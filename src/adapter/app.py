"""Standalone ChampSet adapter and data layer service: no Redis, no job queue.

Run it with ``SERVICE_MODE=adapter ./entrypoint.sh`` or
``uvicorn src.adapter.app:app``. It is what the Cloudflare Container in
``cloudflare/`` runs. Routes:

* ``GET  /health``           readiness check (no auth)
* ``POST /fetch``            {url} -> {title, text, markdown, ...}
* ``POST /rows``             {domain, template, ...} -> {rows, counts, ...}

``/api/champset/fetch`` and ``/api/champset/rows`` are accepted too, so a
caller can use the same paths against this service and the full app.
Those routes need ``ADAPTER_API_TOKEN`` as X-API-Key or Bearer, and no database.

``/api/v1`` is the shared data layer (``src/datalayer``, ``openapi.yaml``). It
has its own keys and needs ``DATA_LAYER_DATABASE_URL``; without it those routes
answer 503 and the rest works as before. ``/docs`` shows ``openapi.yaml``.
``/mcp`` offers the same actions as MCP tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import structlog
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse

from src.adapter import champset
from src.api.routes.champset import FetchInput, RowsInput
from src.config.settings import get_settings
from src.datalayer import dataset_runner, mcp
from src.datalayer.api import v1
from src.datalayer.db import close_pool
from src.datalayer.lookups import clear_old_answers, collect_pending
from src.datalayer.watches import clear_old_watches

log = structlog.get_logger()

OPENAPI = Path(__file__).parents[2] / "openapi.yaml"


async def _hourly() -> None:
    """Settle slow lookups, and clear answers and datasets older than 30 days."""
    while get_settings().data_layer_database_url:
        for job in (collect_pending, clear_old_answers, dataset_runner.clear_old_datasets,
                    clear_old_watches):
            try:
                await job()
            except Exception as e:  # the database may be away; the next hour tries again
                log.warning("data_layer_job_failed", job=job.__name__, error=type(e).__name__)
        await asyncio.sleep(3600)


@contextlib.asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    jobs = [asyncio.create_task(_hourly()), asyncio.create_task(dataset_runner.work())]
    async with mcp.running():
        yield
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)
    await close_pool()


app = FastAPI(title="LakeStream ChampSet adapter", docs_url=None, redoc_url=None,
              lifespan=_lifespan)
app.mount("/api/v1", v1)
app.add_route("/mcp", mcp.Endpoint())


def require_token(request: Request) -> None:
    expected = get_settings().adapter_api_token
    if not expected:
        raise HTTPException(status_code=503, detail="ADAPTER_API_TOKEN is not set")
    given = request.headers.get("X-API-Key", "")
    auth = request.headers.get("Authorization", "")
    if not given and auth.startswith("Bearer "):
        given = auth[len("Bearer "):]
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "service": "lakestream-champset-adapter"}


@app.get("/openapi.yaml")
async def openapi_file() -> FileResponse:
    return FileResponse(OPENAPI, media_type="application/yaml")


@app.get("/docs")
async def docs() -> HTMLResponse:
    return get_swagger_ui_html(openapi_url="/openapi.yaml", title="Data layer API")


@app.post("/fetch", dependencies=[Depends(require_token)])
@app.post("/api/champset/fetch", dependencies=[Depends(require_token)])
async def fetch(body: FetchInput) -> dict[str, Any]:
    try:
        return await champset.fetch_page(body.url, tier=body.tier, max_chars=body.max_chars)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@app.post("/rows", dependencies=[Depends(require_token)])
@app.post("/api/champset/rows", dependencies=[Depends(require_token)])
async def rows(body: RowsInput) -> dict[str, Any]:
    try:
        return await champset.ingest_domain(
            body.domain, template=body.template, data_types=body.data_types,
            max_pages=body.max_pages, tier=body.tier,
            include_content=body.include_content, timeout_seconds=body.timeout_seconds,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
