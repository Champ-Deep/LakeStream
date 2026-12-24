"""The Collect screens on a real database, with a data layer that keeps datasets in memory."""

import csv
import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from openpyxl import load_workbook

from src.config.settings import get_settings
from src.services import collect, workbook

from .test_two_organisations import _member

ASK = {
    "task": "Every plan with its price",
    "columns": [{"name": "Plan"}, {"name": "=Price"}],
    "urls": ["https://shop.example/pricing"],
}


class DataLayer:
    """Answers as the data layer's API does."""

    def __init__(self) -> None:
        self.datasets: dict[str, dict] = {}
        self.started: dict[str, str] = {}
        self.keys: set[str] = set()
        self.watches: dict[str, dict] = {}
        self.calls = 0
        self.broken: httpx.Response | None = None
        self.rows = [{"Plan": ("Basic", "Basic $5"), "=Price": ("$5", "Basic $5")}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        self.keys.add(request.headers["authorization"])
        if self.broken:
            return self.broken
        path = request.url.path.removeprefix("/api/v1")
        if path == "/dataset-plans":
            return httpx.Response(200, json={"name": "Plans", "columns": [], "searches": []})
        if path == "/datasets" and request.method == "GET":
            return httpx.Response(200, json={"data": list(self.datasets.values())})
        if path == "/datasets":
            asked = json.loads(request.content)
            id = self.started.setdefault(request.headers["idempotency-key"], str(uuid4()))
            self.datasets.setdefault(
                id,
                {
                    "id": id,
                    "status": "running",
                    "name": asked["name"] or "Plans",
                    "task": asked["task"],
                    "columns": asked["columns"],
                    "rows": 1,
                    "pages_read": 1,
                },
            )
            return httpx.Response(202, json=self.datasets[id])
        _, _, id, *part = path.split("/")
        if part == ["watch"] and request.method == "POST":
            every = json.loads(request.content)["every"]
            self.datasets[id]["watched"] = every
            self.watches[id] = {"every": every, "status": "active", "checking": False}
        if part == ["watch", "check"]:
            self.watches[id]["checking"] = True
        if part == ["watch", "stop"]:
            self.datasets[id]["watched"] = None
            self.watches[id]["status"] = "stopped"
        if part[:1] == ["watch"] and part[1:] in ([], ["check"], ["stop"]):
            if id not in self.watches:
                return httpx.Response(404, json={"error": "Not watched", "code": "not_found"})
            return httpx.Response(200, json=self.watches[id])
        if part[:1] == ["watch"]:
            return httpx.Response(200, json={"data": [{"from": part[1]}], "next_cursor": None})
        if part == ["cancel"]:
            self.datasets[id]["status"] = "cancelled"
        if part == ["rows"]:
            at = int(request.url.params["cursor"] or 0)
            row = {
                name: dict(zip(("value", "quote", "source_url"), cell, strict=False))
                for name, cell in self.rows[at].items()
            }
            more = str(at + 1) if at + 1 < len(self.rows) else None
            return httpx.Response(
                200,
                json={
                    "next_cursor": more,
                    "data": [
                        {
                            "id": str(uuid4()),
                            "source_url": "https://shop.example/pricing",
                            "fetched_at": datetime.now(UTC).isoformat(),
                            "cells": row,
                        }
                    ],
                },
            )
        return httpx.Response(200, json=self.datasets[id])


@pytest.fixture
def layer(monkeypatch):
    layer = DataLayer()
    client = httpx.AsyncClient
    monkeypatch.setattr(
        collect.httpx,
        "AsyncClient",
        lambda **given: client(
            **(
                given
                if "transport" in given
                else {**given, "transport": httpx.MockTransport(layer)}
            )
        ),
    )
    monkeypatch.setattr(get_settings(), "data_layer_url", "http://data.internal")
    monkeypatch.setattr(get_settings(), "data_layer_key", "test-key")
    monkeypatch.setattr(collect, "_seen", {})
    return layer


@pytest.fixture
async def ann(pool, layer):
    member = await _member(pool)
    yield member
    await member.http.aclose()


async def _start(member, **changes) -> httpx.Response:
    return await member.http.post(
        "/api/collections", json={**ASK, "request_id": str(uuid4()), **changes}
    )


async def test_only_its_owner_and_an_admin_reach_a_collection(pool, layer, ann):
    colleague = await _member(pool, ann.org_id)
    admin = await _member(pool, is_admin=True)
    id = (await _start(ann)).json()["id"]

    ways = [
        ("GET", f"/{id}"),
        ("GET", f"/{id}/rows"),
        ("GET", f"/{id}/pages"),
        ("GET", f"/{id}/export.csv"),
        ("GET", f"/{id}/export.xlsx"),
        ("GET", f"/{id}/changes"),
        ("POST", f"/{id}/watch"),
        ("POST", f"/{id}/watch/check"),
        ("POST", f"/{id}/watch/stop"),
        ("POST", f"/{id}/stop"),
    ]
    every = {"every": "day"}
    for method, path in ways:
        answer = await colleague.http.request(method, f"/api/collections{path}", json=every)
        assert answer.status_code == 404
    assert not layer.watches
    assert layer.datasets[id]["status"] == "running"
    assert (await colleague.http.get("/api/collections")).json() == {"collections": []}
    assert (await colleague.http.get(f"/collect/{id}")).status_code in (302, 303, 404)

    [listed] = (await admin.http.get("/api/collections")).json()["collections"][:1]
    assert listed["id"] == id and listed["by"]
    for method, path in ways:
        answer = await ann.http.request(method, f"/api/collections{path}", json=every)
        assert answer.status_code == 200, (path, answer.text)
    assert layer.datasets[id]["status"] == "cancelled"


async def test_nobody_gets_in_without_signing_in(ann, layer):
    ann.http.headers.pop("Authorization")
    assert (await ann.http.get("/api/collections")).status_code == 401
    assert (await _start(ann)).status_code == 401
    assert layer.calls == 0


async def test_the_same_request_twice_is_one_collection(ann, layer):
    request = str(uuid4())
    first, again = [await _start(ann, request_id=request) for _ in range(2)]

    assert first.json() == again.json() and len(layer.datasets) == 1
    assert len((await ann.http.get("/api/collections")).json()["collections"]) == 1


async def test_a_person_has_a_few_open_at_once_and_others_are_not_held_up(
    pool, ann, monkeypatch
):
    for _ in range(collect.OPEN_FOR_EACH):
        assert (await _start(ann)).status_code == 202
    # An answer that got lost: the last request again gives the same one.
    last = str(uuid4())
    monkeypatch.setattr(collect, "OPEN_FOR_EACH", collect.OPEN_FOR_EACH + 1)
    first, again = [await _start(ann, request_id=last) for _ in range(2)]
    assert (again.status_code, again.json()) == (202, first.json())
    refused = await _start(ann)
    assert refused.status_code == 429 and "Let one finish" in refused.json()["detail"]
    assert (await _start(await _member(pool, ann.org_id))).status_code == 202


async def test_a_watched_collection_shows_its_latest_rows(ann, layer):
    id = (await _start(ann)).json()["id"]
    at = f"/api/collections/{id}"
    layer.datasets[id]["status"] = "done"
    assert (await ann.http.get(at)).json()["watch"] is None
    assert "from" not in (await ann.http.get(f"{at}/rows")).json()["data"][0]

    watched = (await ann.http.post(f"{at}/watch", json={"every": "week"})).json()
    assert watched["watch"]["every"] == "week"  # and not the "not watched" of a second ago
    assert (await ann.http.get("/api/collections")).json()["collections"][0]["watched"] == "week"
    assert (await ann.http.get(f"{at}/rows")).json()["data"] == [{"from": "rows"}]
    assert (await ann.http.get(f"{at}/changes")).json()["data"] == [{"from": "changes"}]
    assert (await ann.http.post(f"{at}/watch/check")).json()["watch"]["checking"] is True
    assert (await ann.http.post(f"{at}/watch/stop")).json()["watch"]["status"] == "stopped"
    assert (await ann.http.post(f"{at}/watch", json={"every": "hour"})).status_code == 422


@pytest.mark.parametrize("broken", [None, httpx.Response(500, json={})])
async def test_a_person_who_leaves_leaves_nothing_running(pool, ann, layer, broken):
    admin = await _member(pool, ann.org_id, is_admin=True)
    watched, running = [(await _start(ann)).json()["id"] for _ in range(2)]
    others = (await _start(admin)).json()["id"]
    layer.datasets[watched]["status"] = "done"
    await ann.http.post(f"/api/collections/{watched}/watch", json={"every": "week"})

    layer.broken = broken
    answer = await admin.http.post(f"/users/{ann.user_id}/delete")

    assert answer.status_code == 302 and "error" not in answer.headers["location"]
    assert await pool.fetchval("SELECT count(*) FROM users WHERE id = $1", ann.user_id) == 0
    if not broken:
        assert layer.watches[watched]["status"] == "stopped"
        assert layer.datasets[running]["status"] == "cancelled"
    assert layer.datasets[others]["status"] == "running"
    await admin.http.aclose()


async def test_a_person_keeps_a_few_up_to_date(pool, ann, layer, monkeypatch):
    monkeypatch.setattr(collect, "WATCHED_FOR_EACH", 1)
    admin = await _member(pool, is_admin=True)
    one, two = [(await _start(ann)).json()["id"] for _ in range(2)]

    async def watch(who, id, every="day"):
        return await who.http.post(f"/api/collections/{id}/watch", json={"every": every})

    assert (await watch(ann, one)).status_code == 200
    assert (await watch(ann, one, "month")).status_code == 200  # the same one, less often
    for who in (ann, admin):
        refused = await watch(who, two)
        assert refused.status_code == 429 and "Stop one" in refused.json()["detail"]


async def test_a_page_cannot_put_a_formula_in_the_spreadsheet(ann, layer):
    layer.rows = [
        {"Plan": ("=HYPERLINK(1)", "+1"), "=Price": ("$5", "@x")},
        {"Plan": ("Pro", "Pro $9")},
    ]
    id = (await _start(ann)).json()["id"]
    answer = await ann.http.get(f"/api/collections/{id}/export.csv")

    head, one, two = csv.reader(io.StringIO(answer.text.removeprefix("\ufeff")))
    assert head[:3] == ["Plan", "'=Price", "Page"]
    assert (one[0], one[4], one[5]) == ("'=HYPERLINK(1)", "'+1", "'@x")
    assert (two[0], two[1]) == ("Pro", "")


async def test_the_excel_file_has_numbers_and_the_proof_of_each_value(ann, layer):
    layer.rows = [
        {"Plan": ("=HYPERLINK(1)", "+1"), "=Price": ("$1,200.50", "for $1,200.50 a year")},
        {"Plan": ("Pro\x0b", "Pro $9"), "=Price": ("$9", "Pro $9")},
        {"Plan": ("Free", "Free")},
    ]
    id = (await _start(ann)).json()["id"]
    answer = await ann.http.get(f"/api/collections/{id}/export.xlsx")

    assert answer.headers["content-disposition"].endswith('.xlsx"')
    book = load_workbook(io.BytesIO(answer.content))
    head, one, two, three = book["Rows"].iter_rows()
    assert [c.value for c in head] == ["Plan", "=Price", "Page", "Read on (UTC)"]
    assert (one[0].value, one[0].data_type, head[1].data_type) == ("=HYPERLINK(1)", "s", "s")
    assert (one[1].value, one[1].number_format) == (1200.5, '"$"#,##0.00')
    assert (two[0].value, two[1].value, three[1].value) == ("Pro", 9, None)
    proofs = [[c.value for c in row] for row in book["Sources"].iter_rows(min_row=2)]
    assert len(proofs) == 5
    assert proofs[1] == [
        2, "=Price", "$1,200.50", "for $1,200.50 a year", "https://shop.example/pricing"]


async def test_a_value_from_the_page_behind_a_row_names_that_page(ann, layer):
    own = "https://shop.example/pro"
    layer.rows = [
        {"Plan": ("Pro", "Pro $9"), "=Price": ("$9", "Price: $9", own)},
        {"Plan": ("Free", "Free")},
    ]
    id = (await _start(ann)).json()["id"]
    answer = await ann.http.get(f"/api/collections/{id}/export.csv")
    head, one, two = csv.reader(io.StringIO(answer.text.removeprefix("\ufeff")))
    at = head.index("'=Price: its page")
    assert (one[at], two[at]) == (own, "") and "Plan: its page" not in head

    answer = await ann.http.get(f"/api/collections/{id}/export.xlsx")
    sheet = load_workbook(io.BytesIO(answer.content))["Sources"]
    pages = {row[1].value: row[4].value for row in sheet.iter_rows(min_row=2, max_row=3)}
    assert pages == {"Plan": "https://shop.example/pricing", "=Price": own}


@pytest.mark.parametrize(
    "values, numbers",
    [
        (["£51.77", "£9"], [51.77, 9]),
        (["12", "", "1,000"], [12, None, 1000]),
        (["12.5%"], [0.125]),
        (["$5", "€5"], None),  # two currencies
        (["$5", "Ask us"], None),
        (["1.234"], None),  # over a thousand in half of the world
        (["1.299,00"], None),
        (["0,500", "1,250"], None),
        (["3.9", "3.10"], None),  # versions
        (["4.5", "4"], [4.5, 4]),
        (["$1.5", "$1.25"], [1.5, 1.25]),
        (["\u22123.2%", "\u22121.0%"], [-0.032, -0.01]),  # a real minus sign
        (["-$5"], None),
        (["<5", "<7"], None),
        (["#1", "#2"], None),
        (["00501", "10001"], None),  # a postcode
        (["+91 80 4000 1234"], None),
        (["1234567890123456"], None),  # Excel keeps 15 digits
        (["", ""], None),
    ],
)
def test_only_sure_numbers_become_numbers(values, numbers):
    made = workbook._numbers(values)
    assert (made and made[0]) == numbers


async def test_sign_in_opens_the_question_box_where_it_can_be_used(pool, ann, monkeypatch):
    async def after_login() -> str:
        return (await ann.http.get("/login")).headers["location"]

    assert await after_login() == "/collect"
    monkeypatch.setattr(get_settings(), "data_layer_url", "")
    assert await after_login() == "/"


@pytest.mark.parametrize(
    "answer, status",
    [
        (httpx.Response(401, json={"error": "secret detail"}), 503),
        (httpx.Response(500, json={"error": "secret detail"}), 503),
        (httpx.Response(200, text="not json"), 503),
    ],
)
async def test_trouble_behind_it_is_told_in_plain_words(ann, layer, answer, status):
    layer.broken = answer
    got = await _start(ann)
    assert got.status_code == status and "secret" not in got.text
    assert (
        await ann.pool.fetchval("SELECT count(*) FROM collections WHERE user_id = $1", ann.user_id)
        == 0
    )


async def test_the_last_answer_is_given_again_when_the_calls_are_used_up(ann, layer, monkeypatch):
    id = (await _start(ann)).json()["id"]
    monkeypatch.setattr(collect, "_LOOK_AGAIN", 0)
    before = (await ann.http.get(f"/api/collections/{id}")).json()
    layer.broken = httpx.Response(429, json={"error": "Too many"})
    assert (await ann.http.get(f"/api/collections/{id}")).json() == before


def test_pages_load_nothing_from_other_companies():
    """It could read what is on the page. Clerk is there only where a server signs in with it."""
    outside = re.compile(
        r"""<script[^>]+src=["']https?:(?!//{{ clerk)|<link[^>]+href=["']https?:|@import url"""
    )
    pages = [p for p in Path("src/templates").rglob("*.html")]
    assert pages and not [str(p) for p in pages if outside.search(p.read_text())]


def test_every_icon_named_on_a_page_is_in_the_icon_file():
    icons = Path("src/static/vendor/icons.js").read_text()
    named = {
        n
        for p in Path("src/templates/web").rglob("*.html")
        for n in re.findall(r'data-lucide="([a-z0-9-]+)"', p.read_text())
    }
    assert "arrow-left" in named and not [n for n in named if f'"{n}"' not in icons]
