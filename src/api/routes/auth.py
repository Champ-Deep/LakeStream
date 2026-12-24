"""Authentication API routes for login and user management.

Endpoints:
- POST /auth/signup - Disabled (returns 403)
- POST /auth/login - Authenticate user and return JWT
- GET /auth/me - Get current user profile
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from src.api.client_address import client_address
from src.api.middleware.auth import get_current_user
from src.db.pool import get_pool
from src.db.queries.users import (
    get_organization,
    update_last_login,
)
from src.models.auth import LoginRequest, LoginResponse, UserProfile
from src.services.auth import create_access_token
from src.services.sign_in import WINDOW_MINUTES, TooManyAttemptsError, sign_in

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/signup")
async def signup():
    """Self-registration is disabled. Use team invites or admin user creation."""
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Self-registration is disabled. Contact your admin for an invite.",
    )


@router.post("/login", response_model=LoginResponse)
async def login(request: LoginRequest, http: Request):
    """Login with email and password.

    Args:
        request: LoginRequest with email and password

    Returns:
        LoginResponse with access token and user profile

    Raises:
        HTTPException 401: If credentials are invalid
        HTTPException 403: If account is disabled
        HTTPException 429: After too many wrong passwords

    Example:
        POST /api/auth/login
        {
            "email": "john@acme.com",
            "password": "SecurePass123!"
        }

        Response:
        {
            "access_token": "eyJhbGc...",
            "token_type": "bearer",
            "user": {...}
        }
    """
    from src.config.settings import get_settings

    if get_settings().auth_provider == "clerk":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Password login is disabled; sign in with Clerk.",
        )

    pool = await get_pool()

    try:
        user = await sign_in(pool, request.email, request.password, client_address(http))
    except TooManyAttemptsError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=e.message,
            headers={"Retry-After": str(WINDOW_MINUTES * 60)},
        ) from e
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    # Check if account is active
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is disabled")

    # Update last login
    await update_last_login(pool, user.id)

    # Generate JWT token
    token = create_access_token(user.id, user.org_id, user.role, is_admin=user.is_admin)

    # Get organization details
    org = await get_organization(pool, user.org_id)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Organization not found"
        )

    return LoginResponse(
        access_token=token,
        user=UserProfile(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            org_id=user.org_id,
            org_name=org.name,
            role=user.role,
            team_id=user.team_id,
            is_admin=user.is_admin,
        ),
    )


@router.get("/me", response_model=UserProfile)
async def get_current_user_profile(user=Depends(get_current_user)):
    """Get current user profile from JWT token.

    Requires:
        Authorization: Bearer <token>

    Returns:
        UserProfile with user details

    Raises:
        HTTPException 401: If token is invalid or expired

    Example:
        GET /api/auth/me
        Headers: Authorization: Bearer eyJhbGc...

        Response:
        {
            "id": "123e4567-...",
            "email": "john@acme.com",
            "full_name": "John Doe",
            "org_id": "123e4567-...",
            "org_name": "Acme Corp",
            "role": "org_owner",
            "team_id": null
        }
    """
    pool = await get_pool()

    # Get user details from database
    from src.db.queries.users import get_user_by_id

    db_user = await get_user_by_id(pool, user["user_id"])
    if not db_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Get organization details
    org = await get_organization(pool, db_user.org_id)
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")

    return UserProfile(
        id=db_user.id,
        email=db_user.email,
        full_name=db_user.full_name,
        org_id=db_user.org_id,
        org_name=org.name,
        role=db_user.role,
        team_id=db_user.team_id,
        is_admin=db_user.is_admin,
    )


@router.post("/logout")
async def logout(request: Request):
    """Logout user by clearing the JWT cookie and the web session.

    The client should redirect to /login after successful logout.

    Returns:
        Response with deleted cookie and success message

    Example:
        POST /api/auth/logout

        Response:
        {
            "message": "Logged out successfully"
        }
    """
    request.session.clear()
    response = Response(
        content='{"message": "Logged out successfully"}',
        media_type="application/json",
    )
    response.delete_cookie("access_token", path="/")
    return response
