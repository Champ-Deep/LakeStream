"""``/api/v1``: the data layer's REST API, described in ``openapi.yaml``.

It is its own small app, mounted in the adapter service, so its errors follow
the ecosystem contract and the older ``/fetch`` and ``/rows`` keep theirs.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import asyncpg
import structlog
from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from src.config.settings import get_settings
from src.datalayer import health, lookups, service
from src.datalayer.db import NotConfiguredError, get_pool, write_audit
from src.datalayer.errors import ApiError
from src.datalayer.keys import Key, find_key

log = structlog.get_logger()

MAX_BODY = 64 * 1024

v1 = FastAPI(title="Data layer API", docs_url=None, redoc_url=None, openapi_url=None)

# When each key's calls of the last minute came in. The service runs as one
# process, so memory is enough.
_calls: dict[Any, deque[float]] = {}


def _check_rate(key: Key) -> None:
    limit = get_settings().data_layer_rate_limit
    now = time.monotonic()
    calls = _calls.setdefault(key.id, deque())
    while calls and calls[0] <= now - 60:
        calls.popleft()
    if len(calls) >= limit:
        raise ApiError("rate_limited", f"Over {limit} requests a minute",
                       retry_after=int(calls[0] + 60 - now) + 1)
    calls.append(now)


def _error(request: Request, e: ApiError) -> JSONResponse:
    headers = {"Retry-After": str(e.retry_after)} if e.retry_after is not None else None
    return JSONResponse(e.body(request.state.request_id), status_code=e.status, headers=headers)


@v1.middleware("http")
async def _gate(
    request: Request, call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Request id, key, rate limit and body size, before the route sees anything."""
    given = request.headers.get("x-request-id", "")
    request.state.request_id = (
        given if re.fullmatch(r"[\x21-\x7e]{1,100}", given) else f"req_{uuid4().hex}")
    try:
        kind, _, secret = request.headers.get("authorization", "").partition(" ")
        key = await find_key(secret.strip()) if kind.lower() == "bearer" else None
        if key is None:
            raise ApiError("unauthorized", "A valid API key is required")
        request.state.key = key
        _check_rate(key)
        if request.method not in ("GET", "HEAD"):
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                raise ApiError("invalid_request", "A Content-Length header is required")
            if int(length) > MAX_BODY:
                raise ApiError("too_large", f"The body is over {MAX_BODY // 1024} KB")
        response = await call_next(request)
    except ApiError as e:
        response = _error(request, e)
    except (NotConfiguredError, OSError, TimeoutError, asyncpg.PostgresError,
            asyncpg.InterfaceError) as e:
        log.error("data_layer_database_error", error=type(e).__name__)
        response = _error(request, ApiError(
            "unavailable", "The data layer's database cannot be reached", retry_after=30))
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("data_layer_error", request_id=request.state.request_id)
        response = _error(request, ApiError("internal", "Something went wrong on our side"))
    response.headers["X-Request-Id"] = request.state.request_id
    return response


@v1.exception_handler(ApiError)
async def _api_error(request: Request, e: ApiError) -> JSONResponse:
    if e.status in (400, 402, 403):  # a rule said no
        key: Key = request.state.key
        await write_audit(
            await get_pool(), actor_type="api_key", actor_id=key.product, key_id=key.id,
            owner_id=key.product, action=_action(request), target_type="request", count=0,
            outcome="refused", reason=e.code, request_id=request.state.request_id)
    return _error(request, e)


def _action(request: Request) -> str:
    return request.scope["route"].operation_id


@v1.exception_handler(RequestValidationError)
async def _bad_request(request: Request, e: RequestValidationError) -> JSONResponse:
    first = e.errors()[0]
    field = ""
    for part in first["loc"][1:]:
        field += f"[{part}]" if isinstance(part, int) else f".{part}" if field else str(part)
    if first["type"] == "json_invalid":
        return _error(request, ApiError("invalid_request", "The body is not valid JSON"))
    message = f"{field}: {first['msg']}" if field else first["msg"]
    return _error(request, ApiError("invalid_request", message, field or None))


@v1.exception_handler(HTTPException)
async def _http_error(request: Request, e: HTTPException) -> JSONResponse:
    if e.status_code in (404, 405):
        return _error(request, ApiError("not_found", "There is no such route"))
    return _error(request, ApiError("invalid_request", str(e.detail)))


