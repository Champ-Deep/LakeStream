"""The /api/v1 routes, against a real Postgres. Pages and searches are faked."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import jsonschema
import pytest
import yaml

from src.config.settings import get_settings
from src.datalayer import db, keys, service, webhooks
from src.datalayer.api import Scope, v1
from src.models.scraping import ScrapingTier
from src.scraping.fetcher import stealth_fallback

SPEC = yaml.safe_load((Path(__file__).parents[3] / "openapi.yaml").read_text())
METHODS = ("get", "post", "put", "patch", "delete")


def fits(schema: str, body: dict) -> None:
    jsonschema.Draft202012Validator(
        {"$ref": f"#/components/schemas/{schema}", "components": SPEC["components"]}
    ).validate(body)


def refused(resp: httpx.Response, status: int, code: str, field: str | None = None) -> None:
    body = resp.json()
    assert (resp.status_code, body["code"], body["field"]) == (status, code, field), body
    assert body["request_id"] == resp.headers["x-request-id"]
    fits("Error", body)


@pytest.fixture
def site(monkeypatch):
    """Stands in for the scraper. Set ``answer`` and read ``calls``."""

    class Site:
        calls: list[str] = []
        known: list[dict] = []  # what was already known about the site, for each call
        answer: dict = {}

        async def scrape(self, url, proxy_available=None, keep_html=False, **known):
            assert proxy_available is False  # the paid proxy stays out
            Site.calls.append(url)
            Site.known.append(known)
            await asyncio.sleep(0.05)
            return {"markdown": f"# Acme\n\ntext {len(Site.calls)}",
                    "metadata": {"title": "About Acme"}, "status_code": 200, "blocked": False,
                    "tier_used": ScrapingTier.LIGHTPANDA.value, "engine": None} | Site.answer

    async def allow(url):
        pass

    monkeypatch.setattr("src.services.scraper.ScraperService", Site)
    monkeypatch.setattr(service, "ensure_safe_url", allow)
    monkeypatch.setattr(service, "_slots", None)
    return Site


HARD = {"tier_used": ScrapingTier.PLAYWRIGHT.value, "engine": "scrapling"}


async def test_a_hard_site_is_remembered_and_forgotten(client, site, pool):
    async def read(path, **answer):
        site.answer = answer
        got = (await client.post("/api/v1/pages/fetch",
                              json={"url": f"https://hard.example/{path}"})).json()
        fits("Page", got)
        return got["source"], site.known[-1]

    straight = {"start": ScrapingTier.PLAYWRIGHT, "engine": "scrapling"}
    assert await read("1", **HARD) == ("hard", {})
    assert await read("2", **HARD) == ("hard", {})  # one page could be an accident
    assert await read("3", **HARD) == ("hard", straight)
    # Another site knows nothing of it.
    await client.post("/api/v1/pages/fetch",  json={"url": "https://easy.example/"})
    assert site.known[-1] == {}
    # After a week the cheap ways get another chance.
    await pool.execute("UPDATE site_routes SET learned_at = now() - interval '8 days'")
    assert await read("4", **HARD) == ("hard", {})
    assert await read("5", **HARD) == ("hard", straight)
    # The way that worked is refused: start over.
    assert (await read("6", **HARD, blocked=True, status_code=403))[1] == straight
    assert await read("7", **HARD) == ("hard", {})
    # A plain request is enough again.
    await read("8", **HARD)
    assert await read("9") == ("direct", straight)
    assert await read("10") == ("direct", {})


async def test_a_closed_site_is_not_asked_for_minutes_each_time(client, site, pool):
    async def read(path, **answer):
        site.answer = answer
        await client.post("/api/v1/pages/fetch", json={"url": f"https://shut.example/{path}"})
        return site.known[-1]

    no = {"tier_used": ScrapingTier.PLAYWRIGHT.value, "blocked": True, "status_code": 403}
    assert [await read(n, **no) for n in range(4)] == [
        {}, {}, {"engine": "none"}, {"engine": "none"}]
    await pool.execute("UPDATE site_routes SET learned_at = now() - interval '7 hours'")
    assert [await read(n, **no) for n in (4, 5)] == [{}, {"engine": "none"}]
    # It opened up for a plain request.
    assert [await read(n) for n in (6, 7)] == [{"engine": "none"}, {}]


async def test_a_page_that_timed_out_in_our_own_queue_says_nothing_about_its_site(
        client, site, pool, monkeypatch):
    waited = 0.0

    async def scrape(self, url, **known):
        stealth_fallback._queue.get().seconds = waited
        await asyncio.sleep(5)

    monkeypatch.setattr(site, "scrape", scrape)
    monkeypatch.setattr(service, "FETCH_SECONDS", 0.05)
    for waited in (60.0, 0.0):
        for n in range(2):
            got = await client.post("/api/v1/pages/fetch",
                                    json={"url": f"https://busy.example/{waited}/{n}"})
            assert got.json()["problem"] == "timeout"
        closed = await pool.fetchval("SELECT count(*) FROM site_routes WHERE how = 'closed'")
        assert closed == (waited == 0)


async def test_a_page_in_a_browser_starts_there_next_time(client, site):
    site.answer = {"tier_used": ScrapingTier.PLAYWRIGHT.value}
    for n in range(3):
        await client.post("/api/v1/pages/fetch",
                       json={"url": f"https://app.example/{n}"})
    assert site.known == [{}, {}, {"start": ScrapingTier.PLAYWRIGHT, "engine": None}]


@pytest.fixture
def engine(monkeypatch):
    """Stands in for the search server, in SearXNG's own shape."""

    def handle(request):
        handle.calls.append(dict(request.url.params))
        return httpx.Response(handle.status, json={"query": "q", "results": handle.results})

    handle.calls, handle.status = [], 200
    handle.results = [{"url": f"https://a{i}.example/", "title": f"A{i}", "content": "text",
                       "publishedDate": None} for i in range(3)]
    real = httpx.AsyncClient
    monkeypatch.setattr("src.services.lakecurrent.httpx.AsyncClient",
                        lambda **k: real(transport=httpx.MockTransport(handle), **k))
    return handle


