"""Signing in on the real app and a real database: who may, how often, and for how long."""

import asyncio
import hashlib
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from starlette.requests import Request

from src.config.settings import Settings, get_settings
from src.services import sign_in as sign_in_module
from src.services.auth import create_access_token, hash_password

PASSWORD = "right-password"
HASH = hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def no_request_limit(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


@pytest.fixture
async def user(pool):
    """A user of their own organisation: id, org_id and email."""
    await pool.execute("DELETE FROM sign_in_attempts")
    mark = uuid4().hex
    return await pool.fetchrow(
        "WITH o AS (INSERT INTO organizations (name, slug) VALUES ($1, $1) RETURNING id) "
        "INSERT INTO users (org_id, email, password_hash) "
        "SELECT id, $1 || '@example.com', $2 FROM o RETURNING id, org_id, email", mark, HASH)


def _browser(address: str = "203.0.113.7", **kwargs) -> httpx.AsyncClient:
    from src.server import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 1234)),
        base_url="http://localhost:3000", **kwargs)


async def _login(client, email: str, password: str = PASSWORD) -> httpx.Response:
    return await client.post("/login", data={"email": email, "password": password})


# --- a change to a user counts at once


@pytest.mark.parametrize("way", ["token", "cookie", "session", "key"])
async def test_a_disabled_user_is_out_at_once(pool, user, way):
    async with _browser() as client:
        if way == "token":
            client.headers["Authorization"] = (
                f"Bearer {create_access_token(user['id'], user['org_id'], 'member')}")
        elif way == "key":
            client.headers["X-API-Key"] = "ls_" + user["email"]
            await pool.execute(
                "INSERT INTO api_keys (org_id, user_id, name, key_hash) VALUES ($1, $2, 't', $3)",
                user["org_id"], user["id"],
                hashlib.sha256(client.headers["X-API-Key"].encode()).hexdigest())
        else:
            assert (await _login(client, user["email"])).status_code == 302
            client.cookies.delete("ls_session" if way == "cookie" else "access_token")
        assert (await client.get("/api/auth/me")).status_code == 200

        await pool.execute("UPDATE users SET is_active = FALSE WHERE id = $1", user["id"])

        assert (await client.get("/api/auth/me")).status_code == 401
        page = await client.get("/jobs")
        assert (page.status_code, page.headers["location"]) == (302, "/login")


async def test_an_admin_right_that_was_taken_away_is_gone_at_once(pool, user):
    await pool.execute("UPDATE users SET is_admin = TRUE WHERE id = $1", user["id"])
    async with _browser() as client:
        await _login(client, user["email"])
        assert (await client.get("/users")).status_code == 200

        await pool.execute("UPDATE users SET is_admin = FALSE WHERE id = $1", user["id"])

        assert (await client.get("/users")).status_code != 200


async def test_logging_out_ends_both_cookies(user):
    async with _browser() as client:
        await _login(client, user["email"])
        await client.post("/api/auth/logout")
        assert (await client.get("/api/auth/me")).status_code == 401


# --- guessing


async def test_guessing_stops_for_that_address_and_not_for_the_owner(user):
    async with _browser("203.0.113.8") as guesser, _browser("203.0.113.9") as owner:
        answers = [(await _login(guesser, user["email"], "wrong")).status_code for _ in range(7)]
        assert answers == [401] * 5 + [429] * 2
        right = await _login(guesser, user["email"])
        assert right.status_code == 429
        assert "Too many wrong passwords" in right.text
        api = await guesser.post(
            "/api/auth/login", json={"email": user["email"].upper(), "password": PASSWORD})
        assert (api.status_code, api.headers["retry-after"]) == (429, "900")

        assert (await _login(owner, user["email"])).status_code == 302


async def test_headers_do_not_give_new_guesses(user):
    async with _browser("203.0.113.10") as client:
        answers = [(await client.post(
            "/api/auth/login", json={"email": user["email"], "password": "wrong-password"},
            headers={"X-Forwarded-For": f"198.51.100.{n}", "X-API-Key": f"ls_{n}"},
        )).status_code for n in range(6)]
    assert answers == [401] * 5 + [429]


@pytest.mark.parametrize("email", ["a\0b@example.com", "\0"])
async def test_an_email_with_a_null_byte_is_a_wrong_login(pool, email):
    async with _browser("203.0.113.14") as client:
        assert (await _login(client, email)).status_code == 401
        answer = await client.post(
            "/api/auth/login", json={"email": email, "password": PASSWORD})
        assert answer.status_code == 422


def test_every_start_command_leaves_the_proxy_header_to_the_app():
    root = Path(__file__).parents[3]
    commands = [
        (name, line) for name in
        ("Procfile", "Makefile", "start.sh", "entrypoint.sh", "docker-compose.yml",
         "DEPLOYMENT.md", "docs/DEPLOYMENT_GUIDE.md")
        for line in (root / name).read_text().splitlines() if "uvicorn src.server:app" in line]
    assert {name for name, _ in commands} >= {"Procfile", "start.sh", "entrypoint.sh"}
    assert [c for c in commands if "--no-proxy-headers" not in c[1]] == []


async def test_guesses_sent_together_are_all_counted(user):
    async with _browser("203.0.113.11") as client:
        answers = await asyncio.gather(
            *(_login(client, user["email"], "wrong") for _ in range(12)))
    assert sorted(a.status_code for a in answers) == [401] * 5 + [429] * 7


