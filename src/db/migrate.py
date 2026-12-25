"""Run SQL migrations from db/migrations/ in sorted order."""

import asyncio
import glob
import os
import sys

import asyncpg
import bcrypt
from dotenv import load_dotenv

# Placeholder stored by migration 012 until a real password is applied.
_PLACEHOLDER_PASSWORD_HASH = "REPLACE_WITH_BCRYPT_HASH"


def get_db_url() -> str:
    """Get database URL with postgres:// to postgresql:// conversion."""
    load_dotenv()  # `make migrate` must see DATABASE_URL from .env, like the app does
    database_url = os.environ.get(
        "DATABASE_URL",
        "postgresql://scraper:scraper_dev@localhost:5433/lakeb2b_scraper",
    )
    # Railway/Heroku provide postgres:// but asyncpg requires postgresql://
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    return database_url


# Mapping from old (deprecated) migration filenames to their new canonical
# names. When _migrations contains an old-name row, we copy the bookkeeping
# under the new name so the renamed file isn't re-applied on existing DBs.
# Safe to keep around indefinitely — it's a no-op when the DB has no old rows.
_RENAMED_MIGRATIONS = {
    # Originally a duplicate "016" alongside 016_add_user_id_and_admin.sql, so it
    # was renamed to 024 (see docs/archive/plan.md S1.5). That then collided with
    # 024_create_page_content.sql, which arrived on a different branch — the
    # branch merge reintroduced exactly the duplicate-numbering the 016 rename
    # existed to remove. Moved again into the free 026 slot. Both prior names map
    # forward so databases carrying either one don't re-apply it.
    #
    # The migration itself is a standalone, idempotent
    # `ALTER TABLE organizations ADD COLUMN IF NOT EXISTS proxy_url`, so its
    # position in the order carries no dependencies.
    "016_add_proxy_url_to_organizations.sql": "026_add_proxy_url_to_organizations.sql",
    "024_add_proxy_url_to_organizations.sql": "026_add_proxy_url_to_organizations.sql",
    # Was a duplicate "017" alongside 017_disable_rls.sql, which was a strict
    # subset of this file. The subset was deleted; this file now occupies the
    # canonical "017_disable_rls.sql" slot.
    "017_disable_rls_for_workers.sql": "017_disable_rls.sql",
    # Both arrived from tech-detect-new, which had its own 031/032 numbering
    # that collided with the canonical slots above. Both statements are
    # idempotent (ADD COLUMN IF NOT EXISTS / CREATE TABLE IF NOT EXISTS) and
    # independent of any other migration, so moving them to free slots 033/034
    # is safe. Databases that already ran them under the old names must not
    # re-apply them.
    "031_add_tech_stack_toggles_to_tracked_domains.sql": (
        "033_add_tech_stack_toggles_to_tracked_domains.sql"
    ),
    "032_create_tech_detect_runs.sql": "034_create_tech_detect_runs.sql",
}
# Old filenames whose effects are entirely subsumed by another migration the
# DB has already applied (or will apply). We never re-run these.
_RETIRED_MIGRATIONS = frozenset()


async def _backfill_renamed_migration_bookkeeping(pool: asyncpg.Pool) -> None:
    """Ensure renamed migrations aren't re-applied on existing databases."""
    for old_name, new_name in _RENAMED_MIGRATIONS.items():
        old_applied = await pool.fetchval(
            "SELECT 1 FROM _migrations WHERE name = $1", old_name
        )
        if not old_applied:
            continue
        new_applied = await pool.fetchval(
            "SELECT 1 FROM _migrations WHERE name = $1", new_name
        )
        if not new_applied:
            await pool.execute(
                "INSERT INTO _migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
                new_name,
            )
            print(f"Backfilled: {new_name} (from prior {old_name})")


# Any fixed number, but not the data layer's own.
_MIGRATION_LOCK = 7_301_202


# A database that starts together with the app needs a moment.
_WAIT_SECONDS = 60


class MigrationError(RuntimeError):
    """The database is not up to date, so the app must not start on it."""


async def _connect(database_url: str) -> asyncpg.Connection:
    """Connect, and wait for a database that is still starting."""
    loop = asyncio.get_running_loop()
    end = loop.time() + _WAIT_SECONDS
    while True:
        try:
            return await asyncpg.connect(database_url, timeout=10)
        except (OSError, TimeoutError, asyncpg.CannotConnectNowError) as e:
            if loop.time() >= end:
                raise MigrationError(
                    f"The database did not answer for {_WAIT_SECONDS} seconds "
                    f"({type(e).__name__}). Check DATABASE_URL and that the database runs."
                ) from e
            await asyncio.sleep(1)
        except ValueError:
            # Its text can hold a part of the password, so it is not passed on.
            raise MigrationError(
                "DATABASE_URL is not a valid address. Write special characters in the user "
                "name and password in their coded form, such as %2F for / and %23 for #."
            ) from None
        except asyncpg.PostgresError as e:
            raise MigrationError(f"The database refused the connection: {e}") from e


