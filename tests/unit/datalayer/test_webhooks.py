"""Signed events from Harbinger."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from src.adapter.app import app
from src.config.settings import get_settings
from src.datalayer import health, webhooks
from src.datalayer.errors import ApiError

from .test_api import refused
from .test_lookups import FOUND, cap, fake, look  # noqa: F401

KEY = b"champ-example-signing-key-000001"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
CLIENT = httpx.AsyncClient  # before the stand-in for Treg replaces it
BOUNCED = health.address_uid(FOUND["email"])


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "data_layer_harbinger_webhook_secrets", SECRET)


def event(type_="contact.bounced", **data):
    return {"id": "evt_1", "type": type_, "api_version": "v1", "source": "harbinger",
            "data": {"field": "email", "problem": "hard_bounce", "address_uid": BOUNCED} | data}


async def send(body, id_="evt_1", age=0, key=KEY, **headers):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    at = str(int(time.time()) - age)
    mac = base64.b64encode(
        hmac.new(key, f"{id_}.{at}.".encode() + raw, hashlib.sha256).digest()).decode()
    async with CLIENT(transport=httpx.ASGITransport(app=app),
                      base_url="http://dl.test") as c:
        return await c.post(webhooks.HARBINGER, content=raw, headers={
            "content-type": "application/json", "webhook-id": id_, "webhook-timestamp": at,
            "webhook-signature": f"v1,{mac}"} | headers)


def test_the_contracts_worked_example(monkeypatch):
    monkeypatch.setattr(webhooks.time, "time", lambda: 1798020902)
    headers = {"webhook-id": "evt_01JFV8Q4ZT", "webhook-timestamp": "1798020902",
               "webhook-signature": "v1,N7tben8Urn/gwlhINA9SqIaJIIoWS2+a46MAdi4MBVQ="}
    body = b'{"id":"evt_01JFV8Q4ZT","type":"contact.bounced"}'
    assert webhooks.check_signature(headers, body).product == "harbinger"
    with pytest.raises(ApiError):
        webhooks.check_signature(headers, body + b" ")


async def test_a_bounce_flags_the_answer_once(pool, client, cap, fake):  # noqa: F811
    lookup = (await look(client)).json()["id"]
    for age in (0, 60):  # a retry has a new time and the same id
        assert (await send(event(), age=age)).status_code == 204
    assert (await client.get(f"/api/v1/lookups/{lookup}")).json()["flagged"] == "hard_bounce"
    row = await pool.fetchrow("SELECT * FROM record_reports")
    assert (row["product"], row["key_id"], row["idempotency_key"]) == ("harbinger", None, "evt_1")
    audit = await pool.fetch("SELECT * FROM audit WHERE action = 'record_report.create'")
    assert [(a["actor_type"], a["actor_id"], a["key_id"]) for a in audit] == [
        ("webhook", "harbinger", None)]
    assert (await send(event(), "evt_2")).status_code == 204
    assert await pool.fetchval("SELECT count(*) FROM record_reports") == 2


@pytest.mark.parametrize("how", [
    {"key": b"another-signing-key-of-32-bytes!"},
    {"age": 301}, {"age": -301},
    {"webhook-id": "evt_other"},
    {"webhook-timestamp": "soon"},
    {"webhook-signature": ""},
    {"webhook-signature": "v1,"},
    {"webhook-signature": "v1,\u00e9".encode("latin-1")},
])
async def test_what_harbinger_did_not_just_sign_is_refused(pool, how):
    refused(await send(event(), **how), 401, "unauthorized")
    assert await pool.fetchval("SELECT count(*) FROM record_reports") == 0


@pytest.mark.parametrize("setting", [
    "", "whsec_", "whsec_c2hvcnQ=", "whsec_not base64!", "whsec_abc\u201d"])
async def test_without_a_usable_secret_everything_is_refused(pool, monkeypatch, setting):
    monkeypatch.setattr(get_settings(), "data_layer_harbinger_webhook_secrets", setting)
    for key in (KEY, b"", b"short"):
        refused(await send(event(), key=key), 401, "unauthorized")


async def test_each_sender_and_a_changed_secret_work(pool, monkeypatch):
    other = b"another-signing-key-of-32-bytes!"
    monkeypatch.setattr(get_settings(), "data_layer_harbinger_webhook_secrets",
                        f"{SECRET} whsec_{base64.b64encode(other).decode()}")
    assert (await send(event(), "evt_1")).status_code == 204
    assert (await send(event(), "evt_2", key=other)).status_code == 204


@pytest.mark.parametrize("host", ["dl.test", "x?", "x/#"])
async def test_an_api_key_is_no_signature(pool, client, host):
    resp = await client.post(webhooks.HARBINGER, json=event(),
                             headers={"host": host, "webhook-id": "evt_1"})
    refused(resp, 401, "unauthorized")
    assert await pool.fetchval("SELECT count(*) FROM record_reports") == 0


async def test_one_mistyped_secret_does_not_stop_the_others(pool, monkeypatch):
    monkeypatch.setattr(get_settings(), "data_layer_harbinger_webhook_secrets",
                        f"whsec_abc\u201d {SECRET}")
    assert (await send(event())).status_code == 204


@pytest.mark.parametrize("body", [
    event("reply.received"), event(problem="soft_bounce"),
    {"type": "draft.ready", "data": {}, "new_field": 1},
])
async def test_other_events_are_accepted_and_left_alone(pool, body):
    assert (await send(body)).status_code == 204
    assert await pool.fetchval("SELECT count(*) FROM record_reports") == 0


@pytest.mark.parametrize(("body", "field"), [
    (event(address_uid="asha.rao@acme.example"), "data.address_uid"),
    (event(address_uid=None), "data.address_uid"),
    ({"type": "contact.bounced"}, "data"),
    (b"not json", None),
])
async def test_a_signed_event_that_makes_no_sense_is_a_bad_request(pool, body, field):
    resp = await send(body)
    refused(resp, 400, "invalid_request", field)
    assert "asha.rao" not in resp.text


async def test_a_body_of_unknown_or_too_large_a_size_is_not_read(pool):
    refused(await send(event(), **{"transfer-encoding": "chunked"}), 400, "invalid_request")
    refused(await send(b"x" * (65 * 1024)), 413, "too_large")
