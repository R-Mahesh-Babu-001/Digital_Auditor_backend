"""FastAPI router for backend-driven Digital Audit endpoints."""
from fastapi import APIRouter

from app.modules.audit.schemas import (
    AuditStartRequest,
    AuditStartResponse,
    AuditStatusResponse,
)
from app.modules.audit.service import audit_service

router = APIRouter(prefix="/api/audit/runs", tags=["audit"])


@router.post("/start", response_model=AuditStartResponse)
async def start_audit(request: AuditStartRequest):
    """Start a full backend-driven Digital Audit using the visible Playwright crawler."""
    return await audit_service.start_audit(request)


@router.get("/{audit_id}/status", response_model=AuditStatusResponse)
def get_audit_status(audit_id: str):
    """Get live audit progress and consolidated Markdown report when complete."""
    return audit_service.get_status(audit_id)


@router.post("/{audit_id}/cancel", response_model=AuditStatusResponse)
async def cancel_audit(audit_id: str):
    """Cancel an active audit run and its underlying crawl."""
    return await audit_service.cancel_audit(audit_id)
