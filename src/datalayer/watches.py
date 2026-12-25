"""Read a dataset's pages again every day, week or month, and tell what changed.

Each check is a dataset of its own (``datasets.watch_of``), so it has the runner's queue,
limits and restarts. ``tick`` starts the checks that are due and settles the finished ones.
It reads the pages that gave rows before and runs no new web search: other pages every time
would make rows come and go that nobody changed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import structlog

from src.datalayer import datasets
from src.datalayer.compare import EVERYWHERE, Seen, compare, key_columns
from src.datalayer.db import get_pool, write_audit
from src.datalayer.errors import ApiError
from src.datalayer.keys import Key

log = structlog.get_logger()

EVERY = {"day": "1 day", "week": "7 days", "month": "1 month"}
MAX_WATCHES = 100  # active ones for each product
MAX_FAILURES = 5  # checks in a row without one row
AGAIN_MINUTES = 10  # between two checks on request
KEEP_CHANGES = 90  # days

_WATCH = """
SELECT w.*, d.product, d.name,
       w.run_id IS NOT NULL OR w.status = 'active' AND w.next_at <= now() AS checking,
       (SELECT count(*) FROM watch_rows r WHERE r.dataset_id = w.dataset_id
        AND gone_at IS NULL) AS rows,
       (SELECT to_jsonb(c) FROM watch_checks c WHERE c.dataset_id = w.dataset_id
        ORDER BY id DESC LIMIT 1) AS last_check
FROM watches w JOIN datasets d ON d.id = w.dataset_id
"""


def _check(row: Any) -> dict[str, Any]:
    at = row["at"]
    return {"at": datasets.when(datetime.fromisoformat(at) if isinstance(at, str) else at)} | {
        name: row[name] for name in (
            "problem", "rows", "added", "changed", "gone", "unconfirmed")}


def _view(row: Any) -> dict[str, Any]:
    active = row["status"] == "active"
    return {
        "dataset_id": str(row["dataset_id"]), "every": row["every"], "status": row["status"],
        "problem": row["problem"], "checking": row["checking"],
        "pages": len(row["urls"]), "rows": row["rows"], "key_columns": list(row["key_columns"]),
        "last_check": _check(row["last_check"]) if row["last_check"] else None,
        "next_check_at": datasets.when(row["next_at"]) if active else None,
        "created_at": datasets.when(row["created_at"]),
    }


async def _find(db: Any, key: Key, given: str) -> Any:
    try:
        row = await db.fetchrow(
            _WATCH + "WHERE w.dataset_id = $1 AND d.product = $2", UUID(given), key.product)
    except ValueError:
        row = None
    if row is None:
        raise ApiError("not_found", "This dataset is not watched")
    return row


# --- start, stop and read --------------------------------------------------------------


async def start(
    key: Key, given: str, every: str, request_id: str, actor_type: str = "api_key",
) -> dict[str, Any]:
    """Watch a dataset, or change how often. A stopped one goes on from its last rows."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                           f"watches:{key.product}")
        dataset = await datasets.find(conn, key, given)
        dataset_id = dataset["id"]
        before = await conn.fetchrow("SELECT * FROM watches WHERE dataset_id = $1", dataset_id)
        if (before is None or before["status"] == "stopped") and await conn.fetchval(
                "SELECT count(*) FROM watches w JOIN datasets d ON d.id = w.dataset_id "
                "WHERE d.product = $1 AND w.status = 'active'", key.product) >= MAX_WATCHES:
            raise ApiError("rate_limited", f"At most {MAX_WATCHES} datasets can be watched",
                           retry_after=3600)
        if before is None:
            await _first(conn, dataset, every)
        else:
            await conn.execute(
                "UPDATE watches SET every = $2, status = 'active', problem = NULL, failures = 0, "
                "stopped_at = NULL, next_at = CASE WHEN every = $2 AND status = 'active' "
                "THEN next_at ELSE now() + $3::text::interval END WHERE dataset_id = $1",
                dataset_id, every, EVERY[every])
        await write_audit(
            conn, actor_type=actor_type, actor_id=key.product, key_id=key.id,
            owner_id=key.product, action="dataset.watch", target_type="dataset",
            target_id=str(dataset_id), outcome="ok", request_id=request_id,
            changed_fields=["every", "status"])
        return _view(await _find(conn, key, given))