# --- the file and the code agree ------------------------------------------------


def _routes():
    for route in v1.routes:
        scopes = [d.call.name for d in route.dependant.dependencies if isinstance(d.call, Scope)]
        for method in route.methods - {"HEAD"}:
            yield f"{method} /api/v1{route.path}", (route.operation_id, *scopes)


def test_openapi_file_and_routes_match():
    ops = {f"{m.upper()} {path}": op
           for path, item in SPEC["paths"].items() for m, op in item.items() if m in METHODS}
    in_file = {name: (op["operationId"], *([op["x-scope"]] if "x-scope" in op else []))
               for name, op in ops.items()}
    assert [n for n, op in ops.items() if "x-scope" not in op] == [f"POST {webhooks.HARBINGER}"]
    assert dict(_routes()) == in_file and in_file


def test_every_example_fits_its_schema():
    for item in SPEC["paths"].values():
        for op in item.values():
            if "requestBody" in op:
                asks = op["requestBody"]["content"]["application/json"]
                jsonschema.validate(
                    asks["example"], asks["schema"] | {"components": SPEC["components"]})
            for answer in op["responses"].values():
                if "content" in answer:
                    good = answer["content"]["application/json"]
                    fits(good["schema"]["$ref"].rsplit("/", 1)[1], good["example"])


# --- keys -----------------------------------------------------------------------


async def test_a_key_is_stored_only_as_a_hash(pool, key):
    row = await pool.fetchrow("SELECT * FROM api_keys")
    assert key.startswith("dl_live_") and len(key) >= len("dl_live_") + 43
    assert key not in str(dict(row)) and row["key_prefix"] == key[:12]
    audit = await pool.fetchrow("SELECT * FROM audit")
    assert (audit["action"], audit["outcome"]) == ("api_key.create", "ok")
    assert key[12:] not in str(dict(audit))


async def test_bad_expired_and_revoked_keys_are_refused(pool, client, site):
    ask = {"json": {"url": "https://acme.example/"}}
    for given in ("", "Bearer", "Bearer nope", "Bearer dl_live_nope", "Basic dl_live_nope"):
        refused(await client.post("/api/v1/pages/fetch", headers={"Authorization": given}, **ask),
                401, "unauthorized")
    assert (await client.post("/api/v1/pages/fetch", **ask)).status_code == 200
    old, _ = await keys.create_key("champsets", ["pages:read"], days=0)
    refused(await client.post("/api/v1/pages/fetch",
                              headers={"Authorization": f"Bearer {old}"}, **ask),
            401, "unauthorized")
    live = await pool.fetchval("SELECT id FROM api_keys WHERE expires_at IS NULL")
    assert await keys.revoke_key(live) and not await keys.revoke_key(live)
    refused(await client.post("/api/v1/pages/fetch", **ask), 401, "unauthorized")


async def test_a_key_needs_the_scope(pool, client, site):
    other, _ = await keys.create_key("harbinger", ["search:read"])
    resp = await client.post("/api/v1/pages/fetch", json={"url": "https://acme.example/"},
                             headers={"Authorization": f"Bearer {other}"})
    refused(resp, 403, "missing_scope")
    assert "pages:read" in resp.json()["error"] and site.calls == []
    row = await pool.fetchrow("SELECT * FROM audit WHERE outcome = 'refused'")
    assert (row["owner_id"], row["action"], row["reason"], row["request_id"]) == (
        "harbinger", "fetchPage", "missing_scope", resp.headers["x-request-id"])


