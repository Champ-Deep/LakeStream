"""The spend cap: one ledger, one cap for each day and each month, per product.

A person who can sign in to the server sets the caps. Until then they are $0
and nothing can be spent:

    python -m src.datalayer.spend cap harbinger --daily 5 --monthly 50
    python -m src.datalayer.spend show
    python -m src.datalayer.spend settle <lookup id> <usd>

``settle`` is for a lookup whose charge never became known, after a person has
checked it at Treg. Its reservation counts against the cap until then.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
from decimal import Decimal
from typing import Any
from uuid import UUID

from src.datalayer.db import close_pool, get_pool, write_audit
from src.datalayer.errors import ApiError
from src.datalayer.keys import PRODUCTS

# Days and months are UTC. An unknown charge is held against every day and month
# until it is settled, or a slow answer would free its money at midnight.
_USED = """
SELECT
    coalesce(sum(charged_usd) FILTER (WHERE created_at >= day), 0) AS day_spent,
    coalesce(sum(charged_usd), 0) AS month_spent,
    coalesce(sum(reserved_usd) FILTER (WHERE charged_usd IS NULL), 0) AS reserved,
    coalesce((SELECT daily_usd FROM spend_caps WHERE product = $1), 0) AS day_cap,
    coalesce((SELECT monthly_usd FROM spend_caps WHERE product = $1), 0) AS month_cap,
    day + interval '1 day' AS day_ends, month + interval '1 month' AS month_ends
FROM (SELECT date_trunc('day', now(), 'UTC') AS day, date_trunc('month', now(), 'UTC') AS month) t
LEFT JOIN lookups ON product = $1 AND (created_at >= month OR charged_usd IS NULL)
GROUP BY day, month
"""


async def used(db: Any, product: str) -> dict[str, Any]:
    """Caps, spent and reserved for this day and month."""
    return dict(await db.fetchrow(_USED, product))


async def check(conn: Any, product: str, cost: Decimal) -> None:
    """Raise when ``cost`` would pass a cap.

    Call it in the transaction that adds the reservation. It holds a lock for
    the product until that transaction ends, so requests at the same time are
    counted one after another and cannot pass the cap together.
    """
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('spend:' || $1, 0))", product)
    now = await used(conn, product)
    for part, word in (("day", "daily"), ("month", "monthly")):
        if now[f"{part}_spent"] + now["reserved"] + cost > now[f"{part}_cap"]:
            raise ApiError(
                "spend_cap_reached",
                f"This would pass the {word} spend cap of ${now[f'{part}_cap']:.2f}. "
                "Nothing was spent.")


def _amount(usd: Decimal) -> Decimal:
    if not usd.is_finite() or usd < 0:
        raise ValueError("An amount is a number of dollars, 0 or more")
    return usd


async def set_cap(product: str, daily: Decimal, monthly: Decimal, actor: str) -> None:
    if product not in PRODUCTS:
        raise ValueError(f"Unknown product '{product}'")
    async with (await get_pool()).acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO spend_caps (product, daily_usd, monthly_usd, updated_by) "
            "VALUES ($1, $2, $3, $4) ON CONFLICT (product) DO UPDATE SET "
            "daily_usd = excluded.daily_usd, monthly_usd = excluded.monthly_usd, "
            "updated_by = excluded.updated_by, updated_at = now()",
            product, _amount(daily), _amount(monthly), actor)
        await write_audit(
            conn, actor_type="person", actor_id=actor, owner_id=product, action="spend_cap.update",
            target_type="spend_cap", target_id=product, outcome="ok", approved_by=actor,
            changed_fields=["daily_usd", "monthly_usd"])


async def settle(lookup_id: UUID, charged: Decimal, actor: str) -> bool:
    """Record a charge a person has checked. False when there is nothing to settle."""
    async with (await get_pool()).acquire() as conn, conn.transaction():
        product = await conn.fetchval(
            "UPDATE lookups SET charged_usd = $2, status = 'failed', "
            "problem = 'settled_by_person', fetched_at = now() "
            "WHERE id = $1 AND charged_usd IS NULL AND created_at < now() - interval '5 minutes' "
            "RETURNING product", lookup_id, _amount(charged))
        if product is None:
            return False
        await write_audit(
            conn, actor_type="person", actor_id=actor, owner_id=product, action="lookup.settle",
            target_type="lookup", target_id=str(lookup_id), outcome="ok", approved_by=actor,
            changed_fields=["charged_usd", "status"], cost_usd=charged)
    return True


async def _main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.datalayer.spend")
    commands = parser.add_subparsers(dest="command", required=True)
    cap = commands.add_parser("cap")
    cap.add_argument("product", choices=PRODUCTS)
    cap.add_argument("--daily", type=Decimal, required=True)
    cap.add_argument("--monthly", type=Decimal, required=True)
    commands.add_parser("show")
    fix = commands.add_parser("settle")
    fix.add_argument("lookup", type=UUID)
    fix.add_argument("usd", type=Decimal)
    args = parser.parse_args()
    actor = getpass.getuser()
    try:
        if args.command == "cap":
            await set_cap(args.product, args.daily, args.monthly, actor)
        elif args.command == "settle":
            done = await settle(args.lookup, args.usd, actor)
            print("Settled." if done else "No unsettled lookup over 5 minutes old has that id.")
        pool = await get_pool()
        for product in PRODUCTS:
            now = await used(pool, product)
            for part in ("day", "month"):
                print(f"{product:10} {part:5}  cap ${now[part + '_cap']:.2f}  "
                      f"spent ${now[part + '_spent']:.4f}  "
                      f"reserved ${now['reserved']:.4f}")
        for row in await pool.fetch(
                "SELECT id, product, kind, reserved_usd, created_at, treg_call_id FROM lookups "
                "WHERE charged_usd IS NULL AND created_at < now() - interval '1 hour' "
                "ORDER BY created_at"):
            print(f"unsettled  {row['id']}  {row['product']}  {row['kind']}  "
                  f"${row['reserved_usd']:.4f}  {row['created_at']:%Y-%m-%d %H:%M}  "
                  f"treg call {row['treg_call_id'] or 'unknown'}")
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(_main())
