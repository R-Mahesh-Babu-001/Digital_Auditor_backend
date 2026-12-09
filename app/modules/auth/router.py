"""FastAPI router for authentication (/api/auth) and user profile."""
import os
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException

from app.modules.auth.dependencies import get_current_user, rate_limit
from app.modules.auth.models import AuthenticatedUser, Role
from app.modules.auth.schemas import (
    LoginRequest,
    LogoutResponse,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserProfileResponse,
)
from app.modules.auth.security import TokenError, create_jwt_token, decode_jwt_token
from app.modules.auth.store import auth_store

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _issue_tokens(
    user_id: str,
    email: str,
    full_name: str,
    role: Role,
    is_active: bool,
    created_at: Optional[str] = None,
) -> TokenResponse:
    access_token, _, access_exp = create_jwt_token(
        subject=user_id,
        email=email,
        role=role.value,
        token_type="access",
    )
    refresh_token, _, _ = create_jwt_token(
        subject=user_id,
        email=email,
        role=role.value,
        token_type="refresh",
    )
    ttl_min = int(os.getenv("AUTH_ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=ttl_min * 60,
        user=UserProfileResponse(
            user_id=user_id,
            email=email,
            full_name=full_name,
            role=role,
            is_active=is_active,
            created_at=created_at,
        ),
    )


@router.post("/register", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_register", 15, 60))])
def register(request: RegisterRequest):
    """Register a new user account. Non-admin self-registration defaults to AUDITOR."""
    # Prevent privilege escalation: self-registration cannot assign ADMIN unless it is the very first user.
    assigned_role = request.role or Role.AUDITOR
    if assigned_role == Role.ADMIN and auth_store.count_users() > 0:
        raise HTTPException(status_code=403, detail="Cannot self-register as ADMIN.")
    try:
        user = auth_store.create_user(
            email=request.email,
            password=request.password,
            full_name=request.full_name,
            role=assigned_role,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _issue_tokens(user.user_id, user.email, user.full_name, user.role, user.is_active, user.created_at)


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_login", 20, 60))])
def login(request: LoginRequest):
    """Authenticate with email and password and receive JWT access + refresh tokens."""
    user = auth_store.authenticate_user(email=request.email, password=request.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return _issue_tokens(user.user_id, user.email, user.full_name, user.role, user.is_active, user.created_at)


@router.post("/refresh", response_model=TokenResponse, dependencies=[Depends(rate_limit("auth_refresh", 30, 60))])
def refresh(request: RefreshRequest):
    """Rotate refresh token and issue a new access token."""
    try:
        payload = decode_jwt_token(request.refresh_token, expected_type="refresh")
    except TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    jti = str(payload["jti"])
    if auth_store.is_token_revoked(jti):
        raise HTTPException(status_code=401, detail="Refresh token has been revoked.")

    user = auth_store.get_user_by_id(str(payload["sub"]))
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="User account is inactive or not found.")

    auth_store.revoke_token(jti=jti, user_id=user.user_id, expires_at=int(payload["exp"]))
    return _issue_tokens(user.user_id, user.email, user.full_name, user.role, user.is_active, user.created_at)


@router.post("/logout", response_model=LogoutResponse)
def logout(
    body: RefreshRequest | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Revoke the current access token (and optional refresh token)."""
    import time

    exp_fallback = int(time.time()) + 3600
    auth_store.revoke_token(jti=user.token_jti, user_id=user.user_id, expires_at=exp_fallback)
    if body and body.refresh_token:
        try:
            ref_payload = decode_jwt_token(body.refresh_token, expected_type="refresh")
            auth_store.revoke_token(
                jti=str(ref_payload["jti"]),
                user_id=user.user_id,
                expires_at=int(ref_payload["exp"]),
            )
        except TokenError:
            pass
    return LogoutResponse(logged_out=True, message="Logged out successfully.")


@router.get("/me", response_model=UserProfileResponse)
def get_me(user: AuthenticatedUser = Depends(get_current_user)):
    """Return the authenticated user's profile."""
    return UserProfileResponse(
        user_id=user.user_id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        is_active=user.is_active,
        created_at=user.created_at,
    )
