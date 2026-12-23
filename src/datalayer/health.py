"""Health scores for the places answers come from, and reports of wrong records."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

import asyncpg
import structlog

from src.datalayer.cache import key_hash
from src.datalayer.db import get_pool, write_audit
from src.datalayer.errors import ApiError
from src.datalayer.keys import Key

log = structlog.get_logger()

CURSOR = r"^((lookup|page|search):[^\x00]+)?$"
MIN_CALLS = 20  # fewer say too little for a score

# What each problem can be said about.
_ABOUT = {
    "hard_bounce": ("person_email", "email_check"),
    "wrong_person": ("person", "person_email", "phone"),
}


def address_uid(email: str) -> str:
    """The ecosystem contract's id for an email address (its section 1)."""
    digest = hashlib.sha256(f"em:{email.strip().lower()}".encode()).hexdigest()
    return f"per_{digest[:32]}"


def answer_hash(kind: str, question: str, output: dict[str, Any]) -> str:
    return key_hash(json.dumps([kind, question, output], sort_keys=True))


async def hold_reports(conn: Any, exclusive: bool = False) -> None:
    """Keep reports out until this transaction ends, or with ``exclusive`` keep answers out.

    Otherwise a report and an answer stored at the same moment would miss each other.
    """
    name = "pg_advisory_xact_lock" + ("" if exclusive else "_shared")
    await conn.execute(f"SELECT {name}(hashtextextended('reports', 0))")


async def count_call(type_: str, name: str, usable: bool) -> None:
    """Count one page read or search. A failure here never costs the caller the answer."""
    try:
        await (await get_pool()).execute(
            "INSERT INTO source_days (type, name, day, calls, usable) "
            "VALUES ($1, $2, (now() AT TIME ZONE 'UTC')::date, 1, $3::int) "
            "ON CONFLICT (type, name, day) DO UPDATE SET calls = source_days.calls + 1, "
            "usable = source_days.usable + excluded.usable", type_, name, int(usable))
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as e:
        log.warning("data_layer_count_failed", error=type(e).__name__)


# The last 7 UTC days, today included. A wrong record counts on the day it is
# reported, because a bounce often comes long after the lookup.
_SCORES = """
WITH since AS (SELECT date_trunc('day', now(), 'UTC') - interval '6 days' AS at),
counted AS (
    SELECT type, name, sum(calls)::int AS calls, sum(usable)::int AS usable, 0 AS wrong
    FROM source_days, since WHERE day >= (since.at AT TIME ZONE 'UTC')::date GROUP BY type, name
    UNION ALL
    SELECT 'lookup', source, (count(*) FILTER (WHERE created_at >= since.at))::int,
           (count(*) FILTER (WHERE created_at >= since.at AND found))::int,
           (count(*) FILTER (WHERE flagged_at >= since.at))::int
    FROM lookups, since
    WHERE NOT from_cache AND source IS NOT NULL AND charged_usd IS NOT NULL
      AND (created_at >= since.at OR flagged_at >= since.at)
    GROUP BY source
)
SELECT * FROM counted WHERE type || ':' || name > $1 COLLATE "C"
ORDER BY (type || ':' || name) COLLATE "C" LIMIT $2
"""


def score(calls: int, usable: int, wrong: int) -> int | None:
    """0 to 100: the share of usable answers, times the share not reported wrong."""
    if calls < MIN_CALLS:
        return None
    kept = 1 - min(wrong / usable, 1) if usable else 0
    return round(100 * usable / calls * kept)


async def list_sources(limit: int, cursor: str) -> dict[str, Any]:
    rows = await (await get_pool()).fetch(_SCORES, cursor, limit + 1)
    data = [{"type": r["type"], "name": r["name"], "calls": r["calls"], "usable": r["usable"],
             "reported_wrong": r["wrong"], "score": score(r["calls"], r["usable"], r["wrong"])}
            for r in rows[:limit]]
    more = len(rows) > limit
    return {"data": data,
            "next_cursor": f"{data[-1]['type']}:{data[-1]['name']}" if more else None}


def _view(row: Any) -> dict[str, Any]:
    from src.datalayer.service import stamp

    return {"id": str(row["id"]), "problem": row["problem"],
            "lookup_id": str(row["lookup_id"]) if row["lookup_id"] else None,
            "address_uid": row["address_uid"], "lookups_flagged": row["lookups_flagged"],
            "created_at": stamp(row["created_at"])}


def one_of(lookup_id: UUID | None, address: str | None) -> None:
    if (lookup_id is None) == (address is None):
        raise ApiError("invalid_request", "Give either lookup_id or address_uid")


async def report(
    key: Key, problem: str, lookup_id: UUID | None, address: str | None, idempotency_key: str,
    request_id: str, actor_type: str = "api_key",
) -> tuple[dict[str, Any], bool]:
    """Flag every stored copy of a wrong answer. Returns the report and whether it is a repeat."""
    one_of(lookup_id, address)
    body_hash = key_hash(json.dumps([problem, str(lookup_id), address]))
    async with (await get_pool()).acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                           f"report:{key.id or key.product}:{idempotency_key}")
        before = await conn.fetchrow(
            "SELECT * FROM record_reports WHERE idempotency_key = $1 AND "
            + ("key_id = $2" if key.id else "key_id IS NULL AND product = $2"),
            idempotency_key, key.id or key.product)
        if before:
            # A signed event is known by its id alone, so its repeat is never refused.
            if key.id and before["body_hash"] != body_hash:
                raise ApiError("idempotency_key_reused",
                               "This Idempotency-Key was used with a different body")
            return _view(before), True

        await hold_reports(conn, exclusive=True)
        kind = question = output = answer = None
        if lookup_id:
            row = await conn.fetchrow(
                "SELECT * FROM lookups WHERE id = $1 AND product = $2", lookup_id, key.product)
            if row is None:
                raise ApiError("not_found", "There is no such lookup")
            if row["kind"] not in _ABOUT[problem] or not row["found"]:
                raise ApiError("invalid_request",
                               f"lookup_id: this lookup gave nothing that can be a {problem}",
                               "lookup_id")
            if row["output"] is None:
                raise ApiError("invalid_request", "lookup_id: this answer was erased after 30 "
                               "days. Report the address_uid instead.", "lookup_id")
            answer = answer_hash(row["kind"], row["input_hash"], row["output"])
            kind, question, output = row["kind"], row["input_hash"], row["output"]
            address = row["address_uid"]
        # The same answer can be stored for other questions and other products.
        flagged = await conn.fetch(
            "UPDATE lookups SET flagged = $1, flagged_at = now() "
            "WHERE flagged IS NULL AND found AND "
            "(address_uid = $2 OR (kind = $3 AND input_hash = $4 AND output = $5)) "
            "RETURNING product", problem, address, kind, question, output)
        # Only the caller's own count: it is never told that another product asked too.
        mine = sum(r["product"] == key.product for r in flagged)
        saved = await conn.fetchrow(
            "INSERT INTO record_reports (product, key_id, idempotency_key, body_hash, problem, "
            "lookup_id, address_uid, answer_hash, lookups_flagged) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
            "RETURNING *", key.product, key.id, idempotency_key, body_hash, problem, lookup_id,
            address, answer, mine)
        await write_audit(
            conn, actor_type=actor_type, actor_id=key.product, key_id=key.id,
            owner_id=key.product, action="record_report.create", target_type="record_report",
            target_id=str(saved["id"]), outcome="ok", reason=problem, request_id=request_id,
            counts={"lookups_flagged": len(flagged)})
    return _view(saved), False
