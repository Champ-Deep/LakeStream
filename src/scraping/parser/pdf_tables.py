"""Find the tables in a PDF, in a process of its own.

One small page can keep pdfplumber busy for a long time and fill gigabytes, so
the search has a time limit and a memory limit. What was found before a limit is
kept: the process prints each page's tables as soon as it has them.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
from pathlib import Path

import structlog

log = structlog.get_logger()

TABLE_SECONDS = 10.0
TABLE_BYTES = 1_500_000_000

_ROOT = Path(__file__).resolve().parents[3]

# Each search may use TABLE_BYTES, so only this many run at once.
_turn = threading.BoundedSemaphore(2)


def read_tables(content: bytes) -> list[list[list[str]]]:
    """The tables of all pages, each a list of rows. Blocks, so call it in a thread."""
    with _turn:
        try:
            done = subprocess.run(
                [sys.executable, "-m", "src.scraping.parser.pdf_tables", str(TABLE_BYTES)],
                input=content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=_ROOT, timeout=TABLE_SECONDS,
            )
            printed, complete = done.stdout, done.returncode == 0
        except subprocess.TimeoutExpired as e:
            printed, complete = e.stdout or b"", False
    lines = printed.split(b"\n")[:-1]  # the last piece is empty or was cut off
    if not complete:
        log.info("pdf_tables_cut", pages_read=len(lines))
    return [table for line in lines for table in json.loads(line)]


def _print_tables(content: bytes) -> None:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages:
            tables = [
                [["" if cell is None else str(cell) for cell in row] for row in table if row]
                for table in page.extract_tables()
            ]
            print(json.dumps([table for table in tables if table]), flush=True)
            page.close()  # drops what pdfplumber keeps for the page


if __name__ == "__main__":
    import resource

    size = int(sys.argv[1])
    resource.setrlimit(resource.RLIMIT_AS, (size, size))
    _print_tables(sys.stdin.buffer.read())
