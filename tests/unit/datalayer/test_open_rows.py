"""The page behind each row: what a list leaves empty stands on a page of its own."""

from __future__ import annotations

import time

import pytest

from src.datalayer import dataset_runner, mapping, watches
from src.datalayer.extract import Cell, Group, read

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
    (own("Enterprise", Seats="900") + "<p>Enterprise replaces our Basic plan.</p>", "other_page"),
    (own("All plans", Seats="7") + "<p>Basic, Pro and Team</p>", "other_page"),
    (own("Sign in to see Basic", Seats="7"), "other_page"),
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
    at = [mapping.OwnPages(page).of({"Plan": Cell(n, n), "Price": Cell(p, p)}, "Plan")
          for n, p in (("Basic", "$5"), ("Pro", "$9"))]
    assert at == [None, None]


def cards(*names, words="View bio"):
    return "<main>" + "".join(
        f'<div class="card"><h3 class="name">{n}</h3><p class="role">Role of {n}</p>'
        f'<a class="more" href="/people/{n.lower()}">{words}</a></div>' for n in names) + "</main>"


async def test_a_button_beside_the_name_leads_to_the_page(shop, collect, see):  # noqa: F811
    shop.pages[LIST] = "<table><tr><th>Plan</th><th>Price</th><th>Seats</th></tr>" + "".join(
        f"<tr><td>{n}</td><td>{p}</td><td>{link('See seats', f'/plans/{n.lower()}')}</td></tr>"
        for n, p in (("Basic", "$5"), ("Pro", "$9"), ("Team", "$20"))) + "</table>"
    assert values(await see(await collect(), "/rows"), "Seats") == ["1", "5", "50"]


def test_the_words_of_a_button_are_no_value():
    group = read(cards("Ada", "Grace", "Alan", "Ada"), LIST).groups[0]  # one stands there twice
    name, bio = (next(k for k in group.keys if k.endswith(e)) for e in (".name", ".more"))
    picked = {"Name": name, "Biography": bio}
    assert all("Biography" not in r for r in mapping._take(group, picked, ["Name", "Biography"]))
    # A category has the same words and the same address in every row, and is one.
    same = read(cards("Ada", "Grace", "Alan").replace("/people/", "/team#"), LIST).groups[0]
    for row in same.rows:
        row[f"{bio} @href"] = Cell(f"{SHOP}/team", "Team")
    assert all("Biography" in r for r in mapping._take(same, picked, ["Name", "Biography"]))


def test_the_small_print_of_an_entry_is_no_list_of_its_own():
    def package(i):
        return (f'<div class="pkg"><h3><a href="/p/{i}">pack{i}</a></h3><p class="meta">'
                f'<span class="b">version <a class="v" href="/p/{i}/v">1.{i}.0 released</a></span>'
                f'<span class="b"><img class="ok" alt="verified"><a class="w" href="/w/{i}">'
                f'publisher number {i}</a></span><span class="b">MIT licence, variant {i}'
                f'</span></p></div>')
    page = read("<main>" + "".join(package(i) for i in range(6)) + "</main>", LIST)
    small = [g for g in page.groups if len(g.rows) > 6]
    assert small and all(mapping._is_pieces(g, page) for g in small)
    assert not any(mapping._is_pieces(g, page) for g in page.groups if len(g.rows) == 6)


async def test_an_address_is_the_last_answer_for_a_licence(monkeypatch):
    async def ask(system, user, shape, size):
        if "part" in shape["properties"]:
            assert "/license" not in user  # nor is it offered to the model
            return {"part": 0, "columns": {"License": -1}}
        return {"rows": [{"License": said}]}

    monkeypatch.setattr(mapping.model, "ask", ask)
    monkeypatch.setattr(mapping.model, "configured", lambda: True)
    page = read(own("Pack", License=f"{SHOP}/license", Logo=f"{SHOP}/logo.png"), LIST)
    names = ["License", "Logo"]
    for said, got in (("MIT", "MIT"), (None, f"{SHOP}/license")):
        job = mapping.Job("Packages", [{"name": n, "description": ""} for n in names], False)
        row = await mapping.more_of(job, "s", "Pack", names, page, "Pack is under MIT")
        assert {n: c.value for n, c in row.items()} == {"License": got, "Logo": f"{SHOP}/logo.png"}


