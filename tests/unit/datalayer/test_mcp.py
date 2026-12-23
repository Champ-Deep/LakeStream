"""``/mcp``: the same actions and the same rules as the routes. Treg is faked."""

from __future__ import annotations

import json

import pytest

from src.datalayer import keys, mcp
from tests.unit.datalayer.test_api import SPEC, engine, fits, refused, site  # noqa: F401
from tests.unit.datalayer.test_health import BOUNCED
from tests.unit.datalayer.test_lookups import ASK, cap, fake  # noqa: F401

# The version we follow, and the one before it that clients still use.
VERSIONS = ("2026-07-28", "2025-11-25")


@pytest.fixture
def call(client):
    async def send(method, params=None, version=VERSIONS[0], **headers):
        params = dict(params or {})
        if version == VERSIONS[0]:
            headers["Mcp-Method"] = method
            if "name" in params:
                headers["Mcp-Name"] = params["name"]
            params["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": version,
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {}}
        async with mcp.running():  # opened here, since pytest runs fixtures in other tasks
            return await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                headers={"Accept": "application/json, text/event-stream",
                         "MCP-Protocol-Version": version} | headers)

    return send


@pytest.fixture
def use(call):
    async def run(name, _version=VERSIONS[0], **arguments):
        resp = await call("tools/call", {"name": name, "arguments": arguments}, _version)
        assert resp.status_code == 200 and resp.headers["x-request-id"], resp.text
        got = resp.json()["result"]
        assert json.loads(got["content"][0]["text"]) == got["structuredContent"]
        return got["structuredContent"], got.get("isError", False)

    return run


@pytest.mark.parametrize("version", VERSIONS)
async def test_every_route_has_a_tool_with_the_same_scope(call, version):
    if version == "2025-11-25":
        hello = await call("initialize", {
            "protocolVersion": version, "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"}}, version)
        assert hello.json()["result"]["protocolVersion"] == version
    tools = (await call("tools/list", version=version)).json()["result"]["tools"]
    assert [t["name"] for t in tools] == list(mcp.TOOLS)
    for tool in tools:
        hints = tool["annotations"]
        writes = mcp.TOOLS[tool["name"]].writes
        assert tool["title"] and hints["readOnlyHint"] is not writes
        assert hints["destructiveHint"] is writes
        assert {"idempotentHint", "openWorldHint"} <= set(hints)
        assert tool["inputSchema"]["additionalProperties"] is False
        assert ("confirm" in tool["inputSchema"].get("properties", {})) is writes
    scopes = sorted(op["x-scope"] for item in SPEC["paths"].values() for op in item.values())
    assert sorted(t.scope for t in mcp.TOOLS.values()) == scopes


@pytest.mark.parametrize("version", VERSIONS)
async def test_reading_tools(use, site, engine, version):  # noqa: F811
    for name, schema, arguments in (
        ("get_page", "Page", {"url": "https://acme.example/"}),
        ("search_web", "SearchResults", {"query": "acme"}),
        ("get_spend", "Spend", {}),
        ("list_sources", "Sources", {"limit": 5}),
    ):
        body, is_error = await use(name, version, **arguments)
        assert not is_error, body
        fits(schema, body)


async def test_buying_needs_a_preview_a_yes_and_its_key(pool, use, cap, fake):  # noqa: F811
    first, is_error = await use("start_lookup", **ASK)
    preview = first["preview"]
    assert not is_error and preview["cost_usd"] == 0.1 and preview["can_undo"] is False
    assert first["done"] is False and preview["affects"] == {"count": 1, "kind": "lookup"}
    assert set(preview) >= {"will_do", "affects", "visible_to", "sends_messages"}
    assert fake.calls == [] and await pool.fetchval("SELECT count(*) FROM lookups") == 0

    body, is_error = await use("start_lookup", **ASK, confirm=True)
    assert is_error and body["code"] == "idempotency_key_missing" and fake.calls == []

    yes = ASK | {"confirm": True, "idempotency_key": first["idempotency_key"]}
    for other in (yes | {"max_cost_usd": 1}, yes | {"idempotency_key": "made-up"}):
        body, is_error = await use("start_lookup", **other)
        assert is_error and body["code"] == "idempotency_key_reused" and fake.calls == []
    ran, is_error = await use("start_lookup", **yes)
    bought = ran["result"]
    fits("Lookup", bought)
    assert not is_error and ran["done"] is True and bought["cost_usd"] == 0.02
    assert (await use("start_lookup", **yes))[0] == ran and len(fake.calls) == 1
    assert (await use("get_lookup", id=bought["id"]))[0] == bought
    row = await pool.fetchrow("SELECT * FROM audit WHERE action = 'lookup.start'")
    assert (row["actor_type"], row["outcome"]) == ("mcp", "ok")


