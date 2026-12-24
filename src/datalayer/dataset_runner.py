"""Works through datasets one page at a time, inside the service.

Postgres is the queue. A run holds a lease and renews it. When the service stops, the
lease runs out and another run goes on with the pages that are still waiting: a page and
its rows are stored together, so nothing is counted twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from itertools import zip_longest
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import structlog

from src.config.settings import get_settings
from src.datalayer import datasets, extract, mapping, model, service, watches
from src.datalayer.cache import clean, key_hash
from src.datalayer.db import get_pool
from src.datalayer.errors import ApiError
from src.utils.egress import ResolveError, UnsafeURLError, ensure_safe_url

log = structlog.get_logger()

LEASE = "2 minutes"
RENEW_SECONDS = 30
IDLE_SECONDS = 2
WATCH_SECONDS = 5
MAX_ATTEMPTS = 3
MAX_SECONDS = 2 * 60 * 60
PAGE_SECONDS = 240  # longer than for one page on request: nobody is waiting on the line
PAGES_AT_ONCE = 3
SITE_PAUSE = 1.0  # between two pages of one site
SEARCH_RESULTS = 20
_AWAY = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError)  # the database, not the page


async def work() -> None:
    """Run datasets for as long as the service runs."""
    if get_settings().data_layer_database_url:
        if not model.configured():
            log.warning("data_layer_has_no_model", hint="Set DATA_LAYER_MODEL_URL. Without it "
                        "nothing can be planned and most pages give no rows.")
        await asyncio.gather(
            _watcher(), *(_worker() for _ in range(get_settings().data_layer_dataset_runs)))


async def _watcher() -> None:
    while True:
        try:
            await watches.tick()
        except Exception as e:  # the database may be away
            log.warning("data_layer_watches_failed", error=type(e).__name__)
        await asyncio.sleep(WATCH_SECONDS)


async def _worker() -> None:
    while True:
        try:
            busy = await run_next()
        except Exception as e:  # the database may be away
            log.warning("data_layer_datasets_failed", error=type(e).__name__)
            busy = False
        if not busy:
            await asyncio.sleep(IDLE_SECONDS)


async def _claim() -> Any:
    """The oldest dataset of the product with the fewest running, so nobody waits for long."""
    pool = await get_pool()
    await pool.execute(
        "UPDATE datasets SET status = 'failed', problem = 'interrupted', finished_at = now(), "
        "lease_until = NULL WHERE status = 'running' AND lease_until < now() AND attempts >= $1",
        MAX_ATTEMPTS)
    return await pool.fetchrow(
        "UPDATE datasets SET status = 'running', attempts = attempts + 1, "
        f"lease_until = now() + interval '{LEASE}', started_at = coalesce(started_at, now()) "
        "WHERE id = (SELECT id FROM datasets d WHERE status = 'queued' "
        "OR status = 'running' AND lease_until < now() "
        "ORDER BY (SELECT count(*) FROM datasets r WHERE r.product = d.product "
        "AND r.status = 'running' AND r.lease_until > now()), created_at "
        "FOR UPDATE SKIP LOCKED LIMIT 1) "
        "RETURNING *, extract(epoch FROM now() - started_at)::float AS age")


async def run_next() -> bool:
    """Claim one dataset and finish it. False when there is none."""
    dataset = await _claim()
    if dataset is None:
        return False
    pool, run = await get_pool(), _Run(dataset)
    work = asyncio.create_task(run.all_pages())
    try:
        ended = {"status": "done", "problem": None}
        while not work.done():
            await asyncio.wait({work}, timeout=RENEW_SECONDS)
            if not work.done() and not await pool.fetchval(
                    f"UPDATE datasets SET lease_until = now() + interval '{LEASE}' "
                    "WHERE id = $1 AND status = 'running' AND attempts = $2 RETURNING true",
                    dataset["id"], dataset["attempts"]):
                return True  # cancelled, or another run took over
        if problem := work.result():
            ended = {"status": "failed", "problem": problem}
        await pool.execute(
            "UPDATE datasets SET status = $3, problem = $4, limit_reached = $5, "
            "finished_at = now(), lease_until = NULL "
            "WHERE id = $1 AND status = 'running' AND attempts = $2",
            dataset["id"], dataset["attempts"], ended["status"], ended["problem"], run.limit)
    except asyncio.CancelledError:
        # The service is stopping. The next start goes on at once, and this was no failure.
        with contextlib.suppress(Exception):
            await asyncio.shield(pool.execute(
                "UPDATE datasets SET status = 'queued', attempts = attempts - 1, "
                "lease_until = NULL WHERE id = $1 AND status = 'running' AND attempts = $2",
                dataset["id"], dataset["attempts"]))
        raise
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
    return True


class _Run:
    def __init__(self, dataset: Any) -> None:
        self.dataset = dataset
        self.id: UUID = dataset["id"]
        self.job = mapping.Job(
            dataset["task"], dataset["columns"], dataset["one_row_per_page"])
        self.limit: str | None = dataset["limit_reached"]
        self.sites: dict[str, asyncio.Lock] = {}
        self.no_script: set[str] = set()  # sites where a browser saw no more in the empty columns

    async def all_pages(self) -> str | None:
        """Returns why the whole dataset failed, or None."""
        if not self.dataset["searched"] and (problem := await self._search()):
            return problem
        pool = await get_pool()
        loop = asyncio.get_running_loop()
        end = loop.time() + max(MAX_SECONDS - self.dataset["age"], 0)
        running: dict[asyncio.Task[None], int] = {}
        try:
            while self.limit != "rows":
                if loop.time() >= end:
                    self.limit = "time"
                    break
                waiting = await pool.fetch(
                    "SELECT * FROM dataset_pages WHERE dataset_id = $1 AND status = 'waiting' "
                    "AND NOT id = ANY($2::bigint[]) ORDER BY id LIMIT $3",
                    self.id, list(running.values()), PAGES_AT_ONCE - len(running))
                for page in waiting:
                    running[asyncio.create_task(self._page(page))] = page["id"]
                if not running:
                    break
                done, _ = await asyncio.wait(
                    running, timeout=max(end - loop.time(), 0),
                    return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    del running[task]
                    task.result()  # a fault of ours ends this run, and the next one goes on
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        return None

    async def _search(self) -> str | None:
        found, failed = [], 0
        for query in self.dataset["searches"]:
            try:
                got = await service.search_web(query, SEARCH_RESULTS, None, False)
                found.append([r["url"] for r in got["results"]])
            except ApiError:
                failed += 1
        # The first result of each search, then the second of each, and so on.
        urls = []
        for url in (u for turn in zip_longest(*found) for u in turn if u):
            with contextlib.suppress(ValueError):
                if urlsplit(url).scheme in ("http", "https"):
                    urls.append(service.normalise_url(clean(url)))
        async with (await get_pool()).acquire() as conn, conn.transaction():
            given = await conn.fetchval(
                "SELECT count(*) FROM dataset_pages WHERE dataset_id = $1", self.id)
            room = self.dataset["max_pages"] - given
            urls = list(dict.fromkeys(urls))
            if len(urls) > room:
                self.limit = "pages"
            await datasets.add_pages(conn, self.id, urls[:room], "search")
            await conn.execute(
                "UPDATE datasets SET searched = true, limit_reached = $2 WHERE id = $1",
                self.id, self.limit)
        if given or urls:
            return None
        return "search_unavailable" if failed else "nothing_found"

    async def _page(self, page: Any) -> None:
        site = urlsplit(page["url"]).netloc
        async with self.sites.setdefault(site, asyncio.Lock()):
            try:
                seen, rows, found_in, next_url = await self._read(page, site)
            except _AWAY:
                raise
            except Exception as e:  # one odd page must not cost the others
                log.warning("data_layer_page_unreadable", site=site, error=type(e).__name__)
                seen, rows, found_in, next_url = (
                    {"source": None, "problem": "unreadable"}, [], "", None)
            await self._store(page["id"], seen, rows, found_in, next_url)
            await asyncio.sleep(SITE_PAUSE)

    async def _read(
        self, waiting: Any, site: str,
    ) -> tuple[dict[str, Any], list[mapping.Row], str, str | None]:
        url = waiting["url"]
        try:
            await ensure_safe_url(url)
        except ResolveError:
            pass  # the fetch says unreachable
        except (UnsafeURLError, ValueError):
            return {"source": None, "problem": "not_public"}, [], "", None
        seen = await service.read_and_count(url, PAGE_SECONDS)
        if seen["problem"] and not (seen["problem"] == "no_text" and seen["html"]):
            return seen, [], "", None
        page = await asyncio.to_thread(extract.read, seen["html"], url)
        if seen["source"] == "direct" and site not in self.no_script and (
                empty := mapping.awaited(self.job.names, page)):
            await asyncio.sleep(SITE_PAUSE)
            again = await service.read_and_count(url, PAGE_SECONDS, browser=True)
            if not again["problem"]:
                full = await asyncio.to_thread(extract.read, again["html"], url)
                if mapping.awaited(self.job.names, full) < empty and full.groups:
                    seen, page = again, full
                else:
                    self.no_script.add(site)
        try:
            rows, found_in = await mapping.rows_of(
                self.job, site, page, seen["text"] or "",
                continued=waiting["found_by"] == "next_page")
        except mapping.NeedsModelError:
            return seen | {"problem": "needs_model"}, [], "", None
        except model.ModelError:
            return seen | {"problem": "model_failed"}, [], "", None
        return (seen | {"problem": None if rows else "no_rows"}, rows, found_in,
                page.next_url if rows else None)

    async def _store(
        self, page_id: int, seen: dict[str, Any], rows: list[mapping.Row], found_in: str,
        next_url: str | None,
    ) -> None:
        data = self.dataset
        async with (await get_pool()).acquire() as conn, conn.transaction():
            # Also stops a run that was cancelled or replaced from storing anything more.
            if not await conn.fetchval(
                    "SELECT true FROM datasets WHERE id = $1 AND status = 'running' "
                    "AND attempts = $2 FOR UPDATE", self.id, data["attempts"]):
                return
            room = data["max_rows"] - await conn.fetchval(
                "SELECT count(*) FROM dataset_rows WHERE dataset_id = $1", self.id)
            added = 0
            for row in rows:
                if added >= room:
                    break
                cells = clean({n: {"value": row[n].value, "quote": row[n].quote}
                               if n in row else None for n in self.job.names})
                same = key_hash(json.dumps([c and c["value"] for c in cells.values()]))
                if await conn.fetchval(
                        "INSERT INTO dataset_rows (dataset_id, page_id, cells, found_in, row_hash) "
                        "VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING RETURNING id",
                        self.id, page_id, cells, found_in, same):
                    added += 1
            if added >= room:
                self.limit = "rows"
            await conn.execute(
                "UPDATE dataset_pages SET status = $2, problem = $3, source = $4, rows = $5, "
                "read_at = now() WHERE id = $1", page_id,
                "failed" if seen["problem"] else "read", seen["problem"], seen["source"], added)
            if next_url and data["follow_pages"] and added:
                count = await conn.fetchval(
                    "SELECT count(*) FROM dataset_pages WHERE dataset_id = $1", self.id)
                if count < data["max_pages"]:
                    await datasets.add_pages(
                        conn, self.id, [service.normalise_url(clean(next_url))], "next_page")
                else:
                    self.limit = self.limit or "pages"
            # Kept with the page, so that a run that goes on later still knows it.
            await conn.execute(
                "UPDATE datasets SET limit_reached = $2 WHERE id = $1", self.id, self.limit)


async def clear_old_datasets() -> None:
    """Take away the rows and pages of datasets that ended over 30 days ago."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        old = [r["id"] for r in await conn.fetch(
            "UPDATE datasets SET status = 'expired' WHERE status IN ('done', 'failed', "
            "'cancelled') AND finished_at < now() - make_interval(days => $1) RETURNING id",
            datasets.KEEP_DAYS)]
        await conn.execute("DELETE FROM dataset_rows WHERE dataset_id = ANY($1)", old)
        await conn.execute("DELETE FROM dataset_pages WHERE dataset_id = ANY($1)", old)
