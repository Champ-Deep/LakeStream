"""Collections: say what you want from the web, get rows with the words they were read from."""

import asyncio
import csv
import io
import re
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from src.api.middleware.auth import require_org
from src.db.pool import get_pool
from src.services import collect, workbook

router = APIRouter(prefix="/collections", tags=["collections"])

Cursor = Annotated[str, Query(max_length=300)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanInput(_Body):
    task: str = Field(min_length=3, max_length=2000, pattern=r"\S")


class ColumnInput(_Body):
    name: str = Field(min_length=1, max_length=60, pattern=r"\S")
    description: str = Field(default="", max_length=300)


class StartInput(PlanInput):
    request_id: UUID  # the same one again gives the same collection
    name: str | None = Field(default=None, min_length=1, max_length=120)
    columns: list[ColumnInput] = Field(min_length=1, max_length=20)
    urls: list[Annotated[str, Field(max_length=4000)]] = Field(default=[], max_length=200)
    searches: list[Annotated[str, Field(max_length=400)]] = Field(default=[], max_length=10)
    one_row_per_page: bool = False
    follow_pages: bool = True
    open_rows: bool = False
    max_pages: int = Field(default=20, ge=1, le=200)
    max_rows: int = Field(default=200, ge=1, le=2000)


def _who(request: Request) -> tuple[UUID, UUID, UUID | None]:
    """Organisation, person, and the person to look for: nobody in particular for an admin."""
    org_id, user_id, is_admin = require_org(request)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")
    return UUID(org_id), UUID(user_id), None if is_admin else UUID(user_id)


def _told(e: collect.CollectError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.message)


@router.get("")
async def list_collections(request: Request) -> dict[str, Any]:
    _, _, look_for = _who(request)
    try:
        return {"collections": await collect.list_own(await get_pool(), look_for)}
    except collect.CollectError as e:
        raise _told(e) from e


@router.post("/plan")
async def plan(request: Request, body: PlanInput) -> dict[str, Any]:
    """Columns and searches for a task, to check. A page that it names is looked at."""
    _who(request)
    try:
        return await collect.plan(body.task.strip())
    except collect.CollectError as e:
        raise _told(e) from e


@router.post("", status_code=202)
async def start(request: Request, body: StartInput) -> dict[str, str]:
    org_id, user_id, _ = _who(request)
    try:
        started = await collect.start(
            await get_pool(),
            org_id,
            user_id,
            body.request_id,
            body.model_dump(exclude={"request_id"}),
        )
    except collect.CollectError as e:
        raise _told(e) from e
    return {"id": str(started)}


@router.get("/{id}")
async def get_collection(request: Request, id: UUID) -> dict[str, Any]:
    _, _, look_for = _who(request)
    try:
        return await collect.get(await get_pool(), look_for, id)
    except collect.CollectError as e:
        raise _told(e) from e


@router.post("/{id}/stop")
async def stop(request: Request, id: UUID) -> dict[str, Any]:
    """Stop reading. The rows so far stay."""
    _, _, look_for = _who(request)
    try:
        return await collect.stop(await get_pool(), look_for, id)
    except collect.CollectError as e:
        raise _told(e) from e


class WatchInput(_Body):
    every: Literal["day", "week", "month"]


@router.post("/{id}/watch")
async def watch(request: Request, id: UUID, body: WatchInput) -> dict[str, Any]:
    """Read its pages again every day, week or month, and note what changed."""
    _, _, look_for = _who(request)
    try:
        return await collect.watch(await get_pool(), look_for, id, body.every)
    except collect.CollectError as e:
        raise _told(e) from e


@router.post("/{id}/watch/check")
async def check_now(request: Request, id: UUID) -> dict[str, Any]:
    _, _, look_for = _who(request)
    try:
        return await collect.check(await get_pool(), look_for, id)
    except collect.CollectError as e:
        raise _told(e) from e


@router.post("/{id}/watch/stop")
async def unwatch(request: Request, id: UUID) -> dict[str, Any]:
    _, _, look_for = _who(request)
    try:
        return await collect.unwatch(await get_pool(), look_for, id)
    except collect.CollectError as e:
        raise _told(e) from e


@router.get("/{id}/export.csv")
async def export(request: Request, id: UUID) -> Response:
    """Every row as plain text, each with its page and the words it was read from."""
    name, names, rows = await _everything(request, id)
    out = io.StringIO()
    out.write("\ufeff")  # Excel reads the file as UTF-8 only with this
    sheet = csv.writer(out)
    titles = [_plain(n) for n in names]
    # Columns that were filled from the pages behind the rows say which page that was.
    own = [n for n in names if any((r["cells"].get(n) or {}).get("source_url") for r in rows)]
    sheet.writerow([*titles, "Page", "Read on", *(f"{t}: words on the page" for t in titles),
                    *(f"{_plain(n)}: its page" for n in own)])
    for row in rows:
        cells = [row["cells"].get(n) or {} for n in names]
        sheet.writerow(
            [
                _plain(v)
                for v in (
                    *(c.get("value", "") for c in cells),
                    row["source_url"],
                    row["fetched_at"],
                    *(c.get("quote", "") for c in cells),
                    *((row["cells"].get(n) or {}).get("source_url", "") for n in own),
                )
            ]
        )
    return _download(out.getvalue(), "text/csv; charset=utf-8", f"{name}.csv")


@router.get("/{id}/export.xlsx")
async def export_excel(request: Request, id: UUID) -> Response:
    """Every row for Excel: prices as numbers, and a second sheet with the proof."""
    name, names, rows = await _everything(request, id)
    return _download(
        await asyncio.to_thread(workbook.build, names, rows),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"{name}.xlsx",
    )


async def _everything(request: Request, id: UUID) -> tuple[str, list[str], list[dict[str, Any]]]:
    """A name for the file, the columns, and all rows."""
    _, _, look_for = _who(request)
    pool = await get_pool()
    try:
        collection = await collect.get(pool, look_for, id)
        rows = [row async for row in collect.all_rows(pool, look_for, id)]
    except collect.CollectError as e:
        raise _told(e) from e
    name = re.sub(r"[^a-z0-9]+", "-", collection["name"].lower()).strip("-")[:60]
    return name or "collection", [c["name"] for c in collection["columns"]], rows


def _download(content: str | bytes, media_type: str, filename: str) -> Response:
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _plain(value: str) -> str:
    """Text from a web page must not run as a formula in a spreadsheet."""
    return f"'{value}" if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@router.get("/{id}/{what}")
async def get_part(
    request: Request,
    id: UUID,
    what: Literal["rows", "pages", "changes"],
    cursor: Cursor = "",
) -> dict[str, Any]:
    _, _, look_for = _who(request)
    try:
        return await collect.part(await get_pool(), look_for, id, what, cursor)
    except collect.CollectError as e:
        raise _told(e) from e
