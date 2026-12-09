"""FastAPI dependencies for authentication, RBAC, workspace isolation, and rate limiting."""
from collections import defaultdict, deque
import os
import threading
import time
from typing import Callable, Optional

from fastapi import Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.modules.auth.models import AuthenticatedUser, Role
from app.modules.auth.security import TokenError, decode_jwt_token
from app.modules.auth.store import auth_store

_bearer_scheme = HTTPBearer(auto_error=False)


def _extract_token(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials],
    token_query: Optional[str],
) -> Optional[str]:
    if credentials and credentials.credentials:
        return credentials.credentials.strip()
    if token_query and token_query.strip():
        return token_query.strip()
    cookie_tok = request.cookies.get("access_token")
    if cookie_tok and cookie_tok.strip():
        return cookie_tok.strip()
    return None


def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
    token: Optional[str] = Query(default=None, include_in_schema=False),
) -> AuthenticatedUser:
    """Validate Bearer JWT (or ?token= for SSE/MJPEG img tags) and return AuthenticatedUser."""
    raw_token = _extract_token(request, credentials, token)
    if not raw_token:
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = decode_jwt_token(raw_token, expected_type="access")
    except TokenError as exc:
        raise HTTPException(
            status_code=401,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    jti = str(payload["jti"])
    if auth_store.is_token_revoked(jti):
        raise HTTPException(
            status_code=401,
            detail="Authentication token has been revoked.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_rec = auth_store.get_user_by_id(str(payload["sub"]))
    if user_rec is None or not user_rec.is_active:
        raise HTTPException(status_code=401, detail="User account is inactive or not found.")

    return AuthenticatedUser(
        user_id=user_rec.user_id,
        email=user_rec.email,
        full_name=user_rec.full_name,
        role=user_rec.role,
        is_active=user_rec.is_active,
        token_jti=jti,
        created_at=user_rec.created_at,
    )


def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
    token: Optional[str] = Query(default=None, include_in_schema=False),
) -> Optional[AuthenticatedUser]:
    raw_token = _extract_token(request, credentials, token)
    if not raw_token:
        return None
    return get_current_user(request, credentials, token)


def require_roles(*allowed_roles: Role) -> Callable[[AuthenticatedUser], AuthenticatedUser]:
    """Dependency factory enforcing RBAC role membership."""
    allowed = set(allowed_roles)

    def _checker(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        if user.role not in allowed:
            raise HTTPException(
                status_code=403,
                detail=f"Role '{user.role.value}' is not authorized for this operation.",
            )
        return user

    return _checker


def assert_workspace_access(
    user: AuthenticatedUser,
    workspace_id: Optional[str],
    *,
    auto_provision: bool = False,
) -> None:
    try:
        auth_store.check_workspace_access(user, workspace_id, auto_provision=auto_provision)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


class InMemoryRateLimiter:
    """
    Thread-safe sliding-window rate limiter.
    Note: Per-process in-memory; for multi-worker deployments, enforce rate limits at the reverse proxy or shared store.
    """

    def __init__(self):
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, max_requests: int, window_seconds: int) -> None:
        if os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() not in {"1", "true", "yes", "on"}:
            return
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            dq = self._hits[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= max_requests:
                raise HTTPException(
                    status_code=429,
                    detail="Rate limit exceeded. Please wait before retrying.",
                )
            dq.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = InMemoryRateLimiter()


def rate_limit(bucket: str, max_requests: int, window_seconds: int = 60):
    """FastAPI dependency enforcing per-IP / per-user sliding-window rate limits."""

    def _limiter(request: Request, user: Optional[AuthenticatedUser] = Depends(get_optional_user)) -> None:
        client_host = request.client.host if request.client else "unknown"
        actor = user.user_id if user else client_host
        rate_limiter.check(f"{bucket}:{actor}", max_requests=max_requests, window_seconds=window_seconds)

    return _limiter
