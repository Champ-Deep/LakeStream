"""One cache for every product, so a page is fetched once for all of them."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from src.datalayer.db import get_pool

KEEP = timedelta(hours=24)

_running: dict[tuple[str, str], asyncio.Task[Any]] = {}


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _clean(value: Any) -> Any:
    """Drop what Postgres and UTF-8 cannot hold: NUL and half of a surrogate pair."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode()
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    return [_clean(v) for v in value] if isinstance(value, list) else value


async def cached(
    kind: str, key: str, make: Callable[[], Awaitable[dict[str, Any]]],
    worth_keeping: Callable[[dict[str, Any]], bool], fresh: bool = False,
) -> tuple[dict[str, Any], datetime, bool]:
    """(value, when it was fetched, whether it came from the cache).

    ``fresh`` skips the stored value. Requests for the same thing at the same
    time share one fetch, and it finishes even if a caller hangs up.
    """
    digest = key_hash(key)
    pool = await get_pool()
    if not fresh:
        row = await pool.fetchrow(
            "SELECT value, fetched_at FROM cache "
            "WHERE kind = $1 AND key_hash = $2 AND expires_at > now()", kind, digest)
        if row:
            return row["value"], row["fetched_at"], True

    async def run() -> tuple[dict[str, Any], datetime]:
        value, now = _clean(await make()), datetime.now(UTC)
        if worth_keeping(value):
            await pool.execute(
                "INSERT INTO cache (kind, key_hash, value, fetched_at, expires_at) "
                "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (kind, key_hash) DO UPDATE SET "
                "value = excluded.value, fetched_at = excluded.fetched_at, "
                "expires_at = excluded.expires_at", kind, digest, value, now, now + KEEP)
            # Expired copies go a few at a time, so no separate job is needed.
            await pool.execute(
                "DELETE FROM cache WHERE (kind, key_hash) IN (SELECT kind, key_hash FROM cache "
                "WHERE expires_at < now() ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED)")
        return value, now

    task = _running.get((kind, digest))
    if task is None:
        task = asyncio.create_task(run())
        _running[(kind, digest)] = task
        task.add_done_callback(lambda _: _running.pop((kind, digest), None))
    value, fetched_at = await asyncio.shield(task)
    return value, fetched_at, False
