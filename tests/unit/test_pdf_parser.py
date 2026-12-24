"""Tests for PDF parser."""

import asyncio
import time

import pytest
from structlog.testing import capture_logs

from src.scraping.parser import document_reader
from src.scraping.parser.pdf_parser import (
    MAX_PDF_BYTES,
    PdfParseResult,
    parse_pdf,
    pdf_to_markdown,
)
from src.utils.aside import in_document_thread


def _pdf(*pages: str, title: str = "", author: str = "") -> bytes:
    """A small PDF whose pages hold these drawing commands."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, commands in enumerate(pages):
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>"
        )
        objects.append(f"<< /Length {len(commands)} >>\nstream\n{commands}\nendstream")
    objects.append(f"<< /Title ({title}) /Author ({author}) >>")

    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {len(objects)} 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return out


def _text(text: str, x: int = 72, y: int = 700) -> str:
    return f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET"


def _table(rows: list[list[str]]) -> str:
    """A ruled table, each cell 100 by 20 points."""
    height = 20 * len(rows)
    lines = [f"72 {700 - y} m {72 + 100 * len(rows[0])} {700 - y} l S"
             for y in range(0, height + 1, 20)]
    lines += [f"{72 + 100 * c} 700 m {72 + 100 * c} {700 - height} l S"
              for c in range(len(rows[0]) + 1)]
    cells = [_text(cell, 76 + 100 * c, 686 - 20 * r)
             for r, row in enumerate(rows) for c, cell in enumerate(row)]
    return "\n".join(lines + cells)


def _make_simple_pdf(text: str = "Hello World", pages: int = 1) -> bytes:
    return _pdf(*(_text(f"{text} - Page {i + 1}") for i in range(pages)))


def _make_pdf_with_metadata(title: str, author: str) -> bytes:
    return _pdf(_text("Content here"), title=title, author=author)


class TestParsePdf:
    def test_extracts_text(self):
        pdf_bytes = _make_simple_pdf("Test content")
        result = parse_pdf(pdf_bytes)

        assert "Test content" in result.text
        assert result.word_count > 0
        assert result.page_count == 1

    def test_multi_page(self):
        pdf_bytes = _make_simple_pdf("Multi page doc", pages=3)
        result = parse_pdf(pdf_bytes)

        assert result.page_count == 3
        assert "Page 1" in result.text
        assert "Page 3" in result.text

    def test_extracts_metadata(self):
        pdf_bytes = _make_pdf_with_metadata("My Title", "John Doe")
        result = parse_pdf(pdf_bytes)

        assert result.metadata["title"] == "My Title"
        assert result.metadata["author"] == "John Doe"
        assert result.metadata["page_count"] == 1

    def test_rejects_oversized_pdf(self):
        try:
            # Create bytes larger than MAX_PDF_BYTES
            parse_pdf(b"x" * (MAX_PDF_BYTES + 1))
            assert False, "Should have raised ValueError"
        except ValueError as e:
            assert "too large" in str(e)

    def test_empty_pdf(self):
        result = parse_pdf(_pdf(""))
        assert result.page_count == 1
        assert result.word_count == 0

    def test_reads_tables(self):
        rows = [["Name", "City"], ["Acme", "Oslo"]]
        assert parse_pdf(_pdf(_table(rows))).tables == [rows]

    @pytest.mark.parametrize("limit, value", [("READ_SECONDS", 4), ("READ_BYTES", 300_000_000)])
    def test_a_heavy_page_costs_only_its_own_tables(self, monkeypatch, limit, value):
        monkeypatch.setattr(document_reader, limit, value)
        rows = [["Name", "City"], ["Acme", "Oslo"]]
        heavy = "\n".join([_text("some text")] * 60_000)
        with capture_logs() as logs:
            result = parse_pdf(_pdf(_table(rows), heavy, _table(rows)))
        assert [(e["event"], e["pages_with_tables"]) for e in logs] == [("document_cut", 1)]
        assert result.tables == [rows]
        assert result.page_count == 3 and "Acme" in result.text

    def test_keeps_the_pages_before_it_becomes_too_much_text(self, monkeypatch):
        monkeypatch.setattr(document_reader, "MAX_PRINTED", 1_000)
        result = parse_pdf(_pdf(_text("First page"), _text("long " * 400)))
        assert result.text == "First page"
        assert result.page_count == 2
        assert not result.complete

    async def test_waiting_documents_leave_the_shared_threads_free(self):
        waiting = [in_document_thread(time.sleep, 0.3) for _ in range(12)]
        documents = asyncio.gather(*waiting)
        start = time.monotonic()
        await asyncio.gather(*(asyncio.to_thread(time.sleep, 0) for _ in range(20)))
        assert time.monotonic() - start < 0.25
        await documents

    def test_returns_empty_result_for_invalid_bytes(self):
        result = parse_pdf(b"not a real pdf")
        # Should not crash — returns empty result
        assert result.text == ""
        assert result.page_count == 0


class TestPdfToMarkdown:
    def test_basic_markdown(self):
        result = PdfParseResult(
            text="Hello world content here.",
            metadata={"title": "Test Doc", "author": "Author"},
            page_count=1,
            word_count=4,
        )
        md = pdf_to_markdown(result)

        assert "# Test Doc" in md
        assert "Author" in md
        assert "Hello world content here." in md

    def test_markdown_with_tables(self):
        result = PdfParseResult(
            text="Some text.",
            tables=[[["Name", "Value"], ["A", "1"], ["B", "2"]]],
            metadata={},
            page_count=1,
            word_count=2,
        )
        md = pdf_to_markdown(result)

        assert "| Name | Value |" in md
        assert "| A | 1 |" in md
        assert "Table 1" in md

    def test_no_metadata_no_header(self):
        result = PdfParseResult(
            text="Just text.",
            metadata={"title": "", "author": ""},
            page_count=1,
            word_count=2,
        )
        md = pdf_to_markdown(result)
        assert md.startswith("Just text.")

    def test_empty_result(self):
        result = PdfParseResult()
        md = pdf_to_markdown(result)
        assert md == ""
