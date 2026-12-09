"""Consolidated 17-section Markdown Digital Audit report builder."""
import asyncio
import logging
import os
import time
from typing import Any
from urllib.parse import urlparse

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.audit_agent import llm
from app.modules.audit.analyzers import AUDIT_CATEGORIES
from app.modules.audit.models import AuditCoverage, AuditFinding
from app.modules.crawler.models import CrawlSession
from app.observability import get_current_thread_id, record_llm_usage, safe_span

logger = logging.getLogger(__name__)


async def _synthesize_executive_summary(
    domain: str,
    status_label: str,
    coverage: AuditCoverage,
    findings: list[AuditFinding],
) -> str:
    """Use existing Gemini LLM to synthesize a qualitative Executive Summary strictly from real findings."""
    sev_counts = {"Critical": 0, "High": 0, "Medium": 0, "Low": 0, "Info": 0}
    for f in findings:
        sev_counts[f.severity] = sev_counts.get(f.severity, 0) + 1

    top_findings_text = "\n".join(
        f"- [{f.finding_id}] ({f.severity}) {f.category}: {f.title} — {len(f.affected_urls)} page(s), observed: {f.observed_value}"
        for f in findings[:12]
    ) or "- No major issues detected across the audited pages."

    prompt = (
        f"Website: {domain}\n"
        f"Audit Status: {status_label}\n"
        f"Coverage: {coverage.audited_pages} audited / {coverage.discovered_pages} discovered "
        f"({coverage.coverage_percent}%), failed={coverage.failed_pages}, skipped={coverage.skipped_pages}, "
        f"unreached={coverage.unreached_pages}\n"
        f"Severity Counts: {sev_counts}\n"
        f"Top Findings:\n{top_findings_text}\n\n"
        "Write a concise, factual 2-3 paragraph Executive Summary summarizing the overall condition of the website, "
        "the most important risks, observable strengths, and top remediation priorities. "
        "Do NOT invent any scores, metrics, or findings beyond the facts above."
    )

    try:
        with safe_span(
            "executive_summary_synthesis",
            run_type="chain",
            inputs={"domain": domain, "findings_count": len(findings)},
            metadata={"model": os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")},
        ) as sum_span:
            tid = get_current_thread_id()
            invoke_cfg = {"metadata": {"thread_id": tid}} if tid else None
            t0 = time.perf_counter()
            resp = await asyncio.to_thread(
                llm.invoke,
                [
                    SystemMessage(
                        content=(
                            "You are a senior Digital Audit Copilot. Summarize only the verified findings provided. "
                            "Never invent metrics, scores, or unverified claims."
                        )
                    ),
                    HumanMessage(content=prompt),
                ],
                invoke_cfg,
            )
            duration_ms = (time.perf_counter() - t0) * 1000.0
            usage_info = record_llm_usage(resp, duration_ms, operation="executive_summary_synthesis")
            sum_span.add_metadata(usage_info)
            sum_span.end(outputs={"usage": usage_info})
        content = resp.content
        if isinstance(content, list):
            text = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content).strip()
        else:
            text = str(content).strip()
        if text:
            return text
    except Exception as exc:
        logger.warning("Gemini executive summary fallback used: %s", exc)

    return (
        f"This digital audit assessed **{coverage.audited_pages}** of **{coverage.discovered_pages}** discovered pages "
        f"({coverage.coverage_percent}% coverage) on **{domain}** (`{status_label}`). "
        f"Deterministic checks identified **{len(findings)}** consolidated findings "
        f"({sev_counts['Critical']} Critical, {sev_counts['High']} High, {sev_counts['Medium']} Medium, "
        f"{sev_counts['Low']} Low, {sev_counts['Info']} Info). "
        f"Immediate focus should address Critical and High severity items before Medium/Low optimizations."
    )


def _format_category_section(
    section_num: int,
    category: str,
    observations: list[str],
    cat_findings: list[AuditFinding],
) -> str:
    lines = [f"## {section_num}. {category}", ""]
    if observations:
        lines.append("**Observations:**")
        for obs in observations:
            lines.append(f"- {obs}")
        lines.append("")

    if not cat_findings:
        lines.append("No issues were triggered by deterministic checks in this category for the audited pages.")
        lines.append("")
        return "\n".join(lines)

    lines.append("**Findings & Recommendations:**")
    for f in cat_findings:
        sample_urls = ", ".join(f"[{u}]({u})" for u in f.affected_urls[:3])
        if len(f.affected_urls) > 3:
            sample_urls += f" (+{len(f.affected_urls) - 3} more)"
        lines.append(
            f"- **[{f.finding_id}] {f.title}** (`{f.severity}` | {f.evidence_type} | Confidence: {f.confidence} | "
            f"Affected pages: {len(f.affected_urls)}): {f.description} "
            f"Observed: `{f.observed_value}`. Evidence: {f.evidence_ref}. "
            f"Affected URLs: {sample_urls}. **Recommendation:** {f.recommendation}"
        )
    lines.append("")
    return "\n".join(lines)


