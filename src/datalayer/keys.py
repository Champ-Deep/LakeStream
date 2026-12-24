"""API keys, one or more for each calling product.

Keys are managed on the server, by a person who can sign in to it:

    python -m src.datalayer.keys create champsets --scopes pages:read search:read
    python -m src.datalayer.keys list
    python -m src.datalayer.keys revoke <id>

``create`` shows the key once. Only its hash is stored.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import secrets
from dataclasses import dataclass
from uuid import UUID

from src.datalayer.db import close_pool, get_pool, write_audit

PREFIX = "dl_live_"
# "lakestream" is LakeStream's own web app, for its Collect screen.
PRODUCTS = ("harbinger", "champsets", "lakestream")
SCOPES = ("pages:read", "search:read", "lookups:read", "lookups:write", "spend:read",
          "sources:read", "records:write", "datasets:read", "datasets:write")


@dataclass(frozen=True)
class Key:
    id: UUID | None  # None for a signed webhook, which has no key
    product: str
    scopes: frozenset[str]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def create_key(
    product: str, scopes: list[str], name: str = "", days: int | None = None, actor: str = "cli",
) -> tuple[str, UUID]:
    """Make a key and return it with its id. This is the only time the key is seen."""
    if product not in PRODUCTS:
        raise ValueError(f"Unknown product '{product}' (one of: {', '.join(PRODUCTS)})")
    if unknown := sorted(set(scopes) - set(SCOPES)):
        raise ValueError(f"Unknown scope '{unknown[0]}' (any of: {', '.join(SCOPES)})")
    key = PREFIX + secrets.token_urlsafe(32)
    async with (await get_pool()).acquire() as conn, conn.transaction():
        key_id = await conn.fetchval(
            "INSERT INTO api_keys (product, name, key_hash, key_prefix, scopes, expires_at) "
            "VALUES ($1, $2, $3, $4, $5, now() + make_interval(days => $6)) RETURNING id",
            product, name or product, hash_key(key), key[:12], sorted(set(scopes)), days)
        await write_audit(
            conn, actor_type="person", actor_id=actor, owner_id=product, action="api_key.create",
            target_type="api_key", target_id=str(key_id), outcome="ok",
            changed_fields=["name", "scopes", "expires_at"])
    return key, key_id


async def revoke_key(key_id: UUID, actor: str = "cli") -> bool:
    """Stop a key from the next request on. False when it is unknown or already revoked."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        product = await conn.fetchval(
            "UPDATE api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL "
            "RETURNING product", key_id)
        if product is None:
            return False
        await write_audit(
            conn, actor_type="person", actor_id=actor, owner_id=product, action="api_key.revoke",
            target_type="api_key", target_id=str(key_id), outcome="ok",
            changed_fields=["revoked_at"])
    return True


async def find_key(key: str) -> Key | None:
    """The live key for this secret, or None when it is unknown, expired or revoked."""
    if not key.startswith(PREFIX):
        return None
    pool = await get_pool()
    row = await pool.fetchrow(
        "SELECT id, product, scopes, coalesce(last_used_at < now() - interval '1 minute', true) "
        "AS stale FROM api_keys WHERE key_hash = $1 AND revoked_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > now())", hash_key(key))
    if row is None:
        return None
    if row["stale"]:  # at most one write a minute for each key
        await pool.execute("UPDATE api_keys SET last_used_at = now() WHERE id = $1", row["id"])
    return Key(row["id"], row["product"], frozenset(row["scopes"]))


async def _main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.datalayer.keys")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("product", choices=PRODUCTS)
    create.add_argument("--scopes", nargs="+", choices=SCOPES, default=[])
    create.add_argument("--name", default="")
    create.add_argument("--days", type=int, help="days until it expires (default: never)")
    commands.add_parser("list")
    commands.add_parser("revoke").add_argument("id", type=UUID)
    args = parser.parse_args()
    try:
        if args.command == "create":
            key, key_id = await create_key(
                args.product, args.scopes, args.name, args.days, getpass.getuser())
            print(f"id   {key_id}\nkey  {key}\nThe key is not shown again.")
        elif args.command == "revoke":
            done = await revoke_key(args.id, getpass.getuser())
            print("Revoked." if done else "No live key has that id.")
        else:
            for r in await (await get_pool()).fetch(
                    "SELECT * FROM api_keys ORDER BY created_at, id"):
                state = "revoked" if r["revoked_at"] else "live"
                print(r["id"], r["key_prefix"] + "...", r["product"], state,
                      ",".join(r["scopes"]) or "no scopes", r["name"], sep="  ")
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(_main())
