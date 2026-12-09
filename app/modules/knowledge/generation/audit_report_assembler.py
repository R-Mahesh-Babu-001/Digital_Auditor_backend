"""Guideline-driven website audit report assembler using the selected guideline's Format Profile."""
import asyncio
import json
import logging
import os
import time
from typing import Any, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.audit_agent import llm
from app.modules.audit.models import AuditCoverage, AuditFinding
from app.modules.crawler.models import CrawlSession
from app.modules.knowledge.generation.citations import (
    build_citation_ledger,
    build_evidence_citation_ledger,
)
from app.modules.knowledge.generation.validator import validate_guideline_response
from app.modules.knowledge.profiles.schema import GuidelineFormatProfile
from app.modules.knowledge.schemas import CitationReference, EvidenceCitationReference
from app.modules.knowledge.services.knowledge_service import knowledge_service
from app.observability import get_current_thread_id, record_llm_usage, safe_span

logger = logging.getLogger(__name__)

GUIDELINE_AUDIT_SYSTEM_PROMPT = """
You are an expert Digital Compliance & Audit Copilot.
You are evaluating a crawled website strictly against the user's selected uploaded guideline document.

MANDATORY STRUCTURAL AUTHORITY:
1. You MUST organize the entire report using the selected guideline's own structure, exact section headings, exact section numbering, exact section order, subsections, tables, checklists, risk matrices, workflows, and Golden Rule as specified in its Format Profile and full guideline text.
2. NEVER use the application's generic 17-section audit report headings (e.g., do NOT output "Technical Audit", "SEO Audit", "Analytics and Tracking Audit", "Consolidated Findings", "Prioritized Remediation Plan", etc. unless those exact headings exist in the selected guideline).
3. Where the guideline defines tables (e.g., Guiding Principles, Review Frequencies, Risk Matrix, Checklists), preserve the original columns and add Assessment / Status / Evidence columns rather than destroying the original table structure.
4. Preserve workflows, escalation paths, tier structures, and any Golden Rule verbatim in sequence, adding website assessment notes alongside them.

STATUS CLASSIFICATION RULES:
Use ONLY these exact status classifications for every applicable requirement:
- COMPLIANT: Available crawl evidence directly demonstrates the requirement is met.
- NON-COMPLIANT: Available crawl evidence directly violates the requirement.
- PARTIALLY COMPLIANT: Some sub-requirements are met and others are not.
- NOT VERIFIABLE: Requires internal records, sign-offs, approvals, scientific substantiation, or consent logs unavailable to a public crawl.
- NOT ASSESSED: The relevant page, social media platform, or content was outside the crawl scope.
- NOT APPLICABLE: The requirement genuinely does not apply to the observed website content.

CRITICAL INTEGRITY RULES:
- Never treat NOT VERIFIABLE as COMPLIANT.
- Never treat NOT ASSESSED as NON-COMPLIANT.
- Never invent violations, findings, approval records, or internal workflows.
- Cite guideline rules immediately using [G-01], [G-02], ... from the Guideline Citations ledger.
- Cite website observations immediately using [E-01], [E-02], ... from the Website Evidence ledger.
- Keep [G-xx] and [E-xx] strictly separate.
- NEVER output Markdown hyperlinks ([text](url)), HTML <a> tags, or clickable external links. Display URLs as plain text only.
"""


