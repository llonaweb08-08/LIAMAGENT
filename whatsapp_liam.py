"""Client for the WhatsApp bridge's authenticated local tool endpoint.

Only the bridge holds the token, so the endpoint cannot be triggered by a
web page. Errors are raised as ``ToolError`` with a safe, human-readable
message; raw HTTP bodies and stack traces never reach the model.
"""

from __future__ import annotations

import os

import requests

import liam_google
import liam_keys
import liam_voice

def _bridge_url() -> str:
    # Prefer explicit URL; otherwise follow the same container-local port the
    # bridge binds to (Render injects PORT).
    explicit = os.environ.get("LIAM_BRIDGE_URL")
    if explicit:
        return explicit.rstrip("/")
    port = os.environ.get("LIAM_PORT") or os.environ.get("PORT") or "5678"
    return f"http://127.0.0.1:{port}"

BRIDGE_URL = _bridge_url()

DATA_DIR = os.environ.get("LIAM_DATA_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "LiamWhatsApp"
)
TOKEN_FILE = os.path.join(DATA_DIR, "tool_token")
STOP_FILE = os.path.join(DATA_DIR, "stop_flag")


class ToolError(RuntimeError):
    """A tool action failed; the message is safe to show to the model."""


def _token() -> str:
    try:
        with open(TOKEN_FILE, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError as exc:
        raise ToolError("the WhatsApp bridge is not running") from exc
    if not token:
        raise ToolError("the WhatsApp bridge is not running")
    return token


def _auth_token(payload: dict) -> str:
    """Pick the owner-scoped token for owner actions, else the loopback token.

    The bridge will reject owner-only actions unless LIAM_OWNER_TOKEN is used.
    Member actions, including vps_exec approval requests, keep the old token.
    Neither token is ever printed or returned to the model.
    """
    sender = payload.get("sender")
    if sender:
        from liam_agent.people import _is_owner
        if _is_owner(sender):
            owner_token = os.environ.get("LIAM_OWNER_TOKEN") or ""
            if owner_token:
                return owner_token
    return _token()


def _post(action: str, http_timeout: float = 60, **kwargs) -> str:
    payload = {"action": action}
    # The bridge needs to know who is acting so it can enforce owner-only
    # actions and one-time approvals. Empty values are omitted.
    payload.update({key: value for key, value in kwargs.items() if value is not None})
    try:
        response = requests.post(
            _bridge_url(),  # resolved per call so env overrides take effect
            json=payload,
            headers={"Authorization": "Bearer " + _auth_token(payload)},
            timeout=http_timeout,
        )
    except requests.RequestException as exc:
        # Name the failure type so logs can tell a timeout from a refused
        # connection. Never echo the URL, headers or tokens.
        raise ToolError(
            "the WhatsApp bridge is not reachable (%s)" % type(exc).__name__) from exc

    try:
        data = response.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    message = str(data.get("msg") or "").strip()
    if not response.ok or data.get("ok") is False:
        raise ToolError(message or "the WhatsApp action failed")
    return message or "ok"


def send_message(to: str, text: str, sender: str | None = None) -> str:
    return _post("send", to=to, text=text, sender=sender)


def send_image(to: str, path: str, sender: str | None = None) -> str:
    return _post("image", to=to, path=path, sender=sender, http_timeout=120)


def send_document(to: str, path: str, text: str = "", sender: str | None = None) -> str:
    return _post("document", to=to, path=path, text=text, sender=sender, http_timeout=120)


def send_voice(to: str, text: str, sender: str | None = None,
               chat: str | None = None, group: bool = False) -> str:
    """Synthesize a voice note and send it.

    The free edge-tts engine is tried first. If it fails and a Google key is
    configured, the older Gemini TTS path is used as a backup; otherwise the
    failure is reported honestly instead of sending silence.
    """
    try:
        path, mimetype = liam_voice.synth(text)
    except liam_voice.VoiceUnavailable as exc:
        if str(getattr(liam_keys, "GOOGLE_API_KEY", "") or "").strip():
            try:
                path, mimetype = liam_google.synth_voice(text)
            except Exception as google_exc:
                # Google errors can carry provider detail; expose only the type.
                raise ToolError(
                    f"voice synthesis failed ({type(google_exc).__name__})") from google_exc
        else:
            raise ToolError(str(exc)) from exc
    try:
        result = _post(
            "voice", to=to, path=path, mimetype=mimetype, sender=sender,
            chat=chat, group=bool(group), http_timeout=120)
        if str(result).strip() == "sent":
            return "sent"
        return f"voice note sent to WhatsApp ({mimetype}, id={result})"
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def leave_group(jid: str, sender: str | None = None) -> str:
    return _post("leave", jid=jid, sender=sender)


def permission(jid: str, who: str, allow: bool, sender: str | None = None) -> str:
    return _post(
        "permission", jid=jid, who=who, allow=bool(allow), sender=sender)


def stop(sender: str | None = None) -> str:
    return _post("stop", sender=sender)


def vps_exec(command: str, timeout: int = 120, cwd: str = "",
             sender: str | None = None, chat: str | None = None,
             group: bool = False) -> str:
    """Run a command on the InstaBox VM; non-owner calls need approval."""
    try:
        seconds = max(1, min(3600, int(timeout or 120)))
    except (TypeError, ValueError):
        seconds = 120
    return _post(
        "vps_exec", command=command, timeout=seconds, cwd=cwd or "",
        sender=sender, chat=chat, group=bool(group),
        http_timeout=max(30, seconds + 30))


def vps_transcribe(path: str, sender: str | None = None) -> str:
    """Transcribe an inbound voice note with the VM's local ASR stack."""
    return _post("vps_transcribe", path=path, sender=sender, http_timeout=680)


def vps_upload(path: str, data: str, sender: str | None = None,
               chat: str | None = None, group: bool = False) -> str:
    """Copy base64 bytes to an absolute path on the InstaBox VM (owner only)."""
    return _post(
        "vps_upload", path=path, data=data, sender=sender, chat=chat,
        group=bool(group), http_timeout=120)


def vps_download(path: str, sender: str | None = None,
                 chat: str | None = None, group: bool = False) -> str:
    """Read an absolute path on the InstaBox VM as base64 (owner only)."""
    return _post(
        "vps_download", path=path, sender=sender, chat=chat,
        group=bool(group), http_timeout=120)


def _atomic_write(path: str, value: str) -> None:
    # Keep the name for old callers; the implementation is the shared helper.
    from liam_agent.runtime import _atomic_write_text
    _atomic_write_text(path, value)


def set_stop(value: bool) -> None:
    _atomic_write(STOP_FILE, "1" if value else "0")


def get_stop() -> bool:
    return get_stop_state()[0] == "1"


def get_stop_state() -> tuple[str, float]:
    """Return (raw content, mtime_ns) for per-turn stop detection (PY-31)."""
    try:
        mtime = float(os.path.getmtime(STOP_FILE)) * 1e9
    except OSError:
        mtime = 0.0
    try:
        with open(STOP_FILE, encoding="utf-8") as handle:
            return handle.read().strip(), mtime
    except OSError:
        return "", mtime
