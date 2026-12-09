"""Crawl orchestration service: BFS queue, navigation, extraction, and progress."""
import asyncio
import base64
from collections import deque
from datetime import datetime, timezone
import logging
import time
import uuid
from typing import Optional
from urllib.parse import urlparse
from fastapi import HTTPException
from playwright.async_api import BrowserContext, Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from app.modules.browser.security import validate_url_security
from app.modules.conversations.store import conversation_store
from app.modules.crawler.accessibility import run_axe_audit
from app.modules.crawler.content_extractor import extract_page_content
from app.modules.crawler.crawl_policy import RobotsPolicy, evaluate_url_policy
from app.modules.crawler.link_discovery import discover_links
from app.modules.crawler.manager import CRAWLER_USER_AGENT, crawl_manager
from app.modules.crawler.models import CrawlConfig, CrawledPageRecord, CrawlSession
from app.modules.crawler.network_observer import PageNetworkCollector, redact_url
from app.modules.crawler.progress import emit_event
from app.modules.crawler.sitemap import discover_sitemaps
from app.observability import get_current_thread_id, safe_span, thread_context
from app.modules.crawler.schemas import (
    CrawlCancelResponse,
    CrawlEventSchema,
    CrawlResultsResponse,
    CrawlStartRequest,
    CrawlStartResponse,
    CrawlStatusResponse,
    HeadingSchema,
    PageDetailSchema,
    PageMetadataSchema,
    PageSummarySchema,
    VisibleContentSchema,
)
from app.modules.crawler.url_normalizer import get_origin, is_https_upgrade, is_same_origin, normalize_url

logger = logging.getLogger(__name__)


