"""Browser lifecycle manager for Playwright Chromium."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Optional
from playwright.async_api import (
    async_playwright,
    Playwright,
    Browser,
    BrowserContext,
    Page,
    Route,
    Request,
)

from app.modules.browser.security import validate_url_security

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 AuditCopilot/1.0"
)


@dataclass
class BrowserSession:
    session_id: str
    context: BrowserContext
    page: Page
    requested_url: str
    final_url: str
    page_title: str
    status: str
    created_at: datetime
    last_active_at: datetime


class BrowserManager:
    """Manages the lifecycle of Playwright and active Chromium browser sessions."""

    def __init__(self):
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._sessions: dict[str, BrowserSession] = {}
        self._lock = asyncio.Lock()

    async def get_browser(self) -> Browser:
        """Retrieve or lazily launch the shared Chromium browser instance."""
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                logger.info("Initializing Playwright and launching Chromium...")
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                )
                logger.info("Chromium launched successfully (version: %s)", self._browser.version)
            return self._browser

    async def _setup_page_security(self, page: Page):
        """Intercept page requests to prevent redirects or subresources targeting internal/SSRF addresses."""

        async def intercept_route(route: Route, request: Request):
            url = request.url
            # Allow data: and blob: URLs
            if url.startswith("data:") or url.startswith("blob:"):
                await route.continue_()
                return

            is_valid, reason, _ = validate_url_security(url)
            if not is_valid:
                logger.warning("Aborted unsafe subresource / redirect to: %s (%s)", url, reason)
                await route.abort("blockedbyclient")
                return

            await route.continue_()

        await page.route("**/*", intercept_route)

    async def create_session(self, session_id: str, url: str) -> BrowserSession:
        """Create an isolated browser context and page for a session."""
        browser = await self.get_browser()

        # Create isolated browser context
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=USER_AGENT,
            ignore_https_errors=False,
        )

        page = await context.new_page()
        await self._setup_page_security(page)

        now = datetime.now(timezone.utc)
        session = BrowserSession(
            session_id=session_id,
            context=context,
            page=page,
            requested_url=url,
            final_url=url,
            page_title="",
            status="initializing",
            created_at=now,
            last_active_at=now,
        )

        self._sessions[session_id] = session
        logger.info("Created browser session %s for URL: %s", session_id, url)
        return session

    def get_session(self, session_id: str) -> Optional[BrowserSession]:
        """Retrieve an active session by ID."""
        session = self._sessions.get(session_id)
        if session:
            session.last_active_at = datetime.now(timezone.utc)
        return session

    async def close_session(self, session_id: str) -> bool:
        """Close page and context for a specific session."""
        session = self._sessions.pop(session_id, None)
        if not session:
            return False

        try:
            await session.page.close()
        except Exception as e:
            logger.debug("Error closing page for session %s: %s", session_id, e)

        try:
            await session.context.close()
        except Exception as e:
            logger.debug("Error closing context for session %s: %s", session_id, e)

        logger.info("Closed browser session %s", session_id)
        return True

    async def cleanup_all(self):
        """Shut down all sessions and close Chromium."""
        logger.info("Cleaning up all browser sessions...")
        session_ids = list(self._sessions.keys())
        for sid in session_ids:
            await self.close_session(sid)

        if self._browser:
            try:
                await self._browser.close()
            except Exception as e:
                logger.debug("Error closing Chromium: %s", e)
            self._browser = None

        if self._playwright:
            try:
                await self._playwright.stop()
            except Exception as e:
                logger.debug("Error stopping Playwright: %s", e)
            self._playwright = None

        logger.info("Browser manager shutdown complete.")


# Global singleton instance
browser_manager = BrowserManager()