async def run_migrations() -> None:
    """Bring the database up to date. One at a time: the server and the worker start together."""
    database_url = get_db_url()
    waiting = await _connect(database_url)
    try:
        # A lock that ends with its transaction also works behind a connection pooler.
        async with waiting.transaction():
            await waiting.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK)
            await _migrate(database_url)
    finally:
        await waiting.close()


async def _migrate(database_url: str) -> None:
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=3, command_timeout=600)
    assert pool is not None

    await pool.execute("""
        CREATE TABLE IF NOT EXISTS _migrations (
            name TEXT PRIMARY KEY,
            applied_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    # Reconcile prior renames before scanning the directory so existing DBs
    # don't try to re-apply a renamed file under its new name.
    await _backfill_renamed_migration_bookkeeping(pool)

    migration_dir = os.path.join(os.path.dirname(__file__), "migrations")
    for path in sorted(glob.glob(f"{migration_dir}/*.sql")):
        name = os.path.basename(path)
        if name in _RETIRED_MIGRATIONS:
            print(f"Skipped (retired): {name}")
            continue
        exists = await pool.fetchval("SELECT 1 FROM _migrations WHERE name = $1", name)
        if not exists:
            with open(path) as f:
                sql = f.read()
            try:
                await pool.execute(sql)
            except (asyncpg.PostgresError, TimeoutError) as e:
                raise MigrationError(
                    f"The database change {name} failed: {str(e) or type(e).__name__}. The "
                    "changes before it are in place. Fix the cause and start again."
                ) from e
            await pool.execute("INSERT INTO _migrations (name) VALUES ($1)", name)
            print(f"Applied: {name}")
        else:
            print(f"Skipped (already applied): {name}")

    # Apply ADMIN_PASSWORD when it is set. Never fall back to a built-in password.
    load_dotenv()
    await _ensure_admin_password(pool)

    await pool.close()
    print("Migrations complete.")


def configured_admin_password() -> str:
    """Return ADMIN_PASSWORD, or an empty string when it is missing or blank."""
    return os.environ.get("ADMIN_PASSWORD", "").strip()


def is_unusable_password_hash(password_hash: str | None) -> bool:
    """True when the stored value cannot authenticate a login."""
    if not password_hash or password_hash == _PLACEHOLDER_PASSWORD_HASH:
        return True
    return not (
        password_hash.startswith("$2a$")
        or password_hash.startswith("$2b$")
        or password_hash.startswith("$2y$")
    )


def password_needs_update(password: str, password_hash: str | None) -> bool:
    """True when the stored hash is missing or does not match `password`."""
    if password_hash is None or is_unusable_password_hash(password_hash):
        return True
    try:
        return not bcrypt.checkpw(password.encode(), password_hash.encode())
    except (ValueError, TypeError):
        return True


async def _ensure_admin_password(pool: asyncpg.Pool) -> None:
    """Apply ADMIN_PASSWORD to the seeded admin user.

    The password is read from the environment only. When it is unset and the
    account still has no usable hash, the account is left unable to log in.
    When it is unset and a real hash is already stored, that hash is kept.
    When it is set, the stored hash is updated to match on every run.
    """
    # Under Clerk there is no local password auth and admin status is granted
    # only via Clerk publicMetadata, so rehashing ADMIN_PASSWORD or forcing
    # is_admin here would resurrect the legacy backdoor on every boot.
    if os.environ.get("AUTH_PROVIDER", "legacy").lower() == "clerk":
        print("AUTH_PROVIDER=clerk, skipping admin password seed.")
        return

    admin_email = os.environ.get("ADMIN_EMAIL", "admin@lakeb2b.internal").strip()
    if not admin_email:
        admin_email = "admin@lakeb2b.internal"
    admin_password = configured_admin_password()

    row = await pool.fetchrow(
        "SELECT id, password_hash, is_admin FROM users WHERE email = $1", admin_email
    )
    if not row:
        print(f"Admin user '{admin_email}' not found in DB — skipping password setup.")
        return

    current_hash = row["password_hash"]

    if not admin_password:
        if is_unusable_password_hash(current_hash):
            print(
                f"ADMIN_PASSWORD is not set. Admin user '{admin_email}' was not "
                "activated and cannot log in. Set ADMIN_PASSWORD and rerun migrations.",
                file=sys.stderr,
            )
        else:
            print(
                f"ADMIN_PASSWORD is not set. Leaving the existing password for "
                f"'{admin_email}' unchanged."
            )
    elif password_needs_update(admin_password, current_hash):
        new_hash = bcrypt.hashpw(admin_password.encode(), bcrypt.gensalt(12)).decode()
        await pool.execute(
            "UPDATE users SET password_hash = $1 WHERE email = $2",
            new_hash,
            admin_email,
        )
        print(f"Admin password updated for {admin_email}.")

    # Ensure admin flag is set
    if not row["is_admin"]:
        await pool.execute("UPDATE users SET is_admin = TRUE WHERE email = $1", admin_email)
        print(f"Admin flag set for {admin_email}.")


def main() -> int:
    try:
        asyncio.run(run_migrations())
    except MigrationError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
