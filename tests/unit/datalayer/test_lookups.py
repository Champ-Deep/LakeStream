"""Paid lookups and the spend cap. Treg is faked, so no test can spend money."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from uuid import UUID

import httpx
import pytest

from src.config.settings import get_settings
from src.datalayer import db, keys, lookups, spend, treg

from .test_api import fits, refused

ASK = {"kind": "person_email", "max_cost_usd": 0.10,
       "input": {"full_name": "Asha Rao", "company_domain": "acme.example"}}
FOUND = {"email": "asha.rao@acme.example", "confidence": 0.94, "verified": True}


@pytest.fixture
def fake(monkeypatch):
    """Stands in for Treg. Change ``answer`` and read ``calls``."""

    def handle(request):
        handle.calls.append(request)
        if isinstance(handle.answer, Exception):
            raise handle.answer
        return handle.answer(request)

    def paid(output, micro="20000", status=200, **headers):
        return lambda _: httpx.Response(
            status, json={"output": output, "raw": {}, "_treg": {"served_by": "provider-a"}},
            headers={"x-treg-cost-micro": micro, "x-treg-call-id": "c1"} | headers)

    handle.calls, handle.paid, handle.answer = [], paid, paid(FOUND)
    real = httpx.AsyncClient
    monkeypatch.setattr(treg.httpx, "AsyncClient",
                        lambda **k: real(transport=httpx.MockTransport(handle), **k))
    monkeypatch.setattr(get_settings(), "data_layer_treg_key", "test-token")
    return handle


@pytest.fixture
async def cap(pool):
    await spend.set_cap("champsets", Decimal(1), Decimal(10), "test")


async def look(client, idem="k1", body=ASK, **headers):
    return await client.post("/api/v1/lookups", json=body,
                             headers={"Idempotency-Key": idem} | headers)


async def left(client):
    body = (await client.get("/api/v1/spend")).json()
    fits("Spend", body)
    return body["daily"]


# --- the cap ----------------------------------------------------------------------


async def test_the_cap_starts_at_zero_and_nothing_is_called(pool, client, fake):
    resp = await look(client)
    refused(resp, 402, "spend_cap_reached")
    assert "Nothing was spent" in resp.json()["error"] and fake.calls == []
    assert await pool.fetchval("SELECT count(*) FROM lookups") == 0
    row = await pool.fetchrow("SELECT * FROM audit WHERE outcome = 'refused'")
    assert (row["action"], row["reason"]) == ("startLookup", "spend_cap_reached")
    assert (await left(client))["cap_usd"] == 0


async def test_requests_at_the_same_time_cannot_pass_the_cap(client, cap, fake):
    fake.answer = fake.paid(FOUND, "100000")
    bodies = [ASK | {"input": {"full_name": f"Asha {i}", "company_domain": "acme.example"}}
              for i in range(25)]
    got = await asyncio.gather(*(look(client, f"k{i}", b) for i, b in enumerate(bodies)))
    codes = [r.status_code for r in got]
    assert (codes.count(201), codes.count(402)) == (10, 15) and len(fake.calls) == 10
    now = await left(client)
    assert (now["spent_usd"], now["reserved_usd"], now["left_usd"]) == (1, 0, 0)


async def test_the_monthly_cap_holds_when_the_daily_one_has_room(client, fake):
    await spend.set_cap("champsets", Decimal(5), Decimal("0.05"), "test")
    resp = await look(client)
    refused(resp, 402, "spend_cap_reached")
    assert "monthly" in resp.json()["error"] and fake.calls == []


async def test_each_product_has_its_own_cap_and_lookups(client, cap, fake):
    mine = (await look(client)).json()["id"]
    other, _ = await keys.create_key("harbinger", list(keys.SCOPES))
    theirs = {"Authorization": f"Bearer {other}"}
    refused(await client.get(f"/api/v1/lookups/{mine}", headers=theirs), 404, "not_found")
    assert (await client.get("/api/v1/spend", headers=theirs)).json()["daily"]["spent_usd"] == 0
    body = ASK | {"input": {"linkedin_url": "https://linkedin.com/in/someone"}}
    refused(await look(client, "k1", body, **theirs), 402, "spend_cap_reached")


async def test_only_the_real_charge_counts_after_the_answer(client, cap, fake):
    body = (await look(client)).json()
    fits("Lookup", body)
    assert (body["status"], body["found"], body["cost_usd"], body["reserved_usd"]) == (
        "done", True, 0.02, 0)
    assert body["output"] == FOUND | {"first_name": None, "last_name": None}
    assert (await left(client))["spent_usd"] == 0.02


# --- what goes to Treg ----------------------------------------------------------------


async def test_the_call_carries_the_ceiling_and_no_more_than_it_needs(client, cap, fake):
    lookup = (await look(client)).json()
    call = fake.calls[0]
    assert str(call.url) == "https://treg.to/call/treg.people.email.find"
    assert json.loads(call.content) == {"full_name": "Asha Rao", "domain": "acme.example"}
    assert call.headers["x-treg-route-max-cost"] == "0.1"
    assert call.headers["idempotency-key"] == lookup["id"]
    assert call.headers["x-treg-token"] == "test-token"
    assert call.headers["x-treg-meta"] == "customer=champsets, feature=data-layer"


@pytest.mark.parametrize("kind", lookups.KINDS)
async def test_every_kind_works(client, cap, fake, kind):
    spec = lookups.KINDS[kind]
    fake.answer = fake.paid({spec.hit[0]: "x"})
    given = {f: "a@acme.example" if f == "email" else "x" for f in spec.needs[0]}
    body = (await look(client, body={"kind": kind, "input": given, "max_cost_usd": 0.1})).json()
    assert body["found"] and set(body["output"]) == set(spec.output)
    assert fake.calls[0].url.path == f"/call/{spec.agent}"


async def test_without_a_token_nothing_is_reserved(pool, client, cap):
    refused(await look(client), 503, "unavailable")
    assert await pool.fetchval("SELECT count(*) FROM lookups") == 0


@pytest.mark.parametrize("change, field", [
    ({"kind": "horoscope"}, "kind"),
    ({"max_cost_usd": 0}, "max_cost_usd"),
    ({"max_cost_usd": 5.01}, "max_cost_usd"),
    ({"input": {"full_name": "Asha Rao"}}, "input"),
    ({"input": {"full_name": " ", "company_domain": "acme.example"}}, "input"),
    ({"input": {"email": "a@acme.example"}}, "input.email"),
    ({"input": {"nickname": "Ash"}}, "input.nickname"),
])
async def test_bad_requests_spend_nothing(client, cap, fake, change, field):
    refused(await look(client, body=ASK | change), 400, "invalid_request", field)
    assert fake.calls == []


# --- the idempotency key -----------------------------------------------------------------


async def test_a_repeat_gets_the_same_lookup_and_pays_once(pool, client, cap, fake):
    refused(await client.post("/api/v1/lookups", json=ASK), 400, "idempotency_key_missing")
    refused(await look(client, "x" * 201), 400, "invalid_request", "Idempotency-Key")
    first = await look(client)
    again = await look(client, '"k1"')  # quoted, as the IETF draft has it
    assert again.json() == first.json() and len(fake.calls) == 1
    assert "idempotent-replayed" not in first.headers
    assert again.headers["idempotent-replayed"] == "true"
    refused(await look(client, body=ASK | {"max_cost_usd": 0.2}), 422, "idempotency_key_reused")
    assert await pool.fetchval("SELECT count(*) FROM audit WHERE action = 'lookup.start'") == 1


async def test_a_double_click_pays_once(client, cap, fake, monkeypatch):
    call = treg.call

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.2)
        return await call(*args, **kwargs)

    monkeypatch.setattr(treg, "call", slow)
    got = await asyncio.gather(look(client), look(client))
    assert sorted(r.status_code for r in got) == [201, 409] and len(fake.calls) == 1
    refused(next(r for r in got if r.status_code == 409), 409, "request_in_progress")


async def test_a_caller_that_hangs_up_does_not_lose_the_answer(client, cap, fake, monkeypatch):
    call = treg.call

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.3)
        return await call(*args, **kwargs)

    monkeypatch.setattr(treg, "call", slow)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(look(client), 0.15)
    await asyncio.gather(*lookups._tasks)
    assert (await look(client)).json()["cost_usd"] == 0.02 and len(fake.calls) == 1


# --- the shared cache ---------------------------------------------------------------------


async def test_a_bought_answer_is_free_for_everyone_for_30_days(pool, client, cap, fake):
    await look(client)
    other, _ = await keys.create_key("harbinger", list(keys.SCOPES))  # its cap is $0
    body = ASK | {"input": {"full_name": "asha  RAO", "company_domain": "ACME.example"}}
    got = await look(client, "k2", body, Authorization=f"Bearer {other}")
    fits("Lookup", got.json())
    assert (got.json()["from_cache"], got.json()["cost_usd"]) == (True, 0)
    assert got.json()["output"]["email"] == FOUND["email"] and len(fake.calls) == 1

    await pool.execute("UPDATE lookups SET fetched_at = fetched_at - interval '31 days'")
    await look(client, "k3")
    assert len(fake.calls) == 2
    assert await lookups.clear_old_answers() == 2
    assert await pool.fetchval("SELECT count(*) FROM lookups WHERE output IS NOT NULL") == 1
    assert await pool.fetchval("SELECT sum(charged_usd) FROM lookups") == Decimal("0.04")


async def test_nothing_about_a_person_stays_after_30_days(pool, client, cap, fake):
    fake.answer = fake.paid({"valid": None})
    check = {"kind": "email_check", "input": {"email": "a@acme.example"}, "max_cost_usd": 0.1}
    await look(client, body=check)  # a miss
    fake.answer = httpx.ReadTimeout("slow")
    await look(client, "k2", check)  # never answered
    await pool.execute("UPDATE lookups SET created_at = created_at - interval '31 days'")
    assert (await lookups.clear_old_answers(), await lookups.clear_old_answers()) == (2, 0)
    for row in await pool.fetch("SELECT * FROM lookups"):
        assert (row["output"], row["address_uid"], row["input_hash"], row["body_hash"]) == (
            None, None, "", "")
    refused(await look(client, "k2", check), 422, "idempotency_key_reused")
    assert len(fake.calls) == 2


async def test_a_miss_can_cost_money_and_is_not_kept(client, cap, fake):
    fake.answer = fake.paid({"email": None}, "5000")
    body = (await look(client)).json()
    assert (body["status"], body["found"], body["output"], body["cost_usd"]) == (
        "done", False, None, 0.005)
    await look(client, "k2")
    assert len(fake.calls) == 2


# --- when the charge is not known ------------------------------------------------------------


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("slow"),
    httpx.RemoteProtocolError("cut off"),
    lambda _: httpx.Response(202, json={"_treg": {"charged_micro": 20000}}),
    lambda _: httpx.Response(200, json={"_treg": {"outcome": "pending"}}),
    lambda _: httpx.Response(504, text="gateway timeout"),
    lambda _: httpx.Response(504, json={}, headers={"x-treg-call-id": "c1"}),
    lambda _: httpx.Response(408, text="gateway timeout"),
    lambda _: httpx.Response(503, text="gateway", headers={"retry-after": "1"}),
    lambda _: httpx.Response(200, text="<html>"),
    lambda _: httpx.Response(200, json={"output": FOUND}, headers={"x-treg-cost-micro": "?"}),
])
async def test_the_whole_amount_stays_held(client, cap, fake, answer):
    fake.answer = answer
    body = (await look(client)).json()
    fits("Lookup", body)
    assert (body["status"], body["cost_usd"], body["reserved_usd"]) == ("pending", None, 0.1)
    assert (await left(client))["reserved_usd"] == 0.1 and len(fake.calls) == 1
    await look(client)  # a repeat asks nobody
    assert len(fake.calls) == 1


async def test_a_held_amount_stays_over_midnight_and_month_end(pool, client, cap, fake):
    fake.answer = httpx.ReadTimeout("slow")
    await look(client, body=ASK | {"max_cost_usd": 1})
    await pool.execute("UPDATE lookups SET created_at = created_at - interval '40 days'")
    other = ASK | {"input": {"full_name": "Asha Two", "company_domain": "acme.example"}}
    refused(await look(client, "k2", other), 402, "spend_cap_reached")
    assert len(fake.calls) == 1


def slow(_):
    return httpx.Response(202, json={}, headers={"x-treg-call-id": "c7"})


def finished(request):
    if request.url.path.endswith("/result"):
        return httpx.Response(200, json={"output": FOUND, "_treg": {"served_by": "b"}})
    return httpx.Response(200, json={"charged_micro": 30000})


async def test_asking_again_collects_the_pending_lookup(pool, client, cap, fake):
    fake.answer = slow
    first = (await look(client)).json()
    fake.answer = finished
    again = (await look(client, "k2")).json()
    assert (again["id"], again["status"], again["cost_usd"]) == (first["id"], "done", 0.03)
    assert [c.method for c in fake.calls] == ["POST", "GET", "GET"]
    assert await pool.fetchval("SELECT count(*) FROM lookups") == 1


async def aged(pool, interval):
    await pool.execute(
        f"UPDATE lookups SET created_at = created_at - interval '{interval}'")


async def test_a_slow_call_that_failed_gives_the_money_back(pool, client, cap, fake):
    fake.answer = slow
    first = (await look(client)).json()["id"]
    fake.answer = lambda r: httpx.Response(404, json={}) if r.url.path.endswith(
        "/result") else httpx.Response(200, json={"charged_micro": 0})
    await lookups.collect_pending()  # it may still be running
    assert (await left(client))["reserved_usd"] == 0.1
    await aged(pool, "61 minutes")
    await lookups.collect_pending()
    body = (await client.get(f"/api/v1/lookups/{first}")).json()
    assert (body["status"], body["problem"], body["cost_usd"]) == ("failed", "provider_error", 0)
    assert (await left(client))["reserved_usd"] == 0


@pytest.mark.parametrize("result, record", [
    (404, {"charged_micro": 30000}), (404, {}), (404, {"charged_micro": None}),
    (202, {"charged_micro": 0}), (500, {"charged_micro": 0}), (401, {"charged_micro": 0}),
])
async def test_an_old_call_that_may_have_cost_money_stays_held(
        pool, client, cap, fake, result, record):
    fake.answer = slow
    await look(client)
    await aged(pool, "2 hours")
    fake.answer = lambda r: httpx.Response(result, json={}) if r.url.path.endswith(
        "/result") else httpx.Response(200, json=record)
    await lookups.collect_pending()
    assert (await left(client))["reserved_usd"] == 0.1


async def test_asking_again_after_a_timeout_sends_the_same_request(pool, client, cap, fake):
    good = fake.answer
    fake.answer = httpx.ReadTimeout("slow")
    first = (await look(client)).json()
    fake.answer = good
    again = (await look(client, "k2", ASK | {"max_cost_usd": 1})).json()
    assert (again["id"], again["status"], again["cost_usd"]) == (first["id"], "done", 0.02)
    one, two = fake.calls
    for name in ("idempotency-key", "x-treg-route-max-cost"):
        assert one.headers[name] == two.headers[name]
    assert one.content == two.content
    now = await left(client)
    assert (now["spent_usd"], now["reserved_usd"]) == (0.02, 0)
    assert await pool.fetchval("SELECT count(*) FROM lookups") == 1


async def test_a_refused_repeat_says_nothing_about_the_lost_request(client, cap, fake):
    fake.answer = httpx.ReadTimeout("slow")
    await look(client)
    for answer in (
            httpx.ConnectError("down"), httpx.ReadTimeout("slow"),
            lambda _: httpx.Response(409, json={}),
            lambda _: httpx.Response(422, json={}, headers={"x-treg-error": "1"}),
            # Pages from something between us and Treg.
            *(lambda _, s=s: httpx.Response(s, text="<html>") for s in (400, 403, 404, 429))):
        fake.answer = answer
        assert (await look(client, "k2")).json()["status"] == "pending"
        assert (await left(client))["reserved_usd"] == 0.1


async def test_a_lost_request_is_sent_again_once_at_a_time_and_for_a_day(
        pool, client, cap, fake):
    good = fake.answer
    fake.answer = httpx.ReadTimeout("slow")
    await look(client)
    await aged(pool, "25 hours")
    await look(client, "k2")
    assert len(fake.calls) == 1
    await pool.execute("UPDATE lookups SET created_at = now()")
    fake.answer = good
    got = await asyncio.gather(*(look(client, f"m{i}") for i in range(5)))
    assert len(fake.calls) == 2 and {r.status_code for r in got} == {201}


async def test_a_stored_answer_is_given_before_a_lost_request_is_sent_again(
        pool, client, cap, fake):
    good = fake.answer
    fake.answer = httpx.ReadTimeout("slow")
    first = (await look(client)).json()["id"]
    await pool.execute("UPDATE lookups SET input_hash = 'x' || input_hash")
    fake.answer = good
    await look(client, "k2")
    await pool.execute("UPDATE lookups SET input_hash = ltrim(input_hash, 'x')")
    body = (await look(client, "k3")).json()
    assert body["from_cache"] and len(fake.calls) == 2 and lookups._resending == set()
    assert (await client.get(f"/api/v1/lookups/{first}")).json()["status"] == "pending"


async def test_a_lookup_the_service_died_in_is_picked_up_again(pool, client, cap, fake):
    good = fake.answer
    fake.answer = httpx.ReadTimeout("slow")
    first = (await look(client)).json()["id"]
    await pool.execute("UPDATE lookups SET status = 'running'")
    await aged(pool, "5 minutes")
    fake.answer = good
    again = (await look(client, "k2")).json()
    # Not today's sum: just after midnight, five minutes ago was yesterday.
    assert (again["id"], again["cost_usd"]) == (first, 0.02)


async def test_the_same_question_at_the_same_time_is_paid_once(client, cap, fake):
    got = await asyncio.gather(*(look(client, f"k{i}") for i in range(5)))
    assert len(fake.calls) == 1 and {r.status_code for r in got} <= {201, 409}


async def test_the_hourly_job_settles_what_nobody_read_again(client, cap, fake):
    fake.answer = slow
    await look(client)
    fake.answer = finished
    await lookups.collect_pending()
    now = await left(client)
    assert (now["spent_usd"], now["reserved_usd"]) == (0.03, 0)


async def test_a_pending_lookup_is_collected_and_settled(pool, client, cap, fake):
    fake.answer = lambda _: httpx.Response(202, json={}, headers={"x-treg-call-id": "c/7"})
    lookup = (await look(client)).json()["id"]
    fake.answer = lambda _: httpx.Response(404, json={})
    assert (await client.get(f"/api/v1/lookups/{lookup}")).json()["status"] == "pending"

    def ready(request):
        if request.url.path.endswith("/result"):
            return httpx.Response(200, json={"output": FOUND, "_treg": {"served_by": "b"}})
        return httpx.Response(200, json={"charged_micro": 30000})

    fake.answer = ready
    body = (await client.get(f"/api/v1/lookups/{lookup}")).json()
    fits("Lookup", body)
    assert (body["status"], body["cost_usd"], body["source"]) == ("done", 0.03, "b")
    assert fake.calls[-1].url.raw_path == b"/calls/c%2F7" and fake.calls[-1].method == "GET"
    audit = await pool.fetchrow("SELECT * FROM audit WHERE action = 'lookup.start'")
    assert (audit["outcome"], audit["cost_usd"]) == ("ok", Decimal("0.03"))
    calls = len(fake.calls)
    await client.get(f"/api/v1/lookups/{lookup}")
    assert len(fake.calls) == calls


async def test_a_person_settles_what_never_became_known(pool, client, cap, fake):
    fake.answer = httpx.ReadTimeout("slow")
    lookup = UUID((await look(client)).json()["id"])
    assert not await spend.settle(lookup, Decimal(0), "test")  # it may still be running
    await pool.execute("UPDATE lookups SET created_at = created_at - interval '6 minutes'")
    for bad in ("-5", "NaN", "Infinity"):
        with pytest.raises(ValueError, match="amount"):
            await spend.settle(lookup, Decimal(bad), "test")
        with pytest.raises(ValueError, match="amount"):
            await spend.set_cap("champsets", Decimal(1), Decimal(bad), "test")
    assert await spend.settle(lookup, Decimal("0.02"), "test")
    assert not await spend.settle(lookup, Decimal(0), "test")
    body = (await client.get(f"/api/v1/lookups/{lookup}")).json()
    assert (body["status"], body["problem"], body["cost_usd"]) == (
        "failed", "settled_by_person", 0.02)


# --- refusals ----------------------------------------------------------------------------


@pytest.mark.parametrize("status, headers, body, problem", [
    (402, {"x-treg-error": "1"}, {"error": "route_max_cost"}, "over_max_cost"),
    (402, {"x-treg-error": "1"}, {"error": "insufficient_balance", "balance_usd": 12.5,
                                  "topup": "https://treg.to/pay"}, "provider_refused"),
    (429, {"x-treg-error": "1"}, {"error": "platform_daily_cap_reached"}, "provider_refused"),
    (401, {"x-treg-error": "1"}, {"detail": {"error": "bad_token"}}, "provider_refused"),
    (451, {"x-treg-error": "1"}, {"error": "opted_out"}, "opted_out"),
    (500, {"x-treg-call-id": "c1"}, {}, "provider_error"),
])
async def test_a_refusal_gives_the_money_back_and_shows_no_figures(
        client, cap, fake, status, headers, body, problem):
    fake.answer = lambda _: httpx.Response(status, json=body, headers=headers)
    resp = await look(client)
    got = resp.json()
    fits("Lookup", got)
    assert (got["status"], got["problem"], got["cost_usd"]) == ("failed", problem, 0)
    assert "12.5" not in resp.text and "pay" not in resp.text
    assert (await left(client))["left_usd"] == 1


async def test_a_providers_own_404_is_a_miss(client, cap, fake):
    fake.answer = lambda _: httpx.Response(404, json={})
    body = (await look(client)).json()
    assert (body["status"], body["found"], body["cost_usd"]) == ("done", False, 0)


async def test_treg_not_reached_costs_nothing(client, cap, fake):
    fake.answer = httpx.ConnectError("down")
    body = (await look(client)).json()
    assert (body["status"], body["problem"], body["cost_usd"]) == ("failed", "unreachable", 0)


async def test_a_short_503_is_tried_once_more_with_the_same_reference(
        client, cap, fake, monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr(treg.asyncio, "sleep", no_wait)
    good = fake.answer
    fake.answer = lambda r: good(r) if len(fake.calls) > 1 else httpx.Response(
        503, headers={"retry-after": "1", "x-treg-error": "1"})
    assert (await look(client)).json()["status"] == "done"
    assert len({c.headers["idempotency-key"] for c in fake.calls}) == 1 < len(fake.calls)


async def test_a_replay_at_treg_counts_the_first_charge(client, cap, fake):
    fake.answer = fake.paid(FOUND, "0", **{"x-treg-original-cost-micro": "20000"})
    assert (await look(client)).json()["cost_usd"] == 0.02


async def test_the_log_and_audit_hold_no_personal_data(pool, client, cap, fake):
    await look(client)
    rows = [dict(r) for r in await (await db.get_pool()).fetch("SELECT * FROM audit")]
    for secret in ("asha", "Rao", "acme.example", "test-token"):
        assert secret not in str(rows)
    columns = [dict(r) for r in await pool.fetch("SELECT input_hash, body_hash FROM lookups")]
    assert "acme" not in str(columns)
