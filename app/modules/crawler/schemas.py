"""Pydantic schemas for crawler API endpoints."""
from typing import Optional
from pydantic import BaseModel, Field


class CrawlStartRequest(BaseModel):
    url: str = Field(..., description="Target website URL to crawl (HTTP or HTTPS)")
    max_pages: int = Field(default=100, ge=1, le=500, description="Maximum pages to visit")
    max_depth: int = Field(default=5, ge=0, le=20, description="Maximum BFS link depth")
    navigation_timeout_ms: int = Field(default=25000, ge=3000, le=60000)
    max_concurrent_pages: int = Field(default=2, ge=1, le=5)
    max_html_bytes: int = Field(default=2_000_000, ge=10_000, le=10_000_000)
    max_text_bytes: int = Field(default=500_000, ge=5_000, le=5_000_000)
    respect_robots_txt: bool = Field(default=True)


class CrawlStartResponse(BaseModel):
    crawl_id: str
    status: str
    requested_url: str
    max_pages: int
    max_depth: int


class CrawlEventSchema(BaseModel):
    event_type: str
    timestamp: str
    message: str
    url: Optional[str] = None
    depth: Optional[int] = None


class CrawlStatusResponse(BaseModel):
    crawl_id: str
    status: str
    original_url: str
    origin: str
    pages_discovered: int
    pages_queued: int
    pages_visited: int
    pages_succeeded: int
    pages_failed: int
    pages_skipped: int
    current_url: Optional[str] = None
    current_action: Optional[str] = None
    current_depth: int
    is_paused: bool = False
    max_pages: int
    max_depth: int
    start_time: Optional[str] = None
    completion_time: Optional[str] = None
    error: Optional[str] = None
    latest_screenshot: Optional[str] = None
    recent_events: list[CrawlEventSchema] = Field(default_factory=list)


class HeadingSchema(BaseModel):
    level: str
    text: str


class PageMetadataSchema(BaseModel):
    meta_description: Optional[str] = None
    meta_keywords: Optional[str] = None
    og_title: Optional[str] = None
    og_description: Optional[str] = None
    og_url: Optional[str] = None
    og_image: Optional[str] = None
    twitter_card: Optional[str] = None
    twitter_title: Optional[str] = None
    twitter_description: Optional[str] = None
    twitter_image: Optional[str] = None


class VisibleContentSchema(BaseModel):
    main_text: str = ""
    paragraphs: list[str] = Field(default_factory=list)
    lists: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    image_alts: list[str] = Field(default_factory=list)
    nav_text: list[str] = Field(default_factory=list)


class PageSummarySchema(BaseModel):
    page_id: str
    requested_url: str
    final_url: str
    depth: int
    status: str
    http_status: Optional[int] = None
    page_title: str
    canonical_url: Optional[str] = None
    page_description: Optional[str] = None
    headings_count: int
    internal_links_count: int
    external_links_count: int
    extracted_at: str
    screenshot: Optional[str] = None
    error: Optional[str] = None


class PageDetailSchema(BaseModel):
    page_id: str
    requested_url: str
    final_url: str
    depth: int
    status: str
    http_status: Optional[int] = None
    page_title: str
    canonical_url: Optional[str] = None
    page_description: Optional[str] = None
    robots_meta: Optional[str] = None
    language: Optional[str] = None
    metadata: PageMetadataSchema
    headings: list[HeadingSchema] = Field(default_factory=list)
    visible_content: VisibleContentSchema
    rendered_html: str
    html_truncated: bool
    text_truncated: bool
    discovered_links: list[str] = Field(default_factory=list)
    internal_links_count: int
    external_links_count: int
    screenshot: Optional[str] = None
    extracted_at: str
    error: Optional[str] = None


class CrawlResultsResponse(BaseModel):
    crawl_id: str
    status: str
    original_url: str
    total_pages: int
    pages_succeeded: int
    pages_failed: int
    pages_skipped: int
    report_note: str
    pages: list[PageSummarySchema] = Field(default_factory=list)


class CrawlCancelResponse(BaseModel):
    crawl_id: str
    status: str
    message: str
