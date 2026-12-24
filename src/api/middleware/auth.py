"""Authentication middleware for JWT validation and request-state population.

This middleware:
1. Extracts JWT tokens from Authorization header OR access_token cookie
2. Validates token and extracts claims (user_id, org_id, role)
3. Stores user context (user_id, org_id, role, is_admin) in request.state for route access
4. Redirects unauthenticated users to /login for protected web routes

Note: Row-Level Security is disabled at the database level (see
src/db/migrations/017_disable_rls.sql). Org/user data isolation is enforced
entirely in application code via explicit `WHERE org_id = $1` filtering in
each query (see e.g. src/api/routes/web.py's _get_user_filter helper), not
via a PostgreSQL session variable.
"""

import asyncio
import hashlib
from uuid import UUID

import jwt
import structlog
from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBearer
from starlette.middleware.base import BaseHTTPMiddleware

from src.config.settings import get_settings
from src.db.pool import get_pool
from src.db.queries.users import get_user_by_id
from src.models.auth import User
from src.services.auth import decode_access_token
from src.services.collect import first_page

security = HTTPBearer()
log = structlog.get_logger()

# Web routes that don't require authentication
PUBLIC_PATHS = {"/login", "/ping"}
PUBLIC_PREFIXES = ("/api/", "/static/")


def _context(user: User) -> dict:
    return {
        "user_id": str(user.id),
        "org_id": str(user.org_id),
        "role": user.role,
        "is_admin": user.is_admin,
    }


async def active_user(user_id: str) -> dict | None:
    """Who this is now, or None when they are disabled or gone.

    A token or a session says who signed in. Whether they may still, and as what,
    is read from the database for each request, so a change counts at once.
    """
    user = await get_user_by_id(await get_pool(), UUID(str(user_id)))
    return _context(user) if user and user.is_active else None


async def resolve_token_context(token: str) -> dict | None:
    """Resolve a session token to {user_id, org_id, role, is_admin} or None.

    Verifies Clerk session JWTs when auth_provider="clerk" (lazy-provisioning the
    local user), falling back to the legacy HS256 token when enable_legacy_jwt is
    set. This is the single verification path shared by the middleware and
    get_current_user.
    """
    settings = get_settings()

    if settings.auth_provider == "clerk":
        try:
            from src.db.queries.users import get_or_create_by_clerk_id
            from src.services.clerk import claims_to_context, verify_clerk_token

            ctx = claims_to_context(verify_clerk_token(token))
            pool = await get_pool()
            user = await get_or_create_by_clerk_id(
                pool, ctx["clerk_user_id"], ctx["email"], ctx["is_admin"], ctx["role"],
                link_by_email=settings.clerk_link_by_email,
                clerk_org_id=ctx.get("clerk_org_id", ""),
                clerk_org_name=ctx.get("clerk_org_slug", ""),
                clerk_org_role=ctx.get("clerk_org_role", ""),
                meta_org_id=ctx.get("meta_org_id", ""),
            )
            # A disabled user is refused here, not tried again as a legacy token.
            return _context(user) if user.is_active else None
        except Exception as e:
            log.debug("clerk_verify_failed", error=str(e))
            if not settings.enable_legacy_jwt:
                return None

    # Legacy HS256 path
    try:
        return await active_user(decode_access_token(token)["user_id"])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        return None
    except Exception as e:
        log.warning("legacy_token_error", error=str(e))
        return None


async def get_current_user(request: Request):
    """Extract and validate user from JWT token, API key, or session cookie.

    Checks authentication sources in order:
    1. request.state (set by TenantContextMiddleware from API key / JWT / session)
    2. Authorization: Bearer <JWT> header (fallback for direct use)

    This dependency can be used in route handlers to require authentication:

    @router.get("/protected")
    async def protected_route(user = Depends(get_current_user)):
        return {"user_id": user["user_id"], "org_id": user["org_id"]}

    Returns:
        Dictionary with user claims: {user_id, org_id, role, is_admin}

    Raises:
        HTTPException 401: If no valid authentication found
    """
    # 1. Check if middleware already authenticated (API key, cookie session, or JWT)
    user_id = getattr(request.state, "user_id", None)
    org_id = getattr(request.state, "org_id", None)
    if user_id and org_id:
        return {
            "user_id": str(user_id),
            "org_id": str(org_id),
            "role": getattr(request.state, "role", "member"),
            "is_admin": getattr(request.state, "is_admin", False),
        }

    # 2. Fallback: direct token check (Clerk or legacy) for endpoints bypassing middleware
    auth_header = request.headers.get("Authorization", "")
    token = None
    if auth_header.startswith("Bearer "):
        token = auth_header.replace("Bearer ", "")
    elif "__session" in request.cookies:
        token = request.cookies["__session"]
    elif "access_token" in request.cookies:
        token = request.cookies["access_token"]

    if token:
        ctx = await resolve_token_context(token)
        if ctx:
            return ctx

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_org(request: Request) -> tuple[str, str | None, bool]:
    """Assert the request is authenticated and return (org_id, user_id, is_admin).

    Use this in routes that read request.state directly (instead of
    Depends(get_current_user)) to avoid the silent-None code paths where
    org_id ends up as Python None and queries fall through to the default org.

    Returns:
        Tuple of (org_id, user_id, is_admin). org_id is always a string;
        user_id may be None for API-key auth that lacks a user binding,
        though current api_keys queries always set both.

    Raises:
        HTTPException 401: If org_id is not set on request.state.
    """
    org_id = getattr(request.state, "org_id", None)
    if not org_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user_id = getattr(request.state, "user_id", None)
    is_admin = bool(getattr(request.state, "is_admin", False))
    return str(org_id), str(user_id) if user_id else None, is_admin


