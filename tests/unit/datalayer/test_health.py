"""Health scores and reports of wrong records. Treg is faked."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx
import pytest

from src.datalayer import health, keys, lookups, spend
from tests.unit.datalayer.test_api import engine, fits, refused, site  # noqa: F401
from tests.unit.datalayer.test_lookups import ASK, FOUND, cap, fake, look  # noqa: F401

BOUNCED = health.address_uid(FOUND["email"])


async def tell(client, idem="r1", **body):
    return await client.post("/api/v1/record-reports", json={"problem": "hard_bounce"} | body,
                             headers={"Idempotency-Key": idem})


def test_the_address_id_is_the_contracts_worked_example():
    assert health.address_uid(" Asha@ACME.example ") == "per_e35ebda5499ae225fc8d48957d624c1c"


@pytest.mark.parametrize("by", ["lookup_id", "address_uid"])
async def test_a_bounce_flags_every_copy_and_stops_the_cache(pool, client, cap, fake, by):  # noqa: F811
    first = (await look(client)).json()
    other, _ = await keys.create_key("harbinger", list(keys.SCOPES))
    theirs = {"Authorization": f"Bearer {other}"}
    copy = (await look(client, "k2", **theirs)).json()
    assert copy["from_cache"] and copy["flagged"] is None

    resp = await tell(client, **{by: first["id"] if by == "lookup_id" else BOUNCED})
    assert resp.status_code == 201
    fits("RecordReport", resp.json())
    assert resp.json()["lookups_flagged"] == 1  # not 2: the other product's stays private
    for lookup, headers in ((first, {}), (copy, theirs)):
        got = (await client.get(f"/api/v1/lookups/{lookup['id']}", headers=headers)).json()
        fits("Lookup", got)
        assert got["flagged"] == "hard_bounce"

    # Asked again, it is bought once more. The same dead address arrives flagged, and
    # from then on it comes back flagged and free.
    again = (await look(client, "k3")).json()
    assert not again["from_cache"] and again["flagged"] == "hard_bounce" and len(fake.calls) == 2
    third = (await look(client, "k4")).json()
    assert third["from_cache"] and third["flagged"] == "hard_bounce" and third["cost_usd"] == 0
    assert len(fake.calls) == 2
    row = await pool.fetchrow("SELECT * FROM audit WHERE action = 'record_report.create'")
    assert (row["outcome"], row["reason"], row["counts"]) == (
        "ok", "hard_bounce", {"lookups_flagged": 2})
    assert BOUNCED not in str(dict(row))


async def test_a_better_answer_after_a_bounce_is_kept(client, cap, fake):  # noqa: F811
    await look(client)
    await tell(client, address_uid=BOUNCED)
    fake.answer = fake.paid({"email": "a.rao@acme.example"})
    assert (await look(client, "k2")).json()["flagged"] is None
    again = (await look(client, "k3")).json()
    assert again["output"]["email"] == "a.rao@acme.example" and again["flagged"] is None
    assert len(fake.calls) == 2


@pytest.mark.parametrize("kind, answer", [
    ("person", {"full_name": "Someone Else", "title": "CFO"}),
    ("phone", {"phone": "+10000000000"}),
])
async def test_a_wrong_person_sold_again_arrives_flagged(client, cap, fake, kind, answer):  # noqa: F811
    fake.answer = fake.paid(answer)
    body = ASK | {"kind": kind}
    lookup = (await look(client, body=body)).json()["id"]
    await tell(client, problem="wrong_person", lookup_id=lookup)
    for i in range(3):
        assert (await look(client, f"n{i}", body)).json()["flagged"] == "wrong_person"
    assert len(fake.calls) == 2


async def test_an_answer_stored_during_a_report_is_not_missed(pool, client, cap, fake):  # noqa: F811
    async with pool.acquire() as conn, conn.transaction():
        await health.hold_reports(conn, exclusive=True)  # a report is half done
        buying = asyncio.create_task(look(client))
        await asyncio.sleep(0.3)
        assert not buying.done()
        await conn.execute(
            "INSERT INTO record_reports (product, key_id, idempotency_key, body_hash, problem, "
            "address_uid, lookups_flagged) SELECT 'champsets', id, 'x', '', 'hard_bounce', $1, 0 "
            "FROM api_keys LIMIT 1", BOUNCED)
    assert (await buying).json()["flagged"] == "hard_bounce"


async def test_an_erased_answer_is_reported_by_its_address(pool, client, cap, fake):  # noqa: F811
    old = (await look(client)).json()["id"]
    await pool.execute("UPDATE lookups SET fetched_at = fetched_at - interval '31 days'")
    await lookups.clear_old_answers()
    resp = await tell(client, lookup_id=old)
    refused(resp, 400, "invalid_request", "lookup_id")
    assert "address_uid" in resp.json()["error"]


async def test_a_bounce_also_flags_the_check_that_called_it_valid(client, cap, fake):  # noqa: F811
    fake.answer = fake.paid({"valid": True})
    body = {"kind": "email_check", "input": {"email": "Asha.Rao@acme.example"},
            "max_cost_usd": 0.1}
    checked = (await look(client, body=body)).json()
    await tell(client, address_uid=BOUNCED)
    got = (await client.get(f"/api/v1/lookups/{checked['id']}")).json()
    assert got["flagged"] == "hard_bounce"


async def test_a_slow_check_can_be_found_by_its_address(client, cap, fake):  # noqa: F811
    fake.answer = lambda _: httpx.Response(202, json={}, headers={"x-treg-call-id": "c1"})
    body = {"kind": "email_check", "input": {"email": FOUND["email"]}, "max_cost_usd": 0.1}
    lookup = (await look(client, body=body)).json()["id"]
    fake.answer = lambda _: httpx.Response(200, json={
        "output": {"valid": True}, "_treg": {}, "charged_micro": 10})
    await client.get(f"/api/v1/lookups/{lookup}")
    assert (await tell(client, address_uid=BOUNCED)).json()["lookups_flagged"] == 1


async def test_a_wrong_phone_owner_is_flagged_by_its_lookup(client, cap, fake):  # noqa: F811
    fake.answer = fake.paid({"phone": "+10000000000"})
    body = ASK | {"kind": "phone"}
    lookup = (await look(client, body=body)).json()["id"]
    refused(await tell(client, lookup_id=lookup), 400, "invalid_request", "lookup_id")
    assert (await tell(client, "r2", problem="wrong_person", lookup_id=lookup)).status_code == 201
    assert not (await look(client, "k2", body)).json()["from_cache"]


async def test_a_repeat_changes_nothing(pool, client):
    refused(await client.post("/api/v1/record-reports", json={
        "problem": "hard_bounce", "address_uid": BOUNCED}), 400, "idempotency_key_missing")
    first = await tell(client, address_uid=BOUNCED)
    again = await tell(client, address_uid=BOUNCED)
    assert again.json() == first.json() and again.headers["idempotent-replayed"] == "true"
    refused(await tell(client, problem="wrong_person", address_uid=BOUNCED),
            422, "idempotency_key_reused")
    assert await pool.fetchval("SELECT count(*) FROM record_reports") == 1


@pytest.mark.parametrize("body, field", [
    ({}, None),
    ({"address_uid": BOUNCED, "lookup_id": "6f1c2f0e-8f0b-4a53-9f55-0d7a4a1f2b3c"}, None),
    ({"address_uid": "asha@acme.example"}, "address_uid"),
    ({"address_uid": BOUNCED, "problem": "opened"}, "problem"),
    ({"lookup_id": "7"}, "lookup_id"),
])
async def test_bad_reports_are_refused(client, body, field):
    refused(await tell(client, **body), 400, "invalid_request", field)


async def test_another_products_lookup_and_a_miss_cannot_be_reported(client, cap, fake):  # noqa: F811
    fake.answer = fake.paid({"email": None})
    miss = (await look(client)).json()["id"]
    refused(await tell(client, lookup_id=miss), 400, "invalid_request", "lookup_id")
    other, _ = await keys.create_key("harbinger", list(keys.SCOPES))
    client.headers["Authorization"] = f"Bearer {other}"
    refused(await tell(client, lookup_id=miss), 404, "not_found")


# --- scores -----------------------------------------------------------------------


@pytest.mark.parametrize("numbers, expected", [
    ((19, 19, 0), None), ((20, 20, 0), 100), ((20, 0, 0), 0), ((40, 30, 3), 68),
    ((20, 10, 10), 0), ((20, 5, 9), 0),
])
def test_score(numbers, expected):
    assert health.score(*numbers) == expected


async def sources(client, **params):
    body = (await client.get("/api/v1/sources", params=params)).json()
    fits("Sources", body)
    return body


async def test_paid_sources_are_scored_and_a_report_lowers_it(pool, client, fake):  # noqa: F811
    await spend.set_cap("champsets", Decimal(9), Decimal(9), "test")
    for i in range(20):
        fake.answer = fake.paid({"email": f"p{i}@acme.example"} if i < 16 else {})
        await look(client, f"k{i}", ASK | {"input": {
            "full_name": f"P {i}", "company_domain": "acme.example"}})
    expected = {"type": "lookup", "name": "provider-a", "calls": 20, "usable": 16,
                "reported_wrong": 0, "score": 80}
    assert (await sources(client))["data"] == [expected]
    # Bought last week, bounced today: it still counts.
    await pool.execute("UPDATE lookups SET created_at = created_at - interval '8 days' "
                       "WHERE address_uid = $1", health.address_uid("p0@acme.example"))
    for i in range(4):
        await tell(client, f"r{i}", address_uid=health.address_uid(f"p{i}@acme.example"))
    assert (await sources(client))["data"] == [
        expected | {"calls": 19, "usable": 15, "reported_wrong": 4, "score": None}]


async def test_pages_and_searches_are_counted(pool, client, site, engine):  # noqa: F811
    async def page(path, **answer):
        site.answer = answer
        await client.post("/api/v1/pages/fetch", json={"url": f"https://acme.example/{path}"})

    await page("a")
    await page("a")  # from the cache, so not a call
    await page("b", blocked=True)
    await page("c", status_code=404)
    engine.status = 500
    await client.post("/api/v1/searches", json={"query": "acme"})
    got = await sources(client)
    assert [(s["type"], s["name"], s["calls"], s["usable"]) for s in got["data"]] == [
        ("page", "direct", 2, 1), ("search", "search_server", 1, 0)]
    first = await sources(client, limit=1)
    assert first["next_cursor"] and first["data"] == got["data"][:1]
    rest = await sources(client, limit=1, cursor=first["next_cursor"])
    assert rest == {"data": got["data"][1:], "next_cursor": None}
    await pool.execute("UPDATE source_days SET day = day - 7")
    assert (await sources(client))["data"] == []
    for name, bad in (("limit", 0), ("cursor", "nonsense"), ("cursor", "page:\x00")):
        refused(await client.get("/api/v1/sources", params={name: bad}), 400, "invalid_request",
                name)
