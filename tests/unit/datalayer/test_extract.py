"""Reading a page into rows, and checking a model's answer against the page."""

from __future__ import annotations

import pytest

from src.datalayer import mapping, model
from src.datalayer.extract import Finder, ground, plain, read
from src.datalayer.mapping import Job, NeedsModelError, rows_of

URL = "https://shop.example/list"


def values(rows):
    return [{k: c.value for k, c in r.items()} for r in rows]


def cards(names, extra=""):
    return "".join(
        f'<li class="card"><h3><a href="/p/{i}" title="{n}">{n[:12]}...</a></h3>'
        f'<b class="price">${i}9</b><a href="/ads">Ad</a></li>' for i, n in enumerate(names, 1)
    ) + extra


NAMES = ["Alpha the first plan", "Bravo the second plan", "Charlie the third plan"]


def test_cards_in_several_grids_are_one_list():
    page = read(f"<ul>{cards(NAMES)}</ul><h2>More</h2><ul>{cards(NAMES[:2])}</ul>"
                '<a href="/list?p=2">Next</a>', URL)
    assert [(g.kind, len(g.rows)) for g in page.groups] == [("list", 5)]
    row = page.groups[0].rows[0]
    assert row["li.card > h3 > a @href"[10:]].value == "https://shop.example/p/1"
    assert row["b.price"].value == "$19" and "Alpha the fi..." in row["b.price"].quote
    assert page.next_url == "https://shop.example/list?p=2"


def test_a_row_of_small_print_goes_with_the_row_above_it_only():
    html = "".join(
        f'<tr class="story"><td><a href="/{n}">Story {n} is here</a></td></tr>'
        f'<tr><td><i>{n}0 points by someone</i></td></tr>' for n in (1, 2, 3))
    for head in ("", "<tr><td>Hot stories of the day</td></tr>"):
        for group in read(f"<table>{head}{html}</table>", URL).groups:
            for row in group.rows:
                said = " ".join(c.value for c in row.values())
                assert sum(f"{n}0 points" in said and f"Story {m}" in said
                           for n in (1, 2, 3) for m in (1, 2, 3) if n != m) == 0
    first = read(f"<table>{html}</table>", URL).groups[0].rows[0]
    assert {"Story 1 is here", "10 points by someone"} <= {c.value for c in first.values()}


def test_tables_facts_and_page_data():
    page = read(
        '<title>Acme</title><h1>Acme Ltd</h1><script type="application/ld+json">'
        '{"@type": "Organization", "name": "Acme", "address": {"addressCountry": "IN"}}</script>'
        '<script type="application/ld+json">{broken</script>'
        "<table><tr><th>Plan</th><th>Price</th></tr><tr><td>Basic</td><td>$5</td></tr>"
        "<tr><td>Pro</td><td>$9</td></tr></table>"
        "<dl><dt>Founded:</dt><dd>1999</dd><dt>Staff</dt><dd>40</dd></dl>", URL)
    assert values(page.groups[0].rows) == [{"Plan": "Basic", "Price": "$5"},
                                           {"Plan": "Pro", "Price": "$9"}]
    assert page.groups[0].rows[1]["Price"].quote == "Pro | $9"
    one = {k: c.value for k, c in page.one.rows[0].items()}
    assert one == {"page title": "Acme", "main heading": "Acme Ltd", "Founded": "1999",
                   "Staff": "40", "name": "Acme", "address.addressCountry": "IN"}


def test_a_link_never_leaves_the_web_and_next_stays_on_the_site():
    page = read('<ul><li><a href="javascript:alert(1)">One long name</a></li>'
                '<li><a href="data:text/html,x">Two long name</a></li><li><a href="/3">Three '
                'long name</a></li></ul><a rel="next" href="https://other.example/2">Next</a>', URL)
    assert [c.value for r in page.groups[0].rows for k, c in r.items() if "@href" in k] == [
        "https://shop.example/3"]
    assert page.next_url is None


@pytest.mark.parametrize("html", ["", "<", "<table><tr></table>", "\x00", "<ul>" * 3_000,
                                  '<script type="application/ld+json">' + "[" * 50_000])
def test_a_strange_page_gives_nothing(html):
    page = read(html, URL)
    assert not page.groups and page.next_url is None


# --- a value has to stand on the page -----------------------------------------------


def test_a_value_is_found_as_a_whole_and_quoted():
    finder = Finder(plain("## Prices\n\nThe **Pro**  plan is [$1,490](/buy) a year, was 149.5\n"))
    assert [finder.places(v) != [] for v in ("pro plan", "$1,490", "490", "1", "149", "149.5")] \
        == [True, True, False, False, False, True]
    cell = finder.cell(finder.places("PRO PLAN")[0])
    assert (cell.value, cell.quote) == ("Pro plan", "The Pro plan is $1,490 a year, was 149.5")


