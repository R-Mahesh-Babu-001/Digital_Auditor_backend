"""Orchestration service for backend-driven Digital Audits."""
import asyncio
from datetime import datetime, timezone
import logging
import os
import time
import uuid
from fastapi import HTTPException

from app.modules.audit.analyzers import compute_coverage, run_all_analyzers
from app.modules.audit.models import AuditRun
from app.modules.audit.report_builder import build_audit_report
from app.modules.audit.schemas import (
    AuditCoverageSchema,
    AuditStartRequest,
    AuditStartResponse,
    AuditStatusResponse,
    AuditUsageSchema,
)
from dataclasses import asdict
from app.modules.conversations.store import conversation_store
from app.modules.crawler.manager import crawl_manager
from app.modules.crawler.network_observer import redact_url
from app.modules.crawler.schemas import CrawlStartRequest
from app.modules.crawler.service import crawl_service
from app.modules.knowledge.generation.audit_report_assembler import build_guideline_audit_report
from app.modules.knowledge.retrieval.retriever import (
    DocumentNotFoundError,
    DocumentNotIndexedError,
    WorkspaceIsolationError,
)
from app.modules.knowledge.services.knowledge_service import knowledge_service
from app.observability import (
    AuditTokenAccumulator,
    create_root_run,
    ensure_thread_id,
    finish_root_run,
    safe_span,
    set_current_token_accumulator,
    thread_context,
)

logger = logging.getLogger(__name__)


