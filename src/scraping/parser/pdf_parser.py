"""Text, tables and metadata from PDF bytes. `document_reader.py` does the reading."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.scraping.parser.document_reader import read_aside

# Max PDF size to process (10 MB)
MAX_PDF_BYTES = 10 * 1024 * 1024


@dataclass
class PdfParseResult:
    text: str = ""
    tables: list[list[list[str]]] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    word_count: int = 0
    page_count: int = 0
    complete: bool = True  # False when a limit or a damaged file cut it short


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

    parts, complete = read_aside("pdf", content)
    result = PdfParseResult(complete=complete)
    pages = []
    for part in parts:
        if "metadata" in part:
            result.page_count = part["page_count"]
            result.metadata = {**part["metadata"], "page_count": result.page_count}
        elif "text" in part:
            pages.append(part["text"])
        else:
            result.tables += part["tables"]
    result.text = "\n\n".join(page for page in pages if page)
    result.word_count = len(result.text.split())
    return result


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
