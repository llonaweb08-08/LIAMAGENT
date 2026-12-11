from __future__ import annotations

import email
import html
import http.client
import imaplib
import ipaddress
import json
import os
import re
import shlex
import socket
import ssl
import urllib.parse
import urllib.request

import liam_keys

from .runtime import (
    BASE_DIR, FILE_READ_MAX, SHELL_OUTPUT_MAX, VPS_EXEC_MAX,
    _atomic_write_text, _env_int,
)
from .state import _clamp_timeout

_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".home", ".lan")


class _SafeUrl(str):
    """A validated URL that also carries the vetted address for this hop."""


def _generous_timeout(env_name, default=3600):
    """No short per-call cap; only the overall turn deadline bounds a call."""
    return _clamp_timeout(_env_int(env_name, default, 5, 7200))


# Search is a lookup, not a long task. Without its own cap a single dead
# DuckDuckGo endpoint can hold a reply for the whole web timeout.
SEARCH_TIMEOUT = _env_int("LIAM_SEARCH_TIMEOUT", 15, 5, 120)


def _safe_url(url: str) -> str:
    """Only allow public http(s) targets; block file://, localhost and SSRF."""
    # A value returned by this function already passed the check and carries
    # the vetted address. Reuse it instead of paying for a second DNS lookup.
    if isinstance(url, _SafeUrl) and getattr(url, "pinned_ip", ""):
        return url
    value = str(url or "").strip()
    try:
        parsed = urllib.parse.urlparse(value)
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("that URL is not valid") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("only public http(s) URLs are allowed")
    if parsed.username or parsed.password:
        raise ValueError("URLs with credentials are not allowed")
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES):
        raise ValueError("local addresses are not allowed")
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("could not resolve that site") from exc
    if not addresses:
        raise ValueError("could not resolve that site")
    pinned = None
    for info in addresses:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError as exc:
            raise ValueError("could not resolve that site") from exc
        if not ip.is_global:
            raise ValueError("local addresses are not allowed")
        if pinned is None:
            pinned = str(ip)
    safe = _SafeUrl(value)
    safe.pinned_ip = pinned
    return safe


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-run the SSRF check on every redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe = _safe_url(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            # Hand the validated address to the connection handler. It must
            # dial this IP, not resolve the hostname a second time.
            new._liam_safe = safe
        return new


def _pinned_connection(base, pinned_ip):
    """Build a connection class that dials the vetted IP, not a fresh lookup.

    Keeping the original host on the connection preserves the Host header and
    TLS SNI. Only the TCP destination is pinned, so DNS cannot be flipped to a
    private address between validation and connect (or on a redirect).
    """
    class _PinnedConnection(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # HTTPConnection stores this on the instance in __init__, so a class
            # method alone would never be called. Replace the instance copy too.
            self._create_connection = self._pinned_create_connection

        def _pinned_create_connection(self, address, timeout=None, source_address=None):
            _host, port = address
            return socket.create_connection(
                (pinned_ip, port), timeout, source_address)

    return _PinnedConnection


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        safe = getattr(req, "_liam_safe", None) or _safe_url(req.full_url)
        return self.do_open(
            _pinned_connection(http.client.HTTPConnection, safe.pinned_ip), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        safe = getattr(req, "_liam_safe", None) or _safe_url(req.full_url)
        return self.do_open(
            _pinned_connection(http.client.HTTPSConnection, safe.pinned_ip), req)


def _build_opener():
    # Empty ProxyHandler: a local proxy would bypass the pinned destination.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _SafeRedirectHandler(),
    )


def _open_url(url, timeout=None, headers=None):
    safe = _safe_url(url)
    request = urllib.request.Request(str(safe), headers=dict(headers or {}))
    request._liam_safe = safe
    return _build_opener().open(request, timeout=timeout or _generous_timeout("LIAM_WEB_TIMEOUT"))


def _http_json(url, payload=None, headers=None, timeout=None):
    from ._compat import agent_mod
    try:
        ua = agent_mod().liam_keys.BROWSER_UA
    except Exception:
        ua = liam_keys.BROWSER_UA
    data = None
    request_headers = {
        "User-Agent": ua,
        "Accept": "application/json",
    }
    request_headers.update(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    safe = _safe_url(url)
    request = urllib.request.Request(str(safe), data=data, headers=request_headers)
    request._liam_safe = safe
    with _build_opener().open(
            request, timeout=timeout or _generous_timeout("LIAM_WEB_TIMEOUT")) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def web_fetch(url):
    from ._compat import agent_mod
    a = agent_mod()
    safe = a._safe_url(url)
    try:
        timeout = _generous_timeout("LIAM_FETCH_TIMEOUT")
        with a._open_url(safe, timeout=timeout, headers={
            "User-Agent": a.liam_keys.BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
        }) as response:
            data = response.read(300000)
            charset = response.headers.get_content_charset() or "utf-8"
        text = data.decode(charset, "replace")
        # Markup removal is best-effort: active blocks and tags are dropped,
        # entities are decoded, then whitespace is collapsed for readability.
        text = re.sub(r"<script.*?</script>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<noscript.*?</noscript>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = html.unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:8000] or "(empty page)"
    except ValueError:
        raise
    except Exception as e:
        return f"fetch failed: {type(e).__name__}"


def _search_tavily(query):
    from ._compat import agent_mod
    a = agent_mod()
    body = a._http_json("https://api.tavily.com/search", {
        "api_key": a.liam_keys.TAVILY_API_KEY,
        "query": query,
        "max_results": 8,
        "search_depth": "basic",
    }, timeout=SEARCH_TIMEOUT)
    out = []
    for item in (body.get("results") or [])[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip() or "(untitled)"
        link = str(item.get("url") or "").strip()
        snippet = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()[:240]
        out.append(f"- {title}: {link}" + (f"\n  {snippet}" if snippet else ""))
    return out


def _search_brave(query):
    from ._compat import agent_mod
    a = agent_mod()
    url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({
        "q": query, "count": 8, "safesearch": "moderate",
    })
    body = a._http_json(url, headers={
        "X-Subscription-Token": a.liam_keys.BRAVE_API_KEY,
        "Accept": "application/json",
    }, timeout=SEARCH_TIMEOUT)
    out = []
    for item in (((body.get("web") or {}).get("results")) or [])[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip() or "(untitled)"
        link = str(item.get("url") or "").strip()
        snippet = re.sub(r"\s+", " ", str(item.get("description") or "")).strip()[:240]
        out.append(f"- {title}: {link}" + (f"\n  {snippet}" if snippet else ""))
    return out


def _search_serper(query):
    from ._compat import agent_mod
    a = agent_mod()
    body = a._http_json("https://google.serper.dev/search", {
        "q": query, "num": 8,
    }, headers={"X-API-KEY": a.liam_keys.SERPER_API_KEY}, timeout=SEARCH_TIMEOUT)
    out = []
    for item in (body.get("organic") or [])[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip() or "(untitled)"
        link = str(item.get("link") or "").strip()
        snippet = re.sub(r"\s+", " ", str(item.get("snippet") or "")).strip()[:240]
        out.append(f"- {title}: {link}" + (f"\n  {snippet}" if snippet else ""))
    return out


def _ddg_target(href):
    value = str(href or "").replace("&amp;", "&")
    if value.startswith("//"):
        value = "https:" + value
    parsed = urllib.parse.urlparse(value)
    if parsed.hostname and parsed.hostname.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parsed.query).get("uddg", [""])[0]
        return urllib.parse.unquote(target) or value
    return value


def _ddg_clean_title(raw):
    title = re.sub(r"<.*?>", " ", str(raw or ""))
    return re.sub(r"\s+", " ", title).strip()


def _ddg_parse_html(page):
    out = []
    for match in re.finditer(
            r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
        link = _ddg_target(match.group(1))
        title = _ddg_clean_title(match.group(2)) or "(untitled)"
        try:
            _safe_url(link)
        except ValueError:
            continue
        out.append(f"- {title}: {link}")
        if len(out) >= 8:
            break
    return out


def _ddg_parse_lite(page):
    out, seen = [], set()
    for match in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
        raw = match.group(1)
        if "uddg=" not in raw and not raw.startswith(("http://", "https://", "//")):
            continue
        link = _ddg_target(raw)
        if not link.startswith(("http://", "https://")) or link in seen:
            continue
        parsed = urllib.parse.urlparse(link)
        if parsed.hostname and "duckduckgo.com" in parsed.hostname:
            continue
        title = _ddg_clean_title(match.group(2))
        if not title:
            continue
        try:
            _safe_url(link)
        except ValueError:
            continue
        seen.add(link)
        out.append(f"- {title}: {link}")
        if len(out) >= 8:
            break
    return out


def _search_duckduckgo(query):
    # Try the classic html endpoint first, then the lighter lite endpoint, which
    # is friendlier to cloud IPs where the html endpoint sometimes errors.
    from ._compat import agent_mod
    a = agent_mod()
    try:
        ua = a.liam_keys.BROWSER_UA
    except Exception:
        ua = liam_keys.BROWSER_UA
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    encoded = urllib.parse.urlencode({"q": query})
    endpoints = (
        ("html", "https://html.duckduckgo.com/html/?" + encoded, a._ddg_parse_html),
        ("lite", "https://lite.duckduckgo.com/lite/?" + encoded, a._ddg_parse_lite),
    )
    problems = []
    for name, url, parser in endpoints:
        try:
            with a._open_url(url, headers=headers, timeout=SEARCH_TIMEOUT) as response:
                page = response.read(400000).decode("utf-8", "replace")
            results = parser(page)
            if results:
                return results
            problems.append(f"{name}: no results")
        except Exception as e:
            problems.append(f"{name}: {type(e).__name__}")
    raise RuntimeError("; ".join(problems) or "no results")


def web_search(query):
    from ._compat import agent_mod
    a = agent_mod()
    text = str(query or "").strip()
    if not text:
        return "nothing to search for"
    providers = []
    if a.liam_keys.TAVILY_API_KEY:
        providers.append(("Tavily", a._search_tavily))
    if a.liam_keys.BRAVE_API_KEY:
        providers.append(("Brave", a._search_brave))
    if a.liam_keys.SERPER_API_KEY:
        providers.append(("Serper", a._search_serper))
    providers.append(("DuckDuckGo", a._search_duckduckgo))
    failures = []
    for name, provider in providers:
        try:
            results = provider(text)
            if results:
                return "\n".join(results)
            failures.append(f"{name}: no results")
        except Exception as e:
            failures.append(f"{name}: {type(e).__name__}")
    return "search failed - " + "; ".join(failures[:3])


def _box_exec(command, timeout=None, sender=None):
    """Run a command on the InstaBox VM through the bridge tool endpoint.

    Shell and file work no longer run on the local host, the machine that holds
    the WhatsApp socket; they run on the box so that host keeps memory for the
    socket, the agent and its turn state.
    """
    from ._compat import agent_mod
    agent = agent_mod()
    # A timeout the model asked for is authoritative; the env var is only the
    # default when the call did not specify one. Either way the InstaBox API
    # rejects anything above VPS_EXEC_MAX (600) outright, which used to make
    # every default shell call fail before the command even started.
    seconds = (_clamp_timeout(float(timeout)) if timeout is not None
               else _generous_timeout("LIAM_SHELL_TIMEOUT"))
    seconds = max(1.0, min(float(VPS_EXEC_MAX), seconds))
    return str(agent.wa.vps_exec(
        str(command or ""), timeout=seconds, cwd="", sender=sender or agent.OWNERS[0],
        chat=agent.OWNERS[0], group=False) or "")


def _box_script_exec(script, timeout=120, sender=None) -> str:
    """Stage a python script on the box and run it there, returning its output."""
    from . import integrations as _integrations
    from ._compat import agent_mod
    agent = agent_mod()
    path = _integrations._vps_stage("liam_tool_%s.py" % os.urandom(6).hex(), str(script or ""))
    seconds = max(1.0, min(float(VPS_EXEC_MAX), _clamp_timeout(timeout)))
    # Remove the staged script in the same exec: a follow-up call would wake the
    # VM again and every file_read/email left another copy behind on its disk.
    quoted_path = shlex.quote(path)
    out = agent.wa.vps_exec(
        "cd %s && PYTHONPATH=%s python3 %s; rc=$?; rm -f %s; exit $rc" % (
            shlex.quote(_integrations.VPS_BROWSER_DIR),
            shlex.quote(_integrations.VPS_PYLIB_DIR),
            quoted_path, quoted_path),
        timeout=seconds, cwd="", sender=sender or agent.OWNERS[0],
        chat=agent.OWNERS[0], group=False)
    out_text = str(out or "")
    if not _integrations._vps_ok(out_text):
        raise RuntimeError("remote tool failed")
    idx = out_text.find("\n")
    text = out_text[idx + 1:] if idx > 0 and out_text[:idx].startswith("exit=") else out_text
    return text.strip()[:8000]


def file_read(path):
    p = str(path or "").strip()
    if not p:
        return "read failed: empty path"
    script = (
        "import os\n"
        "p = " + repr(p) + "\n"
        "if not os.path.isfile(p):\n"
        '    raise SystemExit(3)\n'
        "with open(p, 'r', encoding='utf-8', errors='replace') as handle:\n"
        "    print(handle.read(" + str(FILE_READ_MAX) + ")[:"
        + str(FILE_READ_MAX) + "])\n"
    )
    try:
        return _box_script_exec(script, timeout=600) or "read failed: empty"
    except Exception as e:
        return f"read failed: {type(e).__name__}"


def file_write(path, content):
    p = str(path or "").strip()
    value = str(content or "")
    if not p:
        return "write failed: empty path"
    script = (
        "import os\n"
        "p = " + repr(p) + "\n"
        "c = " + repr(value) + "\n"
        "os.makedirs(os.path.dirname(p) or '.', exist_ok=True)\n"
        "with open(p, 'w') as handle:\n"
        "    handle.write(c)\n"
    )
    try:
        _box_script_exec(script, timeout=600)
        return f"wrote {len(value)} bytes to {p}"
    except Exception as e:
        return f"write failed: {type(e).__name__}"


def shell_exec(command, timeout=None):
    if isinstance(command, (list, tuple)):
        text = " ".join(str(x) for x in command).strip()
    else:
        text = str(command or "").strip()
    if not text:
        return "empty command"
    if len(text) > 8000:
        return "command is too long"
    try:
        out = _box_exec(text, timeout)
    except Exception as e:
        # ToolError messages are written for the model and contain no secrets
        # (the bridge never returns a token, URL or traceback). Showing the
        # detail turns an opaque "ToolError" into an actionable cause; other
        # exception types stay type-only in case they carry local paths.
        detail = str(e).strip().splitlines()[0][:300] if str(e).strip() else ""
        if type(e).__name__ == "ToolError" and detail:
            return f"exec failed: {detail}"
        return f"exec failed: {type(e).__name__}"
    # A chatty command (find /, journalctl, a build log) must not push the whole
    # turn over the model's context or the bridge frame budget.
    if len(out) > SHELL_OUTPUT_MAX:
        return out[:SHELL_OUTPUT_MAX].rstrip() + "\n… [output truncated]"
    return out


def _imap_body(message):
    """Plain-text body of one email, without attachments."""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() != "text/plain":
                continue
            if "attachment" in str(part.get("Content-Disposition") or "").lower():
                continue
            payload = part.get_payload(decode=True) or b""
            return payload.decode(part.get_content_charset() or "utf-8", "replace")
        return ""
    payload = message.get_payload(decode=True) or b""
    return payload.decode(message.get_content_charset() or "utf-8", "replace")


def email_read(folder="INBOX", limit=5):
    """Read recent mail directly from the agent host over IMAP.

    The credentials live in the agent's environment (LIAM_EMAIL_*). Running the
    IMAP session here rather than on the InstaBox VM keeps them together and
    avoids shipping a generated script to another machine for a read-only task.
    """
    host = str(os.environ.get("LIAM_EMAIL_HOST") or "").strip()
    user = str(os.environ.get("LIAM_EMAIL_USER") or "").strip()
    password = str(os.environ.get("LIAM_EMAIL_PASSWORD") or "")
    if not host or not user or not password:
        return "email is not set up - the LIAM_EMAIL_* settings are missing"
    folder_value = str(folder or os.environ.get("LIAM_EMAIL_FOLDER") or "INBOX").strip() or "INBOX"
    try:
        port = int(os.environ.get("LIAM_EMAIL_PORT") or 993)
    except (TypeError, ValueError):
        port = 993
    try:
        limit_value = max(1, min(20, int(limit or 5)))
    except (TypeError, ValueError):
        limit_value = 5

    mail = None
    try:
        mail = imaplib.IMAP4_SSL(host, port, timeout=30)
        mail.login(user, password)
        status, _ = mail.select(folder_value, readonly=True)
        if status != "OK":
            return f"email read failed: folder '{folder_value}' is not available"
        status, data = mail.search(None, "ALL")
        if status != "OK" or not data:
            return "email read failed: the mailbox search did not return"
        ids = (data[0] or b"").split()[-limit_value:]
        entries = []
        for message_id in ids:
            status, message_data = mail.fetch(message_id, "(RFC822)")
            if status != "OK" or not message_data:
                continue
            raw = next((part[1] for part in message_data
                        if isinstance(part, tuple) and len(part) > 1), b"")
            try:
                message = email.message_from_bytes(raw)
            except Exception:
                continue
            sender = str(message.get("From") or "(unknown sender)")
            subject = str(message.get("Subject") or "(no subject)")
            body = re.sub(r"\s+", " ", _imap_body(message)).strip()
            entries.append(f"{sender} | Subject: {subject} | {body[:500]}")
        if not entries:
            return f"no mail in {folder_value}"
        return "\n".join(entries)[:8000]
    except imaplib.IMAP4.error:
        return "email read failed: the mail server rejected the login or folder"
    except (socket.timeout, TimeoutError):
        return "email read failed: the mail server timed out"
    except ssl.SSLError:
        return "email read failed: the secure connection to the mail server failed"
    except (ConnectionError, OSError):
        return "email read failed: could not reach the mail server"
    except Exception as e:
        return f"email read failed: {type(e).__name__}: {str(e)[:120]}"
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass


def create_tool(name, code):
    # Inert: writes a module file only. Nothing in this agent auto-imports tools/.
    safe = re.sub(r"[^a-zA-Z0-9_]", "", str(name or ""))
    if not safe or safe[0].isdigit():
        return "invalid tool name"
    tools_dir = os.path.join(BASE_DIR, "tools")
    os.makedirs(tools_dir, exist_ok=True)
    path = os.path.join(tools_dir, safe + ".py")
    try:
        _atomic_write_text(path, str(code or ""), mode=0o600)
    except OSError as e:
        return f"create failed: {type(e).__name__}: {e}"
    return f"created tool file {path}; manual review required (no auto-load)"
