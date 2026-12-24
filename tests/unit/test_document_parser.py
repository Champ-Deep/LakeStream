"""Offline unit tests for the Parse Bytes document parser + NAICS crosswalk."""

import base64
import io
import zipfile

import pytest

from src.scraping.parser import document_reader
from src.scraping.parser.document_parser import (
    DocumentParseResult,
    detect_document_type,
    parse_document,
)
from src.services.naics_crosswalk import industry_to_codes


def _docx(words: str, picture: str = "") -> bytes:
    """A Word file with one paragraph, and a picture that is a link when asked."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    wp = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    pic = "http://schemas.openxmlformats.org/drawingml/2006/picture"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    drawing = (
        f'<w:r><w:drawing><wp:inline xmlns:wp="{wp}"><a:graphic xmlns:a="{a}"><a:graphicData>'
        f'<pic:pic xmlns:pic="{pic}"><pic:blipFill><a:blip r:link="p1"/></pic:blipFill></pic:pic>'
        "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r>"
    ) if picture else ""
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w") as parts:
        parts.writestr("word/document.xml", (
            f'<w:document xmlns:w="{w}" xmlns:r="{r}"><w:body><w:p>'
            f"<w:r><w:t>{words}</w:t></w:r>{drawing}</w:p></w:body></w:document>"))
        parts.writestr("_rels/.rels", (
            f'<Relationships xmlns="{package}"><Relationship Id="d1" '
            f'Type="{r}/officeDocument" Target="word/document.xml"/></Relationships>'))
        if picture:
            parts.writestr("word/_rels/document.xml.rels", (
                f'<Relationships xmlns="{package}"><Relationship Id="p1" '
                f'Type="{r}/image" Target="{picture}" TargetMode="External"/></Relationships>'))
    return file.getvalue()


class TestDetectDocumentType:
    def test_pdf_magic_bytes(self):
        assert detect_document_type(None, None, b"%PDF-1.7\n...") == "pdf"

    def test_docx_zip_magic(self):
        content = b"PK\x03\x04" + b"..." + b"word/document.xml" + b"..."
        assert detect_document_type("resume.docx", None, content) == "docx"

    def test_html_magic(self):
        assert detect_document_type(None, None, b"<!doctype html><html>") == "html"

    def test_content_type_fallback(self):
        assert detect_document_type(None, "application/pdf", b"garbage") == "pdf"

    def test_extension_fallback(self):
        assert detect_document_type("notes.md", None, b"hello world") == "markdown"

    def test_plain_text_default(self):
        assert detect_document_type(None, None, b"just some text") == "text"


class TestParseDocument:
    def test_html_to_markdown(self):
        html = b"<html><body><main><h1>Title</h1><p>Body text</p></main></body></html>"
        result = parse_document(html, content_type="text/html")
        assert result.source_type == "html"
        assert "# Title" in result.markdown
        assert result.content_hash
        assert result.complete

    def test_word_to_markdown(self):
        result = parse_document(_docx("First words"))
        assert result.source_type == "docx"
        assert result.markdown == result.text == "First words"
        assert result.complete

    def test_word_file_does_not_bring_in_other_files(self, tmp_path):
        secret = tmp_path / "secret.png"
        secret.write_bytes(b"not for the reader")
        result = parse_document(_docx("Words", picture=secret.as_uri()))
        assert "Words" in result.text
        assert base64.b64encode(secret.read_bytes()).decode() not in result.markdown

    @pytest.mark.parametrize("content_type", ["text/html", None])
    def test_keeps_the_plain_text_when_the_markdown_is_too_much(self, monkeypatch, content_type):
        monkeypatch.setattr(document_reader, "MAX_PRINTED", 70)
        content = b"<html><b>Some</b> words</html>" if content_type else _docx("Some words")
        result = parse_document(content, content_type=content_type)
        assert result.markdown.split() == result.text.split() == ["Some", "words"]
        assert not result.complete

    def test_damaged_word_file_raises(self):
        with pytest.raises(ValueError, match="damaged"):
            parse_document(_docx("Some words")[:300], filename="cut.docx")

    def test_text_passthrough(self):
        result = parse_document(b"plain content", content_type="text/plain")
        assert result.source_type == "text"
        assert result.markdown == "plain content"

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="Empty document"):
            parse_document(b"")

    def test_oversize_raises(self):
        from src.scraping.parser.document_parser import MAX_DOC_BYTES

        with pytest.raises(ValueError, match="too large"):
            parse_document(b"x" * (MAX_DOC_BYTES + 1), content_type="text/plain")

    def test_result_is_dataclass(self):
        assert isinstance(parse_document(b"hi", content_type="text/plain"), DocumentParseResult)


class TestNaicsCrosswalk:
    def test_known_industry(self):
        naics, sic = industry_to_codes("Software")
        assert naics == "5112"
        assert sic == "7372"

    def test_case_insensitive(self):
        assert industry_to_codes("software") == industry_to_codes("Software")

    def test_unknown_returns_none(self):
        assert industry_to_codes("Nonexistent Industry") == (None, None)

    def test_none_returns_none(self):
        assert industry_to_codes(None) == (None, None)

    def test_all_taxonomy_industries_mapped(self):
        from src.models.lake_b2b import LAKE_B2B_INDUSTRIES

        for industry in LAKE_B2B_INDUSTRIES:
            naics, sic = industry_to_codes(industry)
            assert naics and sic, f"{industry} has no NAICS/SIC mapping"
