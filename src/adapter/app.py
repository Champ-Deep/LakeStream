"""Standalone ChampSet adapter service: no database, no Redis, no job queue.

Run it with ``SERVICE_MODE=adapter ./entrypoint.sh`` or
``uvicorn src.adapter.app:app``. It is what the Cloudflare Container in
``cloudflare/`` runs. Routes:

* ``GET  /health``           readiness check (no auth)
* ``POST /fetch``            {url} -> {title, text, markdown, ...}
* ``POST /rows``             {domain, template, ...} -> {rows, counts, ...}

``/api/champset/fetch`` and ``/api/champset/rows`` are accepted too, so a
caller can use the same paths against this service and the full app.
Every route but /health needs ``ADAPTER_API_TOKEN`` as X-API-Key or Bearer.
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request

from src.adapter import champset
from src.api.routes.champset import FetchInput, RowsInput
from src.config.settings import get_settings

app = FastAPI(title="LakeStream ChampSet adapter", docs_url=None, redoc_url=None)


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