async def build_audit_report(
    session: CrawlSession,
    status_label: str,
    coverage: AuditCoverage,
    inventory: dict[str, Any],
    findings: list[AuditFinding],
    observations: dict[str, list[str]],
) -> str:
    """Assemble the complete 17-section consolidated Digital Audit Markdown report."""
    parsed = urlparse(session.original_url)
    domain = parsed.hostname or session.original_url

    exec_summary = await _synthesize_executive_summary(domain, status_label, coverage, findings)

    lines: list[str] = [
        f"# Digital Audit Report — {domain}",
        "",
        f"**Website:** {session.original_url}",
        "",
        f"**Audit status:** {status_label}",
        "",
        "**Audit coverage:**",
        f"- Discovered pages: {coverage.discovered_pages}",
        f"- Successfully audited pages: {coverage.audited_pages}",
        f"- Failed pages: {coverage.failed_pages}",
        f"- Skipped pages: {coverage.skipped_pages}",
        f"- Pages not reached due to limits: {coverage.unreached_pages}",
        f"- Coverage percentage: {coverage.coverage_percent}%",
        "",
        "## 1. Executive Summary",
        "",
        exec_summary,
        "",
        "## 2. Website Inventory",
        "",
        f"- **Sampled Pages ({coverage.audited_pages}):** "
        + (", ".join(inventory.get("page_samples", [])[:6]) or "None"),
        f"- **CMS / Framework Indicators:** {', '.join(inventory.get('cms_indicators', [])) or 'None detected'}",
        f"- **Server / CDN Indicators:** {', '.join((inventory.get('servers', []) + inventory.get('cdns', []))) or 'None exposed'}",
        f"- **Analytics & Tracking:** {', '.join(inventory.get('analytics', [])) or 'None detected'}",
        f"- **Third-Party Integrations (Network-Confirmed):** {', '.join(inventory.get('confirmed_network_integrations', [])) or 'None detected'} (DOM heuristics: {', '.join(inventory.get('integrations', [])) or 'None'})",
        f"- **Forms & Scripts Observed:** {inventory.get('total_forms', 0)} forms, {inventory.get('total_scripts', 0)} script elements",
        "",
    ]

    findings_by_cat: dict[str, list[AuditFinding]] = {cat: [] for cat in AUDIT_CATEGORIES}
    for f in findings:
        findings_by_cat.setdefault(f.category, []).append(f)

    for idx, category in enumerate(AUDIT_CATEGORIES, start=3):
        lines.append(
            _format_category_section(
                section_num=idx,
                category=category,
                observations=observations.get(category, []),
                cat_findings=findings_by_cat.get(category, []),
            )
        )

    # 15. Consolidated Findings Table
    lines.extend([
        "## 15. Consolidated Findings",
        "",
        "| ID | Category | Finding | Severity | Affected Pages | Evidence |",
        "|---|---|---|---|---|---|",
    ])
    if findings:
        for f in findings:
            safe_title = f.title.replace("|", "/")
            safe_ev = f"{f.observed_value} ({f.evidence_ref})".replace("|", "/")
            lines.append(
                f"| {f.finding_id} | {f.category} | {safe_title} | **{f.severity}** | {len(f.affected_urls)} | {safe_ev} |"
            )
    else:
        lines.append("| — | All | No issues detected across audited pages | Info | 0 | Verified across crawled pages |")
    lines.append("")

    # 16. Prioritized Remediation Plan
    lines.extend(["## 16. Prioritized Remediation Plan", ""])
    for priority in ("Critical", "High", "Medium", "Low"):
        group = [f for f in findings if f.severity == priority]
        lines.append(f"### {priority} priority")
        if not group:
            lines.append(f"- No {priority.lower()}-priority issues identified in this audit.")
        else:
            for f in group:
                urls_str = ", ".join(f.affected_urls[:3])
                if len(f.affected_urls) > 3:
                    urls_str += f" (+{len(f.affected_urls) - 3} more)"
                lines.append(
                    f"- **[{f.finding_id}] {f.title} ({f.category})**\n"
                    f"  - **What is wrong:** {f.description} (Observed: `{f.observed_value}`)\n"
                    f"  - **Why it matters:** Impacts {f.category.lower()} quality, compliance, or user experience.\n"
                    f"  - **What needs to be changed:** {f.recommendation}\n"
                    f"  - **Affected pages ({len(f.affected_urls)}):** {urls_str}"
                )
        lines.append("")

    # 17. Audit Limitations
    lines.extend([
        "## 17. Audit Limitations",
        "",
        f"- **What was successfully tested:** Real Playwright Chromium navigation, `axe-core` accessibility scanning, live network request/response header capture, Navigation Timing (`TTFB`, `Load`), laboratory `LCP`/`CLS`, metadata, headings, cookies, and third-party integrations across **{coverage.audited_pages}** pages.",
        f"- **Coverage boundary:** Crawl limits (`max_pages={session.config.max_pages}`, `max_depth={session.config.max_depth}`) left **{coverage.unreached_pages}** discovered pages unreached and **{coverage.skipped_pages}** pages skipped by crawl policy.",
        "- **Accessibility limitation:** Automated `axe-core` + DOM checks cannot verify every WCAG 2.1/2.2 criterion (such as full keyboard tab-order, focus traps in authenticated flows, or screen-reader semantics); manual review is required.",
        "- **Unavailable / lab-only measurements:** Laboratory `LCP` and `CLS` reflect a single automated crawl rather than CrUX field data; `INP` is reported as unavailable unless a qualifying user interaction occurred.",
        "- **Third-party cookie visibility:** Cookies are inspected from the Chromium context for visited pages; third-party cookies blocked by browser defaults or triggered only after consent/multi-step flows may not be observed.",
        "",
    ])

    return "\n".join(lines)
