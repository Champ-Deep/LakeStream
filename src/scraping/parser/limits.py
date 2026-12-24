"""Keep a page small enough to parse.

An HTML parser needs time with the square of how deep the tags stand in each other, and
nothing else runs meanwhile. Real pages stay under a few hundred. How deep a page is depends
on many rules about which tags close which, so it is not guessed from the text: the parser
itself tries the page first, in a process of its own that can be stopped.
"""

from __future__ import annotations

import asyncio
import re
import sys

import structlog

log = structlog.get_logger()

MAX_DEPTH = 3_000
MAX_CHARS = 8_000_000
PARSE_SECONDS = 1.0
TRY_SECONDS = 5.0
TRY_BYTES = 2_000_000_000

_TAG = re.compile(r"<[a-zA-Z]")

TOO_MUCH = 3

# Ends with 0 when the page is quick to parse and no tag stands deeper than the limit, and
# with TOO_MUCH when not.
_TRY = """
import resource, sys, time
from selectolax.parser import HTMLParser

limit, seconds, size = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
resource.setrlimit(resource.RLIMIT_AS, (size, size))
page = sys.stdin.buffer.read()
start = time.process_time()
tree = HTMLParser(page)
if time.process_time() - start > seconds:
    sys.exit(3)
node, depth = tree.root, 1
while node is not None:
    if node.child is not None:
        node, depth = node.child, depth + 1
        if depth > limit:
            sys.exit(3)
        continue
    while node is not None and node.next is None:
        node, depth = node.parent, depth - 1
    node = node.next if node is not None else None
"""


def first_tags(html: str) -> str:
    """The page up to its first ``MAX_DEPTH`` tags, which are quick to parse in any order."""
    if html.count("<") <= MAX_DEPTH:
        return html
    for number, tag in enumerate(_TAG.finditer(html), 1):
        if number > MAX_DEPTH:
            return html[:tag.start()]
    return html


async def bounded(html: str) -> str:
    """The page, or only its first part when it is too long or would take too long to parse."""
    html = html[:MAX_CHARS]
    start = first_tags(html)
    if len(start) == len(html) or await _is_quick(html):
        return html
    log.warning("page_cut", chars=len(html), kept=len(start))
    return start


async def _is_quick(html: str) -> bool:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _TRY, str(MAX_DEPTH), str(PARSE_SECONDS), str(TRY_BYTES),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(TRY_SECONDS):
            await process.communicate(html.encode("utf-8", "replace"))
    except TimeoutError:
        return False
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode not in (0, TOO_MUCH):
        log.error("page_try_failed", code=process.returncode)
    return process.returncode == 0
