"""The Collect screen's side of the data layer: a task goes there, rows with their proof come back.

The data layer knows this web app as one caller, so whose each dataset is lives in the
``collections`` table here, and every read and change goes through it first.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import structlog
from asyncpg import Pool

from src.config.settings import get_settings

log = structlog.get_logger()

WATCHED_FOR_EACH = 10  # of the 100 the data layer watches for this whole app
OPEN_FOR_EACH = 5  # of the 20 the data layer keeps open for this whole app
LISTED = 50
PART = 200  # the most rows the data layer gives at once
_LOOK_AGAIN = 3.0  # seconds, so that many open screens do not use up the key's calls
_PLAN_SECONDS = 180

_seen: dict[str, tuple[float, Any]] = {}
_started: dict[tuple[UUID, UUID], UUID] = {}  # the last requests, for one that is sent again


class CollectError(Exception):
    """A refusal with words for the person who asked."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


def ready() -> bool:
    settings = get_settings()
    return bool(settings.data_layer_url and settings.data_layer_key)


def first_page() -> str:
    """Where a person starts: at the question box, on a server that can collect."""
    return "/collect" if ready() else "/"


async def _ask(
    method: str,
    path: str,
    *,
    body: Any = None,
    params: Any = None,
    key: str | None = None,
    seconds: float = 20,
) -> Any:
    settings = get_settings()
    if not ready():
        raise CollectError(503, "Collecting is not set up on this server yet.")
    headers = {"Authorization": f"Bearer {settings.data_layer_key}"}
    if key:
        headers["Idempotency-Key"] = key
    try:
        # trust_env off: the key goes to this address and through no proxy.
        async with httpx.AsyncClient(timeout=seconds, trust_env=False) as client:
            answer = await client.request(
                method,
                f"{settings.data_layer_url.rstrip('/')}/api/v1{path}",
                json=body,
                params=params,
                headers=headers,
            )
        got = answer.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("collect_no_answer", error=type(e).__name__)
        raise CollectError(503, "The collector did not answer. Try again in a minute.") from e
    if answer.is_success:
        return got
    if answer.status_code in (401, 403):
        log.error("collect_key_refused", status=answer.status_code)
        raise CollectError(503, "The collector does not accept this server. Tell your admin.")
    if answer.status_code >= 500 and got.get("code") != "unavailable":
        raise CollectError(503, "The collector could not do this. Try again in a minute.")
    raise CollectError(answer.status_code, str(got.get("error", "This could not be done."))[:500])


async def _look(path: str, params: Any = None) -> Any:
    """An answer from the last seconds, or a new one. When the calls of this minute are used
    up, the last answer is given again."""
    name = f"{path}?{params}"
    at, before = _seen.get(name, (0.0, None))
    if before is not None and time.monotonic() - at < _LOOK_AGAIN:
        return before
    try:
        got = await _ask("GET", path, params=params)
    except CollectError as e:
        if e.status == 429 and before is not None:
            return before
        raise
    _seen.pop(name, None)
    _seen[name] = (time.monotonic(), got)
    while len(_seen) > 300:
        del _seen[next(iter(_seen))]
    return got


async def plan(task: str) -> dict[str, Any]:
    return await _ask("POST", "/dataset-plans", body={"task": task}, seconds=_PLAN_SECONDS)


async def start(
    pool: Pool,
    org_id: UUID,
    user_id: UUID,
    request_id: UUID,
    asked: dict[str, Any],
) -> UUID:
    """Start a dataset and note whose it is. The same request again gives the same one."""
    if before := _started.get((user_id, request_id)):
        return before  # its answer got lost, so it does not count against the limit
    async with pool.acquire() as conn, conn.transaction():
        going = [d for d in await _of(conn, user_id) if d["status"] in ("queued", "running")]
        if len(going) >= OPEN_FOR_EACH:
            raise CollectError(
                429,
                f"You have {OPEN_FOR_EACH} collections waiting or running. "
                "Let one finish, or stop one, then start this.",
            )
        dataset = await _ask("POST", "/datasets", body=asked, key=f"{user_id}:{request_id}")
        dataset_id = UUID(dataset["id"])
        await conn.execute(
            "INSERT INTO collections (dataset_id, user_id, org_id, name, task) "
            "VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
            dataset_id,
            user_id,
            org_id,
            dataset["name"],
            dataset["task"],
        )
    _started[user_id, request_id] = dataset_id
    while len(_started) > 1_000:
        del _started[next(iter(_started))]
    return dataset_id