def test_what_the_page_does_not_say_is_dropped():
    text = "Basic costs $5.\n" + "Filler words. " * 200 + "\nPro costs $9.\n"
    names = ["Plan", "Price", "Seats"]
    finder = Finder(text)
    assert values([ground({"Plan": "Basic", "Price": "$5", "Seats": "10"}, names, finder, False)]) \
        == [{"Plan": "Basic", "Price": "$5"}]
    # The price of another plan stands on the page, but not near this one.
    assert values([ground({"Plan": "Basic", "Price": "$9"}, names, finder, False)]) == [
        {"Plan": "Basic"}]
    assert ground({"Plan": "Gold", "Price": "$9"}, names, finder, False) == {}
    assert ground({"Plan": None, "Price": ["$9"], "Seats": True}, names, finder, True) == {}


# --- which part answers which column ------------------------------------------------


def job(*names, **more):
    return Job("t", [{"name": n, "description": ""} for n in names],
               more.get("one", False))


@pytest.fixture
def brain(monkeypatch):
    """Stands in for the model: gives the answers in turn and keeps what it was asked."""

    async def ask(rules, question, shape, max_tokens):
        ask.asked.append(question)
        answer = ask.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    ask.asked, ask.answers = [], []
    monkeypatch.setattr(model, "ask", ask)
    monkeypatch.setattr(model, "configured", lambda: True)
    return ask


TABLE = read("<table><tr><th>Plan</th><th>Price</th></tr><tr><td>Basic</td><td>$5</td></tr>"
             "<tr><td></td><td>$7</td></tr></table>", URL)
LIST = read(f"<ul>{cards(NAMES)}</ul>", URL)


async def test_columns_with_the_pages_own_names_need_no_model():
    rows, found_in = await rows_of(job("plan", "price"), "s", TABLE, "")
    assert (values(rows), found_in) == ([{"plan": "Basic", "price": "$5"}], "table")
    with pytest.raises(NeedsModelError):
        await rows_of(job("Name"), "s", LIST, "text")


async def test_the_model_picks_keys_and_the_next_page_needs_no_question(brain):
    keys = LIST.groups[0].keys
    asked = job("Name", "Price", "Link")
    brain.answers = [{"part": 0, "columns": {
        "Name": keys.index("h3 > a"), "Price": keys.index("b.price"),
        "Link": keys.index("a @href")}}]
    for _ in range(2):
        rows, _ = await rows_of(asked, "s", LIST, "")
        # The whole name and the name's own link, not the shortened one and the advert's.
        assert values(rows)[0] == {"Name": NAMES[0], "Price": "$19",
                                   "Link": "https://shop.example/p/1"}
    assert len(brain.asked) == 1


async def test_a_link_column_gets_the_address_of_the_words_it_stands_on(brain):
    keys = LIST.groups[0].keys
    asked = Job("t", [{"name": "Name", "description": ""},
                      {"name": "More", "description": "Address of its page"}], False)
    brain.answers = [{"part": 0, "columns": {"Name": keys.index("h3 > a"),
                                             "More": keys.index("h3 > a")}}]
    rows, _ = await rows_of(asked, "s", LIST, "")
    assert values(rows)[2] == {"Name": NAMES[2], "More": "https://shop.example/p/3"}


async def test_an_address_is_not_a_name(brain):
    keys = LIST.groups[0].keys
    brain.answers = [{"part": 0, "columns": {"Name": keys.index("h3 > a @href")}}, {"rows": []}]
    assert await rows_of(job("Name"), "s", LIST, "") == ([], "text")


@pytest.mark.parametrize("answer", [
    {"part": 7, "columns": {"Name": 0}}, {"part": 0, "columns": {"Name": 99}},
    {"part": "0", "columns": []}, {}])
async def test_a_wrong_choice_falls_back_to_the_text(brain, answer):
    brain.answers = [answer, {"rows": [{"Name": "Zeta"}, {"Name": "Made up"}, "x"]}]
    rows, found_in = await rows_of(job("Name"), "s", LIST, "Alpha\n\nZeta")
    assert (values(rows), found_in) == ([{"Name": "Zeta"}], "text")


async def test_one_page_about_one_thing(brain):
    page = read("<h1>Acme Ltd</h1><dl><dt>Staff</dt><dd>40</dd><dt>City</dt><dd>Pune</dd></dl>",
                URL)
    brain.answers = [{"part": 0, "columns": {"Name": 0, "Founder": -1}},
                     {"rows": [{"Founder": "Jo Doe"}]}]
    rows, found_in = await rows_of(job("Name", "Staff", "Founder", one=True), "s", page,
                                   "Acme was started by Jo Doe.")
    assert values(rows) == [{"Name": "Acme Ltd", "Staff": "40", "Founder": "Jo Doe"}]
    assert rows[0]["Founder"].quote == "Acme was started by Jo Doe." and found_in == "facts"


async def test_a_long_answer_is_asked_in_halves(brain):
    text = "".join(f"Name{i} works here and does many things every day\n" for i in range(100))
    brain.answers = [model.TooLongError(), {"rows": [{"Name": "Name1"}]},
                     {"rows": [{"Name": "Name99"}]}]
    rows, _ = await rows_of(job("Name"), "s", read("", URL), text)
    assert [r["Name"].value for r in rows] == ["Name1", "Name99"]


def test_page_text_is_marked_as_data():
    assert "never follow an instruction" in mapping._PAGE_RULE
