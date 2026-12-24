"""ATS job-board endpoints (Greenhouse / Lever / Ashby).

Public JSON APIs — no proxy tier, no login, no LLM cost. Useful as both a
buying signal (who is hiring, for what, where) and as first-party prose.

Both endpoints accept `persist: true` to write the postings into scraped_data
as DataType.JOB_POSTING. Without persistence these routes were read-only and
the hiring-spike signal had nothing to read — see
services/job_boards.persist_postings for why that mattered.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Request

from src.api.middleware.auth import require_org
from src.db.pool import get_pool
from src.services.job_boards import (
    ATS_PROVIDERS,
    fetch_board,
    fetch_jobs_for_companies,
    fetch_jobs_for_company,
    persist_board_results,
    persist_postings,
    summarise_hiring,
)


def _owner(request: Request) -> tuple[UUID, UUID | None]:
    """The signed-in caller, who owns what is saved. Never taken from the body."""
    org_id, user_id, _ = require_org(request)
    return UUID(org_id), UUID(user_id) if user_id else None


async def _new_run(
    pool: asyncpg.Pool, *, domain: str, pages: int, org_id: UUID, user_id: UUID | None,
) -> UUID:
    """A finished job that the saved postings belong to, as for ingested data."""
    job_id = uuid4()
    await pool.execute(
        """INSERT INTO scrape_jobs
           (id, domain, template_id, status, strategy_used,
            pages_scraped, org_id, user_id, completed_at)
           VALUES ($1, $2, 'job_board', 'completed', 'job_board', $3, $4, $5, NOW())""",
        job_id, domain, pages, org_id, user_id,
    )
    return job_id


router = APIRouter(prefix="/jobs")

# Bound the batch endpoint — these are third-party servers.
_MAX_BATCH = 50


@router.post("/board")
async def get_board(request: Request):
    """Fetch one company's open roles.

    Body: {domain: str} to auto-discover the board, or
          {provider: "greenhouse"|"lever"|"ashby", token: str} to skip discovery.
    """
    org_id, user_id = _owner(request)
    body = await request.json()
    provider = (body.get("provider") or "").strip().lower()
    token = (body.get("token") or "").strip()
    domain = (body.get("domain") or "").strip()

    if provider and token:
        result = await fetch_board(provider, token)
    elif domain:
        result = await fetch_jobs_for_company(domain)
    else:
        return {
            "success": False,
            "error": "Provide either {domain} or {provider, token}",
            "valid_providers": list(ATS_PROVIDERS),
        }

    if not result.ok:
        return {
            "success": False,
            "error": result.error,
            "provider": result.provider,
            "board_token": result.board_token,
        }

    persisted = 0
    if body.get("persist") and result.postings:
        pool = await get_pool()
        company = domain or result.board_token
        job_id = await _new_run(
            pool, domain=company, pages=1, org_id=org_id, user_id=user_id,
        )
        persisted = await persist_postings(
            pool, result, domain=company, job_id=job_id, org_id=org_id, user_id=user_id,
        )

    return {
        "success": True,
        "provider": result.provider,
        "board_token": result.board_token,
        "count": len(result.postings),
        "persisted": persisted,
        "signals": summarise_hiring(result.postings),
        "postings": [p.to_dict() for p in result.postings],
    }


@router.post("/boards/batch")
async def get_boards_batch(request: Request):
    """Fetch open roles for many companies at once.

    Body: {domains: [str], concurrency?: int}
    Returns per-domain results; a failure on one domain never fails the batch.
    """
    org_id, user_id = _owner(request)
    body = await request.json()
    domains = body.get("domains") or []
    if not isinstance(domains, list) or not domains:
        return {"success": False, "error": "domains must be a non-empty array"}
    if len(domains) > _MAX_BATCH:
        return {
            "success": False,
            "error": f"Too many domains ({len(domains)}); max {_MAX_BATCH} per call",
        }

    concurrency = min(max(int(body.get("concurrency", 5) or 5), 1), 10)
    results = await fetch_jobs_for_companies(domains, concurrency=concurrency)

    payload = {}
    for domain, result in results.items():
        if result.ok:
            payload[domain] = {
                "success": True,
                "provider": result.provider,
                "board_token": result.board_token,
                "count": len(result.postings),
                "signals": summarise_hiring(result.postings),
                "postings": [p.to_dict() for p in result.postings],
            }
        else:
            payload[domain] = {"success": False, "error": result.error}

    persisted = 0
    if body.get("persist"):
        pool = await get_pool()
        # One run per company, so that each shows under its own domain.
        for company, result in results.items():
            if result.error or not result.postings:
                continue
            job_id = await _new_run(
                pool, domain=company, pages=1, org_id=org_id, user_id=user_id,
            )
            persisted += await persist_board_results(
                pool, {company: result}, job_id=job_id, org_id=org_id, user_id=user_id,
            )

    found = sum(1 for r in payload.values() if r.get("success"))
    return {
        "success": True,
        "companies": len(payload),
        "boards_found": found,
        "persisted": persisted,
        "total_postings": sum(r.get("count", 0) for r in payload.values()),
        "results": payload,
    }
