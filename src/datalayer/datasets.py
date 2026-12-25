"""Datasets: a task in, rows with their proof out. ``dataset_runner`` does the reading."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog

from src.datalayer import model, service
from src.datalayer.cache import clean, key_hash
from src.datalayer.db import get_pool, write_audit
from src.datalayer.errors import ApiError
from src.datalayer.keys import Key
from src.utils.egress import ResolveError, UnsafeURLError, ensure_safe_url

log = structlog.get_logger()

KEEP_DAYS = 30
MAX_OPEN = 20  # datasets a product may have waiting or running

_COUNTS = """
SELECT d.*, w.every AS watched, p.pages, p.pages_read, p.pages_failed,
       (SELECT count(*) FROM dataset_rows r WHERE r.dataset_id = d.id) AS rows,
       (SELECT count(*) FROM dataset_rows r WHERE r.dataset_id = d.id
        AND r.own_page IS NOT NULL AND NOT d.open_rows) AS rows_to_open
FROM datasets d LEFT JOIN watches w ON w.dataset_id = d.id AND w.status = 'active'
CROSS JOIN LATERAL (
    SELECT count(*) AS pages, count(*) FILTER (WHERE status = 'read') AS pages_read,
           count(*) FILTER (WHERE status = 'failed') AS pages_failed
    FROM dataset_pages WHERE dataset_id = d.id) p