async def test_an_account_and_an_address_have_a_limit_of_their_own(monkeypatch, user):
    monkeypatch.setattr(sign_in_module, "PER_ACCOUNT", 6)
    monkeypatch.setattr(sign_in_module, "PER_ADDRESS", 4)
    for n in range(6):
        async with _browser(f"203.0.113.{20 + n}") as client:
            assert (await _login(client, user["email"], "wrong")).status_code == 401
    async with _browser("203.0.113.40") as client:
        assert (await _login(client, user["email"])).status_code == 429
        for n in range(4):
            assert (await _login(client, f"nobody-{n}@example.com", "wrong")).status_code == 401
        assert (await _login(client, "nobody-5@example.com", "wrong")).status_code == 429


async def test_the_right_password_starts_the_count_again(pool, user):
    async with _browser("203.0.113.12") as client:
        for _ in range(2):
            for _ in range(4):
                assert (await _login(client, user["email"], "wrong")).status_code == 401
            assert (await _login(client, user["email"])).status_code == 302
            client.cookies.clear()
        for _ in range(5):
            await _login(client, user["email"], "wrong")
        await pool.execute("UPDATE sign_in_attempts SET at = at - INTERVAL '16 minutes'")
        assert (await _login(client, user["email"])).status_code == 302


async def test_an_account_without_a_usable_password_cannot_sign_in(pool, user):
    await pool.execute("UPDATE users SET password_hash = 'not-a-hash' WHERE id = $1", user["id"])
    async with _browser() as client:
        assert (await _login(client, user["email"])).status_code == 401


# --- request limit


class _Counter:
    def __init__(self):
        self.counts = {}

    async def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, *_args):
        pass


async def test_an_unknown_key_does_not_give_a_new_request_limit(pool, monkeypatch):
    counter = _Counter()

    async def redis():
        return counter

    monkeypatch.setattr("src.api.middleware.rate_limit._get_redis", redis)
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(get_settings(), "rate_limit_per_minute", 2)
    async with _browser() as client:
        answers = [(await client.get("/api/templates", headers={
            "X-API-Key": f"ls_{n}", "X-Forwarded-For": f"198.51.100.{n}"})).status_code
            for n in range(5)]
    assert 429 in answers
    assert all("address:203.0.113.7" in key for key in counter.counts)


@pytest.mark.parametrize("hops,header,expected", [
    (0, "198.51.100.1", "203.0.113.7"),
    (1, "198.51.100.1, 192.0.2.5", "192.0.2.5"),
    (2, "198.51.100.1, 192.0.2.5, 10.0.0.1", "192.0.2.5"),
    (2, "192.0.2.5", "203.0.113.7"),
    (1, "", "203.0.113.7"),
])
def test_only_our_own_proxies_are_believed(monkeypatch, hops, header, expected):
    from src.api.client_address import client_address

    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", hops)
    request = Request({"type": "http", "client": ("203.0.113.7", 1),
                       "headers": [(b"x-forwarded-for", header.encode())]})
    assert client_address(request) == expected


def test_an_unread_proxy_header_is_logged_once(monkeypatch):
    from structlog.testing import capture_logs

    from src.api import client_address as module

    module._warn_of_an_unread_header.cache_clear()

    def ask(hops, headers):
        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", hops)
        module.client_address(Request(
            {"type": "http", "client": ("203.0.113.7", 1), "headers": headers}))

    header = [(b"x-forwarded-for", b"192.0.2.5")]
    with capture_logs() as logs:
        ask(0, [])
        ask(1, header)
        assert logs == []
        ask(0, header)
        ask(0, header)
    assert [entry["event"] for entry in logs] == ["forwarded_address_ignored"]


# --- cookies, other sites, sign-up


@pytest.mark.parametrize("secure", [False, True])
async def test_the_sign_in_cookie_is_closed_to_scripts(monkeypatch, user, secure):
    monkeypatch.setattr(
        get_settings(), "base_url", "https://app.example" if secure else "http://localhost")
    async with _browser() as client:
        cookies = (await _login(client, user["email"])).headers.get_list("set-cookie")
    token = next(c for c in cookies if c.startswith("access_token=")).lower()
    assert "httponly" in token and "samesite=lax" in token
    assert ("secure" in token) == secure


def test_cookies_need_https_wherever_the_app_is_on_https(monkeypatch):
    assert Settings(base_url="https://app.example").secure_cookies
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    assert not Settings(base_url="").secure_cookies


@pytest.mark.parametrize("origin,allowed", [
    ("https://other.up.railway.app", False), ("http://localhost:9999", False),
    ("chrome-extension://" + "a" * 32, True), ("https://evil.example", False),
])
async def test_other_sites_never_get_to_use_cookies(origin, allowed):
    async with _browser() as client:
        answer = await client.get("/ping", headers={"Origin": origin})
    assert ("access-control-allow-origin" in answer.headers) == allowed
    assert "access-control-allow-credentials" not in answer.headers


async def test_there_is_no_sign_up(pool):
    before = await pool.fetchval("SELECT count(*) FROM organizations")
    async with _browser() as client:
        await client.post("/signup", data={
            "email": "new@example.com", "password": PASSWORD, "full_name": "N", "org_name": "N"})
        assert (await client.post("/api/auth/signup")).status_code == 403
    assert await pool.fetchval("SELECT count(*) FROM organizations") == before