async def build_guideline_audit_report(
    *,
    guideline_id: str,
    workspace_id: Optional[str],
    session: CrawlSession,
    status_label: str,
    coverage: AuditCoverage,
    inventory: dict[str, Any],
    findings: list[AuditFinding],
    observations: dict[str, list[str]],
) -> tuple[str, list[CitationReference], list[EvidenceCitationReference]]:
    """Assemble a website compliance report structured strictly by the selected guideline."""
    record = knowledge_service.retriever.validate_guideline(
        document_id=guideline_id,
        workspace_id=workspace_id,
    )
    profile: Optional[GuidelineFormatProfile] = knowledge_service.catalogue.get_profile(guideline_id)

    raw_chunks = knowledge_service.vector_store.get_document_chunks(
        document_id=guideline_id,
        workspace_id=record.workspace_key,
    )
    raw_chunks.sort(key=lambda c: int((c.get("metadata") or {}).get("chunk_index", 0)))

    guideline_ledger = build_citation_ledger(raw_chunks)
    evidence_ledger = build_evidence_citation_ledger(session=session, findings=findings)

    # Map citation IDs to chunks
    cite_by_chunk = {c.chunk_id: c.citation_id for c in guideline_ledger}
    guideline_sections_text = "\n\n---\n\n".join(
        f"[{cite_by_chunk.get(ch.get('chunk_id'), 'G-01')}] "
        f"({(ch.get('metadata') or {}).get('source_location') or 'Section'})\n{ch.get('text', '')}"
        for ch in raw_chunks
    )

    evidence_text = "\n".join(
        f"[{e.citation_id}] URL: {e.url} | Category: {e.category or 'General'} | "
        f"Finding: {e.finding_id or 'Page Observation'} | Observed: {e.observed_value} | Ref: {e.evidence_ref}"
        for e in evidence_ledger[:45]
    )

    profile_json = json.dumps(
        {
            "document_title": profile.document_title if profile else record.original_filename,
            "section_order": profile.section_order if profile else [],
            "required_sections": profile.required_sections if profile else [],
            "table_definitions": [t.model_dump() for t in profile.table_definitions] if profile else [],
            "numbering_style": profile.numbering_style if profile else "none",
            "required_fields": profile.required_fields if profile else [],
            "output_template": profile.output_template if profile else None,
        },
        indent=2,
    )

    prompt = (
        f"Target Website: {session.original_url}\n"
        f"Crawl Status: {status_label} ({coverage.audited_pages}/{coverage.discovered_pages} pages audited, {coverage.coverage_percent}%)\n"
        f"Selected Guideline: {record.original_filename}\n\n"
        f"GUIDELINE FORMAT PROFILE:\n{profile_json}\n\n"
        f"COMPLETE GUIDELINE CONTENT WITH CITATION IDS:\n<guideline_evidence>\n{guideline_sections_text}\n</guideline_evidence>\n\n"
        f"DETERMINISTIC WEBSITE AUDIT EVIDENCE WITH EVIDENCE IDS:\n<website_evidence>\n{evidence_text}\n</website_evidence>\n\n"
        "Generate the complete website compliance assessment report strictly following the selected guideline's "
        "exact section order, numbering, headings, tables, checklists, workflows, and Golden Rule."
    )

    with safe_span(
        "guideline_audit_report_synthesis",
        run_type="chain",
        inputs={"guideline_id": guideline_id, "url": session.original_url, "findings_count": len(findings)},
        metadata={"model": os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")},
    ) as span:
        tid = get_current_thread_id()
        invoke_cfg = {"metadata": {"thread_id": tid}} if tid else None
        t0 = time.perf_counter()
        resp = await asyncio.to_thread(
            llm.invoke,
            [
                SystemMessage(content=GUIDELINE_AUDIT_SYSTEM_PROMPT),
                HumanMessage(content=prompt),
            ],
            invoke_cfg,
        )
        duration_ms = (time.perf_counter() - t0) * 1000.0
        usage_info = record_llm_usage(resp, duration_ms, operation="guideline_audit_report_synthesis")
        span.add_metadata(usage_info)
        span.end(outputs={"usage": usage_info})

    content = resp.content
    raw_report = (
        "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content).strip()
        if isinstance(content, list)
        else str(content).strip()
    )

    validation = validate_guideline_response(
        text=raw_report,
        profile=profile,
        ledger=guideline_ledger,
        intent="content_generation",
        evidence_ledger=evidence_ledger,
    )

    if not validation.is_valid and any("Missing" in iss for iss in validation.issues):
        repair_msg = (
            "Your draft omitted required sections or columns from the selected guideline:\n"
            + "\n".join(f"- {iss}" for iss in validation.issues)
            + "\n\nRevise the report so ALL required sections and table columns from the guideline are present, "
            "using [G-xx] and [E-xx] plain-text citations and NO hyperlinks.\n\nDraft:\n"
            + validation.sanitized_text
        )
        t1 = time.perf_counter()
        rep_resp = await asyncio.to_thread(
            llm.invoke,
            [SystemMessage(content=GUIDELINE_AUDIT_SYSTEM_PROMPT), HumanMessage(content=repair_msg)],
            invoke_cfg,
        )
        record_llm_usage(rep_resp, (time.perf_counter() - t1) * 1000.0, operation="guideline_audit_report_repair")
        rep_content = rep_resp.content
        rep_text = (
            "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in rep_content).strip()
            if isinstance(rep_content, list)
            else str(rep_content).strip()
        )
        validation = validate_guideline_response(
            text=rep_text,
            profile=profile,
            ledger=guideline_ledger,
            intent="content_generation",
            evidence_ledger=evidence_ledger,
        )

    return validation.sanitized_text, guideline_ledger, evidence_ledger
