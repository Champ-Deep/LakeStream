"""Paid lookups: reserve the money, call Treg once, record the real charge."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog

from src.datalayer import spend, treg
from src.datalayer.cache import clean, key_hash
from src.datalayer.db import get_pool, write_audit
from src.datalayer.errors import ApiError
from src.datalayer.health import address_uid, answer_hash, hold_reports
from src.datalayer.keys import Key
from src.datalayer.service import stamp

log = structlog.get_logger()

KEEP = timedelta(days=30)
# Longer than a call can take. A lookup still running then was cut off.
STUCK = timedelta(minutes=4)
# A slow job with no result and no charge by then has failed.
OVERDUE = timedelta(hours=1)
# How long a lost request may be sent again. Treg does not say how long it knows a
# reference, and one it forgot would be paid twice.
RESEND = timedelta(hours=24)


@dataclass(frozen=True)
class Kind:
    agent: str
    fields: dict[str, str]  # our name for an input: Treg's name for it
    needs: tuple[tuple[str, ...], ...]  # one of these sets must be complete
    output: tuple[str, ...]
    hit: tuple[str, ...]  # an answer with none of these is a miss


_PERSON = {"email": "email", "linkedin_url": "linkedin_url", "full_name": "full_name",
           "company_domain": "domain"}

KINDS = {
    "person": Kind(
        "treg.people.enrich", _PERSON,
        (("email",), ("linkedin_url",), ("full_name", "company_domain")),
        ("full_name", "first_name", "last_name", "title", "company", "company_domain",
         "linkedin_url", "location"),
        ("full_name", "title", "company", "linkedin_url")),
    "company": Kind(
        "treg.companies.enrich",
        {"company_domain": "domain", "company_name": "name", "linkedin_url": "linkedin_url"},
        (("company_domain",), ("company_name",), ("linkedin_url",)),
        ("name", "domain", "website", "description", "industry", "employees", "founded",
         "location", "linkedin_url"),
        ("name", "domain", "industry", "description")),
    "person_email": Kind(
        "treg.people.email.find",
        {k: v for k, v in _PERSON.items() if k != "email"},
        (("linkedin_url",), ("full_name", "company_domain")),
        ("email", "confidence", "first_name", "last_name", "verified"), ("email",)),
    "email_check": Kind(
        "treg.people.email.verify", {"email": "email"}, (("email",),),
        ("valid", "status", "score"), ("valid", "status")),
    "phone": Kind(
        "treg.people.phone.find", _PERSON,
        (("linkedin_url",), ("email",), ("full_name", "company_domain")),
        ("phone", "line_type", "country_code"), ("phone",)),
}


def tidy(kind_name: str, given: dict[str, str]) -> dict[str, str]:
    """The input in one form, so the same question always finds the same answer."""
    kind = KINDS[kind_name]
    out = {}
    for name, value in given.items():
        if name not in kind.fields:
            raise ApiError("invalid_request", f"input.{name}: not used for {kind_name}",
                           f"input.{name}")
        value = " ".join(clean(value).split())
        if name in ("email", "company_domain"):
            value = value.lower()
        elif name == "linkedin_url":
            value = re.sub(r"[?#].*$", "", value).rstrip("/")
        if value:
            out[name] = value
    if not any(all(n in out for n in need) for need in kind.needs):
        choices = ", or ".join(" and ".join(need) for need in kind.needs)
        raise ApiError("invalid_request", f"input: {kind_name} needs {choices}", "input")
    return out


def _view(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "kind": row["kind"],
        "status": "pending" if row["status"] == "running" else row["status"],
        "found": row["found"],
        "output": row["output"],
        "flagged": row["flagged"],
        "problem": row["problem"],
        "source": row["source"],
        "from_cache": row["from_cache"],
        "cost_usd": None if row["charged_usd"] is None else float(row["charged_usd"]),
        "reserved_usd": float(row["reserved_usd"]) if row["charged_usd"] is None else 0,
        "created_at": stamp(row["created_at"]),
        "fetched_at": stamp(row["fetched_at"]) if row["fetched_at"] else None,
    }


_tasks: set[asyncio.Task[Any]] = set()
_resending: set[UUID] = set()  # the service runs as one process


async def start(
    key: Key, kind: str, given: dict[str, str], max_cost: Decimal, idempotency_key: str,
    request_id: str, actor_type: str = "api_key",
) -> tuple[dict[str, Any], bool]:
    """Run one lookup. Returns it, and whether this was a repeat of an earlier request."""
    asked = tidy(kind, given)
    question = key_hash(json.dumps(
        [kind, {k: v.lower() for k, v in asked.items()}], sort_keys=True))
    body_hash = key_hash(json.dumps([kind, given, str(max_cost.normalize())], sort_keys=True))
    audit = {"actor_type": actor_type, "actor_id": key.product, "key_id": key.id,
             "owner_id": key.product, "action": "lookup.start", "target_type": "lookup",
             "request_id": request_id}

    async with (await get_pool()).acquire() as conn, conn.transaction():
        # One request at a time for this idempotency key, so a double click pays once.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                           f"lookup:{key.id}:{idempotency_key}")
        before = await conn.fetchrow(
            "SELECT *, status = 'running' AND created_at > now() - $3::interval AS busy "
            "FROM lookups WHERE key_id = $1 AND idempotency_key = $2",
            key.id, idempotency_key, STUCK)
        if before:
            if before["body_hash"] != body_hash:
                raise ApiError("idempotency_key_reused",
                               "This Idempotency-Key was used with a different body")
            if before["busy"]:
                raise ApiError("request_in_progress",
                               "A request with this Idempotency-Key is still running")
            return _view(before), True

        # The same question may still be open under another key. Asking Treg about that
        # one is free, a second call would be paid. The lock lasts until this one is stored.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                           f"question:{key.product}:{question}")
        await hold_reports(conn)
        still_open = await conn.fetchrow(
            "SELECT id, reserved_usd, "
            "status = 'running' AND created_at > now() - $4::interval AS busy, "
            "treg_call_id IS NULL AND created_at > now() - $5::interval AS lost "
            "FROM lookups WHERE product = $1 AND kind = $2 AND input_hash = $3 "
            "AND (status = 'pending' OR status = 'running' AND created_at > now() - $5::interval) "
            "ORDER BY created_at DESC LIMIT 1 FOR UPDATE",
            key.product, kind, question, STUCK, RESEND)
        if still_open and still_open["busy"]:
            raise ApiError("request_in_progress", "The same lookup is still running")

        # An answer that arrived flagged is a wrong one bought again. It is given back
        # with its flag, or every new request would pay for it once more.
        kept = await conn.fetchrow(
            "SELECT * FROM lookups WHERE kind = $1 AND input_hash = $2 AND output IS NOT NULL "
            "AND NOT from_cache AND (flagged IS NULL OR flagged_at = fetched_at) "
            "AND fetched_at > now() - $3::interval "
            "ORDER BY flagged IS NOT NULL, fetched_at DESC LIMIT 1", kind, question, KEEP)
        if kept:
            row = await conn.fetchrow(
                "INSERT INTO lookups (product, key_id, idempotency_key, body_hash, kind, "
                "input_hash, status, output, source, from_cache, reserved_usd, charged_usd, "
                "fetched_at, found, address_uid, flagged, flagged_at) VALUES "
                "($1, $2, $3, $4, $5, $6, 'done', $7, $8, true, 0, 0, $9, true, $10, $11, $12) "
                "RETURNING *", key.product, key.id, idempotency_key, body_hash, kind, question,
                kept["output"], kept["source"], kept["fetched_at"], kept["address_uid"],
                kept["flagged"], kept["flagged_at"])
            await write_audit(conn, **audit, target_id=str(row["id"]), outcome="ok")
            return _view(row), False

        # Treg never told us its call id, so the only way to the answer is the same request
        # with the same reference: a replay is free, and a first arrival uses the money that
        # is still held. The row is locked, so its answer cannot be stored in between.
        resend = bool(still_open and still_open["lost"] and treg.configured()
                      and still_open["id"] not in _resending)
        if resend:
            _resending.add(still_open["id"])

        if not still_open:
            await spend.check(conn, key.product, max_cost)
            if not treg.configured():
                raise ApiError("unavailable", "Paid lookups are not set up on this server")
            lookup_id = await conn.fetchval(
                "INSERT INTO lookups (product, key_id, idempotency_key, body_hash, kind, "
                "input_hash, status, reserved_usd, address_uid) "
                "VALUES ($1, $2, $3, $4, $5, $6, 'running', $7, $8) RETURNING id",
                key.product, key.id, idempotency_key, body_hash, kind, question, max_cost,
                address_uid(asked["email"]) if kind == "email_check" else None)
            # The call happens outside the database, so its audit row starts as pending.
            audit_id = await write_audit(
                conn, **audit, target_id=str(lookup_id), outcome="pending")
            await conn.execute(
                "UPDATE lookups SET audit_id = $2 WHERE id = $1", lookup_id, audit_id)

    if still_open:
        lookup_id, max_cost = still_open["id"], still_open["reserved_usd"]
        if not resend:
            return await get(key, str(lookup_id)), False

    async def run() -> dict[str, Any]:
        try:
            answer = await treg.call(
                KINDS[kind].agent, {KINDS[kind].fields[k]: v for k, v in asked.items()},
                max_cost, str(lookup_id), key.product, repeat=resend)
            if resend and answer.problem not in (None, "provider_error"):
                # Only the repeat was refused. That says nothing about the first request.
                answer = treg.Answer("pending")
            return await _record(lookup_id, answer)
        finally:
            _resending.discard(lookup_id)

    # Money may be on its way, so a caller that hangs up must not stop this.
    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return await asyncio.shield(task), False


async def _record(lookup_id: UUID, answer: treg.Answer) -> dict[str, Any]:
    """Store an answer. A pending one keeps its reservation, a final one is settled once."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        await hold_reports(conn)
        row = await conn.fetchrow("SELECT * FROM lookups WHERE id = $1 FOR UPDATE", lookup_id)
        if row["charged_usd"] is not None:
            return _view(row)
        if answer.status == "pending":
            return _view(await conn.fetchrow(
                "UPDATE lookups SET status = 'pending', treg_call_id = coalesce($2, treg_call_id), "
                "source = coalesce($3, source) WHERE id = $1 RETURNING *",
                lookup_id, answer.call_id, answer.source))
        kind = KINDS[row["kind"]]
        output = {f: clean(answer.output.get(f)) for f in kind.output}
        found = any(output[f] is not None for f in kind.hit)
        # The address this answer vouches for, so a bounce can find it.
        address = row["address_uid"]
        if row["kind"] == "person_email" and isinstance(output["email"], str):
            address = address_uid(output["email"])
        if answer.charged_usd > row["reserved_usd"]:
            log.warning("lookup_cost_over_reservation", lookup=str(lookup_id),
                        reserved=str(row["reserved_usd"]), charged=str(answer.charged_usd))
        row = await conn.fetchrow(
            "UPDATE lookups SET status = $2, problem = $3, output = $4, source = $5, "
            "charged_usd = $6, treg_call_id = coalesce($7, treg_call_id), fetched_at = now(), "
            "found = $8, address_uid = $9, "
            # What was reported before is flagged on arrival.
            "flagged = r.problem, flagged_at = CASE WHEN r.problem IS NOT NULL THEN now() END "
            "FROM (SELECT (SELECT problem FROM record_reports "
            "WHERE address_uid = $9 OR answer_hash = $10 "
            "ORDER BY created_at DESC LIMIT 1) AS problem) r "
            "WHERE id = $1 RETURNING lookups.*", lookup_id, answer.status, answer.problem,
            output if found else None, answer.source or row["source"], answer.charged_usd,
            answer.call_id, found, address,
            answer_hash(row["kind"], row["input_hash"], output) if found else None)
        await conn.execute(
            "UPDATE audit SET outcome = $2, reason = $3, cost_usd = $4 "
            "WHERE id = $1 AND outcome = 'pending'", row["audit_id"],
            "ok" if answer.status == "done" else "failed", answer.problem, answer.charged_usd)
        return _view(row)


