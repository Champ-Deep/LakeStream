"""A database that is not up to date stops the start, with a reason that a person can read."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from src import server
from src.db import migrate

ROOT = Path(__file__).parents[3]


@pytest.fixture
async def empty(postgres, monkeypatch, tmp_path):
    """An empty database, and migrations of which the second one is wrong."""
    name = f"ls_{uuid4().hex}"
    conn = await asyncpg.connect(postgres)
    await conn.execute(f"CREATE DATABASE {name}")
    url = urlsplit(postgres)._replace(path=f"/{name}").geturl()
    monkeypatch.setenv("DATABASE_URL", url)
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations/001_good.sql").write_text("CREATE TABLE good (id INT)")
    (tmp_path / "migrations/002_bad.sql").write_text("ALTER TABLE missing ADD COLUMN x INT")
    monkeypatch.setattr(migrate, "__file__", str(tmp_path / "migrate.py"))
    yield url
    await conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await conn.close()


async def test_a_failed_change_stops_the_server(empty):
    with pytest.raises(migrate.MigrationError, match='002_bad.sql failed: relation "missing"'):
        async with server.lifespan(server.app):
            pytest.fail("the server started on an old database")
    conn = await asyncpg.connect(empty)
    assert [r["name"] for r in await conn.fetch("SELECT name FROM _migrations")] == ["001_good.sql"]
    await conn.close()


async def test_a_database_that_never_answers_is_named(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://lake:not-shown@127.0.0.1:1/lake")
    monkeypatch.setattr(migrate, "_WAIT_SECONDS", 0)
    with pytest.raises(migrate.MigrationError, match="did not answer") as e:
        await migrate.run_migrations()
    assert "not-shown" not in str(e.value)


@pytest.mark.parametrize("password", ["not/shown", "not#shown", "not?shown", "not[shown"])
def test_a_wrong_address_shows_no_password(password):
    """The whole output counts: Python also prints the errors behind an error."""
    env = {**os.environ, "PYTHONPATH": str(ROOT),
           "DATABASE_URL": f"postgresql://lake:{password}@127.0.0.1:1/lake"}
    got = subprocess.run([sys.executable, "-c", (
        "import asyncio; from src.db import migrate; migrate._WAIT_SECONDS = 0; "
        "asyncio.run(migrate.run_migrations())")], env=env, capture_output=True, text=True)
    assert got.returncode == 1 and "DATABASE_URL" in got.stderr
    assert "not" not in got.stderr.replace("is not a valid", "").replace("did not answer", "")


async def test_a_database_that_starts_late_is_waited_for(monkeypatch):
    tries = []

    async def connect(*_, **__):
        tries.append(1)
        if len(tries) < 3:
            raise ConnectionRefusedError
        return "connected"

    async def no_wait(_):
        return None

    monkeypatch.setattr(migrate.asyncpg, "connect", connect)
    monkeypatch.setattr(migrate.asyncio, "sleep", no_wait)
    assert await migrate._connect("postgresql://x") == "connected"


@pytest.mark.parametrize("script", ["entrypoint.sh", "start.sh"])
@pytest.mark.parametrize("fails", [True, False])
def test_the_start_scripts_stop_too(tmp_path, script, fails):
    for name, code in (("python", int(fails)), ("uvicorn", 0)):
        (tmp_path / name).write_text(f"#!/bin/sh\necho ran {name}\nexit {code}\n")
        (tmp_path / name).chmod(0o755)
    path = f"{tmp_path}:{os.path.dirname(shutil.which('timeout'))}:/bin"
    got = subprocess.run(["sh", str(ROOT / script)], capture_output=True, text=True,
                         env={"PATH": path})
    assert (got.returncode != 0) is fails and ("ran uvicorn" in got.stdout) is not fails
    assert ("does not start" in got.stderr) is fails


def test_the_command_says_why(monkeypatch, capsys):
    async def fail():
        raise migrate.MigrationError("The database change 002.sql failed: no")

    monkeypatch.setattr(migrate, "run_migrations", fail)
    assert migrate.main() == 1
    assert capsys.readouterr().err == "ERROR: The database change 002.sql failed: no\n"
