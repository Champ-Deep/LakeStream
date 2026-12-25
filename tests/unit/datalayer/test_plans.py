"""A task in, columns to check out, read from the page that the task names."""

from __future__ import annotations

import pytest

from src.datalayer import model, plans
from src.datalayer.extract import Cell, Group

from .test_api import engine, fits, refused  # noqa: F401
from .test_datasets import table, web  # noqa: F401

SHOP = "https://shop.example"
LIST = f"{SHOP}/books"


def book(i):
    return (f'<li class="book"><img src="/{i}.jpg" alt="Cover of Book {i}"><h3><a href="/b/{i}">'
            f'Book {i}</a></h3><p class="price">£{i}.50</p><p class="line">Book {i} for £{i}.50</p>'
            f'<a class="more" href="/b/{i}">View book</a><button>Add to basket</button></li>')


BOOKS = ("<title>Books | Shop</title><nav><ul><li><a href='/a'>Home</a></li><li><a href='/b'>Shop"
         "</a></li><li><a href='/c'>Help</a></li></ul></nav><main><ul>"
         + "".join(map(book, range(1, 6))) + "</ul></main>")


@pytest.fixture
def say(monkeypatch):
    """The model: answers by the shape that is asked for. Keeps what it was asked."""
    class Said:
        asked: list = []
        name = staticmethod(lambda line: "")
        columns: list = []
        shy = False  # says that no part fits when a column is missing

    async def ask(rules, question, shape, _):
        Said.asked.append((rules, question, shape))
        wants = shape["properties"]
        if "searches" in wants:
            return {"name": "Guess", "columns": [{"name": "Thing", "description": ""}],
                    "searches": ["things"], "one_row_per_page": False}
        if "names_row" in wants:
            lines = [x for x in question.split("\n") if x[:1].isdigit()]
            names = [Said.name(x) for x in lines]
            return {str(i): n for i, n in enumerate(names)} | {"names_row": names.index("Title")}
        if "part" in wants and "columns" in wants:  # mapping.choose
            keys = [x.split("[")[0].strip() for x in question.split("\n") if "£1.50 /" in x]
            heads = [x.split("[")[0].strip() for x in question.split("\n")
                     if x.strip().split("] ")[-1].startswith("Book 1 / Book 2")]
            if Said.shy and len(wants["columns"]["properties"]) > 1 and "PART 1" in question:
                return {"part": -1, "columns": {}}
            picks = {"Title": int(heads[0]), "Price": int(keys[0])}
            part = next(int(x.split()[1][:-1]) for x in question.split("\n")
                        if x.startswith("PART") and "5 rows" in x)
            return {"part": part, "columns": {
                n: picks.get(n, -1) for n in wants["columns"]["properties"]}}
        if "part" in wants:
            return {"part": next(int(x.split()[1][:-1]) for x in question.split("\n")
                                 if x.startswith("PART") and "5 rows" in x)}
        return {"name": "Books", "columns": Said.columns}

    Said.asked = []
    monkeypatch.setattr(model, "configured", lambda: True)
    monkeypatch.setattr(model, "ask", ask)
    return Said


@pytest.fixture
def plan(client):
    async def ask(task):
        got = await client.post("/api/v1/dataset-plans", json={"task": task})
        assert got.status_code == 200, got.text
        fits("DatasetPlan", got.json())
        return got.json()

    return ask


async def test_an_address_is_enough(pool, web, say, plan):  # noqa: F811
    web.pages = {LIST: BOOKS}
    say.name = lambda line: "Title" if "Book 1 /" in line else "Price" if "£" in line else ""
    got = await plan(LIST)
    assert [c["name"] for c in got["columns"]] == ["Title", "Price", "Link"]
    assert (got["name"], got["urls"], got["searches"]) == ("Books | Shop", [LIST], [])
    assert not got["one_row_per_page"] and not got["open_rows"]
    assert got["looked_at"] == {"url": LIST, "problem": None, "rows": 5, "examples": {
        "Title": "Book 1", "Price": "£1.50", "Link": f"{SHOP}/b/1"}}
    # The picture's text, the line with both values and the buttons are not worth a column.
    lines = [x for x in say.asked[-1][1].split("\n") if x[:1].isdigit()]
    assert len(lines) == 2
    assert await pool.fetchval("SELECT count(*) FROM datasets") == 0


@pytest.mark.parametrize("shy", [False, True])
async def test_columns_that_a_person_names_are_kept(web, say, plan, shy):  # noqa: F811
    say.shy = shy
    web.pages = {LIST: BOOKS}
    say.columns = ["Title", "Price", "UPC"]
    got = await plan(f"Title, price and UPC of every book on {LIST}.")
    assert [c["name"] for c in got["columns"]] == ["Title", "Price", "UPC"]
    assert got["looked_at"]["examples"] == {"Title": "Book 1", "Price": "£1.50"}
    # The list has no UPC, and each book has a page.
    assert got["open_rows"] is True and got["urls"] == [LIST]


async def test_a_table_names_its_own_columns(web, say, plan):  # noqa: F811
    web.pages = {LIST: "<h1>Plans</h1><table><tr><th>Plan<th>Seats<th>Price</tr>" + "".join(
        f"<tr><td>P{i}<td>{i}<td></tr>" for i in range(1, 6)) + "</table>"}
    got = await plan(LIST)
    # The price is filled in by a script, so it is a column without a value.
    assert [c["name"] for c in got["columns"]] == ["Plan", "Seats", "Price"]
    assert got["looked_at"]["examples"] == {"Plan": "P1", "Seats": "1"}
    assert not got["open_rows"] and not any("names_row" in s["properties"] for *_, s in say.asked)


@pytest.mark.parametrize("url, problem", [
    ("https://shut.example/", "blocked"), ("https://gone.example/", "not_found"),
    ("http://inside.example/x", "not_public"), ("https://empty.example/", "no_rows")])
async def test_a_page_that_says_nothing_still_gives_a_plan(web, say, plan, url, problem):  # noqa: F811
    web.pages = {"https://shut.example/": 403, "https://gone.example/": 404,
                 "https://empty.example/": "<p>Hello</p>"}
    got = await plan(f"Everything on {url}")
    assert got["looked_at"] == {"url": url, "problem": problem, "rows": 0, "examples": {}}
    assert [c["name"] for c in got["columns"]] == ["Thing"] and got["searches"] == []
    assert ("inside" in url) == (url not in web.read)


async def test_without_an_address_nothing_is_read(web, say, plan):  # noqa: F811
    web.read.clear()
    got = await plan("Hospitals in Pune")
    assert got["looked_at"] is None and got["searches"] == ["things"] and got["urls"] == []
    assert not web.read


def test_addresses_end_where_the_sentence_goes_on():
    assert plans.addresses("See (https://A.example/x), https://a.example/x and http://[b.") == [
        "https://a.example/x"]


def test_a_section_of_a_longer_list_is_left_out():
    people = [{"h3": Cell(f"P{i}", ""), "p": Cell(f"Role {i}", "")} for i in range(12)]
    teams = [{"h2": Cell(f"Team {n}", "")} | {f"{k} #{i}": c for i in range(3)
             for k, c in people[n * 3 + i].items()} for n in range(4)]
    longer, menu = Group("list", people), Group("list", [{"a": Cell(w, w)} for w in "xyz"])
    assert plans._apart([Group("list", teams), longer, menu]) == [longer, menu]
