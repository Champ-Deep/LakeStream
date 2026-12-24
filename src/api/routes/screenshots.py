"""Serve captured page screenshots (v2)."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from src.api.middleware.auth import authorize_resource, get_current_user
from src.db.pool import get_pool
from src.db.queries.jobs import get_job
from src.services.storage import get_storage

router = APIRouter(prefix="/screenshots", tags=["screenshots"])


@router.get("/{job_id}/{name}")
async def get_screenshot(
    job_id: UUID, name: str, user: dict = Depends(get_current_user),
) -> Response:
    """Return a PNG screenshot of one of the caller's own jobs."""
    job = await get_job(await get_pool(), job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Not found")
    authorize_resource(
        resource_org_id=job.org_id,
        resource_user_id=job.user_id,
        caller_org_id=user["org_id"],
        caller_user_id=user.get("user_id"),
        caller_is_admin=user.get("is_admin", False),
    )
    data = get_storage().read_screenshot(f"{job_id}/{name}")
    if data is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=data, media_type="image/png")
