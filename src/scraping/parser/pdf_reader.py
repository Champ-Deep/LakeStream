"""Read a PDF in a process of its own, with a time and a memory limit.

The process prints one JSON object per line as soon as it has it: first the
metadata, then the text of each page, then the tables of each page. What was
printed before a limit is kept.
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

PDF_SECONDS = 15.0
PDF_BYTES = 1_500_000_000
# More than this is not printed, since the caller has to hold it.
MAX_PRINTED = 30_000_000

_ROOT = Path(__file__).resolve().parents[3]


def read_pdf(content: bytes) -> list[dict]:
    """What the process printed. Blocks, so call it in a thread."""
    command = [sys.executable, "-m", "src.scraping.parser.pdf_reader",
               str(PDF_BYTES), str(MAX_PRINTED)]
    try:
        done = subprocess.run(
            command, input=content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=_ROOT, timeout=PDF_SECONDS,
        )
        printed, complete = done.stdout, done.returncode == 0
    except subprocess.TimeoutExpired as e:
        printed, complete = e.stdout or b"", False
    parts = [json.loads(line) for line in printed.split(b"\n")[:-1]]  # the last piece is cut off
    if not complete:
        log.warning(
            "pdf_cut" if parts else "pdf_unreadable",
            pages=sum("text" in part for part in parts),
            pages_with_tables_read=sum("tables" in part for part in parts),
        )
    return parts


def _parts(content: bytes) -> Iterator[dict]:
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


def main() -> None:
    import resource

    memory, room = int(sys.argv[1]), int(sys.argv[2])
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    for part in _parts(sys.stdin.buffer.read()):
        line = json.dumps(part)
        room -= len(line)
        if room < 0:
            sys.exit(1)
        print(line, flush=True)


if __name__ == "__main__":
    main()