class Scope:
    """Dependency that needs one scope. Tests read ``name`` to check openapi.yaml."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, request: Request) -> Key:
        key: Key = request.state.key
        if self.name not in key.scopes:
            raise ApiError("missing_scope", f"This key needs the {self.name} scope")
        return key


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PageFetch(_Body):
    url: Annotated[str, Field(min_length=1, max_length=4000, pattern=r"^\s*[Hh][Tt][Tt][Pp][Ss]?://")]
    max_chars: Annotated[int, Field(ge=1, le=service.MAX_TEXT)] = 20_000
    fresh: bool = False


class Search(_Body):
    query: Annotated[str, Field(min_length=2, max_length=400, pattern=r"\S")]
    limit: Annotated[int, Field(ge=1, le=50)] = 10
    language: Annotated[str, Field(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")] | None = None
    fresh: bool = False


@v1.post("/pages/fetch", operation_id="fetchPage")
async def fetch_page(
    body: PageFetch, _: Annotated[Key, Depends(Scope("pages:read"))],
) -> dict[str, Any]:
    return await service.fetch_page(body.url, body.max_chars, body.fresh)


@v1.post("/searches", operation_id="searchWeb")
async def search_web(
    body: Search, _: Annotated[Key, Depends(Scope("search:read"))],
) -> dict[str, Any]:
    return await service.search_web(body.query, body.limit, body.language, body.fresh)


class LookupInput(_Body):
    email: Annotated[str, Field(max_length=320)] | None = None
    linkedin_url: Annotated[str, Field(max_length=500)] | None = None
    full_name: Annotated[str, Field(max_length=200)] | None = None
    company_domain: Annotated[str, Field(max_length=253)] | None = None
    company_name: Annotated[str, Field(max_length=200)] | None = None


class Lookup(_Body):
    kind: Literal["person", "company", "person_email", "email_check", "phone"]
    input: LookupInput
    max_cost_usd: Annotated[Decimal, Field(ge=Decimal("0.0001"), le=5, decimal_places=4)]


def _idempotency_key(value: str | None) -> str:
    """The header, with or without the quotes the IETF draft puts around it."""
    value = (value or "").strip()
    if len(value) > 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if not value:
        raise ApiError("idempotency_key_missing", "This request needs an Idempotency-Key header")
    if len(value) > 200:
        raise ApiError("invalid_request", "Idempotency-Key: at most 200 characters",
                       "Idempotency-Key")
    return value


@v1.post("/lookups", operation_id="startLookup", status_code=201)
async def start_lookup(
    body: Lookup, request: Request, response: Response,
    key: Annotated[Key, Depends(Scope("lookups:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    lookup, replayed = await lookups.start(
        key, body.kind, body.input.model_dump(exclude_none=True), body.max_cost_usd,
        _idempotency_key(idempotency_key), request.state.request_id)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return lookup


@v1.get("/lookups/{id}", operation_id="getLookup")
async def get_lookup(
    id: str, key: Annotated[Key, Depends(Scope("lookups:read"))],
) -> dict[str, Any]:
    return await lookups.get(key, id)


@v1.get("/spend", operation_id="getSpend")
async def get_spend(key: Annotated[Key, Depends(Scope("spend:read"))]) -> dict[str, Any]:
    return await service.get_spend(key.product)


@v1.get("/sources", operation_id="listSources")
async def list_sources(
    _: Annotated[Key, Depends(Scope("sources:read"))],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str, Query(max_length=300)] = "",
) -> dict[str, Any]:
    return await health.list_sources(limit, cursor)


class RecordReport(_Body):
    problem: Literal["hard_bounce", "wrong_person"]
    lookup_id: UUID | None = None
    address_uid: Annotated[str, Field(pattern=r"^per_[0-9a-f]{32}$")] | None = None


@v1.post("/record-reports", operation_id="createRecordReport", status_code=201)
async def create_record_report(
    body: RecordReport, request: Request, response: Response,
    key: Annotated[Key, Depends(Scope("records:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    report, replayed = await health.report(
        key, body.problem, body.lookup_id, body.address_uid,
        _idempotency_key(idempotency_key), request.state.request_id)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return report
