"""General Chat Attachments module (distinct from Guidelines)."""
from app.modules.attachments.router import router as attachments_router
from app.modules.attachments.service import attachment_service

__all__ = ["attachments_router", "attachment_service"]
