"""Signing in with a password, for the web page and the API.

Wrong passwords are counted in Postgres, which signing in needs anyway, so the
limit cannot be switched off by an outage of something else. Within 15 minutes:

- 5 wrong passwords for an account from one address stop that address there;
- 50 for an account from anywhere stop it for everybody;
- 30 from one address, for any accounts, stop that address.
"""

import asyncio
import hashlib

from asyncpg import Pool

from src.db.queries.users import get_user_by_email
from src.models.auth import User
from src.services.auth import hash_password, verify_password

WINDOW_MINUTES = 15
PER_ACCOUNT_AND_ADDRESS = 5
PER_ACCOUNT = 50
PER_ADDRESS = 30

# Checked when there is no such account, so that the answer takes as long.
_NOBODY = hash_password("no account has this password")


class TooManyAttemptsError(Exception):
    """Too many wrong passwords; the password was not looked at."""

    message = f"Too many wrong passwords. Try again in {WINDOW_MINUTES} minutes."


async def sign_in(pool: Pool, email: str, password: str, address: str) -> User | None:
    """The user with this password, disabled ones included, or None.

    The attempt is counted before the password is checked and taken back when it
    was right, so that guesses sent at the same time are all counted.
    """
    email = email.strip()
    if "\0" in email:  # Postgres has no such text, so no account has it
        return None
    account = hashlib.sha256(email.lower().encode()).hexdigest()
    attempt = await _count(pool, account, address)
    user = await get_user_by_email(pool, email)
    right = await asyncio.to_thread(
        verify_password, password, user.password_hash if user else _NOBODY)
    if not user or not right:
        return None
    if user.is_active:
        await pool.execute(
            "DELETE FROM sign_in_attempts WHERE account = $1 AND address = $2", account, address)
    else:
        await pool.execute("DELETE FROM sign_in_attempts WHERE id = $1", attempt)
    return user


async def _count(pool: Pool, account: str, address: str) -> int:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", account)
        here, everywhere, by_address = await conn.fetchrow(
            """SELECT count(*) FILTER (WHERE account = $1 AND address = $2),
                      count(*) FILTER (WHERE account = $1),
                      count(*) FILTER (WHERE address = $2)
               FROM sign_in_attempts
               WHERE (account = $1 OR address = $2) AND at > NOW() - make_interval(mins => $3)""",
            account, address, WINDOW_MINUTES,
        )
        if (here >= PER_ACCOUNT_AND_ADDRESS or everywhere >= PER_ACCOUNT
                or by_address >= PER_ADDRESS):
            raise TooManyAttemptsError
        await conn.execute("DELETE FROM sign_in_attempts WHERE at < NOW() - INTERVAL '1 day'")
        return await conn.fetchval(
            "INSERT INTO sign_in_attempts (account, address) VALUES ($1, $2) RETURNING id",
            account, address)
