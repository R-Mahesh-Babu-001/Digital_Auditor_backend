"""Orchestration service for backend-driven Digital Audits."""
import asyncio
from datetime import datetime, timezone
import logging
import uuid
from fastapi import HTTPException

from app.modules.audit.analyzers import compute_coverage, run_all_analyzers
from app.modules.audit.models import AuditCoverage, AuditRun
from app.modules.audit.report_builder import build_audit_report
from app.modules.audit.schemas import (
    AuditCoverageSchema,
    AuditStartRequest,
    AuditStartResponse,
    AuditStatusResponse,
)
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.schemas import CrawlStartRequest
from app.modules.crawler.service import crawl_service

logger = logging.getLogger(__name__)


class AuditService:
    """Coordinates visible Playwright crawl + 12-category deterministic analysis + report generation."""

    def __init__(self):
        self._runs: dict[str, AuditRun] = {}

    async def start_audit(self, request: AuditStartRequest) -> AuditStartResponse:
        crawl_res = await crawl_service.start_crawl(
            CrawlStartRequest(
                url=request.url,
                max_pages=request.max_pages,
                max_depth=request.max_depth,
            )
        )

        audit_id = str(uuid.uuid4())
        run = AuditRun(
            audit_id=audit_id,
            crawl_id=crawl_res.crawl_id,
            url=crawl_res.requested_url,
            status="crawling",
            created_at=datetime.now(timezone.utc),
        )
        self._runs[audit_id] = run
        run.task = asyncio.create_task(self._execute_audit_pipeline(run))

        return AuditStartResponse(
            audit_id=audit_id,
            crawl_id=crawl_res.crawl_id,
            status=run.status,
            url=crawl_res.requested_url,
        )

    async def _execute_audit_pipeline(self, run: AuditRun) -> None:
        try:
            session = crawl_manager.get_session(run.crawl_id)
            if not session:
                raise RuntimeError("Crawl session missing")

            # Wait for the visible Playwright crawl to finish or be cancelled
            while session.status in ("running", "paused"):
                run.coverage = compute_coverage(session)
                await asyncio.sleep(0.5)

            run.coverage = compute_coverage(session)

            if session.pages_succeeded == 0:
                if session.status == "cancelled":
                    run.status = "cancelled"
                    run.error = session.error or "Crawl cancelled before any pages were successfully audited."
                else:
                    run.status = "failed"
                    run.error = session.error or (
                        f"Audit failed: 0 pages were successfully audited "
                        f"(failed={session.pages_failed}, skipped={session.pages_skipped})."
                    )
                run.completed_at = datetime.now(timezone.utc)
                return

            run.status = "analyzing"
            coverage, inventory, findings, observations = run_all_analyzers(session)
            run.coverage = coverage
            run.inventory = inventory
            run.findings = findings

            is_partial = (
                session.status in ("cancelled", "failed")
                or coverage.unreached_pages > 0
                or coverage.failed_pages > 0
            )
            status_label = "Partially Completed" if is_partial else "Completed"

            run.status = "synthesizing"
            run.report_markdown = await build_audit_report(
                session=session,
                status_label=status_label,
                coverage=coverage,
                inventory=inventory,
                findings=findings,
                observations=observations,
            )
            run.status = "partially_completed" if is_partial else "completed"
            run.completed_at = datetime.now(timezone.utc)

        except Exception as exc:
            logger.exception("Audit pipeline failed for %s: %s", run.audit_id, exc)
            run.status = "failed"
            run.error = str(exc)
            run.completed_at = datetime.now(timezone.utc)

    def get_status(self, audit_id: str) -> AuditStatusResponse:
        run = self._runs.get(audit_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"Audit run '{audit_id}' not found.")

        session = crawl_manager.get_session(run.crawl_id)
        if session and run.status == "crawling":
            run.coverage = compute_coverage(session)

        return AuditStatusResponse(
            audit_id=run.audit_id,
            crawl_id=run.crawl_id,
            url=run.url,
            status=run.status,
            coverage=AuditCoverageSchema(
                discovered_pages=run.coverage.discovered_pages,
                audited_pages=run.coverage.audited_pages,
                failed_pages=run.coverage.failed_pages,
                skipped_pages=run.coverage.skipped_pages,
                unreached_pages=run.coverage.unreached_pages,
                coverage_percent=run.coverage.coverage_percent,
            ),
            findings_count=len(run.findings),
            report_markdown=run.report_markdown,
            error=run.error,
            created_at=run.created_at.isoformat() if run.created_at else None,
            completed_at=run.completed_at.isoformat() if run.completed_at else None,
        )

    async def cancel_audit(self, audit_id: str) -> AuditStatusResponse:
        run = self._runs.get(audit_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"Audit run '{audit_id}' not found.")
        await crawl_service.cancel_crawl(run.crawl_id)
        return self.get_status(audit_id)


audit_service = AuditService()
