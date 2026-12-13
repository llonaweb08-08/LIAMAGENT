"""Local document reading, writing and voice-note transcription.

Inbound media is downloaded by the Node bridge into ``MEDIA_DIR``. The agent
reads it automatically for the current turn, and the owner-only tools can read
it again, rewrite it, and send the result back through WhatsApp.
"""

from __future__ import annotations

import os
import re
import textwrap

import liam_google

from .runtime import MEDIA_DIR, OUTBOX_DIR

DOC_TEXT_MAX = 12000
TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl",
    ".html", ".htm", ".xml", ".yaml", ".yml", ".log", ".ini", ".cfg",
    ".py", ".js", ".ts", ".sh", ".sql", ".css", ".rtf",
}
WRITE_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".json", ".html", ".pdf", ".docx",
}


def _real(path) -> str:
    return os.path.realpath(os.path.abspath(str(path or "")))


def _checked(path) -> str:
    real = _real(path)
    roots = [os.path.realpath(OUTBOX_DIR), os.path.realpath(MEDIA_DIR)]
    if not any(real == root or real.startswith(root + os.sep) for root in roots):
        raise ValueError("documents must be inside the Liam media or outbox folder")
    if not os.path.isfile(real):
        raise ValueError("document not found")
    return real


def _limit(text: str, max_chars: int = DOC_TEXT_MAX) -> str:
    value = str(text or "").strip()
    if len(value) > max_chars:
        return value[:max_chars] + "\n[truncated]"
    return value


def _read_pdf(path: str) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        raise RuntimeError("PDF support is not installed") from exc
    try:
        reader = PdfReader(path)
        parts = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                continue
        text = "\n".join(parts).strip()
    except Exception as exc:
        # An encrypted or malformed PDF may still be readable as an image by
        # the vision model. Try that before giving up.
        try:
            return liam_google.describe_pdf(path)
        except Exception:
            raise RuntimeError(f"PDF read failed: {type(exc).__name__}") from exc
    if not text:
        # A scanned PDF has no selectable text; let Gemini read the pages.
        return liam_google.describe_pdf(path)
    return text


def _read_docx(path: str) -> str:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        raise RuntimeError("DOCX support is not installed") from exc
    document = Document(path)
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.replace("\n", " ").strip() for cell in row.cells]
            parts.append(" | ".join(cells))
    return "\n".join(parts)


def read_document(path, max_chars: int = DOC_TEXT_MAX) -> str:
    """Extract plain text from a document in the media or outbox folder."""
    real = _checked(path)
    ext = os.path.splitext(real)[1].lower()
    if ext in TEXT_EXTENSIONS:
        with open(real, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(max_chars + 1)
    elif ext == ".pdf":
        text = _read_pdf(real)
    elif ext == ".docx":
        text = _read_docx(real)
    else:
        label = ext or "that file"
        raise ValueError(f"cannot read {label} documents; send a PDF, DOCX or text file")
    text = _limit(text, max_chars)
    if not text:
        raise ValueError("the document is empty")
    return text


def _safe_name(name) -> str:
    raw = os.path.basename(str(name or "").strip()) or "document"
    raw = re.sub(r"[^A-Za-z0-9._ -]+", "-", raw).strip(" .-") or "document"
    return raw[:120]


def _pdf_safe(value) -> str:
    return str(value).encode("latin-1", "replace").decode("latin-1")


def _write_pdf(target: str, content: str) -> None:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        raise RuntimeError("PDF support is not installed") from exc
    page_width, page_height = A4
    margin = 20 * 72 / 25.4  # 20 mm
    line_height = 15
    pdf = canvas.Canvas(target, pagesize=A4)
    pdf.setFont("Helvetica", 11)
    y = page_height - margin
    for raw_line in str(content or "").splitlines() or [""]:
        for line in textwrap.wrap(raw_line, width=95) or [""]:
            if y < margin:
                pdf.showPage()
                pdf.setFont("Helvetica", 11)
                y = page_height - margin
            pdf.drawString(margin, y, _pdf_safe(line))
            y -= line_height
    pdf.save()


def _write_docx(target: str, content: str) -> None:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        raise RuntimeError("DOCX support is not installed") from exc
    document = Document()
    for line in str(content or "").splitlines() or [""]:
        document.add_paragraph(line)
    document.save(target)


def write_document(name, content, format="") -> str:
    """Create a document in the outbox and return its absolute path."""
    target_name = _safe_name(name)
    ext = os.path.splitext(target_name)[1].lower()
    requested = str(format or "").strip().lower().lstrip(".")
    if requested:
        ext = "." + requested
        target_name = os.path.splitext(target_name)[0] + ext
    elif not ext:
        ext = ".txt"
        target_name += ext
    if ext not in WRITE_EXTENSIONS:
        raise ValueError(
            "I can create txt, md, csv, json, html, pdf or docx documents")
    target = os.path.join(os.path.realpath(OUTBOX_DIR), target_name)
    if ext == ".pdf":
        _write_pdf(target, content)
    elif ext == ".docx":
        _write_docx(target, content)
    else:
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(str(content or ""))
    return target


def edit_document(path, content) -> str:
    """Rewrite a document as a new copy in the same format, in the outbox."""
    source = _checked(path)
    ext = os.path.splitext(source)[1].lower()
    if ext not in WRITE_EXTENSIONS:
        raise ValueError(
            "I can edit txt, md, csv, json, html, pdf or docx documents")
    stem = os.path.splitext(os.path.basename(source))[0]
    return write_document(f"edited-{stem}{ext}", content, ext.lstrip("."))


def transcribe_audio(path) -> str:
    """Transcribe an inbound voice note on the VM's local ASR stack.

    WhatsApp voice notes are OGG/Opus. Sending them to Google's API requires a
    key this deployment does not have, so the bridge uploads the file to the
    InstaBox VM and runs the faster-whisper venv that already lives there. The
    audio never leaves that VM.
    """
    source = _checked(path)
    from ._compat import agent_mod
    a = agent_mod()
    return str(a.wa.vps_transcribe(source, sender=a.OWNERS[0]) or "").strip()