async def get(key: Key, lookup_id: str) -> dict[str, Any]:
    """One of the product's own lookups. Asks Treg again when it was still pending."""
    try:
        wanted = UUID(lookup_id)
    except ValueError:
        wanted = None
    row = wanted and await (await get_pool()).fetchrow(
        "SELECT *, created_at < now() - $3::interval AS overdue "
        "FROM lookups WHERE id = $1 AND product = $2", wanted, key.product, OVERDUE)
    if not row:
        raise ApiError("not_found", "There is no such lookup")
    if row["status"] == "pending" and row["treg_call_id"] and treg.configured():
        return await _record(
            row["id"], await treg.collect(row["treg_call_id"], row["overdue"]))
    return _view(row)


async def collect_pending() -> None:
    """Settle the slow lookups nobody read again, so they stop holding money."""
    if not treg.configured():
        return
    rows = await (await get_pool()).fetch(
        "SELECT id, treg_call_id, created_at < now() - $2::interval AS overdue "
        "FROM lookups WHERE status = 'pending' "
        "AND treg_call_id IS NOT NULL AND created_at > now() - $1::interval "
        "ORDER BY random() LIMIT 200", KEEP, OVERDUE)
    for row in rows:
        await _record(row["id"], await treg.collect(row["treg_call_id"], row["overdue"]))


async def clear_old_answers() -> int:
    """Take personal data, hashes of it too, out of lookups after 30 days.

    The spend row stays. Its idempotency key still works as a guard: a repeat then
    is refused, never paid again.
    """
    done = await (await get_pool()).execute(
        "UPDATE lookups SET output = NULL, address_uid = NULL, input_hash = '', body_hash = '' "
        "WHERE (created_at < now() - $1::interval OR fetched_at < now() - $1::interval) "
        "AND (output IS NOT NULL OR address_uid IS NOT NULL OR input_hash <> '')", KEEP)
    return int(done.split()[-1])
