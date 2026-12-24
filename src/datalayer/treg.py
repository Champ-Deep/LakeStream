"""The only place that calls Treg, the paid data provider (https://treg.to).

It uses Treg's routed endpoints, the ones Harbinger calls today. Every call
names the most it may cost. An answer whose charge is not known for sure is
``pending``, so its reservation stays in the ledger.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from src.config.settings import get_settings

TIMEOUT = 75.0  # Treg waits up to 60 seconds for a slow provider


@dataclass(frozen=True)
class Answer:
    status: str  # done, pending or failed
    output: dict[str, Any] = field(default_factory=dict)
    problem: str | None = None
    charged_usd: Decimal | None = None  # None only while pending
    call_id: str | None = None
    source: str | None = None


def configured() -> bool:
    return bool(get_settings().data_layer_treg_key)


def _client() -> httpx.AsyncClient:
    settings = get_settings()
    return httpx.AsyncClient(
        base_url=settings.data_layer_treg_url, timeout=TIMEOUT,
        headers={"X-Treg-Token": settings.data_layer_treg_key, "Accept": "application/json"})


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _info(body: dict[str, Any]) -> dict[str, Any]:
    info = body.get("_treg")
    return info if isinstance(info, dict) else {}


def _usd(micro: Any) -> Decimal | None:
    try:
        value = Decimal(str(micro)) / 1_000_000
    except ArithmeticError:
        return None
    return value if value.is_finite() and value >= 0 else None


def _charge(resp: httpx.Response, info: dict[str, Any]) -> Decimal | None:
    """What the call cost, or None when it said something we cannot read.

    A replay reports 0 and gives the first charge in its own header. Treg leaves
    the figure out when it did not bill. An answer with no sign of Treg at all, such
    as a gateway's own timeout page, says nothing about the charge.
    """
    for micro in (resp.headers.get("x-treg-original-cost-micro"),
                  resp.headers.get("x-treg-cost-micro"), info.get("charged_micro")):
        if micro is not None:
            return _usd(micro)
    if resp.status_code in (408, 499, 504):  # somebody gave up waiting
        return None
    return Decimal(0) if info or _from_treg(resp) or 400 <= resp.status_code < 500 else None


def _from_treg(resp: httpx.Response) -> bool:
    return any(h.startswith("x-treg-") for h in resp.headers)


def _refusal(resp: httpx.Response, body: dict[str, Any]) -> str:
    detail = body.get("detail")
    code = body.get("error") or (detail.get("error") if isinstance(detail, dict) else None)
    if code == "route_max_cost":
        return "over_max_cost"
    if resp.status_code == 451:
        return "opted_out"
    # Balance, caps and token trouble are ours to fix. The caller learns no figures.
    return "provider_refused"


async def call(
    agent: str, body: dict[str, Any], max_cost: Decimal, reference: str, product: str,
    repeat: bool = False,
) -> Answer:
    """One paid call. ``reference`` makes a ``repeat`` of it free."""
    headers = {
        "Idempotency-Key": reference,
        "X-Treg-Route-Max-Cost": format(max_cost.normalize(), "f"),
        "X-Treg-Meta": f"customer={product}, feature=data-layer",
    }
    try:
        async with _client() as client:
            resp = await client.post(f"/call/{agent}", json=body, headers=headers)
            wait = resp.headers.get("retry-after", "")
            # Only Treg's own 503 says that nothing was billed.
            if (resp.status_code == 503 and _from_treg(resp)
                    and wait.isdigit() and 0 < int(wait) <= 5):
                await asyncio.sleep(int(wait))
                resp = await client.post(f"/call/{agent}", json=body, headers=headers)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return Answer("failed", problem="unreachable", charged_usd=Decimal(0))  # never sent
    except httpx.HTTPError:
        return Answer("pending")  # sent, and it may have been charged

    answer = _json(resp)
    info = _info(answer)
    if repeat and not info and not _from_treg(resp):
        return Answer("pending")  # somebody in between, who knows nothing of the first request
    call_id = resp.headers.get("x-treg-call-id")
    source = resp.headers.get("x-treg-served-by") or info.get("served_by")
    charged = _charge(resp, info)
    if resp.status_code in (202, 409) or info.get("outcome") == "pending" or charged is None:
        return Answer("pending", call_id=call_id, source=source)
    if resp.is_success:
        return Answer("done", _output(answer), charged_usd=charged, call_id=call_id, source=source)
    own = resp.headers.get("x-treg-error") == "1"
    if not own and resp.status_code in (400, 404):  # the provider knows nobody by that name
        return Answer("done", charged_usd=charged, call_id=call_id, source=source)
    problem = _refusal(resp, answer) if own or resp.status_code in (402, 451) else "provider_error"
    return Answer("failed", problem=problem, charged_usd=charged, call_id=call_id, source=source)


def _output(answer: dict[str, Any]) -> dict[str, Any]:
    output = answer.get("output")
    return output if isinstance(output, dict) else {}


async def collect(call_id: str, overdue: bool = False) -> Answer:
    """The answer to a call that was still running. Free.

    Treg stores a result for a successful call only, and does not bill a failed one.
    Its docs name no status for "failed", so a call counts as failed once it is
    ``overdue``, has no result and was charged exactly 0. Any other charge stays held.
    """
    try:
        async with _client() as client:
            result = await client.get(f"/calls/{quote(call_id, safe='')}/result")
            record = await client.get(f"/calls/{quote(call_id, safe='')}")
    except httpx.HTTPError:
        return Answer("pending", call_id=call_id)
    answer, facts = _json(result), _json(record)
    info = _info(answer)
    charged = _usd(facts.get("charged_micro")) if record.is_success else None
    if (result.status_code != 200 or charged is None or info.get("outcome") == "pending"
            or not isinstance(answer.get("output"), dict)):
        if overdue and charged == 0 and result.status_code in (404, 409, 410, 422):
            return Answer("failed", problem="provider_error", charged_usd=charged, call_id=call_id)
        return Answer("pending", call_id=call_id)
    return Answer("done", _output(answer), charged_usd=charged, call_id=call_id,
                  source=info.get("served_by"))
