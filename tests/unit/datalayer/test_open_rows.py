"""The page behind each row: what a list leaves empty stands on a page of its own."""

from __future__ import annotations

import pytest

from src.datalayer import dataset_runner, mapping, watches
from src.datalayer.extract import Cell, read

from .test_api import engine, fits, refused  # noqa: F401
from .test_datasets import make, see, table, web  # noqa: F401

SHOP = "https://shop.example"
LIST = f"{SHOP}/plans"
COLUMNS = [{"name": n} for n in ("Plan", "Price", "Seats", "Support")]


def link(name, to=None):
    return f'<a href="{to or "/plans/" + name.lower()}">{name}</a>'


def own(name, **facts):
    return f"<h1>{name}</h1><dl>" + "".join(
        f"<dt>{k}</dt><dd>{v}</dd>" for k, v in (facts | {"Since": "2020"}).items()) + "</dl>"


@pytest.fixture
def shop(web):  # noqa: F811
    web.pages = {
        LIST: table((link("Basic"), "$5"), (link("Pro"), "$9"), (link("Team"), "$20")),
        f"{LIST}/basic": own("Basic", Seats="1", Support="Mail", Price="$6"),
        f"{LIST}/pro": own("Pro", Seats="5"),
        f"{LIST}/team": own("Team", Seats="50", Support="Phone")}
    return web


@pytest.fixture
def collect(make):  # noqa: F811
    async def run(**more):
        given = (await make(columns=COLUMNS, open_rows=True, **more)).json()["id"]
        assert await dataset_runner.run_next()
        return given
    return run


def values(rows, name):
    return [(r["cells"][name] or {}).get("value") for r in rows["data"]]


async def test_empty_columns_come_from_the_page_behind_each_row(shop, collect, see):  # noqa: F811
    given = await collect()
    rows = await see(given, "/rows")
    assert values(rows, "Seats") == ["1", "5", "50"]
    assert values(rows, "Support") == ["Mail", None, "Phone"]
    assert values(rows, "Price") == ["$5", "$9", "$20"]  # what the list says stays
    seats, price = (rows["data"][0]["cells"][n] for n in ("Seats", "Price"))
    assert seats["source_url"] == f"{LIST}/basic" and "source_url" not in price
    assert rows["data"][0]["source_url"] == LIST
    assert [(p["found_by"], p["rows"]) for p in (await see(given, "/pages"))["data"]] == [
        ("given", 3), ("row", 0), ("row", 0), ("row", 0)]
    assert (await see(given))["limit_reached"] is None


async def test_nothing_is_opened_without_asking(shop, make, see):  # noqa: F811
    given = (await make(columns=COLUMNS)).json()["id"]
    await dataset_runner.run_next()
    assert shop.read == [LIST]
    assert values(await see(given, "/rows"), "Seats") == [None] * 3


async def test_full_rows_need_no_page(shop, make):  # noqa: F811
    await make(open_rows=True)
    await dataset_runner.run_next()
    assert shop.read == [LIST]


async def test_the_page_limit_counts_the_pages_behind_rows(shop, collect, see):  # noqa: F811
    given = await collect(max_pages=3)
    assert values(await see(given, "/rows"), "Seats") == ["1", "5", None]
    assert (await see(given))["limit_reached"] == "row_pages"


async def test_rows_get_their_pages_before_the_list_goes_on(shop, collect, see):  # noqa: F811
    shop.pages[LIST] += '<a rel="next" href="/plans?page=2">Next</a>'
    shop.pages[f"{LIST}?page=2"] = table((link("Huge"), "$99"))
    given = await collect(max_pages=4)
    assert values(await see(given, "/rows"), "Seats") == ["1", "5", "50"]
    assert (await see(given))["limit_reached"] == "pages"


async def test_the_row_limit_does_not_stop_their_pages(shop, collect, see):  # noqa: F811
    given = await collect(max_rows=2)
    assert values(await see(given, "/rows"), "Seats") == ["1", "5"]
    assert (await see(given))["limit_reached"] == "rows"
    assert f"{LIST}/team" not in shop.read


@pytest.mark.parametrize("page, problem", [
    ("<h1>Sign in</h1><dl><dt>Seats</dt><dd>7</dd></dl>", "other_page"),
    ("<h1>Basic</h1><p>Our smallest plan.</p>", "no_rows"), (404, "not_found"),
    (403, "blocked")])
async def test_a_page_that_does_not_help_leaves_a_gap(  # noqa: F811
        shop, collect, see, page, problem):  # noqa: F811
    shop.pages[f"{LIST}/basic"] = page
    given = await collect()
    assert values(await see(given, "/rows"), "Seats") == [None, "5", "50"]
    assert (await see(given, "/pages"))["data"][1]["problem"] == problem
    assert (await see(given))["status"] == "done"


