"""What the data layer does. The routes and the MCP tools both call this."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import structlog

from src.config.settings import get_settings
from src.datalayer import site_routes, spend
from src.datalayer.cache import cached
from src.datalayer.db import get_pool
from src.datalayer.errors import ApiError
from src.datalayer.health import count_call
from src.models.scraping import ScrapingTier
from src.scraping.fetcher import stealth_fallback
from src.utils.egress import ResolveError, UnsafeURLError, ensure_safe_url

log = structlog.get_logger()

FETCH_SECONDS = 120
QUEUE_SECONDS = 5  # a page that waited longer than this for a browser timed out because of us
MAX_TEXT = 200_000

# How a page was read, in words a caller can use.
_SOURCES = {
    ScrapingTier.GO_HTTP: "direct",
    ScrapingTier.LIGHTPANDA: "direct",
    ScrapingTier.GO_BROWSER: "browser",
    ScrapingTier.PLAYWRIGHT: "browser",
}

_slots: asyncio.Semaphore | None = None


def _fetch_slots() -> asyncio.Semaphore:
    """A browser needs a lot of memory, so only a few fetches run at once."""
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(get_settings().data_layer_max_fetches)
    return _slots


def stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalise_url(url: str) -> str:
    """The same page under one name: no fragment, host in lower case, a path."""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/",
                       parts.query, ""))


async def _learn_refusal(host: str, known: dict[str, Any]) -> None:
    """The way that used to work does not any more, or no way does."""
    if known.get("start"):
        await site_routes.forget(host)
    else:
        await site_routes.learn(host, site_routes.CLOSED)


async def _read_page(url: str, seconds: float, browser: bool = False) -> dict[str, Any]:
    """Fetch a page the free ways, cheapest first. Never the paid proxy.

    ``browser`` starts with one, for a page whose script adds what a plain request lacks.
    Such a read says nothing about the way that opens the site, so nothing is learned from it.
    """
    from src.services.scraper import ScraperService

    nothing = {"title": None, "text": None, "status_code": None, "source": None, "html": ""}
    host = urlsplit(url).netloc
    known = await site_routes.start_for(host)
    learn = not browser
    if browser and "start" not in known:
        known = known | {"start": ScrapingTier.PLAYWRIGHT}
    queue = stealth_fallback.watch_queue()
    try:
        async with _fetch_slots(), asyncio.timeout(seconds):
            got = await ScraperService().scrape(
                url, proxy_available=False, keep_html=True, **known)
    except TimeoutError:
        if learn and queue.seconds < QUEUE_SECONDS:
            await _learn_refusal(host, known)
        return nothing | {"problem": "timeout"}
    status = got["status_code"] or None
    source = "hard" if got["engine"] else _SOURCES.get(got["tier_used"])
    if learn and (got["blocked"] or known and status is None):
        await _learn_refusal(host, known)
    elif learn and status not in (None, 404, 410):
        await site_routes.learn(host, got["engine"] or source)
    seen = nothing | {"status_code": status, "source": source}
    if status is None:
        return seen | {"problem": "unreachable"}
    if status in (404, 410):
        return seen | {"problem": "not_found"}
    if got["blocked"]:
        return seen | {"problem": "blocked"}
    if status >= 400:
        return seen | {"problem": "http_error"}
    seen["html"] = got.get("html") or ""
    text = got["markdown"].replace("\x00", "").strip()[:MAX_TEXT]
    if not text:
        return seen | {"problem": "no_text"}
    title = (got["metadata"].get("title") or "").strip()
    return seen | {"title": title or None, "text": text, "problem": None}


# Not the source's fault, so they do not count for its health.
_NOT_COUNTED = ("not_found", "unreachable")


async def read_and_count(url: str, seconds: float, browser: bool = False) -> dict[str, Any]:
    page = await _read_page(url, seconds, browser)
    if page["problem"] not in _NOT_COUNTED:
        # After a timeout the source is not known. The browser is the last and slow step.
        await count_call("page", page["source"] or "browser", page["problem"] is None)
    return page


# Raise it when the same page would give another text, so that no old text is given out.
READER_VERSION = 2


async def fetch_page(url: str, max_chars: int, fresh: bool) -> dict[str, Any]:
    try:
        url = normalise_url(url)
        await ensure_safe_url(url)
    except ResolveError:
        pass  # a dead name is an answer about the page, not a mistake in the request
    except UnsafeURLError as e:
        # Which address a private name points to is not the caller's business.
        raise ApiError("invalid_request", f"This address is not on the public web: {url[:200]}",
                       "url") from e
    except ValueError as e:
        raise ApiError("invalid_request", "url: this is not a valid address", "url") from e

    async def read() -> dict[str, Any]:
        page = await read_and_count(url, FETCH_SECONDS)
        del page["html"]  # only the text is kept
        return page

    page, fetched_at, from_cache = await cached(
        "page", f"{READER_VERSION}\n{url}", read, lambda p: p["problem"] is None, fresh)
    text = page["text"]
    return {
        "url": url,
        "title": page["title"],
        "text": text[:max_chars] if text else None,
        "truncated": bool(text) and len(text) > max_chars,
        "problem": page["problem"],
        "status_code": page["status_code"],
        "source": page["source"],
        "fetched_at": stamp(fetched_at),
        "from_cache": from_cache,
        "cost_usd": 0,
    }


async def _run_search(query: str, limit: int, language: str | None) -> dict[str, Any]:
    from src.services.lakecurrent import LakeCurrentClient

    settings = get_settings()
    client = LakeCurrentClient(settings.lakecurrent_base_url, settings.lakecurrent_timeout)
    try:
        found = await client.search(query, limit=limit, language=language)
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.warning("data_layer_search_failed", error=type(e).__name__)
        await count_call("search", "search_server", False)
        raise ApiError("unavailable", "The search service cannot be reached right now",
                       retry_after=30) from e
    finally:
        await client.close()
    await count_call("search", "search_server", bool(found.results))
    return {"results": [
        {"url": r.url, "title": r.title, "snippet": r.snippet, "published": r.published_date}
        for r in found.results[:limit]
    ]}


async def search_web(query: str, limit: int, language: str | None, fresh: bool) -> dict[str, Any]:
    query = " ".join(query.split())
    key = f"{limit}\n{language or ''}\n{query.lower()}"
    found, fetched_at, from_cache = await cached(
        "search", key, lambda: _run_search(query, limit, language),
        lambda f: bool(f["results"]), fresh)
    return {
        "query": query,
        "results": found["results"],
        "fetched_at": stamp(fetched_at),
        "from_cache": from_cache,
        "cost_usd": 0,
    }


async def get_spend(product: str) -> dict[str, Any]:
    """The product's own caps and what it has used of them."""
    now = await spend.used(await get_pool(), product)

    def part(name: str) -> dict[str, Any]:
        cap, spent, reserved = now[f"{name}_cap"], now[f"{name}_spent"], now["reserved"]
        return {"cap_usd": float(cap), "spent_usd": float(spent), "reserved_usd": float(reserved),
                "left_usd": float(max(cap - spent - reserved, 0)),
                "resets_at": stamp(now[f"{name}_ends"])}

    return {"product": product, "daily": part("day"), "monthly": part("month")}