async def test_the_label_of_a_number_is_its_column_when_the_model_misses_it(monkeypatch):
    async def ask(system, user, shape, size):
        return {"part": 0, "columns": {"Name": 0, "Likes": -1}}

    monkeypatch.setattr(mapping.model, "ask", ask)
    monkeypatch.setattr(mapping.model, "configured", lambda: True)
    page = read("<ul>" + "".join(
        f"<li><h3>Package {n}</h3><a class='s'><div><b>{i}.1k</b></div><div class='l'>likes</div>"
        "</a></li>" for i, n in enumerate("abcd")) + "</ul>", LIST)
    job = mapping.Job("Packages", [{"name": n, "description": ""} for n in ("Name", "Likes")],
                      False)
    rows, _ = await mapping.rows_of(job, "s", page, "")
    assert [r["Likes"].value for r in rows] == ["0.1k", "1.1k", "2.1k", "3.1k"]


def test_a_name_in_a_section_leads_to_its_own_page():
    names = ("Ada", "Grace", "Alan", "Edsger")
    page = read(cards(*names), LIST)
    key, more = (next(k for k in page.groups[0].keys if k.endswith(e)) for e in (".name", ".more"))
    # The sections around them have the words of all, and the address of their first one.
    page.groups.append(Group("list", [
        {f"{key} #{i}": Cell(n, n) for i, n in enumerate(names)}
        | {more: Cell("View bio", ""), f"{more} @href": Cell(f"{SHOP}/people/{n.lower()}", "")}
        for n in names[:3]]))
    assert [mapping.OwnPages(page).of({"Name": Cell(n, n)}, "Name") for n in names] == [
        f"{SHOP}/people/{n.lower()}" for n in names]


@pytest.mark.parametrize("words", ["View bio", ""])
def test_a_long_list_is_gone_through_once(words):
    """Each row used to go through the whole page again, which took half a minute."""
    names = [f"P{i}" for i in range(1000)]
    page = read(cards(*names, words=words), LIST)
    started = time.process_time()
    own = mapping.OwnPages(page)
    at = [own.of({"Name": Cell(n, n)}, "Name") for n in names]
    assert at == [f"{SHOP}/people/{n.lower()}" if words else None for n in names]
    assert time.process_time() - started < 2


@pytest.mark.parametrize("name, title, ours", [
    ("Go", "Let us go on", False), ("Go", "Go | Languages", True), ("http", "http 1.7.0", True),
    ("Basic plan", "Plan", False), ("Basic yearly plan", "Plans", False),
    ("Team plan", "Basic plan", False), ("John V. Roos", "John Roos Bio | Company", True),
    ("A Light in the ...", "A Light in the Attic | Books", True), ("httpx 1.2", "httpx", True),
    ("Salesforce Starter", "Login | Salesforce", False), ("Acme Basic", "Sign in | Acme", False),
    ("Acme Basic", "All plans - Acme", False), ("Acme Basic", "Basic - Acme", True),
    ("iPhone 15 Pro", "iPhone 16 Pro", False), ("iPhone 15 Pro", "iPhone 15 Pro | Shop", True),
    ("Model 3", "Model S", False), ("Model 3", "Model 3", True),
    ("Ada Lovelace", "Countess Ada Lovelace, PhD", True), ("Lovelace, Ada", "Ada Lovelace", True),
    ("C", "C | Languages", True)])
def test_whose_page_it_is(name, title, ours):
    page = read(f"<title>{title}</title><p>{name}</p>", LIST)
    assert mapping._is_about(name, page, name) is ours


@pytest.mark.parametrize("words, to, rel", [
    ("Add to cart", "/plans/{}", ""), ("More", "/cart?add={}", ""), ("More", "/{}/delete", ""),
    ("Vote", "/vote?id={}", ""), ("Details", "/plans/{}", "nofollow"), ("Sign in", "/in/{}", "")])
