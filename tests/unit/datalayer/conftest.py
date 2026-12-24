"""The data layer on a schema of its own, for each test."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import asyncpg
import httpx
import pytest

from src.adapter.app import app
from src.config.settings import get_settings
from src.datalayer import api, db, keys


@pytest.fixture
async def pool(postgres, monkeypatch):
    schema = f"dl_{uuid4().hex}"
    admin = await asyncpg.connect(postgres)
    await admin.execute(f"CREATE SCHEMA {schema}")
    url = f"{postgres}{'&' if '?' in postgres else '?'}search_path={schema}"
    monkeypatch.setattr(get_settings(), "data_layer_database_url", url)
    monkeypatch.setattr(get_settings(), "data_layer_treg_key", "")  # never the real Treg
    monkeypatch.setattr(db, "_lock", asyncio.Lock())
    api._calls.clear()
    await db.migrate()
    yield await db.get_pool()
    await db.close_pool()
    await admin.execute(f"DROP SCHEMA {schema} CASCADE")
    await admin.close()


@pytest.fixture
async def key(pool):
    return (await keys.create_key("champsets", list(keys.SCOPES)))[0]


@pytest.fixture
async def client(key):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://dl.test",
                                 headers={"Authorization": f"Bearer {key}"}) as c:
        yield c
