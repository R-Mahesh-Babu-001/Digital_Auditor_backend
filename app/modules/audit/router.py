"""FastAPI router for backend-driven Digital Audit endpoints."""
from fastapi import APIRouter, Depends

from app.modules.auth import AuthenticatedUser, Role, get_current_user, require_roles
from app.modules.auth.dependencies import assert_workspace_access, rate_limit
from app.modules.audit.schemas import (
    AuditStartRequest,
    AuditStartResponse,
    AuditStatusResponse,
)
from app.modules.audit.service import audit_service

router = APIRouter(prefix="/api/audit/runs", tags=["audit"])


@router.post(
    "/start",
    response_model=AuditStartResponse,
    dependencies=[Depends(rate_limit("audit_start", 10, 60))],
)
async def start_audit(
    request: AuditStartRequest,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Start a full backend-driven Digital Audit using the visible Playwright crawler."""
    assert_workspace_access(user, request.workspace_id, auto_provision=True)
    return await audit_service.start_audit(request, user_id=user.user_id)


@router.get("/{audit_id}/status", response_model=AuditStatusResponse)
def get_audit_status(
    audit_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get live audit progress and consolidated Markdown report when complete."""
    return audit_service.get_status(audit_id, user_id=user.user_id, is_admin=(user.role == Role.ADMIN))


@router.post("/{audit_id}/cancel", response_model=AuditStatusResponse)
async def cancel_audit(
    audit_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Cancel an active audit run and its underlying crawl."""
    return await audit_service.cancel_audit(audit_id, user_id=user.user_id, is_admin=(user.role == Role.ADMIN))
