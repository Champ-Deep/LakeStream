from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from src.api.middleware.auth import get_current_user
from src.db.pool import get_pool
from src.db.queries import domains as domain_queries
from src.models.domain_metadata import DomainMetadata

router = APIRouter(prefix="/domains")


def _own(user: dict) -> UUID | None:
    """The user whose domains to show, or None for an admin, who sees all."""
    return None if user.get("is_admin") else UUID(user["user_id"])


@router.get("", response_model=list[DomainMetadata])
async def list_domains(
    limit: int = 50,
    offset: int = 0,
    sort_by: str = "last_scraped_at",
    user: dict = Depends(get_current_user),
) -> list[DomainMetadata]:
    pool = await get_pool()
    return await domain_queries.list_domains(
        pool, limit=limit, offset=offset, sort_by=sort_by, user_id=_own(user),
    )


@router.get("/{domain}/stats")
async def get_domain_stats(domain: str, user: dict = Depends(get_current_user)) -> DomainMetadata:
    pool = await get_pool()
    meta = await domain_queries.get_domain_metadata(pool, domain, user_id=_own(user))
    if meta is None:
        raise HTTPException(status_code=404, detail="Domain not found")
    return meta
