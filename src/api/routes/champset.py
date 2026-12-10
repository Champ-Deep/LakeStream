"""ChampSet adapter endpoints: /api/champset/fetch and /api/champset/rows.

Both need a LakeStream login or an X-API-Key header, because they fetch any
site they are given. See src/adapter/champset.py for the contract.
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from src.adapter import champset
from src.api.middleware.auth import require_org

router = APIRouter(prefix="/champset", tags=["champset"])


class FetchInput(BaseModel):
    url: str = Field(min_length=4)
    tier: str | None = None
    max_chars: int | None = Field(default=None, gt=0)


class RowsInput(BaseModel):
    domain: str = Field(min_length=3)
    template: str | None = "auto"
    data_types: list[str] | None = None
    max_pages: int = Field(default=champset.DEFAULT_MAX_PAGES, gt=0,
                           le=champset.MAX_PAGES_LIMIT)
    tier: str | None = None
    include_content: bool = False
    timeout_seconds: int = Field(default=champset.DEFAULT_TIMEOUT_SECONDS, ge=10, le=600)


@router.post("/fetch")
async def fetch(body: FetchInput, request: Request) -> dict[str, Any]:
    """One URL in, {title, text, markdown, tier_used, ...} out."""
    require_org(request)
    try:
        return await champset.fetch_page(body.url, tier=body.tier, max_chars=body.max_chars)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@router.post("/rows")
async def rows(body: RowsInput, request: Request) -> dict[str, Any]:
    """A domain and a template in, flat rows out (same columns as the CSV export)."""
    require_org(request)
    try:
        return await champset.ingest_domain(
            body.domain, template=body.template, data_types=body.data_types,
            max_pages=body.max_pages, tier=body.tier,
            include_content=body.include_content, timeout_seconds=body.timeout_seconds,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