async def test_unknown_products_and_scopes_make_no_key(pool):
    with pytest.raises(ValueError, match="product"):
        await keys.create_key("someone", [])
    with pytest.raises(ValueError, match="scope"):
        await keys.create_key("harbinger", ["everything:write"])
    assert await pool.fetchval("SELECT count(*) FROM api_keys") == 0


# --- pages ----------------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://[::1/", "http://[::1/x"])
async def test_a_broken_address_is_a_bad_request(client, site, url):
    refused(await client.post("/api/v1/pages/fetch", json={"url": url}),
            400, "invalid_request", "url")


async def test_a_page_is_fetched_once_for_every_product(client, site):
    site.calls = []
    first = (await client.post("/api/v1/pages/fetch",
                               json={"url": "HTTPS://Acme.example/About#team"})).json()
    fits("Page", first)
    assert first["url"] == "https://acme.example/About" and first["title"] == "About Acme"
    assert (first["source"], first["from_cache"], first["cost_usd"]) == ("direct", False, 0)
    other, _ = await keys.create_key("harbinger", ["pages:read"])
    second = (await client.post(
        "/api/v1/pages/fetch", json={"url": "https://acme.example/About", "max_chars": 6},
        headers={"Authorization": f"Bearer {other}"})).json()
    assert second["from_cache"] and second["text"] == "# Acme" and second["truncated"]
    assert second["fetched_at"] == first["fetched_at"] and len(site.calls) == 1
    third = (await client.post("/api/v1/pages/fetch", json={
        "url": "https://acme.example/About", "fresh": True})).json()
    assert not third["from_cache"] and "text 2" in third["text"]


async def test_requests_at_the_same_time_share_one_fetch(client, site):
    site.calls = []
    got = await asyncio.gather(*(client.post(
        "/api/v1/pages/fetch", json={"url": "https://acme.example/"}) for _ in range(5)))
    assert {r.status_code for r in got} == {200} and len(site.calls) == 1


async def test_a_text_from_an_older_reader_is_not_given_out(client, site, monkeypatch):
    ask = {"url": "https://acme.example/"}
    await client.post("/api/v1/pages/fetch", json=ask)
    assert (await client.post("/api/v1/pages/fetch", json=ask)).json()["from_cache"]
    monkeypatch.setattr(service, "READER_VERSION", service.READER_VERSION + 1)
    assert not (await client.post("/api/v1/pages/fetch", json=ask)).json()["from_cache"]


async def test_an_old_page_is_read_again_and_removed(pool, client, site):
    site.calls = []
    for url in ("https://a.example/", "https://b.example/"):
        await client.post("/api/v1/pages/fetch", json={"url": url})
    await pool.execute("UPDATE cache SET expires_at = now() - interval '1 second'")
    resp = await client.post("/api/v1/pages/fetch", json={"url": "https://a.example/"})
    assert resp.json()["from_cache"] is False and len(site.calls) == 3
    assert await pool.fetchval("SELECT count(*) FROM cache") == 1


@pytest.mark.parametrize(("answer", "problem"), [
    ({"status_code": 404}, "not_found"),
    ({"status_code": 403, "blocked": True}, "blocked"),
    ({"status_code": 200, "blocked": True}, "blocked"),
    ({"status_code": 500}, "http_error"),
    ({"status_code": 0, "blocked": True}, "unreachable"),
    ({"markdown": " \x00 "}, "no_text"),
])
async def test_a_page_that_cannot_be_read_says_why_and_is_not_kept(
        pool, client, site, answer, problem, monkeypatch):
    monkeypatch.setattr(site, "answer", answer)
    resp = await client.post("/api/v1/pages/fetch", json={"url": "https://acme.example/"})
    body = resp.json()
    fits("Page", body)
    assert resp.status_code == 200 and body["problem"] == problem and body["text"] is None
    assert await pool.fetchval("SELECT count(*) FROM cache") == 0


async def test_any_text_can_be_kept(client, site, monkeypatch):
    monkeypatch.setattr(site, "answer", {"markdown": "ಕರ್ನಾಟಕ 🐎 \x00 \ud83d end"})
    for cached in (False, True):
        body = (await client.post("/api/v1/pages/fetch",
                                  json={"url": "https://acme.example/"})).json()
        assert body["text"] == "ಕರ್ನಾಟಕ 🐎  ? end" and body["from_cache"] is cached


