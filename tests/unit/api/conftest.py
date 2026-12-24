"""The app's own database, for tests that run the real routes and queries."""

import asyncio
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from src.config.settings import get_settings
from src.db import pool as db_pool
from src.db.migrate import run_migrations


@pytest.fixture(scope="module")
def database(postgres):
    """A database with the app's own migrations, shared by the tests of one file."""
    name = f"ls_{uuid4().hex}"
    url = urlsplit(postgres)._replace(path=f"/{name}").geturl()

    async def on_server(command: str) -> None:
        server = await asyncpg.connect(postgres)
        await server.execute(command)
        await server.close()

    async def first_start() -> None:
        # The server and the worker start together, and both set up the empty database.
        await asyncio.gather(run_migrations(), run_migrations())

    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", url)
        env.delenv("ADMIN_PASSWORD", raising=False)
        asyncio.run(on_server(f"CREATE DATABASE {name}"))
        asyncio.run(first_start())
        yield url
    asyncio.run(on_server(f"DROP DATABASE {name} WITH (FORCE)"))


@pytest.fixture
async def pool(database, monkeypatch):
    monkeypatch.setattr(get_settings(), "database_url", database)
    monkeypatch.setattr(db_pool, "_pool", None)
    yield await db_pool.get_pool()
    await db_pool.close_pool()
