"""Keep a page small enough to parse.

An HTML parser needs time with the square of how deep the tags stand in each other: 60,000
open ``<div>`` take 7 seconds, half a million take minutes, and nothing else runs meanwhile.
Real pages stay under a few hundred, so a page is cut where it goes far past that.
"""

from __future__ import annotations

import re

MAX_DEPTH = 3_000
MAX_CHARS = 8_000_000

_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)")
# These have no end tag, or close themselves when the next one starts.
_CLOSE_THEMSELVES = frozenset(
    "area base br col embed hr img input link meta param source track wbr "
    "p li dt dd option optgroup tr td th thead tbody tfoot path".split())


def bounded(html: str) -> str:
    """The page, or the part of it that comes before it gets too deep or too long."""
    html = html[:MAX_CHARS]
    if html.count("<") <= MAX_DEPTH:
        return html
    depth = 0
    for tag in _TAG.finditer(html):
        if tag[2].lower() in _CLOSE_THEMSELVES:
            continue
        depth = max(depth - 1, 0) if tag[1] else depth + 1
        if depth > MAX_DEPTH:
            return html[:tag.start()]
    return html
