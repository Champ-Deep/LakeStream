"""A real Postgres for the data layer tests.

Set ``DATA_LAYER_TEST_DATABASE_URL`` to use a server you have (each run makes and
drops its own schema in it). Without it, a throwaway server is started when
Postgres is installed, as it is on GitHub's Ubuntu runners. Otherwise these
tests are skipped.
"""

from __future__ import annotations

import asyncio
import glob
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest

from src.adapter.app import app
from src.config.settings import get_settings
from src.datalayer import api, db, keys


def _run(*command: str) -> None:
    # Postgres refuses to run as root.
    prefix = ["runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else []
    subprocess.run([*prefix, *command], check=True, stdout=subprocess.DEVNULL, timeout=60)


@pytest.fixture(scope="session")
def postgres():
    if url := os.environ.get("DATA_LAYER_TEST_DATABASE_URL"):
        yield url
        return
    found = shutil.which("initdb") or next(
        iter(sorted(glob.glob("/usr/lib/postgresql/*/bin/initdb"), reverse=True)), None)
    if not found:
        pytest.skip("Postgres is not installed")
    tools = Path(found).parent
    home = Path(tempfile.mkdtemp(prefix="dl-pg-", dir="/tmp"))
    home.chmod(0o777)
    data = str(home / "data")
    _run(str(tools / "initdb"), "-D", data, "-U", "test", "-A", "trust",
         "-E", "UTF8", "--locale=C", "--no-sync")
    _run(str(tools / "pg_ctl"), "-D", data, "-w", "-l", str(home / "log"),
         "-o", f"-c listen_addresses= -c unix_socket_directories={home} -c fsync=off", "start")
    try:
        yield f"postgresql://test@/postgres?host={home}"
    finally:
        _run(str(tools / "pg_ctl"), "-D", data, "-m", "immediate", "stop")
        shutil.rmtree(home, ignore_errors=True)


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