class CrawlService:
    """Coordinates website crawling using Playwright Chromium."""

    @staticmethod
    def _persist_session(session: CrawlSession) -> None:
        try:
            conversation_store.upsert_crawl_session(
                crawl_id=session.crawl_id,
                audit_run_id=session.audit_run_id,
                user_id=session.user_id,
                workspace_id=session.workspace_id,
                original_url=session.original_url,
                origin=session.origin,
                config={
                    "max_pages": session.config.max_pages,
                    "max_depth": session.config.max_depth,
                    "navigation_timeout_ms": session.config.navigation_timeout_ms,
                },
                status=session.status,
                pages_discovered=session.pages_discovered,
                pages_queued=session.pages_queued,
                pages_visited=session.pages_visited,
                pages_succeeded=session.pages_succeeded,
                pages_failed=session.pages_failed,
                pages_skipped=session.pages_skipped,
                current_url=session.current_url,
                current_action=session.current_action,
                current_depth=session.current_depth,
                is_paused=session.is_paused,
                error_message=session.error,
                started_at=session.start_time.isoformat() if session.start_time else None,
                completed_at=session.completion_time.isoformat() if session.completion_time else None,
            )
        except Exception as exc:
            logger.debug("Failed to persist crawl session %s: %s", session.crawl_id, exc)

    async def _check_sitemap_exists(self, origin: str) -> bool:
        import urllib.request
        sitemap_url = f"{origin}/sitemap.xml"
        is_valid, _, _ = validate_url_security(sitemap_url)
        if not is_valid:
            return False

        def _fetch() -> bool:
            req = urllib.request.Request(sitemap_url, headers={"User-Agent": CRAWLER_USER_AGENT})
            with urllib.request.urlopen(req, timeout=6) as resp:
                return 200 <= resp.status < 400

        try:
            return await asyncio.to_thread(_fetch)
        except Exception:
            return False

    async def start_crawl(
        self,
        request: CrawlStartRequest,
        trace_headers: Optional[dict[str, str]] = None,
        thread_id: Optional[str] = None,
        user_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        audit_run_id: Optional[str] = None,
    ) -> CrawlStartResponse:
        tid = thread_id or get_current_thread_id()
        with thread_context(tid):
            # 1. Validate URL security (SSRF, scheme, DNS)
            with safe_span(
                "url_validation",
                run_type="tool",
                inputs={"url": redact_url(request.url)},
                parent=trace_headers,
            ) as val_span:
                is_valid, error_msg, sec_url = validate_url_security(request.url)
                if not is_valid:
                    val_span.end(outputs={"valid": False, "reason": error_msg})
                    raise HTTPException(status_code=400, detail=error_msg)

                normalized_start = normalize_url(sec_url)
                if not normalized_start:
                    val_span.end(outputs={"valid": False, "reason": "Invalid or unsupported URL."})
                    raise HTTPException(status_code=400, detail="Invalid or unsupported URL.")
                val_span.end(outputs={"valid": True, "normalized_url": redact_url(normalized_start)})

            origin = get_origin(normalized_start)
            crawl_id = str(uuid.uuid4())

            config = CrawlConfig(
                max_pages=request.max_pages,
                max_depth=request.max_depth,
                navigation_timeout_ms=request.navigation_timeout_ms,
                max_concurrent_pages=request.max_concurrent_pages,
                max_html_bytes=request.max_html_bytes,
                max_text_bytes=request.max_text_bytes,
                respect_robots_txt=request.respect_robots_txt,
            )

            session = CrawlSession(
                crawl_id=crawl_id,
                original_url=normalized_start,
                origin=origin,
                config=config,
                status="running",
                start_time=datetime.now(timezone.utc),
                thread_id=tid,
                trace_headers=trace_headers,
                user_id=user_id,
                workspace_id=workspace_id,
                audit_run_id=audit_run_id,
            )
            crawl_manager.register_session(session)
            self._persist_session(session)

            # Launch background crawl task
            session.task = asyncio.create_task(self._run_crawl(session))

            return CrawlStartResponse(
                crawl_id=crawl_id,
                status=session.status,
                requested_url=normalized_start,
                max_pages=config.max_pages,
                max_depth=config.max_depth,
            )

    async def _run_crawl(self, session: CrawlSession) -> None:
        """Execute BFS crawl in a visible headed Chromium window with live mouse/keyboard actions."""
        with thread_context(session.thread_id):
            await self._run_crawl_inner(session)

    async def _run_crawl_inner(self, session: CrawlSession) -> None:
        context: BrowserContext | None = None
        visible_page = None
        net_collector: PageNetworkCollector | None = None
        with safe_span(
            "website_crawl",
            run_type="chain",
            inputs={
                "crawl_id": session.crawl_id,
                "original_url": redact_url(session.original_url),
                "max_pages": session.config.max_pages,
                "max_depth": session.config.max_depth,
            },
            parent=session.trace_headers,
        ) as crawl_span:
            try:
                session.current_action = "Launching visible Chromium"
                with safe_span("browser_initialization", run_type="tool", inputs={"origin": session.origin}):
                    context = await crawl_manager.create_crawl_context(session.crawl_id)
                    visible_page = await crawl_manager.new_secured_page(context)
                    await visible_page.bring_to_front()
                    net_collector = PageNetworkCollector(visible_page)
                    net_collector.attach()

                emit_event(
                    session,
                    "browser_launched",
                    "Visible Chromium browser launched on virtual display",
                    url=session.original_url,
                    depth=0,
                )

                robots_policy = RobotsPolicy(session.origin, user_agent=CRAWLER_USER_AGENT)
                with safe_span("robots_txt_discovery", run_type="tool", inputs={"origin": session.origin}) as rb_span:
                    if session.config.respect_robots_txt:
                        await robots_policy.load()
                        session.robots_txt_found = robots_policy._loaded
                    rb_span.end(outputs={"robots_txt_found": session.robots_txt_found, "declared_sitemaps": len(robots_policy.sitemaps)})

                with safe_span("sitemap_discovery", run_type="tool", inputs={"origin": session.origin}) as sm_span:
                    sm_stats, sm_urls = await discover_sitemaps(
                        origin=session.origin,
                        robots_policy=robots_policy,
                        respect_robots_txt=session.config.respect_robots_txt,
                        user_agent=CRAWLER_USER_AGENT,
                    )
                    session.sitemap_stats = sm_stats
                    session.sitemap_xml_found = sm_stats.sitemap_documents_processed > 0
                    sm_span.end(outputs={
                        "sitemap_docs_processed": sm_stats.sitemap_documents_processed,
                        "urls_accepted": sm_stats.urls_accepted,
                        "failed_sitemaps": sm_stats.failed_sitemaps,
                    })

                bfs_queue: deque[tuple[str, int]] = deque([(session.original_url, 0)])
                seen_urls: set[str] = {session.original_url}
                visited_final_urls: set[str] = set()
                session.pages_discovered = 1

                if session.config.max_depth >= 1:
                    for sm_page_url in sm_urls:
                        if sm_page_url not in seen_urls:
                            seen_urls.add(sm_page_url)
                            bfs_queue.append((sm_page_url, 1))
                            session.pages_discovered += 1

                session.pages_queued = len(bfs_queue)

                emit_event(
                    session,
                    "page_queued",
                    f"Queued initial URL: {session.original_url}",
                    url=session.original_url,
                    depth=0,
                )

                while bfs_queue and session.pages_visited < session.config.max_pages:
                    await session.pause_event.wait()
                    if session.cancel_event.is_set():
                        break

                    target_url, depth = bfs_queue.popleft()
                    session.pages_queued = len(bfs_queue)

                    await self._process_single_page(
                        session=session,
                        page=visible_page,
                        target_url=target_url,
                        depth=depth,
                        robots_policy=robots_policy,
                        seen_urls=seen_urls,
                        visited_final_urls=visited_final_urls,
                        bfs_queue=bfs_queue,
                        net_collector=net_collector,
                    )
                    session.pages_queued = len(bfs_queue)

                if session.cancel_event.is_set():
                    session.status = "cancelled"
                    session.current_action = "Cancelled"
                    session.completion_time = datetime.now(timezone.utc)
                    emit_event(session, "crawl_cancelled", "Crawl cancelled by user")
                else:
                    session.status = "completed"
                    session.current_action = "Completed"
                    session.completion_time = datetime.now(timezone.utc)
                    emit_event(
                        session,
                        "crawl_completed",
                        (
                            f"Processed {session.pages_visited} visited pages "
                            f"({session.pages_succeeded} succeeded, {session.pages_failed} failed, "
                            f"{session.pages_skipped} skipped) within configured limits."
                        ),
                    )
                crawl_span.end(outputs={
                    "status": session.status,
                    "pages_discovered": session.pages_discovered,
                    "pages_visited": session.pages_visited,
                    "pages_succeeded": session.pages_succeeded,
                    "pages_failed": session.pages_failed,
                    "pages_skipped": session.pages_skipped,
                })

            except asyncio.CancelledError:
                session.status = "cancelled"
                session.current_action = "Cancelled"
                session.completion_time = datetime.now(timezone.utc)
                emit_event(session, "crawl_cancelled", "Crawl task cancelled")
            except Exception as exc:
                logger.exception("Fatal crawl error for %s: %s", session.crawl_id, exc)
                session.status = "failed"
                session.current_action = "Failed"
                session.error = str(exc)
                session.completion_time = datetime.now(timezone.utc)
                emit_event(session, "page_failed", f"Crawl failed: {exc}")
            finally:
                session.current_url = None
                self._persist_session(session)
                if net_collector is not None:
                    net_collector.detach()
                if visible_page is not None:
                    try:
                        await visible_page.close()
                    except Exception:
                        pass
                await crawl_manager.close_crawl_context(session.crawl_id)

    async def _try_click_visible_link(self, page, target_url: str):
        """
        If an anchor matching target_url is visible on the current page, move mouse,
        click it, and return (True, nav_response). Otherwise return (False, None).
        """
        try:
            coords = await page.evaluate(
                """(target) => {
                    const anchors = Array.from(document.querySelectorAll('a[href]'));
                    for (const a of anchors) {
                        if (a.href === target) {
                            const rect = a.getBoundingClientRect();
                            if (rect.width > 2 && rect.height > 2) {
                                a.scrollIntoView({ behavior: 'instant', block: 'center' });
                                const r2 = a.getBoundingClientRect();
                                return {
                                    x: r2.left + Math.min(r2.width / 2, 40),
                                    y: r2.top + r2.height / 2,
                                };
                            }
                        }
                    }
                    return null;
                }""",
                target_url,
            )
            if not coords:
                return False, None
            await page.mouse.move(coords["x"], coords["y"], steps=12)
            await asyncio.sleep(0.15)
            async with page.expect_navigation(wait_until="domcontentloaded", timeout=10000) as nav_info:
                await page.mouse.click(coords["x"], coords["y"])
            nav_response = await nav_info.value
            return True, nav_response
        except Exception:
            return False, None

    @staticmethod
    def _extract_redirect_chain(nav_response) -> list[str]:
        """Walk Playwright request.redirected_from chain to record intermediate redirect URLs."""
        if nav_response is None:
            return []
        chain: list[str] = []
        try:
            req = nav_response.request
            while req is not None:
                chain.append(req.url)
                req = req.redirected_from
            chain.reverse()
        except Exception:
            pass
        return chain if len(chain) > 1 else []

    async def _process_single_page(
        self,
        session: CrawlSession,
        page,
        target_url: str,
        depth: int,
        robots_policy: RobotsPolicy,
        seen_urls: set[str],
        visited_final_urls: set[str],
        bfs_queue: deque[tuple[str, int]],
        net_collector: PageNetworkCollector | None = None,
    ) -> None:
        await session.pause_event.wait()
        if session.cancel_event.is_set():
            return

        page_seq = session.pages_visited + 1
        redacted_target = redact_url(target_url)
        redacted_parent = redact_url(session.original_url)

        with safe_span(
            "page_visit",
            run_type="chain",
            inputs={
                "page_url": redacted_target,
                "parent_url": redacted_parent,
                "crawl_depth": depth,
                "page_sequence_number": page_seq,
            },
        ) as visit_span:
            # Re-check policy before navigation
            with safe_span("crawl_policy_check", run_type="tool", inputs={"page_url": redacted_target}) as pol_span:
                allowed, skip_reason = evaluate_url_policy(
                    target_url,
                    session.origin,
                    robots_policy=robots_policy,
                    respect_robots_txt=session.config.respect_robots_txt,
                )
                pol_span.end(outputs={"allowed": allowed, "reason": skip_reason or None})

            if not allowed:
                session.pages_skipped += 1
                emit_event(session, "page_skipped", f"Skipped ({skip_reason})", url=target_url, depth=depth)
                visit_span.end(outputs={
                    "page_url": redacted_target,
                    "crawl_depth": depth,
                    "page_sequence_number": page_seq,
                    "navigation_succeeded": False,
                    "skipped": True,
                    "failed": False,
                    "reason": skip_reason,
                })
                return

            session.pages_visited += 1
            session.current_url = target_url
            session.current_depth = depth
            session.current_action = "Opening website" if session.pages_visited == 1 else "Navigating to internal page"
            emit_event(session, "page_navigation_started", f"{session.current_action}: {target_url}", url=target_url, depth=depth)

            page_id = str(uuid.uuid4())
            if net_collector is not None:
                net_collector.reset_for_page(urlparse(target_url).hostname or "")
            nav_t0 = time.perf_counter()
            nav_duration_ms = 0.0
            try:
                nav_response = None
                clicked = False
                nav_span_name = "homepage_navigation" if session.pages_visited == 1 else "page_navigation"
                with safe_span(nav_span_name, run_type="tool", inputs={"page_url": redacted_target, "depth": depth}) as nav_span:
                    if session.pages_visited > 1:
                        session.current_action = "Clicking an internal link"
                        emit_event(session, "clicking_link", f"Clicking internal link: {target_url}", url=target_url, depth=depth)
                        with safe_span("mouse_and_click", run_type="tool", inputs={"target_url": redacted_target}) as clk_span:
                            clicked, nav_response = await self._try_click_visible_link(page, target_url)
                            clk_span.end(outputs={"clicked": clicked})

                    if not clicked:
                        nav_response = await page.goto(
                            target_url,
                            wait_until="domcontentloaded",
                            timeout=session.config.navigation_timeout_ms,
                        )
                    await page.bring_to_front()
                    nav_duration_ms = round((time.perf_counter() - nav_t0) * 1000.0, 2)
                    nav_span.end(outputs={
                        "navigation_duration_ms": nav_duration_ms,
                        "http_status": nav_response.status if nav_response is not None else None,
                    })

                session.current_action = "Waiting for page rendering"
                emit_event(session, "waiting_render", f"Waiting for page rendering: {target_url}", url=target_url, depth=depth)
                with safe_span("page_rendering_wait", run_type="tool", inputs={"page_url": redacted_target}):
                    try:
                        await page.wait_for_load_state("networkidle", timeout=2500)
                    except Exception:
                        pass
                    await asyncio.sleep(0.3)

                await session.pause_event.wait()
                if session.cancel_event.is_set():
                    visit_span.end(outputs={"skipped": True, "reason": "Cancelled"})
                    return

                final_url = page.url or target_url
                is_safe_final, final_err, _ = validate_url_security(final_url)
                if not is_safe_final:
                    raise ValueError(f"Redirected to blocked destination: {final_err}")

                normalized_final = normalize_url(final_url) or final_url
                redacted_final = redact_url(normalized_final)
                if not is_same_origin(normalized_final, session.origin):
                    if is_https_upgrade(normalized_final, session.origin) and session.pages_succeeded == 0:
                        upgraded_origin = get_origin(normalized_final)
                        logger.info("Upgrading crawl session origin %s -> %s", session.origin, upgraded_origin)
                        session.origin = upgraded_origin
                        robots_policy.origin = upgraded_origin
                        if session.config.respect_robots_txt:
                            await robots_policy.load()
                            session.robots_txt_found = robots_policy._loaded
                        sm_stats, sm_urls = await discover_sitemaps(
                            origin=upgraded_origin,
                            robots_policy=robots_policy,
                            respect_robots_txt=session.config.respect_robots_txt,
                            user_agent=CRAWLER_USER_AGENT,
                        )
                        session.sitemap_stats = sm_stats
                        session.sitemap_xml_found = sm_stats.sitemap_documents_processed > 0
                        if session.config.max_depth >= 1:
                            for sm_page_url in sm_urls:
                                if sm_page_url not in seen_urls:
                                    seen_urls.add(sm_page_url)
                                    bfs_queue.append((sm_page_url, 1))
                                    session.pages_discovered += 1
                            session.pages_queued = len(bfs_queue)
                    else:
                        session.pages_skipped += 1
                        emit_event(
                            session,
                            "page_skipped",
                            f"Redirected outside origin to {normalized_final}",
                            url=normalized_final,
                            depth=depth,
                        )
                        visit_span.end(outputs={"skipped": True, "reason": "Redirected outside origin", "final_url": redacted_final})
                        return

                # Deduplicate if redirected to an already-extracted URL
                if normalized_final in visited_final_urls:
                    session.pages_skipped += 1
                    emit_event(
                        session,
                        "page_skipped",
                        f"Duplicate page after redirect: {normalized_final}",
                        url=normalized_final,
                        depth=depth,
                    )
                    visit_span.end(outputs={"skipped": True, "reason": "Duplicate after redirect", "final_url": redacted_final})
                    return
                visited_final_urls.add(normalized_final)

                http_status = nav_response.status if nav_response is not None else None
                if nav_response is not None and nav_response.status >= 400:
                    session.pages_failed += 1
                    err_title = await page.title() or ""
                    record = CrawledPageRecord(
                        page_id=page_id,
                        requested_url=target_url,
                        final_url=normalized_final,
                        depth=depth,
                        extracted_at=datetime.now(timezone.utc),
                        status="failed",
                        http_status=nav_response.status,
                        page_title=err_title,
                        error=f"HTTP {nav_response.status}",
                    )
                    session.pages[page_id] = record
                    session.page_order.append(page_id)
                    emit_event(session, "page_failed", f"HTTP {nav_response.status} on {normalized_final}", url=normalized_final, depth=depth)
                    visit_span.end(outputs={
                        "page_url": redacted_final,
                        "http_status": nav_response.status,
                        "navigation_succeeded": False,
                        "failed": True,
                        "reason": f"HTTP {nav_response.status}",
                    })
                    return

                # Real visible mouse movement, scrolling, and keyboard interaction
                session.current_action = "Scrolling page"
                emit_event(session, "scrolling_page", f"Scrolling and inspecting {normalized_final}", url=normalized_final, depth=depth)
                with safe_span("scrolling_interaction", run_type="tool", inputs={"page_url": redacted_final}):
                    try:
                        await page.mouse.move(640, 320, steps=10)
                        await page.mouse.wheel(0, 420)
                        await asyncio.sleep(0.25)
                        await page.keyboard.press("PageDown")
                        await asyncio.sleep(0.25)
                        await page.keyboard.press("Home")
                        await asyncio.sleep(0.15)
                    except Exception as act_err:
                        logger.debug("Non-fatal interaction error on %s: %s", normalized_final, act_err)

                await session.pause_event.wait()
                if session.cancel_event.is_set():
                    visit_span.end(outputs={"skipped": True, "reason": "Cancelled"})
                    return

                # Extract rendered DOM content & audit signals
                resp_headers = dict(nav_response.headers) if nav_response is not None else {}
                redirect_chain = self._extract_redirect_chain(nav_response)
                session.current_action = "Extracting headings & metadata"
                emit_event(session, "extracting_content", "Extracting headings, metadata & visible content", url=normalized_final, depth=depth)

                ext_t0 = time.perf_counter()
                with safe_span("dom_extraction", run_type="tool", inputs={"page_url": redacted_final}) as ext_span:
                    extracted = await extract_page_content(
                        page,
                        max_html_bytes=session.config.max_html_bytes,
                        max_text_bytes=session.config.max_text_bytes,
                        response_headers=resp_headers,
                        redirect_chain=redirect_chain,
                    )
                    ext_span.end(outputs={
                        "page_title": extracted.page_title,
                        "headings_count": len(extracted.headings),
                        "word_count": extracted.audit_signals.word_count,
                    })

                with safe_span("performance_analysis", run_type="tool", inputs={"page_url": redacted_final}) as perf_span:
                    v = extracted.audit_signals.vitals
                    perf_span.end(outputs={
                        "ttfb_ms": extracted.audit_signals.ttfb_ms,
                        "load_time_ms": extracted.audit_signals.load_time_ms,
                        "lcp_ms": v.lcp_ms,
                        "lcp_status": v.lcp_status,
                        "cls_score": v.cls_score,
                        "cls_status": v.cls_status,
                        "inp_status": v.inp_status,
                    })

                # Run axe-core accessibility audit and attach live network summary
                if not session.cancel_event.is_set():
                    with safe_span("accessibility_analysis", run_type="tool", inputs={"page_url": redacted_final}) as axe_span:
                        extracted.audit_signals.axe = await run_axe_audit(page)
                        axe_span.end(outputs={
                            "executed": extracted.audit_signals.axe.executed,
                            "violations_count": len(extracted.audit_signals.axe.violations),
                            "passes_count": extracted.audit_signals.axe.passes_count,
                            "incomplete_count": extracted.audit_signals.axe.incomplete_count,
                        })

                if net_collector is not None:
                    with safe_span("network_analysis", run_type="tool", inputs={"page_url": redacted_final}) as net_span:
                        extracted.audit_signals.network = net_collector.build_summary()
                        net_span.end(outputs={
                            "total_requests": extracted.audit_signals.network.total_requests,
                            "failed_requests": extracted.audit_signals.network.failed_requests,
                            "third_party_hosts_count": len(extracted.audit_signals.network.third_party_hosts),
                            "detected_integrations": list(extracted.audit_signals.network.detected_integrations.keys()),
                        })

                # Capture screenshot for historical page inspection after crawl
                screenshot_uri: str | None = None
                try:
                    shot_bytes = await page.screenshot(type="jpeg", quality=75, full_page=False)
                    screenshot_uri = f"data:image/jpeg;base64,{base64.b64encode(shot_bytes).decode('utf-8')}"
                    session.latest_screenshot = screenshot_uri
                except Exception as shot_err:
                    logger.debug("Screenshot failed for %s: %s", normalized_final, shot_err)

                # Discover internal and external links from rendered DOM
                with safe_span("internal_link_discovery", run_type="tool", inputs={"page_url": redacted_final}) as link_span:
                    link_result = await discover_links(page, normalized_final, session.origin)
                    link_span.end(outputs={
                        "internal_links_count": len(link_result.internal_links),
                        "external_links_count": len(link_result.external_links),
                    })
                extraction_duration_ms = round((time.perf_counter() - ext_t0) * 1000.0, 2)

                # Handle canonical URL deduplication
                if extracted.canonical_url:
                    norm_canonical = normalize_url(extracted.canonical_url, base_url=normalized_final)
                    if norm_canonical and is_same_origin(norm_canonical, session.origin):
                        seen_urls.add(norm_canonical)

                record = CrawledPageRecord(
                    page_id=page_id,
                    requested_url=target_url,
                    final_url=normalized_final,
                    depth=depth,
                    extracted_at=datetime.now(timezone.utc),
                    status="succeeded",
                    http_status=http_status,
                    page_title=extracted.page_title or normalized_final,
                    canonical_url=extracted.canonical_url,
                    page_description=extracted.page_description,
                    robots_meta=extracted.robots_meta,
                    language=extracted.language,
                    metadata=extracted.metadata,
                    headings=extracted.headings,
                    visible_content=extracted.visible_content,
                    rendered_html=extracted.rendered_html,
                    html_truncated=extracted.html_truncated,
                    text_truncated=extracted.text_truncated,
                    discovered_links=link_result.internal_links,
                    internal_links_count=len(link_result.internal_links),
                    external_links_count=len(link_result.external_links),
                    screenshot=screenshot_uri,
                    audit_signals=extracted.audit_signals,
                )
                session.pages[page_id] = record
                session.page_order.append(page_id)
                session.pages_succeeded += 1

                if session.pages_succeeded == 1:
                    emit_event(
                        session,
                        "initial_page_loaded",
                        f"Initial page loaded: {record.page_title}",
                        url=normalized_final,
                        depth=depth,
                    )

                session.current_action = "Recording page results"
                emit_event(
                    session,
                    "page_extracted",
                    f"Extracted '{record.page_title}' ({len(link_result.internal_links)} internal links)",
                    url=normalized_final,
                    depth=depth,
                )

                # Enqueue eligible internal links if within depth limit
                if depth < session.config.max_depth:
                    for link in link_result.internal_links:
                        if link in seen_urls:
                            continue
                        seen_urls.add(link)
                        session.pages_discovered += 1

                        link_allowed, link_skip_reason = evaluate_url_policy(
                            link,
                            session.origin,
                            robots_policy=robots_policy,
                            respect_robots_txt=session.config.respect_robots_txt,
                        )
                        if link_allowed:
                            bfs_queue.append((link, depth + 1))
                            session.pages_queued = len(bfs_queue)
                        else:
                            session.pages_skipped += 1
                            logger.debug("Skipped discovered link %s: %s", link, link_skip_reason)

                visit_span.end(outputs={
                    "page_url": redacted_final,
                    "parent_url": redacted_parent,
                    "crawl_depth": depth,
                    "page_sequence_number": session.pages_visited,
                    "navigation_duration_ms": nav_duration_ms,
                    "extraction_duration_ms": extraction_duration_ms,
                    "http_status": http_status,
                    "page_title": record.page_title,
                    "navigation_succeeded": True,
                    "skipped": False,
                    "failed": False,
                    "extracted_links_count": len(link_result.internal_links),
                })

            except PlaywrightTimeoutError:
                session.pages_failed += 1
                err_msg = f"Navigation timed out after {session.config.navigation_timeout_ms}ms"
                record = CrawledPageRecord(
                    page_id=page_id,
                    requested_url=target_url,
                    final_url=target_url,
                    depth=depth,
                    extracted_at=datetime.now(timezone.utc),
                    status="failed",
                    error=err_msg,
                )
                session.pages[page_id] = record
                session.page_order.append(page_id)
                emit_event(session, "page_failed", f"Timeout navigating to {target_url}", url=target_url, depth=depth)
                visit_span.end(outputs={
                    "page_url": redacted_target,
                    "navigation_succeeded": False,
                    "failed": True,
                    "reason": err_msg,
                })
            except (PlaywrightError, Exception) as exc:
                err_str = str(exc)
                if "Download is starting" in err_str:
                    session.pages_skipped += 1
                    emit_event(session, "page_skipped", f"Skipped binary download URL: {target_url}", url=target_url, depth=depth)
                    visit_span.end(outputs={
                        "page_url": redacted_target,
                        "navigation_succeeded": False,
                        "skipped": True,
                        "failed": False,
                        "reason": "Binary download",
                    })
                    return
                session.pages_failed += 1
                record = CrawledPageRecord(
                    page_id=page_id,
                    requested_url=target_url,
                    final_url=target_url,
                    depth=depth,
                    extracted_at=datetime.now(timezone.utc),
                    status="failed",
                    error=err_str,
                )
                session.pages[page_id] = record
                session.page_order.append(page_id)
                emit_event(session, "page_failed", f"Failed {target_url}: {err_str}", url=target_url, depth=depth)
                visit_span.end(outputs={
                    "page_url": redacted_target,
                    "navigation_succeeded": False,
                    "failed": True,
                    "reason": err_str[:200],
                })

    def get_status(
        self,
        crawl_id: str,
        *,
        user_id: str | None = None,
        is_admin: bool = False,
    ) -> CrawlStatusResponse:
        session = crawl_manager.get_session(crawl_id)
        if not session:
            persisted = conversation_store.get_crawl_session(crawl_id)
            if not persisted:
                raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")
            if not is_admin and user_id and persisted.get("user_id") and persisted["user_id"] != user_id:
                raise HTTPException(status_code=403, detail="You do not have access to this crawl session.")
            cfg = persisted.get("config") or {}
            return CrawlStatusResponse(
                crawl_id=persisted["crawl_id"],
                status=persisted["status"],
                original_url=persisted["original_url"],
                origin=persisted["origin"],
                pages_discovered=persisted.get("pages_discovered", 0),
                pages_queued=persisted.get("pages_queued", 0),
                pages_visited=persisted.get("pages_visited", 0),
                pages_succeeded=persisted.get("pages_succeeded", 0),
                pages_failed=persisted.get("pages_failed", 0),
                pages_skipped=persisted.get("pages_skipped", 0),
                current_url=persisted.get("current_url"),
                current_action=persisted.get("current_action"),
                current_depth=persisted.get("current_depth", 0),
                is_paused=persisted.get("is_paused", False),
                max_pages=cfg.get("max_pages", 100),
                max_depth=cfg.get("max_depth", 5),
                start_time=persisted.get("started_at"),
                completion_time=persisted.get("completed_at"),
                error=persisted.get("error_message"),
                latest_screenshot=None,
                recent_events=[],
            )
        if not is_admin and user_id and session.user_id and session.user_id != user_id:
            raise HTTPException(status_code=403, detail="You do not have access to this crawl session.")

        return CrawlStatusResponse(
            crawl_id=session.crawl_id,
            status=session.status,
            original_url=session.original_url,
            origin=session.origin,
            pages_discovered=session.pages_discovered,
            pages_queued=session.pages_queued,
            pages_visited=session.pages_visited,
            pages_succeeded=session.pages_succeeded,
            pages_failed=session.pages_failed,
            pages_skipped=session.pages_skipped,
            current_url=session.current_url,
            current_action=session.current_action,
            current_depth=session.current_depth,
            is_paused=session.is_paused,
            max_pages=session.config.max_pages,
            max_depth=session.config.max_depth,
            start_time=session.start_time.isoformat() if session.start_time else None,
            completion_time=session.completion_time.isoformat() if session.completion_time else None,
            error=session.error,
            latest_screenshot=session.latest_screenshot,
            recent_events=[
                CrawlEventSchema(
                    event_type=ev.event_type,
                    timestamp=ev.timestamp.isoformat(),
                    message=ev.message,
                    url=ev.url,
                    depth=ev.depth,
                )
                for ev in session.events[-30:]
            ],
        )

    def get_results(self, crawl_id: str) -> CrawlResultsResponse:
        session = crawl_manager.get_session(crawl_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")

        summaries = []
        for pid in session.page_order:
            p = session.pages[pid]
            summaries.append(
                PageSummarySchema(
                    page_id=p.page_id,
                    requested_url=p.requested_url,
                    final_url=p.final_url,
                    depth=p.depth,
                    status=p.status,
                    http_status=p.http_status,
                    page_title=p.page_title,
                    canonical_url=p.canonical_url,
                    page_description=p.page_description,
                    headings_count=len(p.headings),
                    internal_links_count=p.internal_links_count,
                    external_links_count=p.external_links_count,
                    extracted_at=p.extracted_at.isoformat(),
                    screenshot=p.screenshot,
                    error=p.error,
                )
            )

        return CrawlResultsResponse(
            crawl_id=session.crawl_id,
            status=session.status,
            original_url=session.original_url,
            total_pages=len(summaries),
            pages_succeeded=session.pages_succeeded,
            pages_failed=session.pages_failed,
            pages_skipped=session.pages_skipped,
            report_note=(
                f"All eligible pages discovered within configured limits "
                f"(max_pages={session.config.max_pages}, max_depth={session.config.max_depth}) were processed."
            ),
            pages=summaries,
        )

    def get_page_detail(self, crawl_id: str, page_id: str) -> PageDetailSchema:
        session = crawl_manager.get_session(crawl_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")

        page = session.pages.get(page_id)
        if not page:
            raise HTTPException(status_code=404, detail=f"Page '{page_id}' not found in crawl '{crawl_id}'.")

        return PageDetailSchema(
            page_id=page.page_id,
            requested_url=page.requested_url,
            final_url=page.final_url,
            depth=page.depth,
            status=page.status,
            http_status=page.http_status,
            page_title=page.page_title,
            canonical_url=page.canonical_url,
            page_description=page.page_description,
            robots_meta=page.robots_meta,
            language=page.language,
            metadata=PageMetadataSchema(
                meta_description=page.metadata.meta_description,
                meta_keywords=page.metadata.meta_keywords,
                og_title=page.metadata.og_title,
                og_description=page.metadata.og_description,
                og_url=page.metadata.og_url,
                og_image=page.metadata.og_image,
                twitter_card=page.metadata.twitter_card,
                twitter_title=page.metadata.twitter_title,
                twitter_description=page.metadata.twitter_description,
                twitter_image=page.metadata.twitter_image,
            ),
            headings=[HeadingSchema(level=h.level, text=h.text) for h in page.headings],
            visible_content=VisibleContentSchema(
                main_text=page.visible_content.main_text,
                paragraphs=page.visible_content.paragraphs,
                lists=page.visible_content.lists,
                tables=page.visible_content.tables,
                image_alts=page.visible_content.image_alts,
                nav_text=page.visible_content.nav_text,
            ),
            rendered_html=page.rendered_html,
            html_truncated=page.html_truncated,
            text_truncated=page.text_truncated,
            discovered_links=page.discovered_links,
            internal_links_count=page.internal_links_count,
            external_links_count=page.external_links_count,
            screenshot=page.screenshot,
            extracted_at=page.extracted_at.isoformat(),
            error=page.error,
        )

    async def refresh_page_screenshot(self, crawl_id: str, page_id: str) -> dict:
        """Capture a fresh Playwright Chromium screenshot for a crawled page URL."""
        session = crawl_manager.get_session(crawl_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")

        record = session.pages.get(page_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Page '{page_id}' not found.")

        is_safe, err_msg, _ = validate_url_security(record.final_url)
        if not is_safe:
            raise HTTPException(status_code=400, detail=err_msg)

        context = await crawl_manager.create_headless_context(f"{crawl_id}_refresh_{page_id}")
        page = None
        try:
            page = await crawl_manager.new_secured_page(context)
            await page.goto(
                record.final_url,
                wait_until="domcontentloaded",
                timeout=session.config.navigation_timeout_ms,
            )
            try:
                await page.wait_for_load_state("networkidle", timeout=2500)
            except Exception:
                pass
            shot_bytes = await page.screenshot(type="jpeg", quality=75, full_page=False)
            screenshot_uri = f"data:image/jpeg;base64,{base64.b64encode(shot_bytes).decode('utf-8')}"
            record.screenshot = screenshot_uri
            return {
                "crawl_id": crawl_id,
                "page_id": page_id,
                "final_url": record.final_url,
                "screenshot": screenshot_uri,
            }
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            await crawl_manager.close_crawl_context(f"{crawl_id}_refresh_{page_id}")

    def pause_crawl(self, crawl_id: str) -> CrawlCancelResponse:
        session = crawl_manager.pause_session(crawl_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Running crawl '{crawl_id}' not found.")
        emit_event(session, "crawl_paused", "Crawl paused by user")
        return CrawlCancelResponse(crawl_id=crawl_id, status=session.status, message="Crawl paused.")

    def resume_crawl(self, crawl_id: str) -> CrawlCancelResponse:
        session = crawl_manager.resume_session(crawl_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Paused crawl '{crawl_id}' not found.")
        emit_event(session, "crawl_resumed", "Crawl resumed by user")
        return CrawlCancelResponse(crawl_id=crawl_id, status=session.status, message="Crawl resumed.")

    async def cancel_crawl(self, crawl_id: str) -> CrawlCancelResponse:
        session = await crawl_manager.cancel_session(crawl_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Crawl '{crawl_id}' not found.")

        return CrawlCancelResponse(
            crawl_id=crawl_id,
            status=session.status,
            message="Crawl cancelled and browser resources released.",
        )


crawl_service = CrawlService()