"""


def when(value: Any) -> str | None:
    return service.stamp(value) if value else None


def _view(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]), "name": row["name"], "task": row["task"], "columns": row["columns"],
        "searches": list(row["searches"]), "one_row_per_page": row["one_row_per_page"],
        "follow_pages": row["follow_pages"], "open_rows": row["open_rows"],
        "max_pages": row["max_pages"],
        "max_rows": row["max_rows"], "status": row["status"], "problem": row["problem"],
        "limit_reached": row["limit_reached"], "pages": row["pages"],
        "pages_read": row["pages_read"], "pages_failed": row["pages_failed"],
        "rows": row["rows"], "rows_to_open": row["rows_to_open"], "watched": row["watched"],
        "created_at": when(row["created_at"]),
        "started_at": when(row["started_at"]), "finished_at": when(row["finished_at"]),
        "cost_usd": 0,
    }


# --- cursors ------------------------------------------------------------------------


def cursor_for(*parts: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps([str(p) for p in parts]).encode()).decode()


def position(cursor: str, *kinds: Any) -> list[Any] | None:
    if not cursor:
        return None
    try:
        parts = json.loads(base64.urlsafe_b64decode(cursor))
        return [kind(part) for kind, part in zip(kinds, parts, strict=True)]
    except (ValueError, TypeError, AttributeError, binascii.Error) as e:
        raise ApiError("invalid_request", "cursor: this is not a cursor from here",
                       "cursor") from e


def row_number(value: str) -> int:
    number = int(value)
    if not 0 <= number < 2**63:
        raise ValueError
    return number


# --- plan and create ----------------------------------------------------------------


async def plan(task: str) -> dict[str, Any]:
    """Columns and searches for a task, for a person to check. Nothing is stored or read."""
    if not model.configured():
        log.warning("data_layer_has_no_model", hint="Set DATA_LAYER_MODEL_URL.")
        raise ApiError("unavailable", "Collecting is not available right now")
    text = {"type": "string", "maxLength": 200}
    try:
        got = await model.ask(
            "You plan how to build a table from public web pages. The first column names what "
            "each row is about. Use short, plain column names with 1 to 3 words, and only columns "
            "that the task asks for or clearly needs. Write 1 to 5 web searches that find pages "
            "that hold the answers. Put a year in a search only when the task has one. When a row "
            "belongs to something, such as a plan to its company, that is a column too. "
            "one_row_per_page is true only when each page is about one single thing, such as one "
            "company's own site. It is false when a page can list many, and always when the task "
            "asks for every or all things on a page or site.",
            f"Today is {datetime.now(UTC):%d %B %Y}.\nTask: {task}",
            {"type": "object", "additionalProperties": False,
             "required": ["name", "columns", "searches", "one_row_per_page"],
             "properties": {
                 "name": {"type": "string", "maxLength": 80},
                 "columns": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                     "type": "object", "additionalProperties": False,
                     "required": ["name", "description"],
                     "properties": {"name": {"type": "string", "maxLength": 60},
                                    "description": text}}},
                 "searches": {"type": "array", "minItems": 1, "maxItems": 5, "items": text},
                 "one_row_per_page": {"type": "boolean"}}}, 1_500)
        columns: dict[str, dict[str, str]] = {}
        for column in got["columns"][:20]:
            name = " ".join(str(column["name"]).split())[:60]
            if name:
                columns.setdefault(name.lower(), {
                    "name": name, "description": str(column["description"])[:300].strip()})
        searches = list(dict.fromkeys(
            q for s in got["searches"] if len(q := " ".join(str(s).split())[:400]) > 1))[:10]
        if not columns or not searches:
            raise ValueError
    except (model.ModelError, KeyError, TypeError, ValueError) as e:
        raise ApiError("unavailable", "The language model gave no usable plan. Try again, or give "
                       "the columns and the pages yourself.", retry_after=30) from e
    return clean({
        "name": " ".join(str(got["name"]).split())[:120] or task[:120], "task": task,
        "columns": list(columns.values()), "searches": searches,
        "one_row_per_page": got["one_row_per_page"] is True})


async def _addresses(urls: list[str]) -> list[str]:
    async def one(i: int, url: str) -> str:
        field = f"urls[{i}]"
        try:
            url = service.normalise_url(url)
            await ensure_safe_url(url)
        except ResolveError:
            pass  # told as the page's own problem later
        except UnsafeURLError as e:
            raise ApiError("invalid_request", f"This address is not on the public web: {url[:200]}",
                           field) from e
        except ValueError as e:
            raise ApiError("invalid_request", f"This is not a valid address: {url[:200]}",
                           field) from e
        return url
    return list(dict.fromkeys(await asyncio.gather(*(one(i, u) for i, u in enumerate(urls)))))


def tidy(asked: dict[str, Any]) -> dict[str, Any]:
    """The request in one form, or a refusal. It does no I/O, so a preview can use it."""
    asked = clean(asked)
    asked["task"] = asked["task"].strip()
    asked["name"] = " ".join((asked["name"] or asked["task"]).split())[:120]
    asked["searches"] = list(dict.fromkeys(" ".join(s.split()) for s in asked["searches"]))
    if not asked["urls"] and not asked["searches"]:
        raise ApiError("invalid_request", "Give urls, searches or both", "urls")
    seen = set()
    for i, column in enumerate(asked["columns"]):
        column["name"] = " ".join(column["name"].split())
        column["description"] = " ".join(column["description"].split())
        if column["name"].lower() in seen:
            raise ApiError("invalid_request", f"columns[{i}].name: used twice",
                           f"columns[{i}].name")
        seen.add(column["name"].lower())
    if len(asked["urls"]) > asked["max_pages"]:
        raise ApiError("invalid_request", "max_pages: lower than the number of urls", "max_pages")
    return asked


async def create(
    key: Key, asked: dict[str, Any], idempotency_key: str, request_id: str,
    actor_type: str = "api_key",
) -> tuple[dict[str, Any], bool]:
    """Put a dataset in the queue. Returns it, and whether this repeats an earlier request."""
    asked = tidy(asked)
    body_hash = key_hash(json.dumps(asked, sort_keys=True))
    pool = await get_pool()
    before = await _before(pool, key, idempotency_key, body_hash)
    if before is not None:
        return before, True
    urls = await _addresses(asked["urls"])
    async with pool.acquire() as conn, conn.transaction():
        # One at a time for each product, so the limit holds and a repeat finds the first.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                           f"datasets:{key.product}")
        before = await _before(conn, key, idempotency_key, body_hash)
        if before is not None:
            return before, True
        if await conn.fetchval("SELECT count(*) FROM datasets WHERE product = $1 "
                               "AND status IN ('queued', 'running') AND watch_of IS NULL",
                               key.product) >= MAX_OPEN:
            raise ApiError("rate_limited", f"At most {MAX_OPEN} datasets can wait or run at the "
                           "same time", retry_after=60)
        dataset_id = await conn.fetchval(
            "INSERT INTO datasets (product, key_id, idempotency_key, body_hash, name, task, "
            "columns, searches, one_row_per_page, follow_pages, max_pages, max_rows, open_rows) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) RETURNING id",
            key.product, key.id, idempotency_key, body_hash, asked["name"], asked["task"],
            asked["columns"], asked["searches"], asked["one_row_per_page"],
            asked["follow_pages"], asked["max_pages"], asked["max_rows"],
            asked["open_rows"])
        await add_pages(conn, dataset_id, urls, "given")
        await write_audit(
            conn, actor_type=actor_type, actor_id=key.product, key_id=key.id,
            owner_id=key.product, action="dataset.create", target_type="dataset",
            target_id=str(dataset_id), outcome="ok", request_id=request_id)
        return _view(await conn.fetchrow(_COUNTS + "WHERE d.id = $1", dataset_id)), False


async def _before(db: Any, key: Key, idempotency_key: str, body_hash: str) -> dict | None:
    row = await db.fetchrow(
        _COUNTS + "WHERE d.key_id = $1 AND d.idempotency_key = $2", key.id, idempotency_key)
    if row is None:
        return None
    if row["body_hash"] != body_hash:
        raise ApiError("idempotency_key_reused",
                       "This Idempotency-Key was used with a different body")
    return _view(row)


async def add_pages(conn: Any, dataset_id: UUID, urls: list[str], found_by: str) -> None:
    await conn.executemany(
        "INSERT INTO dataset_pages (dataset_id, url, url_hash, found_by) VALUES ($1, $2, $3, $4) "
        "ON CONFLICT DO NOTHING",
        [(dataset_id, u, url_hash(u), found_by) for u in urls])


def url_hash(url: str) -> str:
    return key_hash(re.sub(r"^https?://(www\.)?", "", url).rstrip("/"))


# --- read and cancel ----------------------------------------------------------------


async def find(db: Any, key: Key, given: str) -> Any:
    try:
        row = await db.fetchrow(
            _COUNTS + "WHERE d.id = $1 AND d.product = $2 AND d.watch_of IS NULL",
            UUID(given), key.product)
    except ValueError:
        row = None
    if row is None:
        raise ApiError("not_found", "There is no such dataset")
    return row


async def get(key: Key, given: str) -> dict[str, Any]:
    return _view(await find(await get_pool(), key, given))


async def list_all(key: Key, limit: int, cursor: str) -> dict[str, Any]:
    after = position(cursor, UUID)
    rows = await (await get_pool()).fetch(
        _COUNTS + "WHERE d.product = $1 AND d.watch_of IS NULL "
        "AND ($2::uuid IS NULL OR (d.created_at, d.id) < "
        "(SELECT created_at, id FROM datasets WHERE id = $2 AND product = $1)) "
        "ORDER BY d.created_at DESC, d.id DESC LIMIT $3",
        key.product, after[0] if after else None, limit + 1)
    data = [_view(r) for r in rows[:limit]]
    return {"data": data,
            "next_cursor": cursor_for(data[-1]["id"]) if len(rows) > limit else None}


async def rows(key: Key, given: str, limit: int, cursor: str) -> dict[str, Any]:
    pool = await get_pool()
    dataset = await find(pool, key, given)
    after = position(cursor, row_number)
    found = await pool.fetch(
        "SELECT r.id, r.cells, r.found_in, p.url, p.read_at FROM dataset_rows r "
        "JOIN dataset_pages p ON p.id = r.page_id WHERE r.dataset_id = $1 AND r.id > $2 "
        "ORDER BY r.id LIMIT $3", dataset["id"], after[0] if after else 0, limit + 1)
    return {"data": [{"id": str(r["id"]), "cells": r["cells"], "found_in": r["found_in"],
                      "source_url": r["url"], "fetched_at": when(r["read_at"])}
                     for r in found[:limit]],
            "next_cursor": cursor_for(found[limit - 1]["id"]) if len(found) > limit else None}


async def pages(key: Key, given: str, limit: int, cursor: str) -> dict[str, Any]:
    pool = await get_pool()
    dataset = await find(pool, key, given)
    after = position(cursor, row_number)
    found = await pool.fetch(
        "SELECT * FROM dataset_pages WHERE dataset_id = $1 AND id > $2 ORDER BY id LIMIT $3",
        dataset["id"], after[0] if after else 0, limit + 1)
    return {"data": [{"url": p["url"], "found_by": p["found_by"], "status": p["status"],
                      "problem": p["problem"], "source": p["source"], "rows": p["rows"],
                      "fetched_at": when(p["read_at"])} for p in found[:limit]],
            "next_cursor": cursor_for(found[limit - 1]["id"]) if len(found) > limit else None}


async def cancel(
    key: Key, given: str, request_id: str, actor_type: str = "api_key",
) -> dict[str, Any]:
    """Stop a dataset. Its rows so far stay. One that has ended is left as it is."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        dataset = await find(conn, key, given)
        if await conn.fetchval(
                "UPDATE datasets SET status = 'cancelled', finished_at = now(), "
                "lease_until = NULL WHERE id = $1 AND status IN ('queued', 'running') "
                "RETURNING id", dataset["id"]):
            await write_audit(
                conn, actor_type=actor_type, actor_id=key.product, key_id=key.id,
                owner_id=key.product, action="dataset.cancel", target_type="dataset",
                target_id=given, outcome="ok", request_id=request_id, changed_fields=["status"])
        return _view(await find(conn, key, given))