def authorize_resource(
    *,
    resource_org_id,
    resource_user_id,
    caller_org_id: str,
    caller_user_id: str | None,
    caller_is_admin: bool,
) -> None:
    """Raise 404 if the caller cannot access this resource.

    Authorization rules:
      - Admins can access anything.
      - Non-admins must match the resource's org_id.
      - When the resource has a user_id, non-admins must also match it
        (so users in the same org can't read each other's jobs).

    We deliberately raise 404 rather than 403 so cross-tenant probing
    can't enumerate which UUIDs exist.
    """
    if caller_is_admin:
        return

    if resource_org_id is not None and str(resource_org_id) != caller_org_id:
        raise HTTPException(status_code=404, detail="Not found")

    if (
        resource_user_id is not None
        and caller_user_id is not None
        and str(resource_user_id) != caller_user_id
    ):
        raise HTTPException(status_code=404, detail="Not found")


def _set_state(request: Request, ctx: dict) -> None:
    for name in ("user_id", "org_id", "role", "is_admin"):
        setattr(request.state, name, ctx[name])


class TenantContextMiddleware(BaseHTTPMiddleware):
    """Middleware to set request.state from JWT or session.

    Registered AFTER SessionMiddleware so request.session is available.
    Extracts JWT from Authorization header or access_token cookie,
    populates request.state with user/org context, and redirects
    unauthenticated users. Org/user scoping is enforced by each query's
    own WHERE clause, not by PostgreSQL RLS (which is disabled).
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # 1. Check for API key auth (X-API-Key header) — used by Chrome extension
        api_key_header = request.headers.get("X-API-Key")
        authenticated = False

        if api_key_header:
            try:
                from src.db.queries.api_keys import get_api_key_by_hash, touch_api_key

                key_hash = hashlib.sha256(api_key_header.encode()).hexdigest()
                pool = await get_pool()
                key_record = await get_api_key_by_hash(pool, key_hash)
                if key_record:
                    request.state.user_id = str(key_record["user_id"])
                    request.state.org_id = str(key_record["org_id"])
                    request.state.role = "member"
                    request.state.is_admin = False
                    request.state.api_key_id = str(key_record["id"])
                    authenticated = True
                    asyncio.create_task(touch_api_key(pool, key_record["id"]))
            except Exception as exc:
                log.warning("api_key_auth_error", error=str(exc))

        # 2. Extract token: Authorization Bearer, Clerk __session cookie, or legacy cookie
        token = None
        if not authenticated:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header.replace("Bearer ", "")
            elif "__session" in request.cookies:
                token = request.cookies["__session"]
            elif "access_token" in request.cookies:
                token = request.cookies["access_token"]

        if not authenticated and token:
            ctx = await resolve_token_context(token)
            if ctx:
                _set_state(request, ctx)
                authenticated = True

        # 3. The web UI's own session. A session of a disabled user is ended.
        session = request.scope.get("session")
        if not authenticated and session and session.get("user_id"):
            try:
                ctx = await active_user(session["user_id"])
                if ctx:
                    _set_state(request, ctx)
                    authenticated = True
                else:
                    session.clear()
            except Exception as exc:
                log.warning("session_auth_error", error=str(exc))

        # Redirect authenticated users away from login to dashboard
        if authenticated and path == "/login":
            return RedirectResponse(url=first_page(), status_code=302)

        # Protect web routes — redirect unauthenticated users to /login
        is_public = path in PUBLIC_PATHS or any(path.startswith(p) for p in PUBLIC_PREFIXES)
        if not is_public and not authenticated:
            response = RedirectResponse(url="/login", status_code=302)
            if "access_token" in request.cookies:
                response.delete_cookie("access_token", path="/")
            return response

        response = await call_next(request)
        return response
