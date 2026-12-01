"""FastAPI router for browser endpoints."""
from fastapi import APIRouter
from app.modules.browser.schemas import (
    BrowserOpenRequest,
    BrowserOpenResponse,
    BrowserScreenshotResponse,
    BrowserCloseResponse,
    BrowserSessionStatus,
)
from app.modules.browser.service import browser_service

router = APIRouter(prefix="/api/browser", tags=["browser"])


@router.post("/open", response_model=BrowserOpenResponse)
async def open_website(request: BrowserOpenRequest):
    """Open a website in managed Chromium, navigate, and capture initial screenshot."""
    return await browser_service.open_website(request.url)


@router.get("/{session_id}/screenshot", response_model=BrowserScreenshotResponse)
async def get_screenshot(session_id: str):
    """Capture and return a fresh screenshot from an active browser session."""
    return await browser_service.capture_screenshot(session_id)


@router.delete("/{session_id}", response_model=BrowserCloseResponse)
async def close_session(session_id: str):
    """Close an active browser session and release Chromium page/context resources."""
    return await browser_service.close_session(session_id)


@router.get("/{session_id}/status", response_model=BrowserSessionStatus)
def get_session_status(session_id: str):
    """Get status and metadata for a specific browser session."""
    return browser_service.get_status(session_id)
