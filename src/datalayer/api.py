"""``/api/v1``: the data layer's REST API, described in ``openapi.yaml``.

It is its own small app, mounted in the adapter service, so its errors follow
the ecosystem contract and the older ``/fetch`` and ``/rows`` keep theirs.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from decimal import Decimal
from traceback import extract_tb
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import asyncpg
import structlog
from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException

from src.config.settings import get_settings
from src.datalayer import datasets, health, lookups, plans, service, watches, webhooks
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


def error_response(request: Request, e: ApiError) -> JSONResponse:
    headers = {"Retry-After": str(e.retry_after)} if e.retry_after is not None else None
    return JSONResponse(e.body(request.state.request_id), status_code=e.status, headers=headers)


def _name_request(request: Request) -> None:
    given = request.headers.get("x-request-id", "")
    request.state.request_id = (
        given if re.fullmatch(r"[\x21-\x7e]{1,100}", given) else f"req_{uuid4().hex}")


def _check_size(request: Request) -> None:
    # Over HTTP/1.1 a request with neither header has no body.
    length = request.headers.get("content-length", "0")
    if not length.isdigit() or "transfer-encoding" in request.headers:
        raise ApiError("invalid_request", "A Content-Length header is required")
    if int(length) > MAX_BODY:
        raise ApiError("too_large", f"The body is over {MAX_BODY // 1024} KB")


async def admit(request: Request) -> None:
    """Request id, key, rate limit and body size, before anything else is read."""
    _name_request(request)
    kind, _, secret = request.headers.get("authorization", "").partition(" ")
    key = await find_key(secret.strip()) if kind.lower() == "bearer" else None
    if key is None:
        raise ApiError("unauthorized", "A valid API key is required")
    request.state.key = key
    _check_rate(key)
    if request.method not in ("GET", "HEAD"):
        _check_size(request)


async def _admit_webhook(request: Request) -> None:
    """The same for a signed event: the signature over the raw body stands in for a key."""
    _name_request(request)
    _check_size(request)
    request.state.key = webhooks.check_signature(request.headers, await request.body())
    _check_rate(request.state.key)


def as_api_error(e: Exception, request_id: str) -> ApiError:
    """What the caller is told about any failure."""
    if isinstance(e, ApiError):
        return e
    if isinstance(e, (NotConfiguredError, OSError, TimeoutError, asyncpg.PostgresError,
                      asyncpg.InterfaceError)):
        log.error("data_layer_database_error", error=type(e).__name__)
        return ApiError("unavailable", "The data layer's database cannot be reached",
                        retry_after=30)
    # Type and place only: the message, and the locals a console traceback prints,
    # can hold the key or a person's details.
    log.error("data_layer_error", request_id=request_id, error=type(e).__name__, at=[
        f"{f.filename.rpartition('/src/')[2]}:{f.lineno}"
        for f in extract_tb(e.__traceback__)[-5:]])
    return ApiError("internal", "Something went wrong on our side")


@v1.middleware("http")
async def _gate(
    request: Request, call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    try:
        # The path that routing uses. request.url is built from the caller's Host header.
        await (_admit_webhook if request.scope["path"] == webhooks.HARBINGER else admit)(request)
        response = await call_next(request)
    except Exception as e:
        response = error_response(request, as_api_error(e, request.state.request_id))
    response.headers["X-Request-Id"] = request.state.request_id
    return response


async def audit_refusal(request: Request, e: ApiError, action: str, actor_type: str) -> None:
    """One audit row when a rule said no."""
    if e.status in (400, 402, 403):
        key: Key = request.state.key
        await write_audit(
            await get_pool(), actor_type=actor_type, actor_id=key.product, key_id=key.id,
            owner_id=key.product, action=action, target_type="request", count=0,
            outcome="refused", reason=e.code, request_id=request.state.request_id)


@v1.exception_handler(ApiError)
async def _api_error(request: Request, e: ApiError) -> JSONResponse:
    await audit_refusal(request, e, request.scope["route"].operation_id,
                        "api_key" if request.state.key.id else "webhook")
    return error_response(request, e)


def bad_input(error: Any, loc: tuple[int | str, ...]) -> ApiError:
    """Pydantic's first complaint in the contract's shape."""
    if error["type"] == "json_invalid":
        return ApiError("invalid_request", "The body is not valid JSON")
    field = ""
    for part in loc:
        field += f"[{part}]" if isinstance(part, int) else f".{part}" if field else str(part)
    message = f"{field}: {error['msg']}" if field else error["msg"]
    return ApiError("invalid_request", message, field or None)


@v1.exception_handler(RequestValidationError)
async def _bad_request(request: Request, e: RequestValidationError) -> JSONResponse:
    first = e.errors()[0]
    return error_response(request, bad_input(first, first["loc"][1:]))  # [0] is "body"


@v1.exception_handler(HTTPException)
async def _http_error(request: Request, e: HTTPException) -> JSONResponse:
    if e.status_code in (404, 405):
        return error_response(request, ApiError("not_found", "There is no such route"))
    return error_response(request, ApiError("invalid_request", str(e.detail)))


class Scope:
    """Dependency that needs one scope. Tests read ``name`` to check openapi.yaml."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, request: Request) -> Key:
        key: Key = request.state.key
        if self.name not in key.scopes:
            raise ApiError("missing_scope", f"This key needs the {self.name} scope")
        return key


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


