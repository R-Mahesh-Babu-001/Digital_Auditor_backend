"""Browser, Xvfb display, and crawl session lifecycle manager for headed Chromium."""
import asyncio
import logging
import os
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
from app.modules.crawler.display import VirtualDisplay
from app.modules.crawler.models import CrawlSession

logger = logging.getLogger(__name__)

CRAWLER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 AuditCopilotCrawler/1.0"
)

CWV_INIT_SCRIPT = """
(() => {
  const v = {
    lcpMs: null,
    lcpStatus: 'unavailable',
    clsScore: null,
    clsStatus: 'unavailable',
    inpMs: null,
    inpStatus: 'unavailable',
  };
  window.__auditVitals = v;
  if (typeof PerformanceObserver === 'undefined') {
    v.lcpStatus = 'unsupported';
    v.clsStatus = 'unsupported';
    v.inpStatus = 'unsupported';
    return;
  }
  const supported = Array.isArray(PerformanceObserver.supportedEntryTypes)
    ? PerformanceObserver.supportedEntryTypes
    : [];

  if (supported.includes('largest-contentful-paint')) {
    try {
      new PerformanceObserver((list) => {
        const entries = list.getEntries();
        if (entries.length > 0) {
          const last = entries[entries.length - 1];
          v.lcpMs = Math.round(last.startTime);
          v.lcpStatus = 'measured';
        }
      }).observe({ type: 'largest-contentful-paint', buffered: true });
    } catch {
      v.lcpStatus = 'unsupported';
    }
  } else {
    v.lcpStatus = 'unsupported';
  }

  if (supported.includes('layout-shift')) {
    try {
      v.clsScore = 0;
      v.clsStatus = 'measured';
      new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (!entry.hadRecentInput) {
            v.clsScore = Math.round((v.clsScore + entry.value) * 10000) / 10000;
          }
        }
      }).observe({ type: 'layout-shift', buffered: true });
    } catch {
      v.clsScore = null;
      v.clsStatus = 'unsupported';
    }
  } else {
    v.clsStatus = 'unsupported';
  }

  if (supported.includes('event')) {
    try {
      new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (entry.interactionId && entry.interactionId > 0) {
            const dur = Math.round(entry.duration);
            if (v.inpMs === null || dur > v.inpMs) {
              v.inpMs = dur;
              v.inpStatus = 'measured';
            }
          }
        }
      }).observe({ type: 'event', buffered: true, durationThreshold: 16 });
    } catch {
      v.inpStatus = 'unsupported';
    }
  } else {
    v.inpStatus = 'unsupported';
  }
})();
"""


