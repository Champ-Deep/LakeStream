"""CRUD queries for the tracked_domains table."""

import random
from datetime import UTC, datetime, timedelta
from uuid import UUID

import asyncpg

from src.models.tracked_domain import TrackedDomain

FREQUENCY_DELTAS = {
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
    "biweekly": timedelta(weeks=2),
    "monthly": timedelta(days=30),
}


async def add_tracked_domain(
    pool: asyncpg.Pool,
    domain: str,
    *,
    data_types: list[str] | None = None,
    scrape_frequency: str = "weekly",
    max_pages: int = 100,
    template_id: str = "auto",
    webhook_url: str | None = None,
    tech_stack_wappalyzer: bool = False,
    tech_stack_llm_fallback: bool = False,
    org_id: UUID,
    user_id: UUID | None = None,
) -> TrackedDomain:
    """Insert or update an organisation's schedule for a domain.

    user_id is the person who set it up: the scheduled jobs belong to them.
    """
    if data_types is None:
        data_types = [
            "blog_url",
            "article",
            "contact",
            "tech_stack",
            "resource",
            "pricing",
        ]
    delta = FREQUENCY_DELTAS.get(scrape_frequency, timedelta(weeks=1))
    next_scrape = datetime.now(UTC) + delta

    row = await pool.fetchrow(
        """
        INSERT INTO tracked_domains
            (domain, data_types, scrape_frequency, max_pages,
             template_id, webhook_url, tech_stack_wappalyzer,
             tech_stack_llm_fallback, org_id, next_scrape_at, user_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
        ON CONFLICT (org_id, domain) DO UPDATE SET
            data_types = $2,
            scrape_frequency = $3,
            max_pages = $4,
            template_id = $5,
            webhook_url = $6,
            tech_stack_wappalyzer = $7,
            tech_stack_llm_fallback = $8,
            user_id = $11,
            is_active = true,
            next_scrape_at = $10,
            updated_at = NOW()
        RETURNING *
        """,
        domain,
        data_types,
        scrape_frequency,
        max_pages,
        template_id,
        webhook_url,
        tech_stack_wappalyzer,
        tech_stack_llm_fallback,
        org_id,
        next_scrape,
        user_id,
    )
    return TrackedDomain(**dict(row))


async def list_tracked_domains(
    pool: asyncpg.Pool, *, active_only: bool = True, org_id: UUID | None = None
) -> list[TrackedDomain]:
    """List tracked domains, optionally scoped to a single org.

    org_id=None returns every org's rows: only callers with super-admin scope
    (dashboard, results) should rely on that. Tenant-facing routes must pass it.
    """
    conditions = []
    vals: list[object] = []
    if active_only:
        conditions.append("is_active = true")
    if org_id is not None:
        vals.append(org_id)
        conditions.append(f"org_id = ${len(vals)}")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = await pool.fetch(f"SELECT * FROM tracked_domains {where} ORDER BY domain ASC", *vals)
    return [TrackedDomain(**dict(row)) for row in rows]


async def get_tracked_domain(
    pool: asyncpg.Pool, domain: str, *, org_id: UUID,
) -> TrackedDomain | None:
    """Get an organisation's active schedule for a domain."""
    row = await pool.fetchrow(
        "SELECT * FROM tracked_domains WHERE domain = $1 AND org_id = $2 AND is_active = true",
        domain,
        org_id,
    )
    return TrackedDomain(**dict(row)) if row else None


async def remove_tracked_domain(
    pool: asyncpg.Pool,
    domain: str,
    *,
    org_id: UUID | None = None,
) -> bool:
    """Soft-delete a tracked domain. Returns True if a row was actually updated.

    When org_id is provided, only the row owned by that org is affected.
    Pass org_id=None to remove without org scoping (admin/internal callers).
    """
    if org_id is not None:
        result = await pool.execute(
            "UPDATE tracked_domains SET is_active = false, updated_at = NOW() "
            "WHERE domain = $1 AND org_id = $2 AND is_active = true",
            domain,
            org_id,
        )
    else:
        result = await pool.execute(
            "UPDATE tracked_domains SET is_active = false, updated_at = NOW() "
            "WHERE domain = $1 AND is_active = true",
            domain,
        )
    return not result.endswith(" 0")


async def get_due_domains(pool: asyncpg.Pool) -> list[TrackedDomain]:
    """Get tracked domains that are due for their next auto-scrape."""
    rows = await pool.fetch(
        "SELECT * FROM tracked_domains WHERE is_active = true AND next_scrape_at <= NOW()"
    )
    return [TrackedDomain(**dict(row)) for row in rows]


async def mark_scraped(pool: asyncpg.Pool, domain: str, *, org_id: UUID) -> None:
    """Update last/next scrape timestamps after a successful auto-scrape.

    Adds random jitter (0–15 min) to prevent thundering herd when many
    domains share the same frequency.
    """
    row = await pool.fetchrow(
        "SELECT scrape_frequency FROM tracked_domains WHERE domain = $1 AND org_id = $2",
        domain,
        org_id,
    )
    if not row:
        return
    freq = row["scrape_frequency"]
    delta = FREQUENCY_DELTAS.get(freq, timedelta(weeks=1))
    jitter = timedelta(seconds=random.randint(0, 900))  # 0–15 min
    await pool.execute(
        "UPDATE tracked_domains "
        "SET last_auto_scraped_at = NOW(), "
        "    next_scrape_at = NOW() + $2, "
        "    consecutive_failures = 0, "
        "    updated_at = NOW() "
        "WHERE domain = $1 AND org_id = $3",
        domain,
        delta + jitter,
        org_id,
    )


async def mark_scraped_failed(pool: asyncpg.Pool, domain: str, *, org_id: UUID) -> None:
    """Increment failure counter and push back next_scrape_at with exponential backoff.

    Backoff: frequency * 2^failures, capped at 24 hours.
    """
    row = await pool.fetchrow(
        "SELECT scrape_frequency, consecutive_failures FROM tracked_domains "
        "WHERE domain = $1 AND org_id = $2",
        domain,
        org_id,
    )
    if not row:
        return
    freq = row["scrape_frequency"]
    failures = (row["consecutive_failures"] or 0) + 1
    base_delta = FREQUENCY_DELTAS.get(freq, timedelta(weeks=1))
    backoff = min(base_delta * (2 ** failures), timedelta(hours=24))
    jitter = timedelta(seconds=random.randint(0, 900))
    await pool.execute(
        "UPDATE tracked_domains "
        "SET next_scrape_at = NOW() + $2, "
        "    consecutive_failures = $3, "
        "    updated_at = NOW() "
        "WHERE domain = $1 AND org_id = $4",
        domain,
        backoff + jitter,
        failures,
        org_id,
    )
