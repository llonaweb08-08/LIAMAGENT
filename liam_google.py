"""Google Gemini helpers for image generation and voice notes.

The API key is optional. Without it these helpers raise ``GoogleUnavailable``
with a human-readable message, so the agent can report an honest failure
instead of crashing with ``AttributeError``.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import wave

import liam_keys

API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"
_RATE_RE = re.compile(r"rate=(\d+)", re.I)
# Media reading uses the same key as image/voice generation. The model names
# stay overridable so a cheaper or newer Gemini can be selected without a code
# change. Gemini caps the whole inline request at 20 MB, and base64 adds a third,
# so 12 MB of raw media leaves room for the JSON and prompt.
VISION_MODEL = os.environ.get("LIAM_VISION_MODEL", "gemini-2.5-flash")
STT_MODEL = os.environ.get("LIAM_STT_MODEL", "gemini-2.5-flash")
MEDIA_MAX_BYTES = 12 * 1024 * 1024


class GoogleUnavailable(RuntimeError):
    """Raised when image/voice generation is not configured."""


def _key() -> str:
    key = str(getattr(liam_keys, "GOOGLE_API_KEY", "") or "").strip()
    if not key:
        raise GoogleUnavailable(
            "google features are not configured (GOOGLE_API_KEY is missing)"
        )
    return key


def _outbox() -> str:
    base = os.environ.get("LIAM_DATA_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "LiamWhatsApp"
    )
    out = os.path.join(base, "outbox")
    os.makedirs(out, exist_ok=True)
    try:
        os.chmod(out, 0o700)
    except OSError:
        pass
    return out


def _unique(suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix="liam_", suffix=suffix, dir=_outbox())
    os.close(fd)
    return path


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _post(model: str, payload: dict, timeout: int = 90) -> dict:
    # Pass the key as a header, not a query parameter: URLs end up in proxy and
    # server logs. The Generative Language API accepts x-goog-api-key.
    url = f"{API_ROOT}/{model}:generateContent"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": _key()},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(200).decode("utf-8", "replace").replace("\n", " ")[:160]
        except Exception:
            pass
        raise RuntimeError(f"Google API HTTP {exc.code}: {detail}".strip()) from exc
    except Exception as exc:  # network, TLS, timeout, JSON
        raise RuntimeError(f"Google API failed: {type(exc).__name__}") from exc
    if isinstance(body, dict) and body.get("error"):
        raise RuntimeError("Google API returned an error")
    if not isinstance(body, dict):
        raise RuntimeError("Google API returned an unexpected response")
    return body


def _inline_part(body: dict) -> dict:
    candidates = body.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        raise RuntimeError("Google API returned no candidates")
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    for part in reversed(parts):
        if not isinstance(part, dict):
            continue
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            return inline
    raise RuntimeError("Google API returned no media")


def _read_media(path: str, label: str) -> bytes:
    real = os.path.realpath(os.path.abspath(str(path or "")))
    if not os.path.isfile(real):
        raise RuntimeError(f"{label} not found")
    size = os.path.getsize(real)
    if size <= 0:
        raise RuntimeError(f"{label} is empty")
    if size > MEDIA_MAX_BYTES:
        raise RuntimeError(f"{label} is larger than 12 MB")
    with open(real, "rb") as handle:
        return handle.read()


def _audio_mime(path: str) -> str:
    ext = os.path.splitext(str(path or ""))[1].lower()
    fallback = {
        ".ogg": "audio/ogg", ".opus": "audio/ogg", ".mp3": "audio/mpeg",
        ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
        ".flac": "audio/flac",
    }
    mime = fallback.get(ext) or mimetypes.guess_type(str(path))[0] or "audio/ogg"
    if mime == "audio/x-wav":
        mime = "audio/wav"
    if not mime.startswith("audio/"):
        raise RuntimeError("that file is not an audio file")
    return mime


def _text_part(body: dict) -> str:
    candidates = body.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        raise RuntimeError("Google API returned no candidates")
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    out = []
    for part in parts:
        if isinstance(part, dict) and part.get("text"):
            out.append(str(part["text"]))
    text = "\n".join(out).strip()
    if not text:
        raise RuntimeError("Google API returned no text")
    return text


# WhatsApp voice notes are OGG containers around the Opus codec. Gemini's
# audio input accepts OGG Vorbis, not Opus, so a raw .ogg note can be rejected
# even though the upload and the file are valid. ffmpeg (installed in the
# image) converts it to a small mono WAV that Gemini always accepts.
_STT_TRANSCODE_EXTS = (".ogg", ".opus", ".oga")


def _stt_media(path: str) -> tuple[str, str, str]:
    """Return (readable path, mimetype, temporary path to delete)."""
    mime = _audio_mime(path)
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext not in _STT_TRANSCODE_EXTS and mime != "audio/ogg":
        return path, mime, ""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        # No converter on this host: try the original and let the provider
        # answer honestly rather than refusing to attempt a transcription.
        return path, mime, ""
    out = _unique(".wav")
    try:
        result = subprocess.run(
            [ffmpeg, "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "pcm_s16le", out],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if result.returncode == 0 and os.path.getsize(out) > 0:
            return out, "audio/wav", out
    except (OSError, subprocess.SubprocessError):
        pass
    _remove(out)
    return path, mime, ""


def transcribe_audio(path: str) -> str:
    """Transcribe a voice note with Gemini and return plain text."""
    _key()
    read_path, mime, temporary = _stt_media(path)
    try:
        raw = _read_media(read_path, "voice note")
        body = _post(STT_MODEL, {
            "contents": [{"parts": [
                {"text": "Transcribe this voice note exactly as spoken. Preserve "
                         "the speaker's words and language. If there is no speech, "
                         "briefly describe the sounds. Return only the transcript."},
                {"inlineData": {
                    "mimeType": mime,
                    "data": base64.b64encode(raw).decode("ascii"),
                }},
            ]}],
        }, timeout=120)
        return _text_part(body)
    finally:
        if temporary:
            _remove(temporary)


def describe_image(path: str, question: str = "describe this image") -> str:
    """Describe a local image with Gemini."""
    _key()
    raw = _read_media(path, "image")
    mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    if not mime.startswith("image/"):
        raise RuntimeError("that file is not an image")
    body = _post(VISION_MODEL, {
        "contents": [{"parts": [
            {"text": str(question or "describe this image")[:1000]},
            {"inlineData": {
                "mimeType": mime,
                "data": base64.b64encode(raw).decode("ascii"),
            }},
        ]}],
    }, timeout=90)
    return _text_part(body)


def describe_pdf(path: str, question: str = "extract all readable text") -> str:
    """Read a PDF with Gemini. Used when the PDF has no selectable text."""
    _key()
    raw = _read_media(path, "document")
    body = _post(VISION_MODEL, {
        "contents": [{"parts": [
            {"text": str(question or "extract all readable text")[:1000]},
            {"inlineData": {
                "mimeType": "application/pdf",
                "data": base64.b64encode(raw).decode("ascii"),
            }},
        ]}],
    }, timeout=120)
    return _text_part(body)


def generate_image(prompt: str) -> str:
    """Generate one image and return the path of a temporary PNG file."""
    body = _post(
        liam_keys.GOOGLE_IMAGE_MODEL,
        {
            "contents": [{"parts": [{"text": str(prompt or "")}]}],
            "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
        },
    )
    inline = _inline_part(body)
    try:
        raw = base64.b64decode(inline["data"])
    except Exception as exc:
        raise RuntimeError("Google API returned invalid image data") from exc
    if not raw:
        raise RuntimeError("Google API returned an empty image")
    path = _unique(".png")
    with open(path, "wb") as handle:
        handle.write(raw)
    return path


def _write_audio(raw: bytes, mime: str) -> tuple[str, str]:
    """Write PCM or already-encoded audio, returning (path, real mimetype)."""
    lowered = mime.lower()
    if "l16" in lowered or "pcm" in lowered:
        match = _RATE_RE.search(mime)
        rate = int(match.group(1)) if match else 24000
        path = _unique(".wav")
        with wave.open(path, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(raw)
        return path, "audio/wav"
    if "wav" in lowered:
        path = _unique(".wav")
        with open(path, "wb") as handle:
            handle.write(raw)
        return path, "audio/wav"
    if "mpeg" in lowered or "mp3" in lowered:
        path = _unique(".mp3")
        with open(path, "wb") as handle:
            handle.write(raw)
        return path, "audio/mpeg"
    if "ogg" in lowered or "opus" in lowered:
        path = _unique(".ogg")
        with open(path, "wb") as handle:
            handle.write(raw)
        return path, "audio/ogg"
    raise RuntimeError(f"Google API returned unsupported audio type: {mime or 'unknown'}")


def _to_ogg(path: str, mime: str) -> tuple[str, str] | None:
    """Convert to OGG/Opus when ffmpeg exists (WhatsApp's preferred voice format)."""
    if mime == "audio/ogg":
        return path, mime
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out = _unique(".ogg")
    try:
        result = subprocess.run(
            [ffmpeg, "-y", "-i", path, "-c:a", "libopus", "-b:a", "32k", out],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if result.returncode == 0 and os.path.getsize(out) > 0:
            _remove(path)
            return out, "audio/ogg"
    except (OSError, subprocess.SubprocessError):
        pass
    _remove(out)
    return None


def synth_voice(text: str) -> tuple[str, str]:
    """Synthesize a voice note and return (path, mimetype).

    Gemini TTS returns raw PCM; it is wrapped in a real WAV container. If
    ffmpeg is available it is converted to OGG/Opus, which WhatsApp treats as
    a proper voice note. Without ffmpeg the WAV is still valid audio.
    """
    body = _post(
        liam_keys.GOOGLE_TTS_MODEL,
        {
            "contents": [{"parts": [{"text": str(text or "")}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": "Kore"}
                    }
                },
            },
        },
    )
    inline = _inline_part(body)
    try:
        raw = base64.b64decode(inline["data"])
    except Exception as exc:
        raise RuntimeError("Google API returned invalid audio data") from exc
    if not raw:
        raise RuntimeError("Google API returned empty audio")
    mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
    path, real_mime = _write_audio(raw, mime)
    converted = _to_ogg(path, real_mime)
    if converted:
        return converted
    return path, real_mime
