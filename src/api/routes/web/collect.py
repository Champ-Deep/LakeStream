"""The Collect screens. They ask /api/collections for everything."""

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.api.routes.web._shared import _get_user_filter, _require_login, get_templates
from src.db.pool import get_pool
from src.services import collect

router = APIRouter(tags=["web"])


@router.get("/collect", response_class=HTMLResponse)
async def collect_page(request: Request):
    if redirect := _require_login(request):
        return redirect
    return get_templates().TemplateResponse(
        request, "pages/collect/new.html", {"active_page": "collect", "ready": collect.ready()}
    )


@router.get("/collect/{id}", response_class=HTMLResponse)
async def collection_page(request: Request, id: UUID):
    if redirect := _require_login(request):
        return redirect
    try:
        found = await collect.get(await get_pool(), _get_user_filter(request), id)
    except collect.CollectError as e:
        if e.status == 404:
            return RedirectResponse(url="/collect", status_code=302)
        found = None  # the screen asks again by itself
    return get_templates().TemplateResponse(
        request,
        "pages/collect/one.html",
        {"active_page": "collect", "id": str(id), "name": found["name"] if found else "Collection"},
    )
