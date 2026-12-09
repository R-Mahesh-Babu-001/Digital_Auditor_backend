"""FastAPI router for website crawler endpoints."""
import asyncio
import json
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.modules.auth import AuthenticatedUser, Role, get_current_user, require_roles
from app.modules.auth.dependencies import rate_limit
from app.modules.conversations.store import conversation_store
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.schemas import (
    CrawlCancelResponse,
    CrawlResultsResponse,
    CrawlStartRequest,
    CrawlStartResponse,
    CrawlStatusResponse,
    PageDetailSchema,
)
from app.modules.crawler.service import crawl_service

router = APIRouter(prefix="/api/crawler", tags=["crawler"])


def _assert_crawl_owner(crawl_id: str, user: AuthenticatedUser) -> None:
    if user.role == Role.ADMIN:
        return
    session = crawl_manager.get_session(crawl_id)
    if session and session.user_id and session.user_id != user.user_id:
        raise HTTPException(status_code=403, detail="You do not have access to this crawl session.")
    if not session:
        persisted = conversation_store.get_crawl_session(crawl_id)
        if persisted and persisted.get("user_id") and persisted["user_id"] != user.user_id:
            raise HTTPException(status_code=403, detail="You do not have access to this crawl session.")


@router.post(
    "/start",
    response_model=CrawlStartResponse,
    dependencies=[Depends(rate_limit("crawler_start", 10, 60))],
)
async def start_crawl(
    request: CrawlStartRequest,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Start a real Playwright Chromium website crawl."""
    return await crawl_service.start_crawl(request, user_id=user.user_id)


@router.get("/{crawl_id}/status", response_model=CrawlStatusResponse)
def get_crawl_status(
    crawl_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Return real-time crawl progress and counts."""
    return crawl_service.get_status(
        crawl_id,
        user_id=user.user_id,
        is_admin=(user.role == Role.ADMIN),
    )


@router.get("/{crawl_id}/results", response_model=CrawlResultsResponse)
def get_crawl_results(
    crawl_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Return structured extracted page records for a crawl."""
    _assert_crawl_owner(crawl_id, user)
    return crawl_service.get_results(crawl_id)


@router.get("/{crawl_id}/pages/{page_id}", response_model=PageDetailSchema)
def get_crawled_page(
    crawl_id: str,
    page_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Return full extraction data for an individual crawled page."""
    _assert_crawl_owner(crawl_id, user)
    return crawl_service.get_page_detail(crawl_id, page_id)


@router.post("/{crawl_id}/pages/{page_id}/refresh-screenshot")
async def refresh_crawled_page_screenshot(
    crawl_id: str,
    page_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Capture a fresh Playwright screenshot for a crawled page."""
    _assert_crawl_owner(crawl_id, user)
    return await crawl_service.refresh_page_screenshot(crawl_id, page_id)


@router.post("/{crawl_id}/pause", response_model=CrawlCancelResponse)
def pause_crawl(
    crawl_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Pause an active crawl."""
    _assert_crawl_owner(crawl_id, user)
    return crawl_service.pause_crawl(crawl_id)


@router.post("/{crawl_id}/resume", response_model=CrawlCancelResponse)
def resume_crawl(
    crawl_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Resume a paused crawl."""
    _assert_crawl_owner(crawl_id, user)
    return crawl_service.resume_crawl(crawl_id)


@router.post("/{crawl_id}/cancel", response_model=CrawlCancelResponse)
async def cancel_crawl(
    crawl_id: str,
    user: AuthenticatedUser = Depends(require_roles(Role.ADMIN, Role.AUDITOR)),
):
    """Cancel an active crawl safely and release browser resources."""
    _assert_crawl_owner(crawl_id, user)
    return await crawl_service.cancel_crawl(crawl_id)


@router.get("/{crawl_id}/stream")
async def stream_live_browser(
    crawl_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Stream the live Xvfb + headed Chromium display as MJPEG."""
    _assert_crawl_owner(crawl_id, user)
    session = crawl_manager.get_session(crawl_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")

    display = crawl_manager.get_display(crawl_id)
    for _ in range(100):
        if display is not None:
            break
        if session.status not in ("running", "paused"):
            break
        await asyncio.sleep(0.1)
        display = crawl_manager.get_display(crawl_id)

    if not display:
        raise HTTPException(status_code=404, detail=f"Live browser display for crawl '{crawl_id}' is not active.")
    return StreamingResponse(
        display.stream_mjpeg(framerate=12),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@router.get("/{crawl_id}/events")
async def stream_crawl_events(
    crawl_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Server-Sent Events stream of real-time crawl progress."""
    _assert_crawl_owner(crawl_id, user)
    session = crawl_manager.get_session(crawl_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")

    queue: asyncio.Queue = asyncio.Queue()
    session.subscribers.append(queue)

    async def event_generator():
        try:
            # Send existing recent events first
            for ev in session.events[-20:]:
                data = {
                    "event_type": ev.event_type,
                    "timestamp": ev.timestamp.isoformat(),
                    "message": ev.message,
                    "url": ev.url,
                    "depth": ev.depth,
                    "pages_discovered": session.pages_discovered,
                    "pages_queued": session.pages_queued,
                    "pages_visited": session.pages_visited,
                    "pages_succeeded": session.pages_succeeded,
                    "pages_failed": session.pages_failed,
                    "pages_skipped": session.pages_skipped,
                    "status": session.status,
                }
                yield f"data: {json.dumps(data)}\n\n"

            while True:
                if session.status in ("completed", "cancelled", "failed") and queue.empty():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=1.0)
                    yield f"data: {json.dumps(payload)}\n\n"
                    if payload.get("event_type") in ("crawl_completed", "crawl_cancelled"):
                        break
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            if queue in session.subscribers:
                session.subscribers.remove(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")