async def _first(conn: Any, dataset: Any, every: str) -> None:
    """The dataset's own rows are what the first check is compared with."""
    if dataset["status"] in ("queued", "running"):
        raise ApiError("invalid_request", "Wait until the dataset has ended, then watch it")
    rows = await _rows(conn, dataset["id"])
    urls = [p["url"] for p in await conn.fetch(
        "SELECT url FROM dataset_pages WHERE dataset_id = $1 AND rows > 0 "
        "AND found_by NOT IN ('next_page', 'row') ORDER BY id", dataset["id"])]
    if not rows or not urls:
        raise ApiError("invalid_request", "This dataset has no rows to compare with")
    names = [c["name"] for c in dataset["columns"]]
    await conn.execute(
        "INSERT INTO watches (dataset_id, every, urls, key_columns, open_ends, next_at) "
        "VALUES ($1, $2, $3, $4, $5, now() + $6::text::interval)", dataset["id"], every, urls,
        key_columns(names, rows), sorted(await _open_ends(conn, dataset)), EVERY[every])
    at = dataset["finished_at"]
    await _add(conn, dataset["id"], [(i, r) for i, r in enumerate(rows)], at)


async def stop(
    key: Key, given: str, request_id: str, actor_type: str = "api_key",
) -> dict[str, Any]:
    """No more checks. The rows and changes stay for another 30 days."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        watch = await _find(conn, key, given)
        if watch["status"] == "active":
            await _end(conn, watch["dataset_id"], None)
            await write_audit(
                conn, actor_type=actor_type, actor_id=key.product, key_id=key.id,
                owner_id=key.product, action="dataset.unwatch", target_type="dataset",
                target_id=given, outcome="ok", request_id=request_id, changed_fields=["status"])
        return _view(await _find(conn, key, given))


async def _end(conn: Any, dataset_id: UUID, problem: str | None) -> None:
    await conn.execute(
        "UPDATE datasets SET status = 'cancelled', finished_at = now(), lease_until = NULL "
        "WHERE id = (SELECT run_id FROM watches WHERE dataset_id = $1) "
        "AND status IN ('queued', 'running')", dataset_id)
    await conn.execute(
        "UPDATE watches SET status = 'stopped', problem = $2, run_id = NULL, stopped_at = now() "
        "WHERE dataset_id = $1", dataset_id, problem)


async def check_now(key: Key, given: str) -> dict[str, Any]:
    """The next check at once, and the ones after it counted from now."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        watch = await _find(conn, key, given)
        if watch["status"] != "active":
            raise ApiError("invalid_request", "This dataset is not watched any more")
        if not watch["checking"] and not await conn.fetchval(
                "UPDATE watches SET next_at = now() WHERE dataset_id = $1 AND NOT EXISTS ("
                "SELECT 1 FROM watch_checks WHERE dataset_id = $1 "
                "AND at > now() - make_interval(mins => $2)) RETURNING true",
                watch["dataset_id"], AGAIN_MINUTES):
            raise ApiError("rate_limited", "It was checked a few minutes ago",
                           retry_after=AGAIN_MINUTES * 60)
        return _view(await _find(conn, key, given))


async def get(key: Key, given: str) -> dict[str, Any]:
    return _view(await _find(await get_pool(), key, given))


async def rows(key: Key, given: str, limit: int, cursor: str) -> dict[str, Any]:
    """The rows as last seen, without those that are gone."""
    pool = await get_pool()
    watch = await _find(pool, key, given)
    after = datasets.position(cursor, datasets.row_number, datasets.row_number) or [-1, 0]
    found = await pool.fetch(
        "SELECT * FROM watch_rows WHERE dataset_id = $1 AND gone_at IS NULL "
        "AND (position, id) > ($2, $3) ORDER BY position, id LIMIT $4",
        watch["dataset_id"], *after, limit + 1)
    return {"data": [{"id": str(r["id"]), "cells": r["cells"], "found_in": r["found_in"],
                      "source_url": r["source_url"], "fetched_at": datasets.when(r["seen_at"]),
                      "first_seen_at": datasets.when(r["first_at"])} for r in found[:limit]],
            "next_cursor": datasets.cursor_for(
                found[limit - 1]["position"], found[limit - 1]["id"])
            if len(found) > limit else None}


async def _newest_first(table: str, watch: Any, limit: int, cursor: str) -> tuple[list, str | None]:
    before = datasets.position(cursor, datasets.row_number)
    found = await (await get_pool()).fetch(
        f"SELECT * FROM {table} WHERE dataset_id = $1 AND ($2::bigint IS NULL OR id < $2) "
        "ORDER BY id DESC LIMIT $3", watch["dataset_id"], before[0] if before else None, limit + 1)
    return found[:limit], (
        datasets.cursor_for(found[limit - 1]["id"]) if len(found) > limit else None)