async def test_a_slow_page_gives_up(client, site, monkeypatch):
    monkeypatch.setattr(service, "FETCH_SECONDS", 0.01)
    body = (await client.post("/api/v1/pages/fetch", json={"url": "https://slow.example/"})).json()
    assert body["problem"] == "timeout"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8999/", "http://169.254.169.254/",
                                 "http://[::1]/", "http://u:p@8.8.8.8/"])
async def test_an_inside_address_is_refused(pool, client, url):
    resp = await client.post("/api/v1/pages/fetch", json={"url": url})
    refused(resp, 400, "invalid_request", "url")
    row = await pool.fetchrow("SELECT * FROM audit WHERE outcome = 'refused'")
    assert row["reason"] == "invalid_request" and url not in str(dict(row))


# --- search ---------------------------------------------------------------------


async def test_search_reads_searxng_and_is_kept(client, engine):
    ask = {"query": "  hospital   groups ", "limit": 2, "language": "en"}
    body = (await client.post("/api/v1/searches", json=ask)).json()
    fits("SearchResults", body)
    assert body["query"] == "hospital groups" and len(body["results"]) == 2
    assert body["results"][0] == {"url": "https://a0.example/", "title": "A0", "snippet": "text",
                                  "published": None}
    again = (await client.post("/api/v1/searches", json=ask | {"query": "Hospital Groups"})).json()
    assert again["from_cache"] and len(engine.calls) == 1
    assert engine.calls[0]["format"] == "json" and engine.calls[0]["language"] == "en"


async def test_an_empty_search_is_not_kept(client, engine):
    engine.results = []
    for _ in range(2):
        body = (await client.post("/api/v1/searches", json={"query": "nothing"})).json()
        assert body["results"] == [] and not body["from_cache"]
    assert len(engine.calls) == 2


async def test_a_search_server_that_is_down_is_a_503(client, engine):
    engine.status = 500
    resp = await client.post("/api/v1/searches", json={"query": "anything"})
    refused(resp, 503, "unavailable")
    assert resp.headers["retry-after"] == "30"


# --- requests -------------------------------------------------------------------


@pytest.mark.parametrize(("body", "field"), [
    ({}, "url"), ({"url": "acme.example"}, "url"), ({"url": "ftp://acme.example/"}, "url"),
    ({"url": "https://a.example/", "max_chars": 0}, "max_chars"),
    ({"url": "https://a.example/", "tier": "proxy"}, "tier"),
])
async def test_bad_bodies_name_the_field(client, body, field):
    refused(await client.post("/api/v1/pages/fetch", json=body), 400, "invalid_request", field)


async def test_other_bad_requests(client):
    refused(await client.post("/api/v1/pages/fetch", content=b"{"), 400, "invalid_request")
    refused(await client.post("/api/v1/pages/fetch", content=b"x" * 70_000), 413, "too_large")
    refused(await client.get("/api/v1/nothing"), 404, "not_found")
    resp = await client.get("/api/v1/nothing", headers={"X-Request-Id": "mine-1"})
    assert resp.headers["x-request-id"] == "mine-1"


async def test_each_key_has_its_own_rate_limit(client, engine, monkeypatch):
    monkeypatch.setattr(get_settings(), "data_layer_rate_limit", 2)
    got = [await client.post("/api/v1/searches", json={"query": "abc"}) for _ in range(3)]
    assert [r.status_code for r in got] == [200, 200, 429]
    refused(got[2], 429, "rate_limited")
    assert 1 <= int(got[2].headers["retry-after"]) <= 61
    other, _ = await keys.create_key("harbinger", ["search:read"])
    assert (await client.post("/api/v1/searches", json={"query": "abc"}, headers={
        "Authorization": f"Bearer {other}"})).status_code == 200


async def test_without_a_database_only_v1_is_down(client, monkeypatch):
    await db.close_pool()
    for url in ("", "postgresql://nobody@127.0.0.1:1/none"):
        monkeypatch.setattr(get_settings(), "data_layer_database_url", url)
        refused(await client.post("/api/v1/searches", json={"query": "abc"}), 503, "unavailable")
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/openapi.yaml")).status_code == 200


async def test_a_fault_of_ours_shows_no_detail(client, monkeypatch):
    async def broken(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(service, "search_web", broken)
    resp = await client.post("/api/v1/searches", json={"query": "abc"})
    refused(resp, 500, "internal")
    assert "secret" not in resp.text


async def test_migrations_run_once(pool):
    assert await db.migrate() == []


def test_both_dependency_files_ask_for_the_same_mcp():
    """The image installs requirements.txt and CI installs both."""
    root = Path(__file__).parents[3]
    lines = (root / "requirements.txt").read_text().split()
    wanted = next(x for x in lines if x.startswith("mcp["))
    assert f'"{wanted}"' in (root / "pyproject.toml").read_text()
