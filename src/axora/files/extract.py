"""Text extraction for attachments (AX-15 F2).

Pure parsers — no LLM cost. Output is bounded by the caller
(`extracted_text` cap) so a huge PDF can't flood the prompt.
"""

from __future__ import annotations

import csv
import io
import logging
from typing import Any

logger = logging.getLogger("axora.files.extract")

SUPPORTED_EXTENSIONS = {
    ".txt", ".md", ".csv", ".json", ".log",
    ".pdf", ".docx", ".xlsx",
}


def _decode_text(data: bytes) -> str | None:
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def _extract_csv(data: bytes) -> str | None:
    text = _decode_text(data)
    if text is None:
        return None
    # Keep it readable: cap rows and columns for the prompt.
    try:
        rows = list(csv.reader(io.StringIO(text)))[:500]
        if not rows:
            return text[:50000]
        width = max(len(r) for r in rows)
        lines = [" | ".join((r + [""] * width)[:width]) for r in rows]
        return "\n".join(lines)
    except csv.Error:
        return text[:50000]


def _extract_pdf(data: bytes) -> str | None:
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for page in reader.pages[:50]:  # cap pages
            parts.append(page.extract_text() or "")
        return "\n".join(parts)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pdf extraction failed: %s", exc)
        return None


def _extract_docx(data: bytes) -> str | None:
    try:
        import docx
        document = docx.Document(io.BytesIO(data))
        return "\n".join(p.text for p in document.paragraphs if p.text.strip())
    except Exception as exc:  # noqa: BLE001
        logger.warning("docx extraction failed: %s", exc)
        return None


def _extract_xlsx(data: bytes) -> str | None:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        parts = []
        for ws in wb.worksheets[:5]:
            parts.append(f"## Feuille: {ws.title}")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 500:
                    break
                cells = ["" if c is None else str(c) for c in row]
                if any(cells):
                    parts.append(" | ".join(cells))
        wb.close()
        return "\n".join(parts)
    except Exception as exc:  # noqa: BLE001
        logger.warning("xlsx extraction failed: %s", exc)
        return None


def extract_text(filename: str, data: bytes) -> tuple[str | None, str]:
    """Return (text, status). status: ok | failed | unsupported."""
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in SUPPORTED_EXTENSIONS:
        return None, "unsupported"
    try:
        if ext == ".pdf":
            text = _extract_pdf(data)
        elif ext == ".docx":
            text = _extract_docx(data)
        elif ext == ".xlsx":
            text = _extract_xlsx(data)
        elif ext == ".csv":
            text = _extract_csv(data)
        else:  # txt/md/json/log
            text = _decode_text(data)
        if text is None:
            return None, "failed"
        return text, "ok"
    except Exception as exc:  # noqa: BLE001
        logger.warning("extraction failed for %s: %s", filename, exc)
        return None, "failed"