async def test_an_address_inside_the_network_is_not_opened(shop, collect, see):  # noqa: F811
    shop.pages[LIST] = table((link("Basic", "http://inside.example/a"), "$5"))
    given = await collect()
    assert shop.read == [LIST]
    assert (await see(given, "/pages"))["data"][1]["problem"] == "not_public"


async def test_rows_that_cannot_be_told_apart_open_nothing(shop, collect, see):  # noqa: F811
    shop.pages |= {LIST: table((link("Basic"), "$5"), (link("Basic", "/plans/old"), "$5")),
                   f"{LIST}/old": own("Basic", Seats="2")}
    # Which name leads where cannot be told from the row, so neither page is opened.
    given = await collect()
    assert len((await see(given, "/rows"))["data"]) == 1
    assert shop.read == [LIST]


async def test_the_price_tells_two_rows_with_one_name_apart(shop, collect, see):  # noqa: F811
    shop.pages |= {LIST: table((link("Basic"), "$5"), (link("Basic", "/plans/old"), "$7")),
                   f"{LIST}/old": own("Basic", Seats="2")}
    assert values(await see(await collect(), "/rows"), "Seats") == ["1", "2"]


async def test_a_run_that_was_cut_off_goes_on_with_the_pages_left(  # noqa: F811
        pool, shop, collect, see):  # noqa: F811
    given = await collect()
    await pool.execute("UPDATE datasets SET status = 'queued' WHERE id = $1::uuid", given)
    await pool.execute("UPDATE dataset_pages SET status = 'waiting' WHERE url = $1",
                       f"{LIST}/team")
    await pool.execute("UPDATE dataset_rows SET cells = cells || '{\"Seats\": null}'::jsonb "
                       "WHERE own_page = $1", f"{LIST}/team")
    shop.read.clear()
    assert await dataset_runner.run_next()
    assert shop.read == [f"{LIST}/team"]
    assert values(await see(given, "/rows"), "Seats") == ["1", "5", "50"]


async def test_a_watch_opens_them_again(pool, client, shop, collect):  # noqa: F811
    given = await collect()
    made = await client.post(f"/api/v1/datasets/{given}/watch", json={"every": "day"},
                             headers={"Idempotency-Key": "w"})
    assert made.status_code in (200, 202) and made.json()["pages"] == 1
    shop.pages[f"{LIST}/pro"] = own("Pro", Seats="8")
    shop.pages[f"{LIST}/team"] = 403  # keeps what it had, and "gone" can still be told
    shop.pages[LIST] = table((link("Pro"), "$9"), (link("Team"), "$20"))
    await pool.execute("UPDATE watches SET next_at = now()")
    await watches.tick()
    assert await dataset_runner.run_next()
    await watches.tick()
    changes = (await client.get(f"/api/v1/datasets/{given}/watch/changes")).json()["data"]
    assert sorted((c["kind"], c["columns"]) for c in changes) == [
        ("changed", ["Seats"]), ("gone", [])]


async def test_what_the_model_said_about_one_page_holds_for_the_next(monkeypatch):
    asked = []

    async def ask(system, user, shape, size):
        asked.append(shape)
        if "part" in shape["properties"]:
            keys = [line for line in user.splitlines() if "[Places]" in line]
            return {"part": 0, "columns": {"Seats": int(keys[0].split()[0]), "Support": -1}}
        return {"rows": [{"Support": None}]}

    monkeypatch.setattr(mapping.model, "ask", ask)
    monkeypatch.setattr(mapping.model, "configured", lambda: True)
    job = mapping.Job("Plans", [c | {"description": ""} for c in COLUMNS], False)
    for i in range(5):
        html = own(f"Plan {i}", Places=str(i))
        row = await mapping.more_of(
            job, "shop.example", f"Plan {i}", ["Seats", "Support"], read(html, LIST), f"Plan {i}")
        assert {n: c.value for n, c in row.items()} == {"Seats": str(i)}
    # The text stops being asked for a column that three pages did not have.
    assert sum("rows" in s["properties"] for s in asked) == 3


def test_where_a_name_leads():
    page = read(table((link("Basic"), "$5"), (link("Basic", "/plans/old"), "$5"), ("Pro", "$9")),
                LIST)
    at = [mapping.own_page({"Plan": Cell(n, n), "Price": Cell(p, p)}, "Plan", page)
          for n, p in (("Basic", "$5"), ("Pro", "$9"))]
    assert at == [None, None]