class AuditService:
    """Coordinates visible Playwright crawl + 12-category deterministic analysis + report generation."""

    def __init__(self):
        self._runs: dict[str, AuditRun] = {}

    async def start_audit(self, request: AuditStartRequest, user_id: str | None = None) -> AuditStartResponse:
        guideline_filename = None
        if request.guideline_id:
            try:
                rec = knowledge_service.retriever.validate_guideline(
                    document_id=request.guideline_id,
                    workspace_id=request.workspace_id,
                )
                guideline_filename = rec.original_filename
            except DocumentNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except WorkspaceIsolationError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except DocumentNotIndexedError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        audit_id = str(uuid.uuid4())
        thread_id = ensure_thread_id(request.thread_id)
        conversation_id = (request.conversation_id or "").strip() or thread_id
        now = datetime.now(timezone.utc)
        with thread_context(thread_id):
            root_run, trace_headers = create_root_run(
                name="digital_audit",
                inputs={
                    "audit_id": audit_id,
                    "website_url": redact_url(request.url),
                    "max_pages": request.max_pages,
                    "max_depth": request.max_depth,
                },
                metadata={
                    "audit_id": audit_id,
                    "thread_id": thread_id,
                    "website_url": redact_url(request.url),
                    "max_pages": request.max_pages,
                    "max_depth": request.max_depth,
                    "environment": os.getenv("ENVIRONMENT", "local"),
                    "start_time": now.isoformat(),
                },
                tags=["digital-audit"],
            )

            try:
                crawl_res = await crawl_service.start_crawl(
                    CrawlStartRequest(
                        url=request.url,
                        max_pages=request.max_pages,
                        max_depth=request.max_depth,
                    ),
                    trace_headers=trace_headers,
                    thread_id=thread_id,
                    user_id=user_id,
                    workspace_id=request.workspace_id,
                    audit_run_id=audit_id,
                )
            except Exception as exc:
                finish_root_run(root_run, outputs={"audit_status": "failed"}, error=str(exc))
                raise

            run = AuditRun(
                audit_id=audit_id,
                crawl_id=crawl_res.crawl_id,
                url=crawl_res.requested_url,
                user_id=user_id,
                thread_id=thread_id,
                conversation_id=conversation_id,
                guideline_id=request.guideline_id,
                workspace_id=request.workspace_id,
                guideline_filename=guideline_filename,
                status="crawling",
                created_at=now,
                root_run=root_run,
                trace_headers=trace_headers,
            )
            self._runs[audit_id] = run

            conversation_store.upsert_audit_run(
                audit_run_id=audit_id,
                crawl_id=crawl_res.crawl_id,
                user_id=user_id,
                workspace_id=request.workspace_id,
                conversation_id=conversation_id,
                thread_id=thread_id,
                target_url=crawl_res.requested_url,
                status="crawling",
                current_stage="crawling",
                guideline_id=request.guideline_id,
                guideline_filename=guideline_filename,
                started_at=now.isoformat(),
            )

            conversation_store.append_message(
                message_id=(request.message_id or f"audit-req-{audit_id}"),
                conversation_id=conversation_id,
                thread_id=thread_id,
                role="user",
                content=f"Audit {crawl_res.requested_url}",
                message_type="audit_request",
                workspace_id=request.workspace_id,
                user_id=user_id,
                guideline_id=request.guideline_id,
                guideline_filename=guideline_filename,
                audit_run_id=audit_id,
            )

            run.task = asyncio.create_task(self._execute_audit_pipeline(run))

            return AuditStartResponse(
                audit_id=audit_id,
                crawl_id=crawl_res.crawl_id,
                status=run.status,
                url=crawl_res.requested_url,
                thread_id=thread_id,
                conversation_id=conversation_id,
            )

    async def _execute_audit_pipeline(self, run: AuditRun) -> None:
        with thread_context(run.thread_id):
            await self._execute_audit_pipeline_inner(run)

    async def _execute_audit_pipeline_inner(self, run: AuditRun) -> None:
        t0 = time.perf_counter()
        acc = AuditTokenAccumulator()
        token = set_current_token_accumulator(acc)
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
            with safe_span(
                "audit_category_execution",
                run_type="chain",
                inputs={"crawl_id": run.crawl_id, "audited_pages": session.pages_succeeded},
                parent=run.trace_headers,
            ) as cat_span:
                with safe_span("finding_consolidation", run_type="tool", parent=run.trace_headers) as cons_span:
                    coverage, inventory, findings, observations = run_all_analyzers(session)
                    cons_span.end(outputs={"consolidated_findings": len(findings)})
                cat_span.end(outputs={"categories_executed": 12, "findings_count": len(findings)})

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
            with safe_span(
                "report_generation",
                run_type="chain",
                inputs={"status_label": status_label, "findings_count": len(findings), "guideline_id": run.guideline_id},
                parent=run.trace_headers,
            ) as rep_span:
                if run.guideline_id:
                    report_md, g_cites, e_cites = await build_guideline_audit_report(
                        guideline_id=run.guideline_id,
                        workspace_id=run.workspace_id,
                        session=session,
                        status_label=status_label,
                        coverage=coverage,
                        inventory=inventory,
                        findings=findings,
                        observations=observations,
                    )
                    run.report_markdown = report_md
                    run.citations = [c.model_dump() for c in g_cites]
                    run.evidence_citations = [e.model_dump() for e in e_cites]
                else:
                    run.report_markdown = await build_audit_report(
                        session=session,
                        status_label=status_label,
                        coverage=coverage,
                        inventory=inventory,
                        findings=findings,
                        observations=observations,
                    )
                rep_span.end(outputs={"report_length_chars": len(run.report_markdown or "")})

            run.status = "partially_completed" if is_partial else "completed"
            run.completed_at = datetime.now(timezone.utc)

            conv_id = run.conversation_id or run.thread_id or run.audit_id
            tid = run.thread_id or ensure_thread_id(None)
            conversation_store.save_audit_artifact(
                audit_run_id=run.audit_id,
                conversation_id=conv_id,
                thread_id=tid,
                target_url=run.url,
                audit_status=run.status,
                crawl_status=session.status,
                discovered_pages=coverage.discovered_pages,
                audited_pages=coverage.audited_pages,
                failed_pages=coverage.failed_pages,
                coverage_percent=coverage.coverage_percent,
                findings=[asdict(f) for f in findings],
                report_markdown=run.report_markdown,
                guideline_id=run.guideline_id,
                guideline_filename=run.guideline_filename,
                citations=run.citations,
                evidence_citations=run.evidence_citations,
                created_at=run.created_at.isoformat() if run.created_at else datetime.now(timezone.utc).isoformat(),
                completed_at=run.completed_at.isoformat() if run.completed_at else None,
            )
            if run.report_markdown:
                conversation_store.append_message(
                    message_id=f"audit-rep-{run.audit_id}",
                    conversation_id=conv_id,
                    thread_id=tid,
                    role="assistant",
                    content=run.report_markdown,
                    message_type="audit_report",
                    workspace_id=run.workspace_id,
                    user_id=run.user_id,
                    guideline_id=run.guideline_id,
                    guideline_filename=run.guideline_filename,
                    audit_run_id=run.audit_id,
                    citations=run.citations,
                    evidence_citations=run.evidence_citations,
                )

        except Exception as exc:
            logger.exception("Audit pipeline failed for %s: %s", run.audit_id, exc)
            run.status = "failed"
            run.error = str(exc)
            run.completed_at = datetime.now(timezone.utc)
        finally:
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            run.llm_usage = acc.to_summary_dict()
            api_usage = acc.to_api_usage()
            set_current_token_accumulator(token)
            conversation_store.upsert_audit_run(
                audit_run_id=run.audit_id,
                crawl_id=run.crawl_id,
                user_id=run.user_id,
                workspace_id=run.workspace_id,
                conversation_id=run.conversation_id,
                thread_id=run.thread_id,
                target_url=run.url,
                status=run.status,
                progress=run.coverage.coverage_percent,
                current_stage=run.status,
                discovered_pages=run.coverage.discovered_pages,
                audited_pages=run.coverage.audited_pages,
                failed_pages=run.coverage.failed_pages,
                skipped_pages=run.coverage.skipped_pages,
                unreached_pages=run.coverage.unreached_pages,
                coverage_percent=run.coverage.coverage_percent,
                findings_count=len(run.findings),
                report_markdown=run.report_markdown,
                guideline_id=run.guideline_id,
                guideline_filename=run.guideline_filename,
                citations=run.citations,
                evidence_citations=run.evidence_citations,
                usage=run.llm_usage,
                error_message=run.error,
                started_at=run.created_at.isoformat() if run.created_at else None,
                completed_at=run.completed_at.isoformat() if run.completed_at else None,
            )
            finish_root_run(
                run.root_run,
                outputs={
                    "audit_status": run.status,
                    "findings_count": len(run.findings),
                    "coverage": {
                        "discovered_pages": run.coverage.discovered_pages,
                        "audited_pages": run.coverage.audited_pages,
                        "failed_pages": run.coverage.failed_pages,
                        "skipped_pages": run.coverage.skipped_pages,
                    },
                    "llm_usage": api_usage,
                    "total_execution_time_ms": total_ms,
                },
                metadata={
                    "crawl_id": run.crawl_id,
                    "audit_status": run.status,
                    "completion_time": run.completed_at.isoformat() if run.completed_at else None,
                    "pages_discovered": run.coverage.discovered_pages,
                    "pages_audited": run.coverage.audited_pages,
                    "pages_failed": run.coverage.failed_pages,
                    "pages_skipped": run.coverage.skipped_pages,
                    **run.llm_usage,
                    "total_execution_time_ms": total_ms,
                },
                error=run.error,
            )

    def get_status(
        self,
        audit_id: str,
        *,
        user_id: str | None = None,
        is_admin: bool = False,
    ) -> AuditStatusResponse:
        run = self._runs.get(audit_id)
        if not run:
            persisted = conversation_store.get_audit_run(audit_id)
            if not persisted:
                raise HTTPException(status_code=404, detail=f"Audit run '{audit_id}' not found.")
            if not is_admin and user_id and persisted.get("user_id") and persisted["user_id"] != user_id:
                raise HTTPException(status_code=403, detail="You do not have access to this audit run.")
            u_dict = persisted.get("usage") or {}
            usage_schema = (
                AuditUsageSchema(
                    llm_calls=u_dict.get("llm_calls", 0),
                    input_tokens=u_dict.get("total_input_tokens"),
                    output_tokens=u_dict.get("total_output_tokens"),
                    total_tokens=u_dict.get("total_tokens"),
                    cached_tokens=u_dict.get("total_cached_tokens"),
                )
                if u_dict
                else None
            )
            return AuditStatusResponse(
                audit_id=persisted["audit_run_id"],
                crawl_id=persisted["crawl_id"],
                url=persisted["target_url"],
                thread_id=persisted.get("thread_id"),
                status=persisted["status"],
                coverage=AuditCoverageSchema(
                    discovered_pages=persisted.get("discovered_pages", 0),
                    audited_pages=persisted.get("audited_pages", 0),
                    failed_pages=persisted.get("failed_pages", 0),
                    skipped_pages=persisted.get("skipped_pages", 0),
                    unreached_pages=persisted.get("unreached_pages", 0),
                    coverage_percent=persisted.get("coverage_percent", 0.0),
                ),
                findings_count=persisted.get("findings_count", 0),
                report_markdown=persisted.get("report_markdown"),
                guideline_id=persisted.get("guideline_id"),
                guideline_filename=persisted.get("guideline_filename"),
                citations=persisted.get("citations") or [],
                evidence_citations=persisted.get("evidence_citations") or [],
                error=persisted.get("error_message"),
                created_at=persisted.get("started_at"),
                completed_at=persisted.get("completed_at"),
                usage=usage_schema,
            )

        if not is_admin and user_id and run.user_id and run.user_id != user_id:
            raise HTTPException(status_code=403, detail="You do not have access to this audit run.")

        session = crawl_manager.get_session(run.crawl_id)
        if session and run.status == "crawling":
            run.coverage = compute_coverage(session)

        usage_schema = None
        if run.llm_usage:
            usage_schema = AuditUsageSchema(
                llm_calls=run.llm_usage.get("llm_calls", 0),
                input_tokens=run.llm_usage.get("total_input_tokens"),
                output_tokens=run.llm_usage.get("total_output_tokens"),
                total_tokens=run.llm_usage.get("total_tokens"),
                cached_tokens=run.llm_usage.get("total_cached_tokens"),
            )

        return AuditStatusResponse(
            audit_id=run.audit_id,
            crawl_id=run.crawl_id,
            url=run.url,
            thread_id=run.thread_id,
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
            guideline_id=run.guideline_id,
            guideline_filename=run.guideline_filename,
            citations=[c for c in run.citations],
            evidence_citations=[e for e in run.evidence_citations],
            error=run.error,
            created_at=run.created_at.isoformat() if run.created_at else None,
            completed_at=run.completed_at.isoformat() if run.completed_at else None,
            usage=usage_schema,
        )

    async def cancel_audit(
        self,
        audit_id: str,
        *,
        user_id: str | None = None,
        is_admin: bool = False,
    ) -> AuditStatusResponse:
        run = self._runs.get(audit_id)
        if not run:
            persisted = conversation_store.get_audit_run(audit_id)
            if not persisted:
                raise HTTPException(status_code=404, detail=f"Audit run '{audit_id}' not found.")
            if not is_admin and user_id and persisted.get("user_id") and persisted["user_id"] != user_id:
                raise HTTPException(status_code=403, detail="You do not have access to this audit run.")
            return self.get_status(audit_id, user_id=user_id, is_admin=is_admin)
        if not is_admin and user_id and run.user_id and run.user_id != user_id:
            raise HTTPException(status_code=403, detail="You do not have access to this audit run.")
        await crawl_service.cancel_crawl(run.crawl_id)
        return self.get_status(audit_id, user_id=user_id, is_admin=is_admin)


audit_service = AuditService()
