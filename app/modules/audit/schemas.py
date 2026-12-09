"""Pydantic schemas for Digital Audit API endpoints."""
from typing import Any, Optional
from pydantic import BaseModel, Field


from app.modules.knowledge.schemas import CitationReference, EvidenceCitationReference


class AuditStartRequest(BaseModel):
    url: str = Field(..., description="Target website URL to audit")
    max_pages: int = Field(default=15, ge=1, le=100)
    max_depth: int = Field(default=3, ge=0, le=10)
    thread_id: Optional[str] = Field(default=None, description="Conversation thread UUID v7 for LangSmith grouping")
    conversation_id: Optional[str] = Field(default=None, description="Stable frontend conversation ID")
    message_id: Optional[str] = Field(default=None, description="Unique user message ID for idempotent persistence")
    guideline_id: Optional[str] = Field(default=None, description="Optional selected guideline document ID")
    workspace_id: Optional[str] = Field(default=None, description="Active workspace ID for guideline isolation")


class AuditStartResponse(BaseModel):
    audit_id: str
    crawl_id: str
    status: str
    url: str
    thread_id: Optional[str] = None
    conversation_id: Optional[str] = None


class AuditCoverageSchema(BaseModel):
    discovered_pages: int
    audited_pages: int
    failed_pages: int
    skipped_pages: int
    unreached_pages: int
    coverage_percent: float


class AuditFindingSchema(BaseModel):
    finding_id: str
    category: str
    title: str
    description: str
    severity: str
    confidence: str
    affected_urls: list[str]
    observed_value: str
    evidence_ref: str
    recommendation: str


class AuditUsageSchema(BaseModel):
    llm_calls: int = 0
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None


class AuditStatusResponse(BaseModel):
    audit_id: str
    crawl_id: str
    url: str
    thread_id: Optional[str] = None
    status: str
    coverage: AuditCoverageSchema
    findings_count: int
    report_markdown: Optional[str] = None
    guideline_id: Optional[str] = None
    guideline_filename: Optional[str] = None
    citations: list[CitationReference] = Field(default_factory=list)
    evidence_citations: list[EvidenceCitationReference] = Field(default_factory=list)
    error: Optional[str] = None
    created_at: Optional[str] = None
    completed_at: Optional[str] = None
    usage: Optional[AuditUsageSchema] = None
