"""Login and logout routes."""

import structlog
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.api.client_address import client_address
from src.api.routes.web._shared import (
    _auth_user_id,
    _clerk_frontend_api,
    get_templates,
)
from src.services import collect

logger = structlog.get_logger()
router = APIRouter(tags=["web"])


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Login page. Renders Clerk.js when auth_provider='clerk', else the legacy form."""
    if _auth_user_id(request):
        return RedirectResponse(url=collect.first_page(), status_code=302)
    from src.config.settings import get_settings

    cfg = get_settings()
    return get_templates().TemplateResponse(
        request,
        "pages/login.html",
        {
            "request": request,
            "first_page": collect.first_page(),
            "error": None,
            "email": None,
            "auth_provider": cfg.auth_provider,
            "clerk_publishable_key": cfg.clerk_publishable_key,
            "clerk_frontend_api": _clerk_frontend_api(cfg.clerk_publishable_key),
        },
    )


@router.post("/login")
async def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
):
    """Handle login form submission."""
    from src.config.settings import get_settings

    if get_settings().auth_provider == "clerk":
        # The Clerk login page never renders this form; a direct POST is a
        # stale client or a probe for the retired password path.
        raise HTTPException(
            status_code=410, detail="Password login is disabled; sign in with Clerk."
        )

    from src.db.pool import get_pool
    from src.db.queries.users import update_last_login
    from src.services.sign_in import TooManyAttemptsError, sign_in

    def refused(error: str, status_code: int):
        return get_templates().TemplateResponse(
            request,
            "pages/login.html",
            {"request": request, "error": error, "email": email},
            status_code=status_code,
        )

    pool = await get_pool()
    try:
        user = await sign_in(pool, email, password, client_address(request))
    except TooManyAttemptsError as e:
        return refused(e.message, 429)
    if not user:
        return refused("Invalid email or password", 401)
    if not user.is_active:
        return refused("Account is disabled", 403)

    await update_last_login(pool, user.id)
    request.session["user_id"] = str(user.id)
    request.session["org_id"] = str(user.org_id)
    request.session["role"] = user.role
    request.session["email"] = user.email
    request.session["is_admin"] = user.is_admin
    request.session["full_name"] = user.full_name or user.email

    from src.config.settings import get_settings
    from src.services.auth import create_access_token

    cfg = get_settings()
    token = create_access_token(user.id, user.org_id, user.role, is_admin=user.is_admin)
    response = RedirectResponse(url=collect.first_page(), status_code=302)
    response.set_cookie(
        "access_token",
        token,
        httponly=True,
        secure=cfg.secure_cookies,
        samesite="lax",
        max_age=cfg.access_token_expire_hours * 3600,
    )
    return response


@router.get("/logout")
async def logout(request: Request):
    """Log out: clear the local session + JWT cookie, and Clerk session if active."""
    request.session.clear()
    from src.config.settings import get_settings

    cfg = get_settings()
    if cfg.auth_provider == "clerk":
        # Clerk's session cookie is managed by Clerk.js; sign out client-side.
        fapi = _clerk_frontend_api(cfg.clerk_publishable_key)
        html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Signing out…</title>
<script async crossorigin="anonymous"
  data-clerk-publishable-key="{cfg.clerk_publishable_key}"
  src="https://{fapi}/npm/@clerk/clerk-js@5/dist/clerk.browser.js"
  onload="(async()=>{{try{{await window.Clerk.load();await window.Clerk.signOut();}}catch(e){{}}window.location.href='/login';}})()"></script>
</head><body>Signing out…</body></html>"""
        response = HTMLResponse(content=html)
    else:
        response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie("access_token", path="/")
    return response