def test_links_that_do_something_are_not_opened(words, to, rel):
    page = read("<main>" + "".join(
        f"<div><h3>{n}</h3><p>From $5</p><a rel='{rel}' href='{to.format(n)}'>{words}</a></div>"
        for n in ("Basic", "Pro", "Team")) + "</main>", LIST)
    assert mapping._buttons(page.groups[0])
    assert mapping.OwnPages(page).of({"Plan": Cell("Pro", "")}, "Plan") is None


async def test_a_link_that_only_counts_clicks_is_the_same_page(shop, collect, see):  # noqa: F811
    shop.pages[LIST] = table((link("Basic"), "$5"), (link("Pro"), "$9"), (link("Team"), "$20"),
                             more='<a rel="next" href="/plans?page=2">Next</a>')
    shop.pages[f"{LIST}?page=2"] = table((link("Basic", "/plans/basic?ref=2"), "$5"),
                                         (link("Max"), "$99"))
    rows = await see(await collect(), "/rows")
    assert values(rows, "Plan") == ["Basic", "Pro", "Team", "Max"]


async def test_out_of_time_with_complete_lists_only_leaves_gaps(  # noqa: F811
        pool, shop, collect, see, monkeypatch):  # noqa: F811
    given = await collect()
    await pool.execute("UPDATE datasets SET status = 'queued' WHERE id = $1::uuid", given)
    await pool.execute("UPDATE dataset_pages SET status = 'waiting' WHERE found_by = 'row'")
    monkeypatch.setattr(dataset_runner, "MAX_SECONDS", 0)
    assert await dataset_runner.run_next()
    assert (await see(given))["limit_reached"] == "row_pages"


async def test_a_stated_address_needs_no_model(monkeypatch):
    monkeypatch.setattr(mapping.model, "configured", lambda: False)
    page = read(own("Pack", Repository="https://git.example/x/y"), LIST)
    job = mapping.Job("Packages", [{"name": "Repository", "description": ""}], False)
    row = await mapping.more_of(job, "s", "Pack", ["Repository"], page, "Pack")
    assert row["Repository"].value == "https://git.example/x/y"


async def test_a_list_with_few_of_the_columns_is_found_by_its_names(monkeypatch):
    page = read(cards("Ada", "Grace", "Alan"), LIST)
    keys = page.groups[0].keys
    name, role = (next(i for i, k in enumerate(keys) if k.endswith(e)) for e in (".name", ".role"))
    answers = [{"part": -1, "columns": {}}, {"part": 0, "columns": {"Name": name}},
               {"part": 0, "columns": {"Name": -1, "Role": role, "Email": -1, "Office": -1}}]

    async def ask(system, user, shape, size):
        return answers.pop(0)

    monkeypatch.setattr(mapping.model, "ask", ask)
    monkeypatch.setattr(mapping.model, "configured", lambda: True)
    job = mapping.Job("People", [{"name": n, "description": ""} for n in (
        "Name", "Role", "Email", "Office")], False, open_rows=True)
    rows, _ = await mapping.rows_of(job, "s", page, "")
    assert not answers and [{n: c.value for n, c in r.items()} for r in rows] == [
        {"Name": n, "Role": f"Role of {n}"} for n in ("Ada", "Grace", "Alan")]


async def test_a_list_says_which_gaps_could_be_filled(shop, make, see):  # noqa: F811
    shop.pages[LIST] = table((link("Basic"), "$5"), (link("Pro"), "$9"), ("Free", "$0"))
    given = (await make(columns=COLUMNS)).json()["id"]
    await dataset_runner.run_next()
    assert (await see(given))["rows_to_open"] == 2 and shop.read == [LIST]
    full = (await make(key="k2")).json()["id"]
    await dataset_runner.run_next()
    assert (await see(full))["rows_to_open"] == 0


async def test_opened_rows_are_not_offered_again(shop, collect, see):  # noqa: F811
    assert (await see(await collect()))["rows_to_open"] == 0