async def test_the_cap_holds_here_too(pool, use, fake):  # noqa: F811
    first, _ = await use("start_lookup", **ASK)
    body, is_error = await use("start_lookup", **ASK, confirm=True,
                               idempotency_key=first["idempotency_key"])
    fits("Error", body)
    assert is_error and body["code"] == "spend_cap_reached" and fake.calls == []
    row = await pool.fetchrow("SELECT * FROM audit WHERE outcome = 'refused'")
    assert (row["action"], row["actor_type"], row["reason"]) == (
        "start_lookup", "mcp", "spend_cap_reached")


async def test_reporting_a_record(pool, use):
    preview, _ = await use("create_record_report", problem="hard_bounce", address_uid=BOUNCED)
    assert preview["done"] is False
    assert await pool.fetchval("SELECT count(*) FROM record_reports") == 0
    body, is_error = await use("create_record_report", problem="hard_bounce", address_uid=BOUNCED,
                               confirm=True, idempotency_key=preview["idempotency_key"])
    fits("RecordReport", body["result"])
    assert body["done"] is True and not is_error


@pytest.mark.parametrize("name, arguments, code, field", [
    ("get_page", {"url": "http://127.0.0.1/"}, "invalid_request", "url"),
    ("get_page", {}, "invalid_request", "url"),
    ("get_spend", {"product": "harbinger"}, "invalid_request", "product"),
    ("start_lookup", ASK | {"input": {"full_name": "A"}}, "invalid_request", "input"),
    ("create_record_report", {"problem": "hard_bounce"}, "invalid_request", None),
    ("get_lookup", {"id": "7"}, "not_found", None),
    ("list_sources", {"cursor": "nonsense"}, "invalid_request", "cursor"),
    ("start_lookup", ASK | {"confirm": True, "idempotency_key": "a\x00"}, "invalid_request",
     "Idempotency-Key"),
    ("drop_tables", {}, "not_found", None),
])
async def test_refusals_have_the_error_shape(use, name, arguments, code, field):
    body, is_error = await use(name, **arguments)
    fits("Error", body)
    assert is_error and (body["code"], body["field"]) == (code, field)


async def test_a_tool_needs_the_scope(use, client, site):  # noqa: F811
    site.calls = []
    other, _ = await keys.create_key("harbinger", ["search:read"])
    client.headers["Authorization"] = f"Bearer {other}"
    body, is_error = await use("get_page", url="https://acme.example/")
    assert is_error and body["code"] == "missing_scope" and site.calls == []


async def test_the_gate_is_the_same_as_for_the_routes(call, client):
    refused(await call("tools/list", Authorization="Bearer dl_live_no"), 401, "unauthorized")
    refused(await client.post("/mcp", content=b"x" * 70_000), 413, "too_large")
    resp = await client.get("/mcp")
    assert (resp.status_code, resp.headers["allow"]) == (405, "POST")


async def test_a_fault_shows_nothing_of_itself(use, client, key, monkeypatch, capsys):
    async def boom(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(mcp.service, "get_spend", boom)
    monkeypatch.setattr(mcp.lookups, "start", boom)
    body, is_error = await use("get_spend")
    assert is_error and body["code"] == "internal" and "secret" not in str(body)
    refused(await client.post("/api/v1/lookups", json=ASK, headers={"Idempotency-Key": "k"}),
            500, "internal")
    logged = "".join(capsys.readouterr())
    assert "RuntimeError" in logged and "datalayer/mcp.py:" in logged
    for secret in (key[12:], "secret detail", "Asha", "acme.example"):
        assert secret not in logged