class CrawlManager:
    """Manages per-crawl Xvfb virtual displays, headed Chromium instances, and sessions."""

    def __init__(self):
        self._sessions: dict[str, CrawlSession] = {}
        self._displays: dict[str, VirtualDisplay] = {}
        self._playwrights: dict[str, Playwright] = {}
        self._browsers: dict[str, Browser] = {}
        self._contexts: dict[str, BrowserContext] = {}

    async def create_crawl_context(self, crawl_id: str) -> BrowserContext:
        """Start an isolated Xvfb display and launch headed Chromium inside it."""
        display = VirtualDisplay(width=1280, height=800)
        display_str = await display.start()
        self._displays[crawl_id] = display

        pw = await async_playwright().start()
        self._playwrights[crawl_id] = pw

        launch_env = {**os.environ, "DISPLAY": display_str}
        browser = await pw.chromium.launch(
            headless=False,
            env=launch_env,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--ozone-platform=x11",
                "--window-size=1280,800",
                "--window-position=0,0",
            ],
        )
        self._browsers[crawl_id] = browser
        logger.info("Launched headed Chromium (version: %s) on Xvfb %s for crawl %s", browser.version, display_str, crawl_id)

        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=CRAWLER_USER_AGENT,
            ignore_https_errors=False,
        )
        self._contexts[crawl_id] = context
        return context

    async def create_headless_context(self, temp_id: str) -> BrowserContext:
        """Create a lightweight temporary context (used for on-demand screenshot refresh)."""
        pw = await async_playwright().start()
        self._playwrights[temp_id] = pw
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        self._browsers[temp_id] = browser
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=CRAWLER_USER_AGENT,
            ignore_https_errors=False,
        )
        self._contexts[temp_id] = context
        return context

    async def new_secured_page(self, context: BrowserContext) -> Page:
        """Open a new Page with CWV observers and SSRF / internal-network route interception."""
        page = await context.new_page()
        await page.add_init_script(CWV_INIT_SCRIPT)

        async def intercept_route(route: Route, request: Request):
            url = request.url
            if url.startswith("data:") or url.startswith("blob:"):
                await route.continue_()
                return

            is_valid, reason, _ = validate_url_security(url)
            if not is_valid:
                logger.warning("Crawler blocked unsafe request to %s: %s", url, reason)
                await route.abort("blockedbyclient")
                return

            await route.continue_()

        await page.route("**/*", intercept_route)
        return page

    async def close_crawl_context(self, crawl_id: str) -> None:
        """Close BrowserContext, headed Chromium, Playwright, and Xvfb display for a crawl."""
        context = self._contexts.pop(crawl_id, None)
        if context:
            try:
                await context.close()
            except Exception as exc:
                logger.debug("Error closing context %s: %s", crawl_id, exc)

        browser = self._browsers.pop(crawl_id, None)
        if browser:
            try:
                await browser.close()
            except Exception as exc:
                logger.debug("Error closing browser %s: %s", crawl_id, exc)

        pw = self._playwrights.pop(crawl_id, None)
        if pw:
            try:
                await pw.stop()
            except Exception as exc:
                logger.debug("Error stopping playwright %s: %s", crawl_id, exc)

        display = self._displays.pop(crawl_id, None)
        if display:
            await display.stop()

    def get_display(self, crawl_id: str) -> Optional[VirtualDisplay]:
        return self._displays.get(crawl_id)

    def register_session(self, session: CrawlSession) -> None:
        self._sessions[session.crawl_id] = session

    def get_session(self, crawl_id: str) -> Optional[CrawlSession]:
        return self._sessions.get(crawl_id)

    def pause_session(self, crawl_id: str) -> Optional[CrawlSession]:
        session = self._sessions.get(crawl_id)
        if not session or session.status != "running":
            return None
        session.is_paused = True
        session.status = "paused"
        session.current_action = "Paused by user"
        session.pause_event.clear()
        return session

    def resume_session(self, crawl_id: str) -> Optional[CrawlSession]:
        session = self._sessions.get(crawl_id)
        if not session or session.status != "paused":
            return None
        session.is_paused = False
        session.status = "running"
        session.current_action = "Resuming crawl"
        session.pause_event.set()
        return session

    async def cancel_session(self, crawl_id: str) -> Optional[CrawlSession]:
        session = self._sessions.get(crawl_id)
        if not session:
            return None
        session.cancel_event.set()
        session.pause_event.set()
        if session.task and not session.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(session.task), timeout=6.0)
            except asyncio.TimeoutError:
                session.task.cancel()
            except Exception:
                pass
        await self.close_crawl_context(crawl_id)
        return session

    async def cleanup_all(self) -> None:
        """Cancel all running crawls and release all Chromium + Xvfb resources."""
        logger.info("Shutting down crawler manager...")
        for crawl_id, session in list(self._sessions.items()):
            session.cancel_event.set()
            session.pause_event.set()
            if session.task and not session.task.done():
                session.task.cancel()
            await self.close_crawl_context(crawl_id)

        for key in list(self._contexts.keys()):
            await self.close_crawl_context(key)

        logger.info("Crawler manager shutdown complete.")


crawl_manager = CrawlManager()
