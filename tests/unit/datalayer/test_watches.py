"""Reading a dataset again, and what is then called new, changed or gone."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.datalayer import dataset_runner, keys, watches
from src.datalayer.compare import EVERYWHERE, Seen, compare, key_columns

from .test_api import engine, fits, refused  # noqa: F401
from .test_datasets import make, table, web  # noqa: F401
from .test_mcp import call, use  # noqa: F401

PLANS = "https://shop.example/plans"


# --- comparing two readings ------------------------------------------------------------


def row(name, price="$5", url=PLANS, found_in="table", missed=0):
    cells = {"Plan": name, "Price": price}
    return Seen({c: {"value": v, "quote": v} if v else None for c, v in cells.items()},
                found_in, url, name, missed)


def told(known, now, open_before=(), open_now=()):
    d = compare(["Plan", "Price"], ["Plan"], known, now, set(open_before), set(open_now))
    return {k: [r.cells["Plan"]["value"] for r in getattr(d, k)]
            for k in ("added", "gone", "unconfirmed", "quiet")} | {
        "changed": [(n.cells["Plan"]["value"], names) for _, n, names in d.changed]}


def test_new_changed_and_gone():
    got = told([row("Basic"), row("Pro"), row("Team")],
               [row("Pro", "$9"), row("Basic"), row("Solo")])
    assert got == {"added": ["Solo"], "gone": ["Team"], "unconfirmed": [], "quiet": [],
                   "changed": [("Pro", ["Price"])]}


def test_a_value_that_is_missing_is_no_change():
    assert told([row("Basic")], [row("Basic", None)])["changed"] == []


@pytest.mark.parametrize("open_now", [{"shop.example"}, {EVERYWHERE}])
def test_a_row_is_not_gone_when_its_site_was_not_read_to_the_end(open_now):
    got = told([row("Basic"), row("Pro")], [row("Basic")], open_now=open_now)
    assert (got["gone"], got["unconfirmed"]) == ([], ["Pro"])


def test_a_row_that_a_model_read_has_to_be_missed_twice():
    known = [row("Basic", found_in="text"), row("Pro", found_in="text")]
    got = told(known, known[:1])
    assert (got["gone"], got["unconfirmed"]) == ([], ["Pro"])
    known[1] = row("Pro", found_in="text", missed=1)
    assert told(known, known[:1])["gone"] == ["Pro"]


def test_most_of_a_site_gone_at_once_has_to_be_seen_twice():
    known = [row(str(i) + "x") for i in range(8)]
    assert told(known, known[:3])["gone"] == []
    assert len(told(known, known[:3])["gone"]) == 5  # missed is counted on the known rows
    known = [row(str(i) + "x") for i in range(8)]
    assert len(told(known, known[:4])["gone"]) == 4


def test_rows_beyond_the_old_end_are_not_news():
    got = told([row("Basic")], [row("Basic"), row("Pro")], open_before={EVERYWHERE})
    assert (got["added"], got["quiet"]) == ([], ["Pro"])


def test_the_key_is_what_tells_rows_apart():
    assert key_columns(["Plan", "Price"], [row("A"), row("B")]) == ["Plan"]
    assert key_columns(["Price", "Plan"], [row("A"), row("B")]) == ["Plan"]
    assert key_columns(["Plan", "Price"], [row("A", "low"), row("A", "high")]) == ["Plan", "Price"]
    assert key_columns(["Plan", "Price"], [row("A", "$1"), row("A", "$2")]) == ["Plan"]


# --- the whole way ---------------------------------------------------------------------


@pytest.fixture
def ask(client):
    async def send(given, part="", method="get", **body):
        resp = await client.request(
            method, f"/api/v1/datasets/{given}/watch{part}", json=body or None,
            headers={"Idempotency-Key": "k"} if method == "post" else {})
        assert resp.status_code == 200, resp.text
        fits({"/rows": "DatasetWatchRowList", "/changes": "DatasetWatchChangeList",
              "/checks": "DatasetWatchCheckList"}.get(part, "DatasetWatch"), resp.json())
        return resp.json()
    return send


@pytest.fixture
async def watched(pool, web, make, ask):  # noqa: F811
    web.pages = {PLANS: table(("Basic", "$5"), ("Pro", "$9"), ("Team", "$20"))}
    given = (await make()).json()["id"]
    await dataset_runner.run_next()
    await ask(given, method="post", every="day")
    return given


async def again(pool, given):
    """The day has passed: one whole check."""
    await pool.execute("UPDATE watches SET next_at = now() WHERE dataset_id = $1::uuid", given)
    await watches.tick()
    assert await dataset_runner.run_next() is True
    await watches.tick()


def values(rows, column="Plan"):
    return [r["cells"][column]["value"] for r in rows["data"]]


async def test_a_watched_dataset_tells_what_changed(pool, client, web, ask, watched):  # noqa: F811
    first = await ask(watched)
    assert (first["every"], first["status"], first["rows"], first["pages"]) == (
        "day", "active", 3, 1)
    assert first["last_check"] is None and first["key_columns"] == ["Plan"]
    ahead = datetime.fromisoformat(first["next_check_at"]) - datetime.now(UTC)
    assert 23 < ahead.total_seconds() / 3600 < 25

    await watches.tick()  # not due yet
    assert await dataset_runner.run_next() is False
    web.pages[PLANS] = table(("Solo", "$1"), ("Basic", "$5"), ("Pro", "$12"))
    await again(pool, watched)
    assert values(await ask(watched, "/rows")) == ["Solo", "Basic", "Pro"]
    news = (await ask(watched, "/changes"))["data"]
    assert [(c["kind"], c["columns"]) for c in news] == [
        ("added", []), ("changed", ["Price"]), ("gone", [])]
    assert news[1]["before"]["Price"]["value"] == "$9"
    assert news[1]["after"]["Price"] == {"value": "$12", "quote": "Pro | $12"}
    assert (news[0]["before"], news[2]["after"]) == (None, None)
    check, = (await ask(watched, "/checks"))["data"]
    assert [check[k] for k in ("problem", "rows", "added", "changed", "gone", "unconfirmed")] == [
        None, 3, 1, 1, 1, 0]
    assert (await ask(watched))["last_check"] == check

    await again(pool, watched)
    assert len((await ask(watched, "/changes"))["data"]) == 3  # nothing new, nothing said twice

    # The checks themselves are not datasets of the caller.
    listed = (await client.get("/api/v1/datasets")).json()["data"]
    assert [(d["id"], d["watched"]) for d in listed] == [(watched, "day")]
    run = await pool.fetchval("SELECT id FROM datasets WHERE watch_of IS NOT NULL LIMIT 1")
    assert (await client.get(f"/api/v1/datasets/{run}")).status_code == 404


async def test_pages_of_changes_and_rows(pool, web, client, ask, watched):  # noqa: F811
    web.pages[PLANS] = table(*((f"P{i}", "$1") for i in range(5)))
    await again(pool, watched)
    for part, total in (("/changes", 8), ("/rows", 5)):
        seen, cursor = [], ""
        while cursor is not None:
            page = (await client.get(f"/api/v1/datasets/{watched}/watch{part}",
                                     params={"limit": 3, "cursor": cursor})).json()
            seen += [r["id"] for r in page["data"]]
            cursor = page["next_cursor"]
        assert len(seen) == len(set(seen)) == total


async def test_a_closed_page_is_a_problem_and_no_news(pool, web, ask, watched):  # noqa: F811
    web.pages[PLANS] = 403
    for _ in range(watches.MAX_FAILURES):
        await again(pool, watched)
    now = await ask(watched)
    assert (now["status"], now["problem"], now["rows"]) == ("stopped", "no_rows", 3)
    assert {c["problem"] for c in (await ask(watched, "/checks"))["data"]} == {"no_rows"}
    assert (await ask(watched, "/changes"))["data"] == []

    web.pages[PLANS] = table(("Basic", "$6"), ("Pro", "$9"), ("Team", "$20"))
    assert (await ask(watched, method="post", every="week"))["status"] == "active"
    await again(pool, watched)
    assert [c["columns"] for c in (await ask(watched, "/changes"))["data"]] == [["Price"]]


async def test_a_value_that_went_missing_keeps_its_last_one(pool, web, ask, watched):  # noqa: F811
    web.pages[PLANS] = table(("Basic", ""), ("Pro", "$9"), ("Team", "$20"))
    await again(pool, watched)
    assert values(await ask(watched, "/rows"), "Price") == ["$5", "$9", "$20"]
    assert (await ask(watched, "/changes"))["data"] == []


async def test_check_now_and_stop(client, pool, web, ask, watched):  # noqa: F811
    assert (await ask(watched, "/check", "post"))["checking"] is True  # due counts too
    await watches.tick()
    assert (await ask(watched))["checking"] is True
    await ask(watched, "/check", "post")  # one is under way: nothing more to do
    await dataset_runner.run_next()
    await watches.tick()
    resp = await client.post(f"/api/v1/datasets/{watched}/watch/check",
                             headers={"Idempotency-Key": "k"})
    refused(resp, 429, "rate_limited")
    assert resp.headers["retry-after"] == "600"

    await pool.execute("UPDATE watches SET next_at = now()")
    await watches.tick()
    stopped = await ask(watched, "/stop", "post")
    assert (stopped["status"], stopped["problem"], stopped["checking"]) == ("stopped", None, False)
    assert stopped["next_check_at"] is None
    assert await dataset_runner.run_next() is False  # the check that was waiting is off too
    await ask(watched, "/stop", "post")
    assert [a["action"] for a in await pool.fetch(
        "SELECT action FROM audit WHERE action LIKE 'dataset.%watch' ORDER BY at")] == [
        "dataset.watch", "dataset.unwatch"]
    refused(await client.post(f"/api/v1/datasets/{watched}/watch/check",
                              headers={"Idempotency-Key": "k"}), 400, "invalid_request")


async def test_what_cannot_be_watched(monkeypatch, client, web, make, watched):  # noqa: F811
    async def start(given):
        return await client.post(f"/api/v1/datasets/{given}/watch", json={},
                                 headers={"Idempotency-Key": "k"})

    waiting = (await make()).json()["id"]
    refused(await start(waiting), 400, "invalid_request")
    refused(await client.get(f"/api/v1/datasets/{waiting}/watch"), 404, "not_found")
    refused(await client.get("/api/v1/datasets/none/watch"), 404, "not_found")
    await dataset_runner.run_next()
    monkeypatch.setattr(watches, "MAX_WATCHES", 1)
    refused(await start(waiting), 429, "rate_limited")
    monkeypatch.setattr(watches, "MAX_WATCHES", 3)
    assert (await start(waiting)).status_code == 200
    web.pages = {}
    empty = (await make()).json()["id"]
    await dataset_runner.run_next()
    refused(await start(empty), 400, "invalid_request")


async def test_a_watch_belongs_to_its_product(client, watched):
    other, _ = await keys.create_key("harbinger", list(keys.SCOPES))
    as_other = {"Authorization": f"Bearer {other}", "Idempotency-Key": "k"}
    for part in ("", "/rows", "/changes", "/checks"):
        refused(await client.get(f"/api/v1/datasets/{watched}/watch{part}", headers=as_other),
                404, "not_found")
    for part in ("", "/check", "/stop"):
        refused(await client.post(f"/api/v1/datasets/{watched}/watch{part}", headers=as_other,
                                  json={} if part == "" else None), 404, "not_found")


async def test_an_empty_post_needs_no_length(client, watched):
    request = client.build_request("POST", f"/api/v1/datasets/{watched}/watch/stop",
                                   headers={"Idempotency-Key": "k"})
    del request.headers["content-length"]
    assert (await client.send(request)).status_code == 200


async def test_no_key_no_checks(pool, ask, watched):
    owner = await pool.fetchval("SELECT product FROM datasets LIMIT 1")
    await pool.execute("UPDATE api_keys SET revoked_at = now() WHERE product = $1", owner)
    await pool.execute("UPDATE watches SET next_at = now()")
    await watches.tick()
    assert await dataset_runner.run_next() is False
    left = await pool.fetchrow("SELECT status, problem FROM watches")
    assert tuple(left) == ("stopped", "no_key")


async def test_old_watches_are_cleared(pool, web, ask, watched):  # noqa: F811
    web.pages[PLANS] = table(("Basic", "$5"), ("Pro", "$9"))
    await again(pool, watched)
    await pool.execute("UPDATE datasets SET finished_at = now() - interval '40 days' "
                       "WHERE id = $1::uuid", watched)
    await dataset_runner.clear_old_datasets()
    await watches.clear_old_watches()
    assert len(values(await ask(watched, "/rows"))) == 2  # a watch outlives its dataset's rows
    await again(pool, watched)
    assert (await ask(watched, "/checks"))["data"][0]["problem"] is None

    await pool.execute("UPDATE watch_changes SET at = now() - interval '91 days'")
    await pool.execute("UPDATE watch_rows SET gone_at = now() - interval '91 days' "
                       "WHERE gone_at IS NOT NULL")
    await watches.clear_old_watches()
    assert await pool.fetchval("SELECT count(*) FROM watch_rows") == 2
    assert await pool.fetchval("SELECT count(*) FROM watch_changes") == 0

    await ask(watched, "/stop", "post")
    await pool.execute("UPDATE watches SET stopped_at = now() - interval '31 days'")
    await watches.clear_old_watches()
    for name in ("watches", "watch_rows", "watch_checks"):
        assert await pool.fetchval(f"SELECT count(*) FROM {name}") == 0


async def test_an_agent_watches_after_a_yes(use, watched, pool):  # noqa: F811
    async def told(name, **given):
        result, is_error = await use(name, **given)
        assert not is_error, result
        return result

    preview = await told("watch_dataset", id=watched, every="week")
    assert await pool.fetchval("SELECT every FROM watches") == "day"
    done = await told("watch_dataset", id=watched, every="week", confirm=True,
                     idempotency_key=preview["idempotency_key"])
    assert done["result"]["every"] == "week"
    assert (await told("get_dataset_watch", id=watched))["status"] == "active"
    assert len((await told("get_watched_rows", id=watched))["data"]) == 3
    assert (await told("get_dataset_changes", id=watched))["data"] == []
    assert (await told("get_dataset_checks", id=watched))["data"] == []
    for name in ("check_dataset_now", "stop_dataset_watch"):
        preview = await told(name, id=watched)
        done = await told(name, id=watched, confirm=True,
                         idempotency_key=preview["idempotency_key"])
        assert done["done"] is True
    assert await pool.fetchval("SELECT status FROM watches") == "stopped"