Address = Annotated[
    str, Field(min_length=1, max_length=4000, pattern=r"^\s*[Hh][Tt][Tt][Pp][Ss]?://")]
SearchText = Annotated[str, Field(min_length=2, max_length=400, pattern=r"\S")]


class PageFetch(Body):
    url: Address
    max_chars: Annotated[int, Field(ge=1, le=service.MAX_TEXT)] = 20_000
    fresh: bool = False


class Search(Body):
    query: SearchText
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


class LookupInput(Body):
    email: Annotated[str, Field(max_length=320)] | None = None
    linkedin_url: Annotated[str, Field(max_length=500)] | None = None
    full_name: Annotated[str, Field(max_length=200)] | None = None
    company_domain: Annotated[str, Field(max_length=253)] | None = None
    company_name: Annotated[str, Field(max_length=200)] | None = None


class Lookup(Body):
    kind: Literal["person", "company", "person_email", "email_check", "phone"]
    input: LookupInput
    max_cost_usd: Annotated[Decimal, Field(ge=Decimal("0.0001"), le=5, decimal_places=4)]


def idempotency_key_of(value: str | None) -> str:
    """The header, with or without the quotes the IETF draft puts around it."""
    value = (value or "").strip()
    if len(value) > 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if not value:
        raise ApiError("idempotency_key_missing", "This request needs an Idempotency-Key header")
    if not re.fullmatch(r"[\x20-\x7e]{1,200}", value):
        raise ApiError("invalid_request", "Idempotency-Key: at most 200 plain characters",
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
        idempotency_key_of(idempotency_key), request.state.request_id)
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
    cursor: Annotated[str, Query(max_length=300, pattern=health.CURSOR)] = "",
) -> dict[str, Any]:
    return await health.list_sources(limit, cursor)


class DatasetPlan(Body):
    task: Annotated[str, Field(min_length=3, max_length=2000, pattern=r"\S")]


class Column(Body):
    name: Annotated[str, Field(min_length=1, max_length=60, pattern=r"\S")]
    description: Annotated[str, Field(max_length=300)] = ""


class DatasetCreate(DatasetPlan):
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    columns: Annotated[list[Column], Field(min_length=1, max_length=20)]
    urls: Annotated[list[Address], Field(max_length=200)] = []
    searches: Annotated[list[SearchText], Field(max_length=10)] = []
    one_row_per_page: bool = False
    follow_pages: bool = True
    open_rows: bool = False
    max_pages: Annotated[int, Field(ge=1, le=200)] = 20
    max_rows: Annotated[int, Field(ge=1, le=2000)] = 200


Limit = Annotated[int, Query(ge=1, le=200)]
Cursor = Annotated[str, Query(max_length=300)]


@v1.post("/dataset-plans", operation_id="planDataset")
async def plan_dataset(
    body: DatasetPlan, _: Annotated[Key, Depends(Scope("datasets:write"))],
) -> dict[str, Any]:
    return await plans.plan(body.task)


