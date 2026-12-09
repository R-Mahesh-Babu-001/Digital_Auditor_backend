"""Authentication, RBAC, and workspace ownership module."""
from app.modules.auth.dependencies import (
    get_current_user,
    get_optional_user,
    require_roles,
)
from app.modules.auth.models import AuthenticatedUser, Role
from app.modules.auth.router import router as auth_router
from app.modules.auth.workspaces_router import router as workspaces_router

__all__ = [
    "AuthenticatedUser",
    "Role",
    "auth_router",
    "get_current_user",
    "get_optional_user",
    "require_roles",
    "workspaces_router",
]
