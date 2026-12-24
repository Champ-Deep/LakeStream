from uuid import UUID

import asyncpg

from src.models.domain_metadata import DomainMetadata


def _used_by(position: int) -> str:
    """SQL: the user asked for exactly this host, or has a record from it.

    A longer or shorter name is another site: "com" is not everything under it.
    """
    asked = "split_part(regexp_replace(lower(domain), '^https?://', ''), '/', 1)"
    bare = f"regexp_replace({asked}, '^www\\.', '')"
    return f"""dm.domain IN (
        SELECT {bare} FROM scrape_jobs WHERE user_id = ${position}
        UNION SELECT 'www.' || {bare} FROM scrape_jobs WHERE user_id = ${position}
        UNION SELECT split_part(regexp_replace(lower(url), '^https?://', ''), '/', 1)
        FROM scraped_data WHERE user_id = ${position} AND url IS NOT NULL)"""


async def get_domain_metadata(
    pool: asyncpg.Pool, domain: str, *, user_id: UUID | None = None,
) -> DomainMetadata | None:
    """Stats of a domain. With ``user_id``, only of one that this user has scraped."""
    vals: list[object] = [domain]
    owned = ""
    if user_id is not None:
        vals.append(user_id)
        owned = f" AND {_used_by(2)}"
    row = await pool.fetchrow(f"SELECT * FROM domain_metadata dm WHERE domain = $1{owned}", *vals)
    if row is None:
        return None
    return DomainMetadata(**dict(row))


async def upsert_domain_metadata(
    pool: asyncpg.Pool,
    domain: str,
    *,
    last_successful_strategy: str | None = None,
    block_count_increment: int = 0,
    success: bool | None = None,
) -> None:
    success_inc = 1 if success else 0
    scrape_inc = 1 if success is not None else 0  # Only count when success is explicitly passed

    await pool.execute(
        """
        INSERT INTO domain_metadata (
            domain, last_successful_strategy, block_count,
            last_scraped_at, total_scrapes, successful_scrapes, success_rate
        )
        VALUES ($1, $2, $3, NOW(), $4::int, $5::int,
                CASE WHEN $4 > 0 THEN $5::float / $4 ELSE NULL END)
        ON CONFLICT (domain) DO UPDATE SET
            last_successful_strategy = COALESCE($2, domain_metadata.last_successful_strategy),
            block_count = domain_metadata.block_count + $3,
            last_scraped_at = NOW(),
            total_scrapes = domain_metadata.total_scrapes + $4::int,
            successful_scrapes = domain_metadata.successful_scrapes + $5::int,
            success_rate = CASE
                WHEN (domain_metadata.total_scrapes + $4::int) > 0
                THEN (domain_metadata.successful_scrapes + $5::int)::float
                     / (domain_metadata.total_scrapes + $4::int)
                ELSE domain_metadata.success_rate
            END,
            updated_at = NOW()
        """,
        domain,
        last_successful_strategy,
        block_count_increment,
        scrape_inc,
        success_inc,
    )


async def list_domains(
    pool: asyncpg.Pool,
    *,
    limit: int = 50,
    offset: int = 0,
    sort_by: str = "last_scraped_at",
    user_id: UUID | None = None,
) -> list[DomainMetadata]:
    """Domains with their stats. ``user_id=None`` lists everyone's, for admins only."""
    allowed_sorts = {"last_scraped_at", "success_rate", "domain"}
    if sort_by not in allowed_sorts:
        sort_by = "last_scraped_at"

    vals: list[object] = [limit, offset]
    owned = ""
    if user_id is not None:
        vals.append(user_id)
        owned = f"WHERE {_used_by(3)}"
    order = "DESC" if sort_by != "domain" else "ASC"
    rows = await pool.fetch(
        f"SELECT * FROM domain_metadata dm {owned} "
        f"ORDER BY {sort_by} {order} NULLS LAST LIMIT $1 OFFSET $2",
        *vals,
    )
    return [DomainMetadata(**dict(row)) for row in rows]
