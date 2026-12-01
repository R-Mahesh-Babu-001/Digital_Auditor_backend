"""Pydantic schemas for Digital Audit API endpoints."""
from typing import Optional
from pydantic import BaseModel, Field


class AuditStartRequest(BaseModel):
    url: str = Field(..., description="Target website URL to audit")
    max_pages: int = Field(default=15, ge=1, le=100)
    max_depth: int = Field(default=3, ge=0, le=10)


class AuditStartResponse(BaseModel):
    audit_id: str
    crawl_id: str
    status: str
    url: str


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


class AuditStatusResponse(BaseModel):
    audit_id: str
    crawl_id: str
    url: str
    status: str
    coverage: AuditCoverageSchema
    findings_count: int
    report_markdown: Optional[str] = None
    error: Optional[str] = None
    created_at: Optional[str] = None
    completed_at: Optional[str] = None
