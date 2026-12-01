"""Browser navigation and screenshot service."""
import base64
from datetime import datetime, timezone
import logging
import uuid
from fastapi import HTTPException
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError

from app.modules.browser.manager import browser_manager
from app.modules.browser.schemas import (
    BrowserOpenResponse,
    BrowserScreenshotResponse,
    BrowserCloseResponse,
    BrowserSessionStatus,
)
from app.modules.browser.security import validate_url_security

logger = logging.getLogger(__name__)


class BrowserService:
    """Orchestrates website opening, navigation, and screenshot operations."""

    async def open_website(self, raw_url: str) -> BrowserOpenResponse:
        """Validate URL, launch session, navigate with Chromium, and capture screenshot."""
        # 1. URL Security & SSRF Validation
        is_valid, error_msg, normalized_url = validate_url_security(raw_url)
        if not is_valid:
            logger.warning("Rejected unsafe or invalid URL: %s (%s)", raw_url, error_msg)
            raise HTTPException(status_code=400, detail=error_msg)

        session_id = str(uuid.uuid4())
        session = await browser_manager.create_session(session_id, normalized_url)

        try:
            # 2. Navigation with DOM wait and timeout
            logger.info("Navigating session %s to %s", session_id, normalized_url)
            nav_response = await session.page.goto(
                normalized_url,
                wait_until="domcontentloaded",
                timeout=25000,
            )

            # Wait briefly for dynamic JS hydration / layouts
            try:
                await session.page.wait_for_timeout(1500)
            except Exception:
                pass

            final_url = session.page.url
            # Revalidate final URL in case of HTTP redirects
            is_valid_final, final_err, _ = validate_url_security(final_url)
            if not is_valid_final:
                logger.warning("Redirect to unsafe URL blocked: %s (%s)", final_url, final_err)
                await browser_manager.close_session(session_id)
                raise HTTPException(
                    status_code=400,
                    detail=f"Navigation redirected to an unsafe target: {final_err}",
                )

            # 3. Retrieve Page Metadata
            page_title = await session.page.title()
            if not page_title:
                page_title = final_url

            status_code = nav_response.status if nav_response else 200

            # 4. Capture Real Chromium Screenshot
            screenshot_bytes = await session.page.screenshot(
                type="jpeg",
                quality=85,
                full_page=False,
            )
            screenshot_b64 = base64.b64encode(screenshot_bytes).decode("utf-8")
            screenshot_data_uri = f"data:image/jpeg;base64,{screenshot_b64}"

            # 5. Update Session State
            session.final_url = final_url
            session.page_title = page_title
            session.status = "loaded"
            session.last_active_at = datetime.now(timezone.utc)

            logger.info("Successfully loaded %s (title: '%s', status: %s)", final_url, page_title, status_code)

            return BrowserOpenResponse(
                session_id=session_id,
                requested_url=normalized_url,
                final_url=final_url,
                page_title=page_title,
                status="loaded",
                screenshot=screenshot_data_uri,
                http_status=status_code,
            )

        except PlaywrightTimeoutError:
            logger.error("Navigation timed out for %s", normalized_url)
            # Try capturing what loaded before timeout if possible
            try:
                partial_bytes = await session.page.screenshot(type="jpeg", quality=75)
                partial_b64 = f"data:image/jpeg;base64,{base64.b64encode(partial_bytes).decode('utf-8')}"
                return BrowserOpenResponse(
                    session_id=session_id,
                    requested_url=normalized_url,
                    final_url=session.page.url or normalized_url,
                    page_title=await session.page.title() or "Timed Out",
                    status="timeout",
                    screenshot=partial_b64,
                    error="Page load timed out after 25 seconds. Partial content captured.",
                )
            except Exception:
                await browser_manager.close_session(session_id)
                raise HTTPException(
                    status_code=504,
                    detail=f"Navigation timed out while loading {normalized_url}",
                )

        except PlaywrightError as e:
            logger.error("Playwright navigation error for %s: %s", normalized_url, e)
            await browser_manager.close_session(session_id)
            raise HTTPException(
                status_code=502,
                detail=f"Failed to load website with Chromium: {str(e)}",
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("Unexpected error navigating to %s: %s", normalized_url, e)
            await browser_manager.close_session(session_id)
            raise HTTPException(
                status_code=500,
                detail=f"Unexpected internal browser error: {str(e)}",
            )

    async def capture_screenshot(self, session_id: str) -> BrowserScreenshotResponse:
        """Capture a fresh screenshot of an existing active browser session."""
        session = browser_manager.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Browser session '{session_id}' not found or has expired.")

        try:
            screenshot_bytes = await session.page.screenshot(type="jpeg", quality=85, full_page=False)
            screenshot_b64 = base64.b64encode(screenshot_bytes).decode("utf-8")
            screenshot_data_uri = f"data:image/jpeg;base64,{screenshot_b64}"
            current_title = await session.page.title()
            now = datetime.now(timezone.utc)
            session.last_active_at = now

            return BrowserScreenshotResponse(
                session_id=session_id,
                current_url=session.page.url,
                page_title=current_title or session.page_title,
                status="active",
                screenshot=screenshot_data_uri,
                captured_at=now.isoformat(),
            )
        except Exception as e:
            logger.error("Failed to capture screenshot for session %s: %s", session_id, e)
            raise HTTPException(status_code=500, detail=f"Failed to capture screenshot: {str(e)}")

    async def close_session(self, session_id: str) -> BrowserCloseResponse:
        """Close page and context for an active session."""
        closed = await browser_manager.close_session(session_id)
        if not closed:
            raise HTTPException(status_code=404, detail=f"Browser session '{session_id}' not found.")

        return BrowserCloseResponse(
            session_id=session_id,
            status="closed",
            message="Browser session resources released successfully.",
        )

    def get_status(self, session_id: str) -> BrowserSessionStatus:
        """Get current metadata for an active session."""
        session = browser_manager.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Browser session '{session_id}' not found.")

        return BrowserSessionStatus(
            session_id=session_id,
            current_url=session.page.url,
            page_title=session.page_title,
            status=session.status,
            created_at=session.created_at.isoformat(),
            last_active_at=session.last_active_at.isoformat(),
        )


browser_service = BrowserService()
