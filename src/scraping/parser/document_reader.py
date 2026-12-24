"""Read a document in a process of its own, with a time and a memory limit.

The process prints one JSON object per line as soon as it has it. What was
printed before a limit is kept, so the plain text always comes first:

  - pdf: the metadata, the text of each page, the tables of each page
  - docx, html: the plain text, then the Markdown
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import structlog

log = structlog.get_logger()

READ_SECONDS = 15.0
READ_BYTES = 1_500_000_000
# More than this is not printed, since the caller has to hold it.
MAX_PRINTED = 30_000_000

_ROOT = Path(__file__).resolve().parents[3]


def read_aside(kind: str, content: bytes) -> tuple[list[dict], bool]:
    """What the process printed, and whether it got to the end of the document.

    Blocks, so call it in a thread. HTML has to be in UTF-8.
    """
    command = [sys.executable, "-m", "src.scraping.parser.document_reader",
               kind, str(READ_BYTES), str(MAX_PRINTED)]
    try:
        done = subprocess.run(
            command, input=content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=_ROOT, timeout=READ_SECONDS,
        )
        printed, complete = done.stdout, done.returncode == 0
    except subprocess.TimeoutExpired as e:
        printed, complete = e.stdout or b"", False
    parts = [json.loads(line) for line in printed.split(b"\n")[:-1]]  # the last piece is cut off
    if not complete:
        log.warning(
            "document_cut" if parts else "document_unreadable",
            kind=kind,
            parts_with_text=sum("text" in part for part in parts),
            pages_with_tables=sum("tables" in part for part in parts),
        )
    return parts, complete


def _pdf(content: bytes) -> Iterator[dict]:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(content)
    meta = doc.get_metadata_dict()
    yield {
        "page_count": len(doc),
        "metadata": {
            "title": meta.get("Title", ""),
            "author": meta.get("Author", ""),
            "subject": meta.get("Subject", ""),
            "creator": meta.get("Creator", ""),
            "producer": meta.get("Producer", ""),
            "creation_date": meta.get("CreationDate", ""),
        },
    }
    for page in doc:
        words = page.get_textpage()
        text = words.get_text_range()
        words.close()
        page.close()
        # PDFium puts U+FFFE where a word was hyphenated at a line end.
        yield {"text": text.replace("\ufffe", "").replace("\r\n", "\n").strip()}
    doc.close()

    import pdfplumber

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages:
            tables = [
                [["" if cell is None else str(cell) for cell in row] for row in table if row]
                for table in page.extract_tables()
            ]
            yield {"tables": [table for table in tables if table]}
            page.close()  # drops what pdfplumber keeps for the page


def _docx(content: bytes) -> Iterator[dict]:
    import mammoth

    from src.scraping.parser.markdown import html_to_markdown, plain_text

    read = mammoth.convert_to_html(io.BytesIO(content))
    yield {
        "text": plain_text(read.value),
        "metadata": {"messages": [str(message) for message in read.messages[:10]]},
    }
    yield {
        "markdown": html_to_markdown(read.value, find_main=False),
        "text": html_to_markdown(read.value, find_main=False, strip_images=True),
    }


def _html(content: bytes) -> Iterator[dict]:
    from src.scraping.parser.markdown import html_to_markdown, plain_text

    html = content.decode("utf-8")
    yield {"text": plain_text(html)}
    markdown = html_to_markdown(html)
    yield {"markdown": markdown, "text": markdown}


def main() -> None:
    import resource

    structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))
    read = {"pdf": _pdf, "docx": _docx, "html": _html}[sys.argv[1]]
    memory, room = int(sys.argv[2]), int(sys.argv[3])
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    for part in read(sys.stdin.buffer.read()):
        line = json.dumps(part, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        room -= len(line)
        if room < 0:
            sys.exit(1)
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