async def changes(key: Key, given: str, limit: int, cursor: str) -> dict[str, Any]:
    watch = await _find(await get_pool(), key, given)
    found, more = await _newest_first("watch_changes", watch, limit, cursor)
    return {"data": [{"id": str(c["id"]), "kind": c["kind"], "at": datasets.when(c["at"]),
                      "columns": list(c["columns"]), "before": c["before"], "after": c["after"],
                      "source_url": c["source_url"]} for c in found], "next_cursor": more}


async def checks(key: Key, given: str, limit: int, cursor: str) -> dict[str, Any]:
    watch = await _find(await get_pool(), key, given)
    found, more = await _newest_first("watch_checks", watch, limit, cursor)
    return {"data": [_check(c) for c in found], "next_cursor": more}


# --- the checks ------------------------------------------------------------------------


async def tick() -> None:
    """Settle the checks that ended, then start the ones that are due."""
    pool = await get_pool()
    for step in (_settle_one, _start_one):
        while True:
            async with pool.acquire() as conn, conn.transaction():
                if not await step(conn):
                    break


async def _start_one(conn: Any) -> bool:
    watch = await conn.fetchrow(
        "SELECT * FROM watches WHERE status = 'active' AND run_id IS NULL AND next_at <= now() "
        "ORDER BY next_at LIMIT 1 FOR UPDATE SKIP LOCKED")
    if watch is None:
        return False
    dataset_id = watch["dataset_id"]
    # A product whose keys were all taken away has nobody left to check for.
    if not await conn.fetchval(
            "SELECT true FROM datasets d JOIN api_keys k ON k.product = d.product "
            "WHERE d.id = $1 AND k.revoked_at IS NULL "
            "AND (k.expires_at IS NULL OR k.expires_at > now()) LIMIT 1", dataset_id):
        await _end(conn, dataset_id, "no_key")
        return True
    run_id = await conn.fetchval(
        "INSERT INTO datasets (product, key_id, idempotency_key, body_hash, name, task, columns, "
        "searches, searched, one_row_per_page, follow_pages, max_pages, max_rows, "
        "open_rows, watch_of) SELECT product, key_id, 'watch:' || gen_random_uuid(), '', name, "
        "task, columns, "
        "'{}', true, one_row_per_page, follow_pages, max_pages, max_rows, "
        "open_rows, id "
        "FROM datasets WHERE id = $1 RETURNING id", dataset_id)
    await datasets.add_pages(conn, run_id, watch["urls"], "given")
    # Counted from now, so that a server that was off for a week does not catch up seven times.
    await conn.execute(
        "UPDATE watches SET run_id = $2, next_at = now() + $3::text::interval "
        "WHERE dataset_id = $1", dataset_id, run_id, EVERY[watch["every"]])
    return True


async def _settle_one(conn: Any) -> bool:
    watch = await conn.fetchrow(
        "SELECT w.* FROM watches w JOIN datasets r ON r.id = w.run_id "
        "WHERE r.status NOT IN ('queued', 'running') LIMIT 1 FOR UPDATE OF w SKIP LOCKED")
    if watch is None:
        return False
    dataset_id = watch["dataset_id"]
    run = await conn.fetchrow("SELECT * FROM datasets WHERE id = $1", watch["run_id"])
    now = await _rows(conn, run["id"]) if run["status"] == "done" else []
    if not now:
        problem = run["problem"] or ("cancelled" if run["status"] == "cancelled" else "no_rows")
        await conn.execute(
            "INSERT INTO watch_checks (dataset_id, run_id, problem) VALUES ($1, $2, $3)",
            dataset_id, run["id"], problem)
        if watch["failures"] + 1 >= MAX_FAILURES:
            await _end(conn, dataset_id, "no_rows")
        else:
            await conn.execute("UPDATE watches SET run_id = NULL, failures = failures + 1 "
                               "WHERE dataset_id = $1", dataset_id)
        return True

    names = [c["name"] for c in run["columns"]]
    known = [Seen(r["cells"], r["found_in"], r["source_url"], r["id"], r["missed"])
             for r in await conn.fetch("SELECT * FROM watch_rows WHERE dataset_id = $1 "
                                       "AND gone_at IS NULL ORDER BY position, id", dataset_id)]
    open_now = await _open_ends(conn, run)
    told = compare(names, list(watch["key_columns"]), known, now,
                   set(watch["open_ends"]), open_now)
    await _keep(conn, dataset_id, told, now, run["finished_at"])
    await conn.execute(
        "INSERT INTO watch_checks (dataset_id, run_id, rows, added, changed, gone, unconfirmed) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)", dataset_id, run["id"], len(now),
        len(told.added), len(told.changed), len(told.gone), len(told.unconfirmed))
    await conn.execute(
        "UPDATE watches SET run_id = NULL, failures = 0, open_ends = $2 WHERE dataset_id = $1",
        dataset_id, sorted(open_now))
    return True


