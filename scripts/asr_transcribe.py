"""Transcribe one voice note with the VM's local faster-whisper stack.

The bridge uploads this script and the audio, runs it with the VM's ASR venv,
and removes both files afterwards. Only the transcript goes to stdout; all
diagnostics go to stderr so the bridge can return a clean string.

No audio leaves the InstaBox VM and no Google key is involved.
"""

from __future__ import annotations

import glob
import os
import sys


def _hub_roots():
    roots = []
    for name in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        value = str(os.environ.get(name) or "").strip()
        if value:
            roots.append(value)
    hf_home = str(os.environ.get("HF_HOME") or "").strip()
    if hf_home:
        roots.append(os.path.join(hf_home, "hub"))
    xdg = str(os.environ.get("XDG_CACHE_HOME") or "").strip()
    if xdg:
        roots.append(os.path.join(xdg, "huggingface", "hub"))
    roots.append(os.path.expanduser("~/.cache/huggingface/hub"))
    roots.append("/data/home/liam/.cache/huggingface/hub")
    return roots


def _complete_model(path):
    # A Hugging Face cache entry is only usable once the CT2 weights landed.
    return bool(glob.glob(os.path.join(path, "snapshots", "*", "model.bin")))


def _cached_models():
    seen = set()
    for root in _hub_roots():
        if not os.path.isdir(root):
            continue
        for path in glob.glob(os.path.join(root, "models--*--faster-whisper-*")):
            if not _complete_model(path):
                continue
            name = os.path.basename(path)
            model_id = name[len("models--"):].replace("--", "/", 1)
            if model_id and model_id not in seen:
                seen.add(model_id)
                yield model_id


_QUALITY = ("large-v3", "large-v2", "large", "medium", "small", "base", "tiny")


def _rank(model_id):
    lowered = model_id.lower()
    for index, name in enumerate(_QUALITY):
        if name in lowered:
            # Prefer the multilingual model over the same-size English one.
            return index, 1 if lowered.endswith(".en") else 0
    return len(_QUALITY), 1


def _pick_model():
    """Return (model, local_only). Prefer a model already cached on the VM."""
    requested = str(os.environ.get("LIAM_WHISPER_MODEL") or "").strip()
    if requested:
        return requested, False
    cached = sorted(_cached_models(), key=_rank)
    if cached:
        return cached[0], True
    # Nothing cached: let faster-whisper fetch a small multilingual model once.
    return "base", False


def _load(WhisperModel, model_name, local_only):
    last = None
    for compute in ("int8", "float32"):
        try:
            return WhisperModel(
                model_name,
                device="cpu",
                compute_type=compute,
                local_files_only=local_only,
            )
        except Exception as exc:  # noqa: BLE001 - report the final reason
            last = exc
    raise last


def _segments(model, audio, vad):
    segments, _info = model.transcribe(
        audio,
        beam_size=5,
        vad_filter=vad,
        condition_on_previous_text=False,
        no_speech_threshold=0.6,
    )
    # The generator does the work lazily, so consume it here.
    return [segment.text.strip() for segment in segments if segment.text.strip()]


def main():
    if len(sys.argv) != 2:
        print("usage: asr_transcribe.py <audio>", file=sys.stderr)
        return 2
    audio = sys.argv[1]
    if not os.path.isfile(audio) or os.path.getsize(audio) <= 0:
        print("audio file is missing or empty", file=sys.stderr)
        return 2

    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        print(f"faster-whisper is not importable: {exc}", file=sys.stderr)
        return 3

    model_name, local_only = _pick_model()
    try:
        model = _load(WhisperModel, model_name, local_only)
    except Exception as exc:  # noqa: BLE001
        print(f"could not load whisper model {model_name}: {exc}", file=sys.stderr)
        return 4

    try:
        try:
            parts = _segments(model, audio, True)
        except Exception:  # VAD may be unavailable on an older install
            parts = _segments(model, audio, False)
    except Exception as exc:  # noqa: BLE001
        print(f"transcription failed: {exc}", file=sys.stderr)
        return 5

    print(" ".join(" ".join(parts).split()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
