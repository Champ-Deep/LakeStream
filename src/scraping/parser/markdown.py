"""Shared HTML→Markdown conversion and content hashing.

Consolidates the previously duplicated converters in ScraperService and
LLMExtractor so markdown output, LLM input, and persisted page content all
come from one implementation.
"""

import asyncio
import hashlib
import re
import sys

import structlog
from markdownify import markdownify as md
from selectolax.parser import HTMLParser

from src.utils.aside import python_aside

log = structlog.get_logger()

# Main-content containers, tried in order. Superset of both former lists.
DEFAULT_MAIN_SELECTORS = [
    "main",
    "article",
    "[role='main']",
    "#content",
    ".content",
    ".main-content",
    "#main-content",
    ".post-content",
    ".entry-content",
]

# Noise removed before conversion.
DEFAULT_NOISE_SELECTORS = (
    "nav, footer, header, aside, .sidebar, .ads, .cookie-banner, .popup, "
    "script, style, noscript, iframe"
)

LARGE_CHARS = 100_000
CONVERT_SECONDS = 10.0

_MARKDOWN_STRIP_TAGS = ["script", "style", "nav", "footer", "header", "aside"]


# A main-content candidate holding less than this share of the page's text is
# rejected in favour of <body>. Selector priority alone is not enough: on a blog
# *listing* page the first <article> is one post teaser, and on a JS-rendered
# page <main> is often an empty shell — in both cases the highest-priority
# selector matches a container that is missing most of the page's content.
MAIN_CONTENT_MIN_TEXT_SHARE = 0.5


def _text_len(node) -> int:
    return len(node.text(deep=True, strip=True) or "") if node is not None else 0


def find_main_html(
    html: str,
    selectors: list[str] | None = None,
    strip_noise: bool = True,
) -> str:
    """Return the HTML of the main-content container, noise removed.

    Candidates are scored by how much of the page's text they actually hold,
    rather than taking the first selector that matches anything. Falls back to
    <body> (then the whole document) when nothing matches, or when the best
    candidate is missing most of the text.
    """
    tree = HTMLParser(html)

    # Strip noise up front so every candidate — including <body> — is scored on
    # its real content. Previously only the winning container was cleaned.
    if strip_noise:
        for noise in tree.css(DEFAULT_NOISE_SELECTORS):
            noise.decompose()

    body = tree.body

    candidates = []
    for selector in selectors or DEFAULT_MAIN_SELECTORS:
        node = tree.css_first(selector)
        if node is not None:
            candidates.append(node)

    if not candidates:
        return (body.html if body is not None else None) or html

    # Highest text volume wins; selector order breaks ties, since max() keeps
    # the first of equal scores.
    best = max(candidates, key=_text_len)
    body_len = _text_len(body)
    if body_len and _text_len(best) < body_len * MAIN_CONTENT_MIN_TEXT_SHARE:
        return (body.html or html) if body is not None else html

    return best.html or html


def html_to_markdown(
    html: str,
    *,
    find_main: bool = True,
    selectors: list[str] | None = None,
    strip_images: bool = False,
    max_chars: int | None = None,
) -> str:
    """Convert HTML to clean Markdown.

    find_main: locate and isolate the main-content container first. Set False
        when the caller has already extracted the target node.
    strip_images: drop <img> tags (used for LLM input to save tokens).
    max_chars: truncate the result, appending a marker.
    """
    try:
        source_html = find_main_html(html, selectors) if find_main else html
        if not source_html:
            text = HTMLParser(html).text(separator="\n", strip=True)
            return _truncate(text, max_chars, marker=False)

        strip_tags = list(_MARKDOWN_STRIP_TAGS)
        if strip_images:
            strip_tags.append("img")

        markdown = md(source_html, heading_style="ATX", bullets="-", strip=strip_tags)
        markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
        return _truncate(markdown, max_chars, marker=True)
    except Exception as e:  # pragma: no cover - defensive, mirrors prior behavior
        log.warning("html_to_markdown_failed", error=str(e))
        try:
            tree = HTMLParser(html)
            for tag in tree.css("script, style, noscript"):
                tag.decompose()
            return _truncate(tree.text(separator="\n", strip=True), max_chars, marker=False)
        except Exception:
            return _truncate(html, max_chars, marker=False)


async def markdown_of(html: str) -> str:
    """The Markdown of already isolated content, while the service keeps answering.

    The conversion takes seconds for a large page, so that is done in a process of its own.
    When it takes too long there, the page is given as plain text.
    """
    if len(html) <= LARGE_CHARS:
        return await asyncio.to_thread(html_to_markdown, html, find_main=False)
    code, markdown = await python_aside(
        "-m", "src.scraping.parser.markdown", text=html, seconds=CONVERT_SECONDS)
    if code == 0:
        return markdown
    log.warning("page_given_as_plain_text", chars=len(html), code=code)
    tree = HTMLParser(html)
    for unseen in tree.css("script, style, noscript"):
        unseen.decompose()
    return tree.text(separator="\n", strip=True)


def content_hash(markdown: str) -> str:
    """Stable SHA-256 over normalized markdown for cache/change detection.

    Normalizes whitespace so cosmetic reflow does not register as a change.
    """
    normalized = re.sub(r"\s+", " ", markdown or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _truncate(text: str, max_chars: int | None, marker: bool) -> str:
    if max_chars is None or len(text) <= max_chars:
        return text
    return text[:max_chars] + ("\n\n[... truncated]" if marker else "")


if __name__ == "__main__":  # started by markdown_of
    page = sys.stdin.buffer.read().decode("utf-8")
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))
    sys.stdout.buffer.write(html_to_markdown(page, find_main=False).encode("utf-8", "replace"))
