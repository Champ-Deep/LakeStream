"""Datasets from request to rows, on a real Postgres. Pages, search and model are faked."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from src.datalayer import dataset_runner, datasets, extract, keys, model, plans, service
from src.models.scraping import ScrapingTier
from src.utils.egress import UnsafeURLError

from .test_api import engine, fits, refused  # noqa: F401
from .test_mcp import call, use  # noqa: F401

ASK = {"task": "Plans and their prices", "columns": [{"name": "Plan"}, {"name": "Price"}],
       "urls": ["https://shop.example/plans"]}


def table(*rows, more=""):
    cells = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows)
    return f"<table><tr><th>Plan</th><th>Price</th></tr>{cells}</table>{more}"


@pytest.fixture
def web(monkeypatch):
    """The web: {address: HTML, or a status code}. Anything else cannot be reached."""

    class Site:
        pages: dict = {}
        scripted: dict = {}  # what a browser sees, where that is something else
        read: list = []
        wait = None

        async def scrape(self, url, proxy_available=None, keep_html=False, **known):
            assert proxy_available is False and keep_html
            Site.read.append(url)
            if Site.wait:
                await Site.wait.wait()
            page = Site.pages.get(url, 0)
            tier = ScrapingTier.PLAYWRIGHT if known.get("start") else ScrapingTier.LIGHTPANDA
            if known.get("start"):
                page = Site.scripted.get(url, page)
            return {"markdown": page if isinstance(page, str) else "", "metadata": {},
                    "status_code": 200 if isinstance(page, str) else page, "engine": None,
                    "blocked": page == 403, "html": page if isinstance(page, str) else "",
                    "tier_used": tier.value}

    async def check(url):
        if "inside" in url:
            raise UnsafeURLError("private")

    Site.pages, Site.scripted, Site.read, Site.wait = {}, {}, [], None
    monkeypatch.setattr("src.services.scraper.ScraperService", Site)
    monkeypatch.setattr(datasets, "ensure_safe_url", check)
    monkeypatch.setattr(dataset_runner, "ensure_safe_url", check)
    monkeypatch.setattr(plans, "ensure_safe_url", check)
    monkeypatch.setattr(service, "_slots", None)
    monkeypatch.setattr(dataset_runner, "SITE_PAUSE", 0)
    return Site


@pytest.fixture
def make(client):
    async def send(key=None, **more):
        return await client.post("/api/v1/datasets", json=ASK | more,
                                 headers={"Idempotency-Key": key or uuid4().hex})
    return send


@pytest.fixture
def see(client):
    async def get(given, part="", **params):
        resp = await client.get(f"/api/v1/datasets/{given}{part}", params=params)
        assert resp.status_code == 200, resp.text
        fits({"": "Dataset", "/rows": "DatasetRowList", "/pages": "DatasetPageList"}[part],
             resp.json())
        return resp.json()
    return get


async def test_a_task_becomes_rows_with_their_proof(pool, client, web, make, see):
    web.pages = {
        "https://shop.example/plans": table(("Basic", "$5"), ("Pro", "$9"), ("Pro", "$9"),
                                            more='<a href="/plans?p=2">Next</a>'),
        "https://shop.example/plans?p=2": table(("Team", "$20"), ("Basic", "$5"))}
    resp = await make(urls=["https://Shop.example/plans#top", "https://shop.example/plans",
                            "https://shop.example/closed"])
    assert resp.status_code == 202, resp.text
    fits("Dataset", resp.json())
    assert (resp.json()["status"], resp.json()["pages"]) == ("queued", 2)
    given = resp.json()["id"]
    web.pages["https://shop.example/closed"] = 403

    assert await dataset_runner.run_next() is True
    assert await dataset_runner.run_next() is False
    done = await see(given)
    assert (done["status"], done["problem"], done["limit_reached"]) == ("done", None, None)
    assert (done["pages"], done["pages_read"], done["pages_failed"], done["rows"]) == (3, 2, 1, 3)
    first = await see(given, "/rows", limit=2)
    rest = await see(given, "/rows", limit=2, cursor=first["next_cursor"])
    rows = first["data"] + rest["data"]
    assert rest["next_cursor"] is None
    assert [r["cells"]["Plan"]["value"] for r in rows] == ["Basic", "Pro", "Team"]
    assert rows[1]["cells"]["Price"] == {"value": "$9", "quote": "Pro | $9"}
    assert (rows[2]["source_url"], rows[2]["found_in"]) == (
        "https://shop.example/plans?p=2", "table")
    pages = (await see(given, "/pages"))["data"]
    assert [(p["found_by"], p["status"], p["problem"], p["rows"]) for p in pages] == [
        ("given", "read", None, 2), ("given", "failed", "blocked", 0),
        ("next_page", "read", None, 1)]
    assert [r["action"] for r in await pool.fetch(
        "SELECT action FROM audit WHERE target_type = 'dataset'")] == ["dataset.create"]


async def test_searches_take_turns_up_to_the_limit(client, web, engine, make, see):  # noqa: F811
    web.pages = {f"https://a{i}.example/": table((f"P{i}", "$1")) for i in range(3)}
    given = (await make(urls=[], searches=["plans", " other  plans"], max_pages=2)).json()["id"]
    await dataset_runner.run_next()
    done = await see(given)
    assert (done["pages"], done["rows"], done["limit_reached"]) == (2, 2, "pages")
    assert [c["q"] for c in engine.calls] == ["plans", "other plans"]

    engine.results = []
    given = (await make(urls=[], searches=["nothing"])).json()["id"]
    await dataset_runner.run_next()
    assert (await see(given))["problem"] == "nothing_found"
    engine.status = 500
    given = (await make(urls=[], searches=["something"])).json()["id"]
    await dataset_runner.run_next()
    done = await see(given)
    assert (done["status"], done["problem"]) == ("failed", "search_unavailable")


@pytest.mark.parametrize("scripted, prices, times", [
    ("$5", ["$5"] * 3, 2),
    ("", [None] * 3, 2),  # the page has no prices
    (403, [None] * 3, 2),  # the browser is refused: what was read stays
])
async def test_prices_that_a_script_fills_in_are_read_with_a_browser(
        web, make, see, scripted, prices, times):
    at = "https://shop.example/plans"

    def page(price):
        return table(*((name, price) for name in ("Basic", "Pro", "Team")))

    web.pages = {at: page("")}
    web.scripted = {at: page(scripted) if isinstance(scripted, str) else scripted}
    given = (await make()).json()["id"]
    await dataset_runner.run_next()
    rows = (await see(given, "/rows"))["data"]
    assert [(r["cells"].get("Price") or {}).get("value") for r in rows] == prices
    assert web.read == [at] * times


@pytest.mark.parametrize("loading", [
    table(("Plan 1", "$1"), ("Plan 2", "$2"), ("Plan 3", "$3")),
    table(("Plan 1", ""), ("Plan 2", "")) + "<ul><li>Our products</li><li>Our prices</li></ul>"])
async def test_a_browser_page_that_still_loads_takes_no_rows_away(web, make, see, loading):
    at = "https://shop.example/plans"
    web.pages = {at: table(*((f"Plan {i}", "") for i in range(12)))}
    web.scripted = {at: loading}
    given = (await make()).json()["id"]
    await dataset_runner.run_next()
    assert len((await see(given, "/rows"))["data"]) == 12


@pytest.mark.parametrize("left", [0, 2])
async def test_a_browser_page_without_another_table_is_not_taken(web, make, see, left):
    def items(rows: int) -> str:
        return "<table><tr><th>Plan</th><th>Price</th><th>Unit</th></tr>" + "".join(
            f"<tr><td>Item {i}</td><td>${i}</td><td>hour</td></tr>" for i in range(rows)
        ) + "</table>" if rows else ""

    at, names = "https://shop.example/plans", ("Basic", "Pro", "Team")
    web.pages = {at: items(40) + table(*((n, "") for n in names))}
    web.scripted = {at: items(left) + table(*((n, "$5") for n in names))}
    given = (await make()).json()["id"]
    await dataset_runner.run_next()
    assert len((await see(given, "/rows"))["data"]) == 40


@pytest.mark.parametrize("refused", [False, True])
async def test_a_site_whose_browser_page_has_no_more_is_asked_once(web, make, refused):
    pages = [f"https://shop.example/plans/{i}" for i in range(3)]
    web.scripted = dict.fromkeys(pages, 403) if refused else {}
    web.pages = {at: table(*((f"Plan {i} {at[-1]}", "") for i in range(3))) for at in pages}
    await make(urls=pages)
    await dataset_runner.run_next()
    assert len(web.read) == 4


async def test_reading_again_with_a_browser_teaches_nothing_about_the_site(
        web, make, monkeypatch):
    taught = []

    async def learn(*said):
        taught.append(said)

    monkeypatch.setattr(service.site_routes, "learn", learn)
    monkeypatch.setattr(service.site_routes, "forget", learn)
    at = "https://shop.example/plans"
    for page in (table(("Basic", "$5")), 403):
        web.scripted = {at: page}
        await service._read_page(at, 5, browser=True)
    assert taught == []
    web.pages = {at: table(("Basic", "$5"))}
    await service._read_page(at, 5)
    assert len(taught) == 1


async def test_the_row_limit_stops_it(web, make, see):
    web.pages = {f"https://shop.example/{i}": table(*((f"P{i}{n}", "$1") for n in range(5)))
                 for i in range(9)}
    given = (await make(urls=list(web.pages), max_rows=7)).json()["id"]
    await dataset_runner.run_next()
    done = await see(given)
    assert (done["status"], done["rows"], done["limit_reached"]) == ("done", 7, "rows")
    assert len(web.read) < 9


async def test_pages_that_give_nothing_say_why(monkeypatch, web, make, see):
    web.pages = {"https://a.example/": "<p>Only a text</p>", "https://c.example/": 404,
                 "https://d.example/": 500}
    urls = [*web.pages, "https://b.example/"]
    given = (await make(urls=urls)).json()["id"]
    await dataset_runner.run_next()
    assert [p["problem"] for p in (await see(given, "/pages"))["data"]] == [
        "needs_model", "not_found", "http_error", "unreachable"]

    async def broken(*_):
        raise model.ModelError

    monkeypatch.setattr(model, "configured", lambda: True)
    monkeypatch.setattr(model, "ask", broken)
    given = (await make(urls=urls[:1])).json()["id"]
    await dataset_runner.run_next()
    assert [p["problem"] for p in (await see(given, "/pages"))["data"]] == ["model_failed"]
    assert (await see(given))["status"] == "done"


async def test_a_search_result_inside_our_network_is_not_read(
        client, web, engine, make, see):  # noqa: F811
    engine.results = [{"url": "http://inside.example/", "title": "", "content": ""},
                      {"url": "ftp://a.example/", "title": "", "content": ""}]
    given = (await make(urls=[], searches=["plans"])).json()["id"]
    await dataset_runner.run_next()
    assert [p["problem"] for p in (await see(given, "/pages"))["data"]] == ["not_public"]
    assert web.read == []


async def test_cancelling_stops_the_run_and_keeps_the_rows(monkeypatch, client, web, make, see):
    monkeypatch.setattr(dataset_runner, "RENEW_SECONDS", 0.05)
    web.pages = {"https://shop.example/plans": table(("Basic", "$5"))}
    web.wait = asyncio.Event()
    given = (await make()).json()["id"]
    run = asyncio.create_task(dataset_runner.run_next())
    while not web.read:
        await asyncio.sleep(0.01)
    url = f"/api/v1/datasets/{given}/cancel"
    refused(await client.post(url), 400, "idempotency_key_missing")
    for _ in range(2):
        resp = await client.post(url, headers={"Idempotency-Key": "stop"})
        assert (resp.status_code, resp.json()["status"]) == (200, "cancelled")
    assert await asyncio.wait_for(run, 5) is True
    web.wait.set()
    assert ((await see(given))["status"], (await see(given))["rows"]) == ("cancelled", 0)


async def test_a_run_that_was_cut_off_goes_on(pool, web, make, see):
    web.pages = {"https://a.example/": table(("Basic", "$5")),
                 "https://b.example/": table(("Pro", "$9"))}
    given = (await make(urls=list(web.pages))).json()["id"]
    web.wait = asyncio.Event()
    run = asyncio.create_task(dataset_runner.run_next())
    while not web.read:
        await asyncio.sleep(0.01)
    run.cancel()  # the service stops
    await asyncio.gather(run, return_exceptions=True)
    row = await pool.fetchrow("SELECT status, attempts FROM datasets")
    assert tuple(row) == ("queued", 0)
    # This time it is killed, after the first page was stored.
    await pool.execute("UPDATE datasets SET status = 'running', attempts = 1, "
                       "lease_until = now() - interval '1 second'")
    await pool.execute("UPDATE dataset_pages SET status = 'read' WHERE url LIKE '%a.example%'")
    web.wait, web.read = None, []
    await dataset_runner.run_next()
    assert (await see(given))["status"] == "done" and web.read == ["https://b.example/"]
    # One that never gets through is given up.
    await pool.execute("UPDATE datasets SET status = 'running', attempts = 3, "
                       "lease_until = now() - interval '1 second'")
    assert await dataset_runner.run_next() is False
    assert (await see(given))["problem"] == "interrupted"


async def test_a_product_sees_only_its_own(pool, client, web, make):
    given = (await make()).json()["id"]
    other = {"Authorization": "Bearer " + (
        await keys.create_key("harbinger", list(keys.SCOPES)))[0]}
    for part in ("", "/rows", "/pages"):
        refused(await client.get(f"/api/v1/datasets/{given}{part}", headers=other),
                404, "not_found")
    refused(await client.post(f"/api/v1/datasets/{given}/cancel",
                              headers=other | {"Idempotency-Key": "x"}), 404, "not_found")
    mine = (await client.get("/api/v1/datasets")).json()
    fits("DatasetList", mine)
    assert [d["id"] for d in mine["data"]] == [given]
    assert (await client.get("/api/v1/datasets", headers=other)).json()["data"] == []


async def test_the_list_is_read_page_by_page(client, web, make):
    made = [(await make()).json()["id"] for _ in range(3)]
    first = (await client.get("/api/v1/datasets", params={"limit": 2})).json()
    rest = (await client.get("/api/v1/datasets", params={
        "limit": 2, "cursor": first["next_cursor"]})).json()
    assert [d["id"] for d in first["data"] + rest["data"]] == made[::-1]
    assert rest["next_cursor"] is None
    for bad in ("x", "WyJhIl0=", "W10="):
        refused(await client.get("/api/v1/datasets", params={"cursor": bad}),
                400, "invalid_request", "cursor")


async def test_the_same_key_makes_one_dataset(pool, web, make):
    both = await asyncio.gather(make("k"), make("k"))
    assert both[0].json()["id"] == both[1].json()["id"]
    assert sorted(r.headers.get("Idempotent-Replayed", "") for r in both) == ["", "true"]
    refused(await make("k", max_rows=3), 422, "idempotency_key_reused")
    assert await pool.fetchval("SELECT count(*) FROM datasets") == 1


async def test_a_product_can_only_queue_so_many(monkeypatch, web, make):
    monkeypatch.setattr(datasets, "MAX_OPEN", 1)
    assert (await make()).status_code == 202
    refused(await make(), 429, "rate_limited")


@pytest.mark.parametrize("wrong, field", [
    ({"urls": []}, "urls"), ({"urls": ["ftp://a"]}, "urls[0]"),
    ({"urls": ["https://a.example/", "http://inside.example/"]}, "urls[1]"),
    ({"columns": []}, "columns"), ({"columns": [{"name": "A"}, {"name": " a "}]},
                                   "columns[1].name"),
    ({"urls": ["https://a.example/1", "https://a.example/2"], "max_pages": 1}, "max_pages"),
    ({"max_rows": 0}, "max_rows"), ({"task": "  "}, "task"), ({"other": 1}, "other")])
async def test_a_wrong_request_names_the_field(web, make, wrong, field):
    refused(await make(**wrong), 400, "invalid_request", field)


async def test_a_refused_address_is_named(web, make):
    said = (await make(urls=["https://a.example/", "http://inside.example/x"])).json()["error"]
    assert said == "This address is not on the public web: http://inside.example/x"


async def test_a_plan_is_tidied_and_stores_nothing(monkeypatch, pool, client):
    url = "/api/v1/dataset-plans"
    with capture_logs() as logs:
        no = await client.post(url, json={"task": "CRM prices"})
    refused(no, 503, "unavailable")
    # The customer is told what it means, and the admin why.
    assert no.json()["error"] == "Collecting is not available right now"
    assert "data_layer_has_no_model" in [entry["event"] for entry in logs]
    answer = {"name": "CRM", "columns": [{"name": " Plan ", "description": "x"},
                                         {"name": "plan", "description": ""}],
              "searches": ["crm prices", "crm  prices", ""], "one_row_per_page": False}

    async def ask(*_):
        return answer

    monkeypatch.setattr(model, "configured", lambda: True)
    monkeypatch.setattr(model, "ask", ask)
    plan = await client.post(url, json={"task": "CRM prices"})
    assert plan.status_code == 200
    fits("DatasetPlan", plan.json())
    assert plan.json()["columns"] == [{"name": "Plan", "description": "x"}]
    assert plan.json()["searches"] == ["crm prices"]
    answer = {"columns": "no"}
    refused(await client.post(url, json={"task": "CRM prices"}), 503, "unavailable")
    assert await pool.fetchval("SELECT count(*) FROM datasets") == 0


async def test_old_datasets_lose_their_rows(pool, web, make, see):
    web.pages = {"https://shop.example/plans": table(("Basic", "$5"))}
    old, new = [(await make()).json()["id"] for _ in range(2)]
    await dataset_runner.run_next()
    await dataset_runner.run_next()
    await pool.execute(
        "UPDATE datasets SET finished_at = now() - interval '31 days' WHERE id = $1", old)
    await dataset_runner.clear_old_datasets()
    assert [((await see(i))["status"], (await see(i))["rows"]) for i in (old, new)] == [
        ("expired", 0), ("done", 1)]


async def test_an_agent_builds_one_after_a_yes(pool, web, use):  # noqa: F811
    web.pages = {"https://shop.example/plans": table(("Basic", "$5"))}
    preview, _ = await use("create_dataset", **ASK)
    assert preview["preview"]["cost_usd"] == 0 and preview["preview"]["can_undo"] is True
    assert "20 public web pages" in preview["preview"]["will_do"]
    assert await pool.fetchval("SELECT count(*) FROM datasets") == 0
    agreed = {"confirm": True, "idempotency_key": preview["idempotency_key"]}
    other, is_error = await use("create_dataset", **(ASK | {"max_pages": 200} | agreed))
    assert is_error and other["code"] == "idempotency_key_reused"
    made, _ = await use("create_dataset", **ASK, **agreed)
    given = made["result"]["id"]
    await dataset_runner.run_next()
    assert (await use("get_dataset", id=given))[0]["rows"] == 1
    assert (await use("list_datasets"))[0]["data"][0]["id"] == given
    rows, _ = await use("get_dataset_rows", id=given)
    assert rows["data"][0]["cells"]["Price"]["value"] == "$5"
    assert (await use("get_dataset_pages", id=given))[0]["data"][0]["status"] == "read"
    stop, _ = await use("cancel_dataset", id=given)
    stopped, _ = await use("cancel_dataset", id=given, confirm=True,
                           idempotency_key=stop["idempotency_key"])
    assert stopped["result"]["status"] == "done"  # it had ended already


async def test_one_odd_page_does_not_cost_the_others(monkeypatch, web, make, see):
    web.pages = {f"https://a{n}.example/": table((f"P{n}", "$1")) for n in range(3)}
    real = extract.read

    def read(html, url):
        if "a0" in url:
            raise AttributeError("odd")
        return real(html, url)

    monkeypatch.setattr(extract, "read", read)
    given = (await make(urls=list(web.pages))).json()["id"]
    await dataset_runner.run_next()
    done = await see(given)
    assert (done["status"], done["rows"], done["pages_failed"]) == ("done", 2, 1)
    assert (await see(given, "/pages"))["data"][0]["problem"] == "unreadable"


async def test_a_limit_is_still_known_after_a_restart(pool, monkeypatch, web, make, see):
    first, second, other = (f"https://{h}" for h in (
        "shop.example/1", "shop.example/2", "other.example/"))
    web.pages = {first: table(("A", "$1"), more=f'<a rel="next" href="{second}">Next</a>'),
                 other: table(("B", "$2"))}
    given = (await make(urls=[first, other], max_pages=2)).json()["id"]
    store = dataset_runner._Run._store

    async def cut_off(self, *args):
        await store(self, *args)
        raise OSError("the database went away")

    monkeypatch.setattr(dataset_runner, "PAGES_AT_ONCE", 1)
    monkeypatch.setattr(dataset_runner._Run, "_store", cut_off)
    with pytest.raises(OSError):
        await dataset_runner.run_next()
    monkeypatch.setattr(dataset_runner._Run, "_store", store)
    await pool.execute("UPDATE datasets SET lease_until = now() - interval '1 second'")
    await dataset_runner.run_next()
    done = await see(given)
    assert (done["status"], done["rows"], done["limit_reached"]) == ("done", 2, "pages")


@pytest.mark.parametrize("cursor", ["x", "WzVd", "W1sxXV0=", "e30=", "bnVsbA=="])
async def test_a_made_up_cursor_is_a_mistake_in_the_request(client, web, cursor):
    refused(await client.get("/api/v1/datasets", params={"cursor": cursor}),
            400, "invalid_request", "cursor")


async def test_many_old_rows_go_quickly(pool, web, make):
    given = (await make()).json()["id"]
    await pool.execute("UPDATE datasets SET status = 'done', finished_at = now() - interval "
                       "'31 days'")
    await pool.execute(
        "INSERT INTO dataset_pages (dataset_id, url, url_hash, found_by) "
        "SELECT $1::uuid, 'u' || n, 'h' || n, 'given' FROM generate_series(1, 1000) n", given)
    await pool.execute(
        "INSERT INTO dataset_rows (dataset_id, page_id, cells, found_in, row_hash) "
        "SELECT p.dataset_id, p.id, '{}', 'table', p.id || '-' || n "
        "FROM dataset_pages p, generate_series(1, 100) n", )
    await dataset_runner.clear_old_datasets()
    assert await pool.fetchval("SELECT count(*) FROM dataset_rows") == 0