async def _rows(conn: Any, dataset_id: UUID) -> list[Seen]:
    return [Seen(r["cells"], r["found_in"], r["url"]) for r in await conn.fetch(
        "SELECT r.cells, r.found_in, p.url FROM dataset_rows r "
        "JOIN dataset_pages p ON p.id = r.page_id WHERE r.dataset_id = $1 ORDER BY p.id, r.id",
        dataset_id)]


async def _open_ends(conn: Any, dataset: Any) -> set[str]:
    """Where there may be rows that this reading did not reach. A row's own page adds none."""
    failed = await conn.fetch(
        "SELECT url FROM dataset_pages WHERE dataset_id = $1 AND status <> 'read' "
        "AND found_by <> 'row'", dataset["id"])
    cut_off = dataset["limit_reached"] not in (None, "row_pages") or dataset["status"] != "done"
    return {urlsplit(p["url"]).netloc for p in failed} | ({EVERYWHERE} if cut_off else set())


async def _add(conn: Any, dataset_id: UUID, placed: list[tuple[int, Seen]], at: Any) -> None:
    await conn.executemany(
        "INSERT INTO watch_rows (dataset_id, position, cells, found_in, source_url, first_at, "
        "seen_at) VALUES ($1, $2, $3, $4, $5, $6, $6)",
        [(dataset_id, i, r.cells, r.found_in, r.source_url, at) for i, r in placed])


async def _keep(conn: Any, dataset_id: UUID, told: Any, now: list[Seen], at: Any) -> None:
    place = {id(row): i for i, row in enumerate(now)}
    await _add(conn, dataset_id, [(place[id(r)], r) for r in told.added + told.quiet], at)

    def merged(old: Seen, new: Seen) -> dict[str, Any]:
        """A value that was not found this time keeps its last one."""
        return {c: cell or old.cells.get(c) for c, cell in new.cells.items()}

    await conn.executemany(
        "UPDATE watch_rows SET cells = $2, found_in = $3, source_url = $4, position = $5, "
        "seen_at = $6, missed = 0 WHERE id = $1",
        [(old.id, merged(old, new), new.found_in, new.source_url, place[id(new)], at)
         for old, new in told.same + [(o, n) for o, n, _ in told.changed]])
    await conn.executemany("UPDATE watch_rows SET missed = $2 WHERE id = $1",
                           [(r.id, r.missed) for r in told.unconfirmed])
    await conn.execute("UPDATE watch_rows SET gone_at = $2 WHERE id = ANY($1::bigint[])",
                       [r.id for r in told.gone], at)
    await conn.executemany(
        "INSERT INTO watch_changes (dataset_id, kind, at, columns, before, after, source_url) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)",
        [(dataset_id, "gone", at, [], r.cells, None, r.source_url) for r in reversed(told.gone)]
        + [(dataset_id, "changed", at, names, old.cells, merged(old, new), new.source_url)
           for old, new, names in reversed(told.changed)]
        + [(dataset_id, "added", at, [], None, r.cells, r.source_url)
           for r in reversed(told.added)])


async def clear_old_watches() -> None:
    """Changes and gone rows go after 90 days, and a stopped watch's rows after 30."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        for table, old in (("watch_rows", "gone_at"), ("watch_changes", "at"),
                           ("watch_checks", "at")):
            await conn.execute(
                f"DELETE FROM {table} t USING watches w WHERE w.dataset_id = t.dataset_id AND ("
                f"t.{old} < now() - make_interval(days => $1) "
                "OR w.stopped_at < now() - make_interval(days => $2))",
                KEEP_CHANGES, datasets.KEEP_DAYS)
        await conn.execute(
            "DELETE FROM watches WHERE stopped_at < now() - make_interval(days => $1)",
            datasets.KEEP_DAYS)
