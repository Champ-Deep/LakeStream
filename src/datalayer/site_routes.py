"""What it takes to read each site, learned from the pages read so far.

Trying the cheap ways first on a site that always refuses them costs up to a
minute a page. Once two pages in a row needed a browser, or a stealth engine,
the next page of that site starts there. After a week the cheap ways are tried
again, and one page that a plain request can read is enough to forget it.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import structlog

from src.datalayer.db import get_pool
from src.models.scraping import ScrapingTier

log = structlog.get_logger()

DIRECT = "direct"
BROWSER = "browser"
PAGES = 2
_FRESH = "learned_at > now() - interval '7 days'"

_AWAY = (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError)


async def start_for(host: str) -> dict[str, Any]:
    """Arguments for ``ScraperService.scrape`` that skip what is known to fail."""
    try:
        how = await (await get_pool()).fetchval(
            f"SELECT how FROM site_routes WHERE host = $1 AND seen >= $2 AND {_FRESH}",
            host, PAGES)
    except _AWAY as e:
        log.warning("site_route_unread", error=type(e).__name__)
        return {}
    if how is None:
        return {}
    return {"start": ScrapingTier.PLAYWRIGHT, "engine": None if how == BROWSER else how}


async def learn(host: str, how: str) -> None:
    """Note how a page was read. A failure here never costs the caller the page."""
    if how == DIRECT:
        return await forget(host)
    await _write(
        "INSERT INTO site_routes AS r (host, how) VALUES ($1, $2) "
        "ON CONFLICT (host) DO UPDATE SET how = excluded.how, "
        "seen = CASE WHEN r.how = excluded.how THEN r.seen + 1 ELSE 1 END, "
        f"learned_at = CASE WHEN r.how = excluded.how AND r.{_FRESH} "
        "THEN r.learned_at ELSE now() END", host, how)


async def forget(host: str) -> None:
    await _write("DELETE FROM site_routes WHERE host = $1", host)


async def _write(query: str, *args: str) -> None:
    try:
        await (await get_pool()).execute(query, *args)
    except _AWAY as e:
        log.warning("site_route_unsaved", error=type(e).__name__)
