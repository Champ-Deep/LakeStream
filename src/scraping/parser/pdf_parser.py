"""PDF document parser using PDFium (pypdfium2) and pdfplumber.

PDFium reads text and metadata; pdfplumber reads tables. Both come as wheels
with permissive licences (BSD/Apache and MIT), with no system dependencies.
"""

from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass, field

import pdfplumber
import pypdfium2 as pdfium
import structlog

log = structlog.get_logger()

# Max PDF size to process (10 MB)
MAX_PDF_BYTES = 10 * 1024 * 1024

# Finding tables is slow, so after this long the pages left are not searched.
TABLE_SECONDS = 10.0

# PDFium must not be called from two threads at once.
_pdfium_lock = threading.Lock()


@dataclass
class PdfParseResult:
    text: str = ""
    tables: list[list[list[str]]] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    word_count: int = 0
    page_count: int = 0


def parse_pdf(content: bytes) -> PdfParseResult:
    """Extract text, tables, and metadata from PDF bytes.

    Args:
        content: Raw PDF file bytes.

    Returns:
        PdfParseResult with extracted text, tables, metadata, and word count.

    Raises:
        ValueError: If content exceeds MAX_PDF_BYTES.
    """
    if len(content) > MAX_PDF_BYTES:
        raise ValueError(
            f"PDF too large ({len(content)} bytes, max {MAX_PDF_BYTES})"
        )

    result = PdfParseResult()

    try:
        with _pdfium_lock:
            _read_text(content, result)
    except Exception as e:
        log.error("pdf_text_extraction_error", error=str(e))
        return result

    try:
        result.tables = _read_tables(content)
    except Exception as e:
        log.warning("pdf_table_extraction_error", error=str(e))

    return result


def _read_text(content: bytes, result: PdfParseResult) -> None:
    doc = pdfium.PdfDocument(content)
    try:
        result.page_count = len(doc)
        meta = doc.get_metadata_dict()
        result.metadata = {
            "title": meta.get("Title", ""),
            "author": meta.get("Author", ""),
            "subject": meta.get("Subject", ""),
            "creator": meta.get("Creator", ""),
            "producer": meta.get("Producer", ""),
            "creation_date": meta.get("CreationDate", ""),
            "page_count": result.page_count,
        }
        pages = []
        for page in doc:
            text = page.get_textpage().get_text_range()
            # PDFium puts U+FFFE where a word was hyphenated at a line end.
            text = text.replace("\ufffe", "").replace("\r\n", "\n").strip()
            if text:
                pages.append(text)
        result.text = "\n\n".join(pages)
        result.word_count = len(result.text.split())
    finally:
        doc.close()


def _read_tables(content: bytes) -> list[list[list[str]]]:
    tables = []
    stop = time.monotonic() + TABLE_SECONDS
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            if time.monotonic() > stop:
                log.info("pdf_tables_cut", pages_read=number - 1, pages=len(pdf.pages))
                break
            for table in page.extract_tables():
                rows = [["" if cell is None else str(cell) for cell in row] for row in table if row]
                if rows:
                    tables.append(rows)
            page.close()  # drops what pdfplumber keeps for the page
    return tables


def pdf_to_markdown(result: PdfParseResult) -> str:
    """Convert PdfParseResult to clean Markdown.

    Includes text content and any tables rendered as Markdown tables.
    """
    parts: list[str] = []

    # Metadata header
    title = result.metadata.get("title", "")
    author = result.metadata.get("author", "")
    if title:
        parts.append(f"# {title}")
    if author:
        parts.append(f"*Author: {author}*")
    if title or author:
        parts.append(f"*Pages: {result.page_count} | Words: {result.word_count}*")
        parts.append("---")

    # Main text
    if result.text:
        parts.append(result.text)

    # Tables
    if result.tables:
        parts.append("\n---\n## Extracted Tables\n")
        for i, table in enumerate(result.tables, 1):
            if len(table) < 2:
                continue

            parts.append(f"### Table {i}")

            # First row as header
            header = table[0]
            parts.append("| " + " | ".join(header) + " |")
            parts.append("| " + " | ".join("---" for _ in header) + " |")

            # Data rows
            for row in table[1:]:
                # Pad row to match header length
                padded = row + [""] * (len(header) - len(row))
                parts.append("| " + " | ".join(padded[:len(header)]) + " |")

            parts.append("")

    return "\n\n".join(parts)