async def _of(conn: Any, user_id: UUID) -> list[dict[str, Any]]:
    """A person's datasets, one request at a time, so that many at once count each other."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"collect:{user_id}"
    )
    mine = {
        str(r["dataset_id"])
        for r in await conn.fetch("SELECT dataset_id FROM collections WHERE user_id = $1", user_id)
    }
    found, cursor = [], ""
    while cursor is not None:
        got = await _ask("GET", "/datasets", params={"limit": 200, "cursor": cursor})
        found += [d for d in got["data"] if d["id"] in mine]
        cursor = got.get("next_cursor")
    return found


async def _own(pool: Pool, user_id: UUID | None, dataset_id: UUID) -> None:
    """``user_id`` None is an administrator, who may see every one."""
    if not await pool.fetchval(
        "SELECT true FROM collections WHERE dataset_id = $1 AND ($2::uuid IS NULL OR user_id = $2)",
        dataset_id,
        user_id,
    ):
        raise CollectError(404, "There is no such collection.")


async def list_own(pool: Pool, user_id: UUID | None) -> list[dict[str, Any]]:
    mine = await pool.fetch(
        "SELECT c.dataset_id, c.name, c.task, c.created_at, u.email FROM collections c "
        "JOIN users u ON u.id = c.user_id WHERE $1::uuid IS NULL OR c.user_id = $1 "
        "ORDER BY c.created_at DESC LIMIT $2",
        user_id,
        LISTED,
    )
    if not mine:
        return []
    now = {d["id"]: d for d in (await _look("/datasets", {"limit": 200}))["data"]}
    listed = []
    for c in mine:
        dataset = now.get(str(c["dataset_id"]), {})
        listed.append(
            {
                "id": str(c["dataset_id"]),
                "name": c["name"],
                "task": c["task"],
                "by": c["email"] if user_id is None else None,
                "created_at": c["created_at"].isoformat(),
                "status": dataset.get("status"),
                "rows": dataset.get("rows"),
                "pages_read": dataset.get("pages_read"),
                "watched": dataset.get("watched"),
            }
        )
    return listed


async def get(pool: Pool, user_id: UUID | None, dataset_id: UUID) -> dict[str, Any]:
    """The dataset, with ``watch`` when it is read again, or was until a short time ago."""
    await _own(pool, user_id, dataset_id)
    dataset = await _look(f"/datasets/{dataset_id}")
    ended = dataset["status"] not in ("queued", "running")
    return {**dataset, "watch": await _watch(dataset_id) if ended else None}


async def _watch(dataset_id: UUID) -> dict[str, Any] | None:
    try:
        return await _look(f"/datasets/{dataset_id}/watch")
    except CollectError as e:
        if e.status == 404:
            return None
        raise


async def part(
    pool: Pool,
    user_id: UUID | None,
    dataset_id: UUID,
    what: str,
    cursor: str,
) -> dict[str, Any]:
    """Some of its ``rows``, ``pages`` or ``changes``. The rows of a watched one are the latest."""
    await _own(pool, user_id, dataset_id)
    if what == "changes" or what == "rows" and await _watch(dataset_id):
        what = f"watch/{what}"
    return await _look(f"/datasets/{dataset_id}/{what}", {"limit": PART, "cursor": cursor})


async def _change(
    pool: Pool, user_id: UUID | None, dataset_id: UUID, path: str, key: str, body: Any = None
) -> dict[str, Any]:
    await _own(pool, user_id, dataset_id)
    try:
        await _ask("POST", f"/datasets/{dataset_id}/{path}", body=body, key=key)
    finally:  # what was seen of it before is old now
        for name in [n for n in _seen if n.startswith((f"/datasets/{dataset_id}", "/datasets?"))]:
            del _seen[name]
    return await get(pool, user_id, dataset_id)


async def stop(pool: Pool, user_id: UUID | None, dataset_id: UUID) -> dict[str, Any]:
    return await _change(pool, user_id, dataset_id, "cancel", "stop")


async def watch(
    pool: Pool, user_id: UUID | None, dataset_id: UUID, every: str
) -> dict[str, Any]:
    """Read it again every day, week or month. The limit is its owner's, also for an admin."""
    await _own(pool, user_id, dataset_id)
    async with pool.acquire() as conn, conn.transaction():
        owner = await conn.fetchval(
            "SELECT user_id FROM collections WHERE dataset_id = $1", dataset_id
        )
        others = [
            d for d in await _of(conn, owner) if d.get("watched") and d["id"] != str(dataset_id)
        ]
        if len(others) >= WATCHED_FOR_EACH:
            raise CollectError(
                429,
                f"{WATCHED_FOR_EACH} collections are kept up to date already. "
                "Stop one, then start this.",
            )
        await _change(pool, user_id, dataset_id, "watch", "watch", {"every": every})
    return await get(pool, user_id, dataset_id)


async def check(pool: Pool, user_id: UUID | None, dataset_id: UUID) -> dict[str, Any]:
    return await _change(pool, user_id, dataset_id, "watch/check", "check")


async def unwatch(pool: Pool, user_id: UUID | None, dataset_id: UUID) -> dict[str, Any]:
    return await _change(pool, user_id, dataset_id, "watch/stop", "stop")


async def stop_all(pool: Pool, user_id: UUID) -> None:
    """End what still runs for a person who leaves. Nobody could see or stop it later."""
    async with pool.acquire() as conn, conn.transaction():
        mine = await _of(conn, user_id)
    for one in mine:
        for open_, path in ((one["status"] in ("queued", "running"), "cancel"),
                            (one.get("watched"), "watch/stop")):
            if open_:
                try:
                    await _ask("POST", f"/datasets/{one['id']}/{path}", key="leave")
                except CollectError as e:  # it can have ended by itself
                    log.warning("collect_not_stopped", dataset=one["id"], status=e.status)


async def all_rows(
    pool: Pool,
    user_id: UUID | None,
    dataset_id: UUID,
) -> AsyncIterator[dict[str, Any]]:
    cursor = ""
    while True:
        got = await part(pool, user_id, dataset_id, "rows", cursor)
        for row in got["data"]:
            yield row
        cursor = got["next_cursor"]
        if not cursor:
            return
