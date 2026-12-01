"""Deterministic 12-category website audit analyzers operating on real crawl records."""
from collections import Counter, defaultdict
from typing import Any

from app.modules.audit.models import AuditCoverage, AuditFinding
from app.modules.crawler.models import CrawledPageRecord, CrawlSession

SEVERITY_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3, "Info": 4}

CSRF_COOKIE_NAMES = {
    "csrftoken",
    "csrf_token",
    "__host-csrftoken",
    "__secure-csrftoken",
    "xsrf-token",
    "x-xsrf-token",
}


def _is_csrf_cookie(name: str) -> bool:
    n = name.strip().lower()
    return n in CSRF_COOKIE_NAMES or n.endswith("csrftoken") or n.endswith("xsrf-token")

AUDIT_CATEGORIES = [
    "Technical Audit",
    "SEO Audit",
    "Content Audit",
    "User Experience Audit",
    "Accessibility Audit",
    "Security Audit",
    "Privacy and Compliance Audit",
    "Analytics and Tracking Audit",
    "Third-Party Integration Audit",
    "Conversion Audit",
    "Brand and Visual Audit",
    "Performance Audit",
]


class _FindingCollector:
    """Aggregates page-level observations into deduplicated website-level findings."""

    def __init__(self):
        self._buckets: dict[tuple[str, str], dict[str, Any]] = {}

    def add(
        self,
        category: str,
        rule_key: str,
        title: str,
        description: str,
        severity: str,
        confidence: str,
        url: str,
        observed_value: str,
        evidence_ref: str,
        recommendation: str,
        evidence_type: str = "Confirmed",
    ) -> None:
        key = (category, rule_key)
        if key not in self._buckets:
            self._buckets[key] = {
                "category": category,
                "rule_key": rule_key,
                "title": title,
                "description": description,
                "severity": severity,
                "confidence": confidence,
                "urls": [],
                "observed_values": [],
                "evidence_ref": evidence_ref,
                "recommendation": recommendation,
                "evidence_type": evidence_type,
            }
        bucket = self._buckets[key]
        if url and url not in bucket["urls"]:
            bucket["urls"].append(url)
        if observed_value and observed_value not in bucket["observed_values"]:
            bucket["observed_values"].append(observed_value)

    def build_sorted(self) -> list[AuditFinding]:
        items = sorted(
            self._buckets.values(),
            key=lambda b: (SEVERITY_ORDER.get(b["severity"], 99), -len(b["urls"]), b["category"]),
        )
        findings: list[AuditFinding] = []
        for idx, item in enumerate(items, start=1):
            obs = "; ".join(item["observed_values"][:3])
            if len(item["observed_values"]) > 3:
                obs += f" (+{len(item['observed_values']) - 3} more)"
            findings.append(
                AuditFinding(
                    finding_id=f"F-{idx:03d}",
                    category=item["category"],
                    rule_key=item["rule_key"],
                    title=item["title"],
                    description=item["description"],
                    severity=item["severity"],
                    confidence=item["confidence"],
                    affected_urls=item["urls"],
                    observed_value=obs,
                    evidence_ref=item["evidence_ref"],
                    recommendation=item["recommendation"],
                    evidence_type=item.get("evidence_type", "Confirmed"),
                )
            )
        return findings


def compute_coverage(session: CrawlSession) -> AuditCoverage:
    discovered = session.pages_discovered
    audited = session.pages_succeeded
    failed = session.pages_failed
    skipped = session.pages_skipped
    unreached = max(0, discovered - (audited + failed + skipped))
    pct = round((audited / discovered) * 100.0, 1) if discovered > 0 else 0.0
    return AuditCoverage(
        discovered_pages=discovered,
        audited_pages=audited,
        failed_pages=failed,
        skipped_pages=skipped,
        unreached_pages=unreached,
        coverage_percent=pct,
    )


def build_inventory(session: CrawlSession, pages: list[CrawledPageRecord]) -> dict[str, Any]:
    cms = sorted({c for p in pages for c in p.audit_signals.cms_indicators})
    analytics = sorted({a for p in pages for a in p.audit_signals.analytics_indicators})
    integrations = sorted({i for p in pages for i in p.audit_signals.integration_indicators})
    confirmed_network_integrations = sorted({
        svc
        for p in pages
        for svc in p.audit_signals.network.detected_integrations.keys()
    })
    consent = sorted({c for p in pages for c in p.audit_signals.consent_indicators})
    third_party = sorted({
        h
        for p in pages
        for h in (p.audit_signals.third_party_hosts + p.audit_signals.network.third_party_hosts)
    })
    schemas = sorted({s for p in pages for s in p.audit_signals.schema_types})
    servers = sorted({
        p.audit_signals.response_headers.get("server", "")
        for p in pages
        if p.audit_signals.response_headers.get("server")
    })
    cdns = sorted({
        hdr
        for p in pages
        for hdr in (
            "Cloudflare" if "cloudflare" in p.audit_signals.response_headers.get("server", "").lower() or "cf-ray" in p.audit_signals.response_headers else "",
            "CloudFront" if "cloudfront" in p.audit_signals.response_headers.get("via", "").lower() or "x-amz-cf-id" in p.audit_signals.response_headers else "",
            "Fastly" if "fastly" in p.audit_signals.response_headers.get("via", "").lower() or "x-served-by" in p.audit_signals.response_headers else "",
            "Akamai" if "akamai" in p.audit_signals.response_headers.get("server", "").lower() else "",
        )
        if hdr
    })
    total_forms = sum(p.audit_signals.forms_count for p in pages)
    total_scripts = sum(p.audit_signals.scripts_count for p in pages)
    page_types = [f"{p.page_title or p.final_url} ({p.final_url})" for p in pages[:12]]

    return {
        "page_samples": page_types,
        "cms_indicators": cms,
        "servers": servers,
        "cdns": cdns,
        "analytics": analytics,
        "integrations": integrations,
        "confirmed_network_integrations": confirmed_network_integrations,
        "consent": consent,
        "third_party_hosts": third_party,
        "schema_types": schemas,
        "total_forms": total_forms,
        "total_scripts": total_scripts,
    }


