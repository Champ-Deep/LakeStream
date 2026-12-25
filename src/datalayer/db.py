"""The data layer's own Postgres database.

It is separate from LakeStream's: the adapter service has no other database,
and the data layer keeps no copy of any product's data. Create or update the
tables with ``python -m src.datalayer.db``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import asyncpg

from src.config.settings import get_settings

MIGRATIONS = Path(__file__).parent / "migrations"
_MIGRATION_LOCK = 7_270_001  # so two containers starting together take turns

_pool: asyncpg.Pool | None = None
_lock = asyncio.Lock()


class NotConfiguredError(RuntimeError):
    """DATA_LAYER_DATABASE_URL is not set, or is not an address."""


def database_url() -> str:
    url = get_settings().data_layer_database_url
    if not url:
        raise NotConfiguredError("DATA_LAYER_DATABASE_URL is not set")
    try:
        parts = urlsplit(url)
        for host in parts.netloc.rpartition("@")[2].split(","):  # Postgres takes several
            _ = urlsplit(f"//{host}").port
        if parts.query:
            parse_qs(parts.query, strict_parsing=True)
        if "@" in parts.path + parts.fragment:  # the rest of a password that was cut off
            raise ValueError
    except ValueError:
        raise NotConfiguredError(
            "DATA_LAYER_DATABASE_URL is not a valid address. Write special characters in the user "
            "name and password in their coded form, such as %2F for / and %23 for #.") from None
    return url.replace("postgres://", "postgresql://", 1)


async def _prepare(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def get_pool() -> asyncpg.Pool:
    global _pool
    async with _lock:
        if _pool is None:
            _pool = await asyncpg.create_pool(
                database_url(), min_size=0, max_size=10, command_timeout=10, timeout=5,
                init=_prepare,
            )
        return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def migrate(url: str | None = None) -> list[str]:
    """Run the migrations that have not run yet, all or none. Returns their names."""
    conn = await asyncpg.connect(url or database_url())
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK)
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS migrations "
                "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
            done = {r["name"] for r in await conn.fetch("SELECT name FROM migrations")}
            new = [p for p in sorted(MIGRATIONS.glob("*.sql")) if p.name not in done]
            for path in new:
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO migrations (name) VALUES ($1)", path.name)
        return [p.name for p in new]
    finally:
        await conn.close()


async def write_audit(db: Any, **row: Any) -> UUID:
    """Add one audit row and return its id.

    Pass the connection of the change so both land or neither.
    """
    columns = list(row)
    marks = ", ".join(f"${i + 1}" for i in range(len(columns)))
    return await db.fetchval(
        f"INSERT INTO audit ({', '.join(columns)}) VALUES ({marks}) RETURNING id", *row.values())


if __name__ == "__main__":
    try:
        print("Applied:", ", ".join(asyncio.run(migrate())) or "nothing new")
    except NotConfiguredError as e:
        raise SystemExit(f"ERROR: {e}") from None
