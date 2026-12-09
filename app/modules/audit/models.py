"""Internal models for the backend-driven Digital Audit engine."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


@dataclass
class AuditFinding:
    finding_id: str
    category: str
    rule_key: str
    title: str
    description: str
    severity: str  # "Critical" | "High" | "Medium" | "Low" | "Info"
    confidence: str  # "High" | "Medium" | "Low"
    affected_urls: list[str]
    observed_value: str
    evidence_ref: str
    recommendation: str
    evidence_type: str = "Confirmed"  # "Confirmed" | "Heuristic"


@dataclass
class AuditCoverage:
    discovered_pages: int = 0
    audited_pages: int = 0
    failed_pages: int = 0
    skipped_pages: int = 0
    unreached_pages: int = 0
    coverage_percent: float = 0.0


@dataclass
class AuditRun:
    audit_id: str
    crawl_id: str
    url: str
    user_id: Optional[str] = None
    thread_id: Optional[str] = None
    conversation_id: Optional[str] = None
    guideline_id: Optional[str] = None
    workspace_id: Optional[str] = None
    guideline_filename: Optional[str] = None
    status: str = "crawling"  # "crawling" | "analyzing" | "synthesizing" | "completed" | "partially_completed" | "cancelled" | "failed"
    coverage: AuditCoverage = field(default_factory=AuditCoverage)
    findings: list[AuditFinding] = field(default_factory=list)
    category_summaries: dict[str, list[str]] = field(default_factory=dict)
    inventory: dict[str, object] = field(default_factory=dict)
    report_markdown: Optional[str] = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    evidence_citations: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    task: Optional[asyncio.Task] = None
    root_run: Any = None
    trace_headers: Optional[dict[str, str]] = None
    llm_usage: dict[str, Any] = field(default_factory=dict)