def run_all_analyzers(session: CrawlSession) -> tuple[AuditCoverage, dict[str, Any], list[AuditFinding], dict[str, list[str]]]:
    """Execute all 12 deterministic audit categories across crawled pages."""
    all_records = [session.pages[pid] for pid in session.page_order if pid in session.pages]
    ok_pages = [p for p in all_records if p.status == "succeeded"]
    failed_pages = [p for p in all_records if p.status == "failed"]

    coverage = compute_coverage(session)
    inventory = build_inventory(session, ok_pages)
    collector = _FindingCollector()
    observations: dict[str, list[str]] = defaultdict(list)

    # 1. Technical Audit
    for p in failed_pages:
        collector.add(
            "Technical Audit", "http_error",
            "Failed / Error HTTP Responses",
            "One or more discovered internal URLs returned an HTTP error or failed to load.",
            "High", "High", p.final_url,
            p.error or f"HTTP {p.http_status}", f"Page crawl error on {p.final_url}",
            "Investigate and fix broken routes, server errors, or invalid internal links.",
        )
    for p in ok_pages:
        sig = p.audit_signals
        if not sig.viewport_meta:
            collector.add(
                "Technical Audit", "missing_viewport",
                "Missing Mobile Viewport Meta Tag",
                "Pages lack a `<meta name='viewport'>` tag required for responsive mobile scaling.",
                "High", "High", p.final_url,
                "viewport meta absent", f"<head> on {p.final_url}",
                "Add `<meta name='viewport' content='width=device-width, initial-scale=1'>` to all templates.",
            )
        if sig.rendered_html_bytes > 1_500_000:
            collector.add(
                "Technical Audit", "large_dom",
                "Excessive Rendered HTML Payload",
                "Rendered HTML size exceeds 1.5 MB, which can slow parsing and memory usage.",
                "Medium", "High", p.final_url,
                f"{sig.rendered_html_bytes:,} bytes", f"Rendered DOM on {p.final_url}",
                "Reduce DOM size, paginate large lists, and remove unused inline scripts/markup.",
            )
    observations["Technical Audit"].append(
        f"Evaluated {len(ok_pages)} loaded pages and {len(failed_pages)} failed pages."
    )
    redirected_pages = [p for p in ok_pages if p.audit_signals.redirect_chain]
    if redirected_pages:
        observations["Technical Audit"].append(
            f"Redirects observed on {len(redirected_pages)} page(s): "
            + "; ".join(" -> ".join(p.audit_signals.redirect_chain) for p in redirected_pages[:3])
        )
    cache_headers_seen = sum(
        1 for p in ok_pages
        if any(h in p.audit_signals.response_headers for h in ("cache-control", "etag", "last-modified", "expires"))
    )
    observations["Technical Audit"].append(
        f"HTML caching/validation headers (`Cache-Control`, `ETag`, `Last-Modified`, `Expires`) present on "
        f"{cache_headers_seen}/{len(ok_pages)} loaded pages."
    )
    for p in ok_pages:
        hdrs = p.audit_signals.response_headers
        if hdrs and "cache-control" not in hdrs and "expires" not in hdrs:
            collector.add(
                "Technical Audit", "missing_html_cache_headers",
                "Missing Cache-Control / Expires on HTML Document",
                "HTML response lacked both `Cache-Control` and `Expires` headers.",
                "Info", "High", p.final_url,
                "Cache-Control & Expires absent", f"Response headers on {p.final_url}",
                "Configure an explicit `Cache-Control` policy appropriate for dynamic or static HTML (e.g. `no-cache` with `ETag` or short CDN `s-maxage`).",
            )
        # Resource-level failed network requests
        failed_sub = [e for e in p.audit_signals.network.events if e.failed and e.resource_type != "document"]
        if failed_sub:
            collector.add(
                "Technical Audit", "failed_network_resources",
                "Failed Subresource Network Requests",
                "One or more subresources (scripts, stylesheets, images, or XHRs) failed to load during page rendering.",
                "Medium", "High", p.final_url,
                f"{len(failed_sub)} failed ({failed_sub[0].url}: {failed_sub[0].failure_reason})",
                f"Live network listener on {p.final_url}",
                "Fix broken asset URLs, missing files, or blocked third-party endpoints.",
            )
    total_net_reqs = sum(p.audit_signals.network.total_requests for p in ok_pages)
    total_net_failed = sum(p.audit_signals.network.failed_requests for p in ok_pages)
    observations["Technical Audit"].append(
        f"Live network requests captured across {len(ok_pages)} pages: {total_net_reqs} total, {total_net_failed} failed."
    )

    # 2. SEO Audit
    if not session.robots_txt_found:
        collector.add(
            "SEO Audit", "missing_robots_txt",
            "Missing or Unreachable robots.txt",
            "No valid `robots.txt` file was detected at the website origin.",
            "Low", "High", session.origin,
            "robots.txt not found", f"{session.origin}/robots.txt",
            "Publish a valid `robots.txt` at the root origin specifying crawl rules and sitemap location.",
        )
    sm = session.sitemap_stats
    if sm.sitemap_documents_processed == 0:
        collector.add(
            "SEO Audit", "missing_sitemap_xml",
            "Missing or Unparseable XML Sitemap",
            "No valid XML sitemap was processed from `robots.txt` `Sitemap:` directives or `/sitemap.xml`.",
            "Medium", "Medium", session.origin,
            f"discovered={sm.sitemap_urls_discovered}, failed={sm.failed_sitemaps}",
            f"{session.origin}/sitemap.xml",
            "Publish a valid XML sitemap (`<urlset>` or `<sitemapindex>`) and declare it in `robots.txt`.",
        )
    elif sm.failed_sitemaps > 0:
        collector.add(
            "SEO Audit", "partial_sitemap_failure",
            "One or More Sitemaps Failed to Parse or Load",
            "At least one declared or child sitemap failed validation, download, or XML parsing.",
            "Low", "High", session.origin,
            f"processed={sm.sitemap_documents_processed}, failed={sm.failed_sitemaps}",
            "Sitemap discovery logs",
            "Verify all `Sitemap:` and `<sitemapindex>` child URLs return valid HTTP 200 XML within size limits.",
        )

    title_counts = Counter(p.page_title.strip() for p in ok_pages if p.page_title.strip())
    for p in ok_pages:
        sig = p.audit_signals
        title = p.page_title.strip()
        if not title or title == p.final_url:
            collector.add(
                "SEO Audit", "missing_title",
                "Missing Page Title",
                "Page does not define a descriptive `<title>` element.",
                "High", "High", p.final_url,
                "Empty title", f"<title> on {p.final_url}",
                "Add a unique, descriptive `<title>` (50–60 characters) for every indexable page.",
            )
        elif len(title) > 65:
            collector.add(
                "SEO Audit", "long_title",
                "Page Title Exceeds Recommended Length",
                "Titles longer than 65 characters may be truncated in search results.",
                "Low", "High", p.final_url,
                f"{len(title)} chars ({title[:50]}...)", f"<title> on {p.final_url}",
                "Keep `<title>` tags concise (50–60 characters) with primary keywords first.",
            )
        if title and title_counts[title] > 1:
            collector.add(
                "SEO Audit", "duplicate_title",
                "Duplicate Page Titles Across Multiple URLs",
                "Multiple pages share the exact same `<title>`, reducing search differentiation.",
                "Medium", "High", p.final_url,
                f"Title '{title}' shared by {title_counts[title]} pages", f"<title> on {p.final_url}",
                "Ensure every indexable URL has a unique `<title>` reflecting its specific content.",
            )
        if not p.metadata.meta_description:
            collector.add(
                "SEO Audit", "missing_meta_description",
                "Missing Meta Description",
                "Page lacks a `<meta name='description'>` tag for search snippet control.",
                "Medium", "High", p.final_url,
                "meta[name=description] absent or empty", f"<head> on {p.final_url}",
                "Add a unique 120–155 character meta description summarizing each page.",
            )
        if not p.canonical_url:
            collector.add(
                "SEO Audit", "missing_canonical",
                "Missing Canonical Link Tag (Context-Dependent)",
                "Page does not declare `<link rel='canonical'>`; this is only a defect if duplicate URLs, query parameters, or syndicated copies exist.",
                "Low", "Medium", p.final_url,
                "No canonical link", f"<head> on {p.final_url}",
                "Consider adding a self-referencing `<link rel='canonical'>` if URL variants or query parameters are indexable.",
                evidence_type="Heuristic",
            )
        if sig.h1_count == 0:
            collector.add(
                "SEO Audit", "missing_h1",
                "Missing H1 Heading",
                "Page has no visible `<h1>` heading.",
                "Medium", "High", p.final_url,
                "0 H1 headings", f"DOM headings on {p.final_url}",
                "Include one clear `<h1>` heading describing the primary topic of each page.",
            )
        elif sig.h1_count > 1:
            collector.add(
                "SEO Audit", "multiple_h1",
                "Multiple H1 Headings on Page",
                "Page contains multiple visible `<h1>` elements.",
                "Low", "High", p.final_url,
                f"{sig.h1_count} H1 headings", f"DOM headings on {p.final_url}",
                "Use a single primary `<h1>` per page and use `<h2>`–`<h3>` for subsections.",
            )
        if not p.metadata.og_title and not p.metadata.og_description:
            collector.add(
                "SEO Audit", "missing_open_graph",
                "Missing Open Graph Social Metadata",
                "Pages lack `og:title` and `og:description` tags for social sharing previews.",
                "Low", "High", p.final_url,
                "No og:title / og:description", f"<head> on {p.final_url}",
                "Add Open Graph (`og:title`, `og:description`, `og:image`, `og:url`) tags.",
            )
        if not sig.schema_types:
            collector.add(
                "SEO Audit", "missing_structured_data",
                "No JSON-LD Structured Data Detected",
                "Pages do not include `application/ld+json` structured data for rich results.",
                "Info", "High", p.final_url,
                "0 JSON-LD blocks", f"<script type='application/ld+json'> on {p.final_url}",
                "Add relevant Schema.org JSON-LD markup (Organization, WebSite, Product, Article, etc.).",
            )
    sm = session.sitemap_stats
    observations["SEO Audit"].append(
        f"robots.txt found={session.robots_txt_found}; sitemaps processed={sm.sitemap_documents_processed} "
        f"(discovered={sm.sitemap_urls_discovered}, extracted={sm.urls_extracted}, accepted={sm.urls_accepted}, "
        f"rejected={sm.urls_rejected}, duplicates={sm.duplicate_urls}, failed={sm.failed_sitemaps}); "
        f"Schema types detected={inventory['schema_types'] or ['None']}."
    )

    # 3. Content Audit
    word_counts = [p.audit_signals.word_count for p in ok_pages]
    for p in ok_pages:
        wc = p.audit_signals.word_count
        if wc < 100:
            collector.add(
                "Content Audit", "thin_content",
                "Thin Visible Text Content (< 100 words)",
                "Page contains very little visible editorial text, which may limit user clarity and search value.",
                "Low", "High", p.final_url,
                f"{wc} words", f"Main visible text on {p.final_url}",
                "Expand key pages with clear value propositions, supporting details, and structured copy.",
            )
    avg_wc = round(sum(word_counts) / len(word_counts), 1) if word_counts else 0
    observations["Content Audit"].append(
        f"Average visible word count across {len(ok_pages)} pages: {avg_wc} words."
    )

    # 4. User Experience Audit
    for p in ok_pages:
        sig = p.audit_signals
        if not sig.has_nav_landmark and len(p.visible_content.nav_text) == 0:
            collector.add(
                "User Experience Audit", "missing_nav",
                "No Semantic Navigation Landmark Detected",
                "Page lacks a `<nav>` or `[role='navigation']` landmark for primary site navigation.",
                "Low", "Medium", p.final_url,
                "No <nav> element", f"DOM landmarks on {p.final_url}",
                "Wrap primary navigation menus in semantic `<nav>` elements with clear links.",
            )
    observations["User Experience Audit"].append(
        f"Observed {inventory['total_forms']} total forms across {len(ok_pages)} pages."
    )

    # 5. Accessibility Audit
    for p in ok_pages:
        sig = p.audit_signals
        if not p.language:
            collector.add(
                "Accessibility Audit", "missing_html_lang",
                "Missing HTML Language Attribute",
                "The `<html>` element lacks a `lang` attribute, impacting screen reader pronunciation.",
                "Medium", "High", p.final_url,
                "html[lang] missing", f"<html> on {p.final_url}",
                "Set `<html lang='en'>` (or the appropriate BCP-47 language code) on all pages.",
            )
        if sig.images_missing_alt > 0:
            collector.add(
                "Accessibility Audit", "images_missing_alt",
                "Images Missing Alternative Text (alt)",
                "One or more `<img>` elements have empty or missing `alt` attributes.",
                "Medium", "High", p.final_url,
                f"{sig.images_missing_alt}/{sig.images_total} images missing alt", f"<img> tags on {p.final_url}",
                "Provide descriptive `alt` text for informative images and `alt=''` only for purely decorative images.",
            )
        if sig.inputs_missing_label > 0:
            collector.add(
                "Accessibility Audit", "inputs_missing_label",
                "Form Controls Missing Accessible Labels",
                "Form inputs/selects lack associated `<label>` or `aria-label` attributes.",
                "High", "High", p.final_url,
                f"{sig.inputs_missing_label} unlabeled inputs", f"Form elements on {p.final_url}",
                "Associate every form control with a visible `<label for='...'>` or `aria-label`.",
            )
        if sig.buttons_without_name > 0:
            collector.add(
                "Accessibility Audit", "buttons_without_name",
                "Buttons Missing Accessible Names",
                "Interactive button elements have no discernible text or `aria-label`.",
                "High", "High", p.final_url,
                f"{sig.buttons_without_name} unnamed buttons", f"Buttons on {p.final_url}",
                "Ensure every `<button>` has visible text or a descriptive `aria-label`.",
            )
        if not sig.has_main_landmark:
            collector.add(
                "Accessibility Audit", "missing_main_landmark",
                "Missing Main Landmark (<main>)",
                "Page lacks a `<main>` or `[role='main']` landmark for keyboard skip navigation.",
                "Low", "High", p.final_url,
                "No <main> landmark", f"DOM landmarks on {p.final_url}",
                "Wrap the primary page content in a single `<main>` landmark.",
            )
        if sig.has_heading_skip:
            collector.add(
                "Accessibility Audit", "heading_hierarchy_skip",
                "Skipped Heading Levels (H1 → H3)",
                "Headings skip hierarchy levels, which can confuse screen-reader outline navigation.",
                "Low", "High", p.final_url,
                "Heading level skip detected", f"Headings on {p.final_url}",
                "Maintain sequential heading levels (`h1` → `h2` → `h3`) without skipping levels.",
            )
        # Integrate real axe-core violations (cap best-practice-only rules at Medium)
        impact_map = {"critical": "Critical", "serious": "High", "moderate": "Medium", "minor": "Low"}
        if sig.axe.executed:
            for v in sig.axe.violations:
                has_wcag = any("wcag" in t.lower() for t in v.wcag_tags)
                sev = impact_map.get(v.impact.lower(), "Medium")
                if not has_wcag and sev in ("Critical", "High"):
                    sev = "Medium"
                tags_str = ", ".join(v.wcag_tags[:4]) or "WCAG"
                sel_str = ", ".join(v.sample_selectors[:2]) or "DOM"
                collector.add(
                    "Accessibility Audit", f"axe_{v.rule_id}",
                    f"axe-core: {v.help_text or v.rule_id}",
                    f"{v.description} (Tags: {tags_str}).",
                    sev, "High", p.final_url,
                    f"{v.node_count} node(s) at {sel_str}",
                    f"axe-core rule `{v.rule_id}` ({v.help_url})" if v.help_url else f"axe-core rule `{v.rule_id}`",
                    f"Resolve `{v.rule_id}` accessibility violation on affected elements ({sel_str}).",
                )

    axe_pages = [p for p in ok_pages if p.audit_signals.axe.executed]
    axe_passes = sum(p.audit_signals.axe.passes_count for p in axe_pages)
    axe_inc = sum(p.audit_signals.axe.incomplete_count for p in axe_pages)
    axe_inapp = sum(p.audit_signals.axe.inapplicable_count for p in axe_pages)
    inc_rules = sorted({r for p in axe_pages for r in p.audit_signals.axe.incomplete_rules})
    observations["Accessibility Audit"].append(
        f"axe-core executed on {len(axe_pages)}/{len(ok_pages)} pages: "
        f"{axe_passes} rule passes, {axe_inc} incomplete checks ({', '.join(inc_rules[:6]) or 'none'}), "
        f"{axe_inapp} inapplicable. Automated axe-core + DOM checks do not guarantee full WCAG 2.1/2.2 compliance."
    )

    # 6. Security Audit
    for p in ok_pages:
        hdrs = p.audit_signals.response_headers
        if not p.final_url.startswith("https://"):
            collector.add(
                "Security Audit", "non_https",
                "Page Served Over Unencrypted HTTP",
                "Target URL is not served over HTTPS.",
                "Critical", "High", p.final_url,
                p.final_url, f"Protocol on {p.final_url}",
                "Enforce HTTPS with valid TLS certificates and 301 redirects from HTTP to HTTPS.",
            )
        if p.audit_signals.mixed_content_urls:
            collector.add(
                "Security Audit", "mixed_content",
                "Mixed Content (HTTP Subresources on HTTPS Page)",
                "HTTPS page references insecure `http://` subresources.",
                "High", "High", p.final_url,
                f"{len(p.audit_signals.mixed_content_urls)} insecure URLs", f"Subresources on {p.final_url}",
                "Update all subresource URLs (`src`/`href`) to HTTPS.",
            )
        if hdrs:
            for h_name, title, sev, rec in [
                ("strict-transport-security", "Missing Strict-Transport-Security (HSTS) Header", "Medium", "Set `Strict-Transport-Security: max-age=31536000; includeSubDomains`."),
                ("content-security-policy", "Missing Content-Security-Policy (CSP) Header", "Medium", "Define a Content-Security-Policy header to mitigate XSS and injection attacks."),
                ("x-frame-options", "Missing X-Frame-Options Header", "Low", "Set `X-Frame-Options: DENY` or `SAMEORIGIN` (or CSP `frame-ancestors`)."),
                ("x-content-type-options", "Missing X-Content-Type-Options Header", "Low", "Set `X-Content-Type-Options: nosniff` on all responses."),
                ("referrer-policy", "Missing Referrer-Policy Header", "Low", "Set `Referrer-Policy: strict-origin-when-cross-origin`."),
            ]:
                if h_name not in hdrs:
                    collector.add(
                        "Security Audit", f"missing_{h_name}",
                        title,
                        f"HTTP response did not include `{h_name}`.",
                        sev, "High", p.final_url,
                        f"{h_name} absent", f"HTTP response headers on {p.final_url}",
                        rec,
                    )
        # Cookie security attribute checks (never recording cookie values)
        for ck in p.audit_signals.cookies:
            if p.final_url.startswith("https://") and not ck.secure:
                collector.add(
                    "Security Audit", "cookie_missing_secure",
                    "Cookie Missing Secure Flag on HTTPS Page",
                    "One or more cookies were set without the `Secure` attribute on an HTTPS page.",
                    "Medium", "High", p.final_url,
                    f"cookie '{ck.name}' (domain={ck.domain}, Secure=False)",
                    f"Browser cookie metadata on {p.final_url}",
                    "Set the `Secure` attribute on all cookies served over HTTPS.",
                )
            if not ck.http_only and not _is_csrf_cookie(ck.name):
                collector.add(
                    "Security Audit", "cookie_missing_httponly",
                    "Cookie Accessible to Client-Side JavaScript (Missing HttpOnly)",
                    "One or more non-CSRF cookies lack the `HttpOnly` flag, exposing them to `document.cookie`.",
                    "Low", "Medium", p.final_url,
                    f"cookie '{ck.name}' (HttpOnly=False)",
                    f"Browser cookie metadata on {p.final_url}",
                    "Set `HttpOnly` on session/authentication cookies that do not require JavaScript access.",
                )
            if not ck.same_site or (ck.same_site == "None" and not ck.secure):
                collector.add(
                    "Security Audit", "cookie_weak_samesite",
                    "Cookie Missing or Unsafe SameSite Attribute",
                    "Cookie lacks a `SameSite` attribute or sets `SameSite=None` without `Secure`.",
                    "Low", "High", p.final_url,
                    f"cookie '{ck.name}' (SameSite={ck.same_site or 'unset'})",
                    f"Browser cookie metadata on {p.final_url}",
                    "Set `SameSite=Lax` or `SameSite=Strict` (or `SameSite=None; Secure` for intentional cross-site cookies).",
                )

    all_cookies = [ck for p in ok_pages for ck in p.audit_signals.cookies]
    first_party_ck = len({(ck.name, ck.domain) for ck in all_cookies if not ck.is_third_party})
    third_party_ck = len({(ck.name, ck.domain) for ck in all_cookies if ck.is_third_party})
    observations["Security Audit"].append(
        f"Server headers observed: {inventory['servers'] or ['Not exposed / unavailable']}; "
        f"CDN indicators: {inventory['cdns'] or ['None detected']}; "
        f"Cookies observed: {first_party_ck} first-party, {third_party_ck} third-party (values redacted)."
    )

    # 7. Privacy and Compliance Audit
    has_any_privacy = any(p.audit_signals.privacy_link for p in ok_pages)
    has_any_terms = any(p.audit_signals.terms_link for p in ok_pages)
    cookies_found = sorted({c for p in ok_pages for c in p.audit_signals.cookie_names})
    non_csrf_cookies = [c for c in cookies_found if not _is_csrf_cookie(c)]
    csrf_only_cookies = [c for c in cookies_found if _is_csrf_cookie(c)]
    if not has_any_privacy and ok_pages:
        collector.add(
            "Privacy and Compliance Audit", "missing_privacy_policy",
            "No Observable Privacy Policy Link",
            "No link to a Privacy Policy was detected in the crawled pages.",
            "Medium", "Medium", session.original_url,
            "No privacy link found", "Anchor inspection across crawled pages",
            "Publish an accessible Privacy Policy link in the site footer and data-collection forms.",
            evidence_type="Heuristic",
        )
    if non_csrf_cookies and not inventory["consent"]:
        collector.add(
            "Privacy and Compliance Audit", "cookies_without_consent_ui",
            "Non-CSRF Cookies Set Without Observable Consent Mechanism",
            "Non-CSRF browser cookies were observed during initial load without an observable cookie consent banner/CMP.",
            "Medium", "Medium", session.original_url,
            f"Cookies: {', '.join(non_csrf_cookies[:5])}", "Browser context cookies on initial load",
            "Verify cookie classification and implement a Consent Management Platform (CMP) before non-essential cookies are set.",
            evidence_type="Heuristic",
        )
    observations["Privacy and Compliance Audit"].append(
        f"Privacy link detected={has_any_privacy}; Terms link detected={has_any_terms}; "
        f"Non-CSRF cookies={non_csrf_cookies or ['None']}; Strictly-necessary CSRF cookies={csrf_only_cookies or ['None']}; "
        f"Consent UI={inventory['consent'] or ['None detected']}."
    )

    # 8. Analytics and Tracking Audit
    confirmed_analytics = [
        svc for svc in inventory.get("confirmed_network_integrations", [])
        if any(k in svc for k in ("Analytics", "Tag Manager", "Pixel", "Clarity", "Hotjar", "Insight"))
    ]
    if not inventory["analytics"] and not confirmed_analytics and ok_pages:
        collector.add(
            "Analytics and Tracking Audit", "no_analytics_detected",
            "No Observable Web Analytics Platform Detected",
            "No common client-side analytics scripts or network beacons were observed.",
            "Info", "Medium", session.original_url,
            "0 analytics scripts/beacons detected", "Rendered <script> & live network inspection",
            "If measurement is required, verify whether analytics are server-side or configure privacy-compliant analytics.",
        )
    observations["Analytics and Tracking Audit"].append(
        f"Confirmed via live network requests: {confirmed_analytics or ['None']}; "
        f"DOM script heuristics: {inventory['analytics'] or ['None']}."
    )

    # 9. Third-Party Integration Audit
    observations["Third-Party Integration Audit"].append(
        f"Confirmed via live network requests: {inventory.get('confirmed_network_integrations') or ['None']}; "
        f"DOM heuristics: {inventory['integrations'] or ['None']}; "
        f"Unique external hosts ({len(inventory['third_party_hosts'])}): {', '.join(inventory['third_party_hosts'][:10]) or 'None'}."
    )

    # 10. Conversion Audit
    all_ctas = sorted({c for p in ok_pages for c in p.audit_signals.cta_texts})
    if not all_ctas and inventory["total_forms"] == 0 and ok_pages:
        collector.add(
            "Conversion Audit", "no_clear_cta_or_form",
            "No Clear Calls-to-Action or Lead Forms Detected",
            "Crawled pages did not expose obvious CTA buttons or enquiry forms.",
            "Low", "Medium", session.original_url,
            "0 CTAs / 0 forms", "DOM button, link, and form inspection",
            "Add clear primary calls-to-action and accessible enquiry/contact entry points on key pages.",
        )
    observations["Conversion Audit"].append(
        f"Observed CTA labels: {all_ctas[:10] or ['None']}; Total forms: {inventory['total_forms']}."
    )

    # 11. Brand and Visual Audit
    missing_favicon_pages = [p.final_url for p in ok_pages if not p.audit_signals.has_favicon]
    for u in missing_favicon_pages:
        collector.add(
            "Brand and Visual Audit", "missing_favicon",
            "Missing Favicon Link",
            "Page does not declare a favicon (`<link rel='icon'>`).",
            "Low", "High", u,
            "No favicon link", f"<head> on {u}",
            "Add a standard SVG/PNG `<link rel='icon'>` across all pages for brand recognition in browser tabs.",
        )
    fonts = sorted({f for p in ok_pages for f in p.audit_signals.font_families})
    socials = sorted({s for p in ok_pages for s in p.audit_signals.social_links})
    observations["Brand and Visual Audit"].append(
        f"Computed body fonts: {fonts[:3] or ['Default']}; Social profile links: {socials[:6] or ['None detected']}."
    )

    # 12. Performance Audit
    ttfbs = [p.audit_signals.ttfb_ms for p in ok_pages if p.audit_signals.ttfb_ms is not None]
    loads = [p.audit_signals.load_time_ms for p in ok_pages if p.audit_signals.load_time_ms is not None]
    lcps = [p.audit_signals.vitals.lcp_ms for p in ok_pages if p.audit_signals.vitals.lcp_status == "measured" and p.audit_signals.vitals.lcp_ms is not None]
    clss = [p.audit_signals.vitals.cls_score for p in ok_pages if p.audit_signals.vitals.cls_status == "measured" and p.audit_signals.vitals.cls_score is not None]
    inps = [p.audit_signals.vitals.inp_ms for p in ok_pages if p.audit_signals.vitals.inp_status == "measured" and p.audit_signals.vitals.inp_ms is not None]

    for p in ok_pages:
        sig = p.audit_signals
        if sig.ttfb_ms is not None and sig.ttfb_ms > 800:
            collector.add(
                "Performance Audit", "slow_ttfb",
                "Slow Time to First Byte (TTFB > 800ms)",
                "Server response time exceeded 800ms, delaying initial rendering.",
                "Medium", "High", p.final_url,
                f"{sig.ttfb_ms} ms", f"Navigation Timing API on {p.final_url}",
                "Optimize server processing, database queries, and edge/CDN caching.",
            )
        if sig.load_time_ms is not None and sig.load_time_ms > 4000:
            collector.add(
                "Performance Audit", "slow_load_time",
                "Slow Page Load Time (> 4000ms)",
                "Full page load event exceeded 4 seconds.",
                "Medium", "High", p.final_url,
                f"{sig.load_time_ms} ms", f"Navigation Timing API on {p.final_url}",
                "Compress assets, defer non-critical JavaScript, and optimize images.",
            )
        if sig.vitals.lcp_status == "measured" and sig.vitals.lcp_ms is not None and sig.vitals.lcp_ms > 2500:
            collector.add(
                "Performance Audit", "poor_lcp",
                "Slow Largest Contentful Paint (LCP > 2500ms)",
                "Measured laboratory LCP exceeded the 2,500ms Good threshold.",
                "Medium", "High", p.final_url,
                f"{sig.vitals.lcp_ms} ms (lab)", f"PerformanceObserver LCP on {p.final_url}",
                "Preload the hero/LCP image, inline critical CSS, and reduce server TTFB.",
            )
        if sig.vitals.cls_status == "measured" and sig.vitals.cls_score is not None and sig.vitals.cls_score > 0.1:
            collector.add(
                "Performance Audit", "high_cls",
                "Elevated Cumulative Layout Shift (CLS > 0.1)",
                "Measured laboratory CLS exceeded the 0.1 Good threshold.",
                "Medium", "High", p.final_url,
                f"{sig.vitals.cls_score} (lab)", f"PerformanceObserver CLS on {p.final_url}",
                "Set explicit width/height dimensions on images/embeds and reserve space for dynamic content.",
            )
        ce = sig.response_headers.get("content-encoding", "")
        if sig.response_headers and not any(alg in ce.lower() for alg in ("gzip", "br", "deflate", "zstd")):
            collector.add(
                "Performance Audit", "missing_compression",
                "HTTP Response Compression Not Observed",
                "HTML response did not advertise `gzip`, `br`, or `zstd` `Content-Encoding`.",
                "Low", "Medium", p.final_url,
                f"content-encoding={ce or 'absent'}", f"Response headers on {p.final_url}",
                "Enable Brotli (`br`) or `gzip` compression at the web server or CDN.",
            )

        # Resource-level caching & compression from live network responses
        static_uncached = [
            e for e in sig.network.events
            if not e.failed and e.resource_type in ("image", "script", "stylesheet", "font")
            and not e.cache_control and not e.expires and e.status == 200
        ]
        if static_uncached:
            collector.add(
                "Performance Audit", "missing_static_asset_cache",
                "Static Subresources Missing Cache-Control / Expires",
                "Static assets (images, scripts, stylesheets, or fonts) were served without `Cache-Control` or `Expires` headers.",
                "Medium", "High", p.final_url,
                f"{len(static_uncached)} uncached static asset(s) (e.g. {static_uncached[0].url})",
                f"Live network response headers on {p.final_url}",
                "Configure long-lived `Cache-Control` (with `immutable` for versioned assets) on static resources.",
            )
        uncompressed_text = [
            e for e in sig.network.events
            if not e.failed and e.resource_type in ("script", "stylesheet")
            and e.status == 200 and not e.is_third_party
            and not any(alg in (e.content_encoding or "").lower() for alg in ("gzip", "br", "deflate", "zstd"))
        ]
        if uncompressed_text:
            collector.add(
                "Performance Audit", "uncompressed_static_assets",
                "First-Party JS/CSS Assets Missing Compression",
                "First-party JavaScript or CSS resources were served without `Content-Encoding` (`gzip`/`br`).",
                "Low", "High", p.final_url,
                f"{len(uncompressed_text)} uncompressed asset(s) (e.g. {uncompressed_text[0].url})",
                f"Live network response headers on {p.final_url}",
                "Enable Brotli (`br`) or `gzip` compression for all JS and CSS responses.",
            )
        if len(sig.network.third_party_hosts) > 10:
            collector.add(
                "Performance Audit", "excessive_third_party_hosts",
                "High Number of Third-Party Network Hosts",
                "Page triggers network requests to more than 10 distinct third-party hostnames.",
                "Medium", "High", p.final_url,
                f"{len(sig.network.third_party_hosts)} third-party hosts",
                f"Live network requests on {p.final_url}",
                "Audit and consolidate third-party scripts to reduce DNS/TLS overhead and main-thread blocking.",
            )
    avg_ttfb = f"{round(sum(ttfbs) / len(ttfbs))} ms" if ttfbs else "Unavailable"
    avg_load = f"{round(sum(loads) / len(loads))} ms" if loads else "Unavailable"
    lcp_summary = f"{round(sum(lcps) / len(lcps))} ms avg ({len(lcps)} pages, lab)" if lcps else "Unavailable / Unsupported"
    cls_summary = f"{round(sum(clss) / len(clss), 4)} avg ({len(clss)} pages, lab)" if clss else "Unavailable / Unsupported"
    inp_summary = f"{round(sum(inps) / len(inps))} ms avg ({len(inps)} pages, lab)" if inps else "Unavailable (no qualifying user interaction during crawl)"

    # Resource-level summary across all pages
    res_counts: dict[str, int] = defaultdict(int)
    res_cached: dict[str, int] = defaultdict(int)
    for p in ok_pages:
        for e in p.audit_signals.network.events:
            res_counts[e.resource_type] += 1
            if e.cache_control or e.expires:
                res_cached[e.resource_type] += 1
    res_summary = ", ".join(
        f"{rtype}: {cnt} ({res_cached[rtype]} cached)"
        for rtype, cnt in sorted(res_counts.items())
    ) or "None captured"

    observations["Performance Audit"].append(
        f"Measured Navigation Timing averages across {len(ok_pages)} pages — TTFB: {avg_ttfb}, Load Time: {avg_load}."
    )
    observations["Performance Audit"].append(
        f"Laboratory Core Web Vitals (single-crawl, non-CrUX) — LCP: {lcp_summary}; CLS: {cls_summary}; INP: {inp_summary}."
    )
    observations["Performance Audit"].append(
        f"Resource-level network breakdown: {res_summary}."
    )

    findings = collector.build_sorted()
    return coverage, inventory, findings, dict(observations)
