"""Internal data models for the crawler module."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class HeadingItem:
    level: str  # "h1" | "h2" | "h3"
    text: str


@dataclass
class PageMetadata:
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


@dataclass
class VisibleContent:
    main_text: str = ""
    paragraphs: list[str] = field(default_factory=list)
    lists: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    image_alts: list[str] = field(default_factory=list)
    nav_text: list[str] = field(default_factory=list)


@dataclass
class CookieMeta:
    name: str
    domain: str
    path: str
    secure: bool
    http_only: bool
    same_site: Optional[str] = None
    is_session: bool = True
    is_third_party: bool = False


@dataclass
class CoreWebVitals:
    lcp_ms: Optional[float] = None
    lcp_status: str = "unavailable"  # "measured" | "unavailable" | "unsupported"
    cls_score: Optional[float] = None
    cls_status: str = "unavailable"
    inp_ms: Optional[float] = None
    inp_status: str = "unavailable"


@dataclass
class SitemapStats:
    sitemap_urls_discovered: int = 0
    sitemap_documents_processed: int = 0
    urls_extracted: int = 0
    urls_accepted: int = 0
    urls_rejected: int = 0
    duplicate_urls: int = 0
    failed_sitemaps: int = 0
    sitemap_sources: list[str] = field(default_factory=list)


@dataclass
class AxeViolation:
    rule_id: str
    impact: str  # "critical" | "serious" | "moderate" | "minor"
    description: str
    help_text: str
    help_url: str
    wcag_tags: list[str] = field(default_factory=list)
    node_count: int = 0
    sample_selectors: list[str] = field(default_factory=list)


@dataclass
class AxeSummary:
    executed: bool = False
    violations: list[AxeViolation] = field(default_factory=list)
    passes_count: int = 0
    incomplete_count: int = 0
    inapplicable_count: int = 0
    incomplete_rules: list[str] = field(default_factory=list)
    error: Optional[str] = None


@dataclass
class NetworkEventRecord:
    url: str  # Redacted URL
    host: str
    method: str
    resource_type: str
    status: Optional[int] = None
    is_third_party: bool = False
    failed: bool = False
    failure_reason: Optional[str] = None
    content_type: Optional[str] = None
    cache_control: Optional[str] = None
    expires: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    content_encoding: Optional[str] = None
    vary: Optional[str] = None
    redirected_from_url: Optional[str] = None


@dataclass
class NetworkSummary:
    total_requests: int = 0
    failed_requests: int = 0
    third_party_requests: int = 0
    first_party_hosts: list[str] = field(default_factory=list)
    third_party_hosts: list[str] = field(default_factory=list)
    events: list[NetworkEventRecord] = field(default_factory=list)
    detected_integrations: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class AuditSignals:
    response_headers: dict[str, str] = field(default_factory=dict)
    redirect_chain: list[str] = field(default_factory=list)
    ttfb_ms: Optional[float] = None
    dom_content_loaded_ms: Optional[float] = None
    load_time_ms: Optional[float] = None
    vitals: CoreWebVitals = field(default_factory=CoreWebVitals)
    cookies: list[CookieMeta] = field(default_factory=list)
    axe: AxeSummary = field(default_factory=AxeSummary)
    network: NetworkSummary = field(default_factory=NetworkSummary)
    scripts_count: int = 0
    stylesheets_count: int = 0
    images_total: int = 0
    images_missing_alt: int = 0
    forms_count: int = 0
    inputs_missing_label: int = 0
    buttons_without_name: int = 0
    has_main_landmark: bool = False
    has_nav_landmark: bool = False
    has_header_landmark: bool = False
    has_footer_landmark: bool = False
    viewport_meta: Optional[str] = None
    has_favicon: bool = False
    schema_types: list[str] = field(default_factory=list)
    word_count: int = 0
    h1_count: int = 0
    has_heading_skip: bool = False
    mixed_content_urls: list[str] = field(default_factory=list)
    third_party_hosts: list[str] = field(default_factory=list)
    analytics_indicators: list[str] = field(default_factory=list)
    consent_indicators: list[str] = field(default_factory=list)
    integration_indicators: list[str] = field(default_factory=list)
    cms_indicators: list[str] = field(default_factory=list)
    font_families: list[str] = field(default_factory=list)
    cta_texts: list[str] = field(default_factory=list)
    social_links: list[str] = field(default_factory=list)
    privacy_link: Optional[str] = None
    terms_link: Optional[str] = None
    cookie_names: list[str] = field(default_factory=list)
    rendered_html_bytes: int = 0


@dataclass
class CrawledPageRecord:
    page_id: str
    requested_url: str
    final_url: str
    depth: int
    extracted_at: datetime
    status: str = "succeeded"  # "succeeded" | "failed"
    http_status: Optional[int] = None
    page_title: str = ""
    canonical_url: Optional[str] = None
    page_description: Optional[str] = None
    robots_meta: Optional[str] = None
    language: Optional[str] = None
    metadata: PageMetadata = field(default_factory=PageMetadata)
    headings: list[HeadingItem] = field(default_factory=list)
    visible_content: VisibleContent = field(default_factory=VisibleContent)
    rendered_html: str = ""
    html_truncated: bool = False
    text_truncated: bool = False
    discovered_links: list[str] = field(default_factory=list)
    internal_links_count: int = 0
    external_links_count: int = 0
    screenshot: Optional[str] = None
    error: Optional[str] = None
    audit_signals: AuditSignals = field(default_factory=AuditSignals)


@dataclass
class CrawlEvent:
    event_type: str
    timestamp: datetime
    message: str
    url: Optional[str] = None
    depth: Optional[int] = None


@dataclass
class CrawlConfig:
    max_pages: int = 100
    max_depth: int = 5
    navigation_timeout_ms: int = 25000
    max_concurrent_pages: int = 2
    max_html_bytes: int = 2_000_000
    max_text_bytes: int = 500_000
    respect_robots_txt: bool = True


@dataclass
class CrawlSession:
    crawl_id: str
    original_url: str
    origin: str
    config: CrawlConfig
    status: str = "running"  # "running" | "paused" | "completed" | "cancelled" | "failed"
    pages_discovered: int = 0
    pages_queued: int = 0
    pages_visited: int = 0
    pages_succeeded: int = 0
    pages_failed: int = 0
    pages_skipped: int = 0
    current_url: Optional[str] = None
    current_action: Optional[str] = None
    current_depth: int = 0
    is_paused: bool = False
    start_time: Optional[datetime] = None
    completion_time: Optional[datetime] = None
    error: Optional[str] = None
    latest_screenshot: Optional[str] = None
    pages: dict[str, CrawledPageRecord] = field(default_factory=dict)
    page_order: list[str] = field(default_factory=list)
    events: list[CrawlEvent] = field(default_factory=list)
    robots_txt_found: bool = False
    sitemap_xml_found: bool = False
    sitemap_stats: SitemapStats = field(default_factory=SitemapStats)
    thread_id: Optional[str] = None
    trace_headers: Optional[dict[str, str]] = None
    user_id: Optional[str] = None
    workspace_id: Optional[str] = None
    audit_run_id: Optional[str] = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    pause_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task] = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)

    def __post_init__(self):
        self.pause_event.set()