@v1.post("/datasets", operation_id="createDataset", status_code=202)
async def create_dataset(
    body: DatasetCreate, request: Request, response: Response,
    key: Annotated[Key, Depends(Scope("datasets:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    dataset, replayed = await datasets.create(
        key, body.model_dump(), idempotency_key_of(idempotency_key), request.state.request_id)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return dataset


@v1.get("/datasets", operation_id="listDatasets")
async def list_datasets(
    key: Annotated[Key, Depends(Scope("datasets:read"))], limit: Limit = 50, cursor: Cursor = "",
) -> dict[str, Any]:
    return await datasets.list_all(key, limit, cursor)


@v1.get("/datasets/{id}", operation_id="getDataset")
async def get_dataset(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
) -> dict[str, Any]:
    return await datasets.get(key, id)


@v1.get("/datasets/{id}/rows", operation_id="listDatasetRows")
async def list_dataset_rows(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
    limit: Limit = 50, cursor: Cursor = "",
) -> dict[str, Any]:
    return await datasets.rows(key, id, limit, cursor)


@v1.get("/datasets/{id}/pages", operation_id="listDatasetPages")
async def list_dataset_pages(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
    limit: Limit = 50, cursor: Cursor = "",
) -> dict[str, Any]:
    return await datasets.pages(key, id, limit, cursor)


@v1.post("/datasets/{id}/cancel", operation_id="cancelDataset")
async def cancel_dataset(
    id: str, request: Request, key: Annotated[Key, Depends(Scope("datasets:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    idempotency_key_of(idempotency_key)  # a repeat finds it cancelled and changes nothing
    return await datasets.cancel(key, id, request.state.request_id)


class Watch(Body):
    every: Literal["day", "week", "month"] = "week"


@v1.post("/datasets/{id}/watch", operation_id="watchDataset")
async def watch_dataset(
    id: str, body: Watch, request: Request,
    key: Annotated[Key, Depends(Scope("datasets:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    idempotency_key_of(idempotency_key)  # a repeat finds it watched and changes nothing
    return await watches.start(key, id, body.every, request.state.request_id)


@v1.get("/datasets/{id}/watch", operation_id="getWatch")
async def get_watch(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
) -> dict[str, Any]:
    return await watches.get(key, id)


@v1.get("/datasets/{id}/watch/rows", operation_id="listWatchRows")
async def list_watch_rows(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
    limit: Limit = 50, cursor: Cursor = "",
) -> dict[str, Any]:
    return await watches.rows(key, id, limit, cursor)


@v1.get("/datasets/{id}/watch/changes", operation_id="listWatchChanges")
async def list_watch_changes(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
    limit: Limit = 50, cursor: Cursor = "",
) -> dict[str, Any]:
    return await watches.changes(key, id, limit, cursor)


@v1.get("/datasets/{id}/watch/checks", operation_id="listWatchChecks")
async def list_watch_checks(
    id: str, key: Annotated[Key, Depends(Scope("datasets:read"))],
    limit: Limit = 50, cursor: Cursor = "",
) -> dict[str, Any]:
    return await watches.checks(key, id, limit, cursor)


@v1.post("/datasets/{id}/watch/check", operation_id="checkWatchNow")
async def check_watch_now(
    id: str, key: Annotated[Key, Depends(Scope("datasets:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    idempotency_key_of(idempotency_key)  # a repeat finds the check due or under way
    return await watches.check_now(key, id)


@v1.post("/datasets/{id}/watch/stop", operation_id="stopWatch")
async def stop_watch(
    id: str, request: Request, key: Annotated[Key, Depends(Scope("datasets:write"))],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    idempotency_key_of(idempotency_key)  # a repeat finds it stopped and changes nothing
    return await watches.stop(key, id, request.state.request_id)


class RecordReport(Body):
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
        idempotency_key_of(idempotency_key), request.state.request_id)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return report


class Bounce(BaseModel):
    problem: str
    address_uid: Annotated[str, Field(pattern=r"^per_[0-9a-f]{32}$")]


class Event(BaseModel):
    """A sender may add fields and events, so what is not known here is left alone."""

    type: str
    data: dict[str, Any]


@v1.post("/webhooks/harbinger", operation_id="receiveHarbingerEvent", status_code=204)
async def receive_harbinger_event(event: Event, request: Request) -> None:
    if request.state.key.id is not None:
        raise ApiError("unauthorized", "This route takes signed events, not an API key")
    if event.type != "contact.bounced":
        return
    try:
        bounce = Bounce.model_validate(event.data)
    except ValidationError as e:
        first = e.errors()[0]
        raise bad_input(first, ("data", *first["loc"])) from None
    if bounce.problem == "hard_bounce":
        await health.report(
            request.state.key, "hard_bounce", None, bounce.address_uid,
            request.headers["webhook-id"], request.state.request_id, "webhook")
