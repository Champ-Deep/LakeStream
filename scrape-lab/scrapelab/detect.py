"""Decide whether a fetch actually got the page, or got a block / challenge / empty shell."""
from __future__ import annotations

import re

from .result import ScrapeResult

BLOCK_STATUSES = {401, 403, 407, 429, 503}

# Markers that mean "this is an anti-bot or interstitial page, not the content".
CHALLENGE_MARKERS = [
    r"just a moment\.\.\.",
    r"attention required! \| cloudflare",
    r"cf-chl-",
    r"checking (if the site connection is secure|your browser)",
    r"verify you are (a )?human",
    r"px-captcha",
    r"captcha-delivery\.com",  # DataDome
    r"request unsuccessful\. incapsula",
    r"access denied.{0,80}(reference|edgesuite|akamai)",
    r"please enable (javascript|js) and (cookies|disable any ad blocker)",
    r"enable javascript to (run|view) this (app|site)",
    r"you need to enable javascript to run this app",
]
_CHALLENGE_RE = re.compile("|".join(CHALLENGE_MARKERS), re.I | re.S)

# A challenge marker inside a long, real page is probably just text about captchas.
CHALLENGE_MAX_CHARS = 6000


def assess(result: ScrapeResult, min_chars: int = 400) -> ScrapeResult:
    """Set result.ok and result.blocked_reason in place and return it."""
    if result.error and not result.markdown:
        result.ok, result.blocked_reason = False, result.blocked_reason or "error"
        return result
    if result.status in BLOCK_STATUSES:
        result.ok, result.blocked_reason = False, f"http_{result.status}"
        return result
    text = result.markdown or ""
    if len(text) < CHALLENGE_MAX_CHARS and _CHALLENGE_RE.search(text + " " + result.title):
        result.ok, result.blocked_reason = False, "challenge"
        return result
    if len(text.strip()) < min_chars:
        result.ok, result.blocked_reason = False, "thin"
        return result
    result.ok, result.blocked_reason = True, ""
    return result


def recall(markdown: str, expected: list[str]) -> float:
    """Share of expected strings found in the page (case-insensitive). 1.0 when nothing is expected."""
    if not expected:
        return 1.0
    low = (markdown or "").lower()
    return round(sum(1 for e in expected if e.lower() in low) / len(expected), 3)
