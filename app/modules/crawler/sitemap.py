"""XML sitemap & sitemapindex discovery with SSRF, size, and crawl-policy enforcement."""
import asyncio
import gzip
import logging
import urllib.request
import xml.etree.ElementTree as ET
from typing import Optional

from app.modules.browser.security import validate_url_security
from app.modules.crawler.crawl_policy import RobotsPolicy, evaluate_url_policy
from app.modules.crawler.models import SitemapStats
from app.modules.crawler.url_normalizer import is_https_upgrade, is_same_origin, normalize_url

logger = logging.getLogger(__name__)

MAX_SITEMAP_BYTES = 2_000_000
MAX_SITEMAP_DOCS = 10
MAX_SITEMAP_DEPTH = 2
MAX_SITEMAP_URLS = 500


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_sitemap_xml(raw_xml: str) -> tuple[str, list[str]]:
    """
    Parse a sitemap XML string into ('urlset' | 'sitemapindex', list_of_locs).
    Raises ET.ParseError on malformed XML.
    """
    root = ET.fromstring(raw_xml)
    root_tag = _strip_ns(root.tag)
    locs: list[str] = []

    if root_tag == "urlset":
        for child in root:
            if _strip_ns(child.tag) == "url":
                for sub in child:
                    if _strip_ns(sub.tag) == "loc" and sub.text:
                        locs.append(sub.text.strip())
        return "urlset", locs

    if root_tag == "sitemapindex":
        for child in root:
            if _strip_ns(child.tag) == "sitemap":
                for sub in child:
                    if _strip_ns(sub.tag) == "loc" and sub.text:
                        locs.append(sub.text.strip())
        return "sitemapindex", locs

    return "unknown", []


async def _fetch_sitemap_xml(url: str, origin: str, user_agent: str) -> Optional[str]:
    """Safely fetch a sitemap XML document, enforcing SSRF, same-origin, and byte limits."""
    is_valid, reason, _ = validate_url_security(url)
    if not is_valid:
        logger.warning("Blocked unsafe sitemap URL %s: %s", url, reason)
        return None

    if not is_same_origin(url, origin) and not is_https_upgrade(url, origin):
        logger.warning("Rejected external sitemap URL %s (origin=%s)", url, origin)
        return None

    def _download() -> Optional[str]:
        req = urllib.request.Request(url, headers={"User-Agent": user_agent})
        with urllib.request.urlopen(req, timeout=8) as resp:
            final_url = resp.geturl()
            is_safe_fin, _, _ = validate_url_security(final_url)
            if not is_safe_fin:
                return None
            if not is_same_origin(final_url, origin) and not is_https_upgrade(final_url, origin):
                return None
            if resp.status >= 400:
                return None
            raw = resp.read(MAX_SITEMAP_BYTES + 1)
            if len(raw) > MAX_SITEMAP_BYTES:
                logger.warning("Sitemap %s exceeded %d bytes; skipping", url, MAX_SITEMAP_BYTES)
                return None
            if url.lower().endswith(".gz") or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    return None
            return raw.decode("utf-8", errors="replace")

    try:
        return await asyncio.to_thread(_download)
    except Exception as exc:
        logger.debug("Failed fetching sitemap %s: %s", url, exc)
        return None


async def discover_sitemaps(
    origin: str,
    robots_policy: RobotsPolicy,
    respect_robots_txt: bool = True,
    user_agent: str = "AuditCopilotCrawler/1.0",
) -> tuple[SitemapStats, list[str]]:
    """
    Discover and parse sitemaps from robots.txt Sitemap: directives and default /sitemap.xml.
    Returns (SitemapStats, accepted_normalized_urls).
    """
    stats = SitemapStats()
    accepted_urls: list[str] = []
    seen_extracted: set[str] = set()
    seen_sitemaps: set[str] = set()

    candidates: list[str] = []
    for sm in robots_policy.sitemaps:
        norm = normalize_url(sm, base_url=origin)
        if norm and norm not in candidates:
            candidates.append(norm)

    default_sm = f"{origin}/sitemap.xml"
    alt_sitemaps = {f"{origin}/sitemap_index.xml", f"{origin}/sitemap-index.xml"}
    for probe in (default_sm, *sorted(alt_sitemaps)):
        if probe not in candidates:
            candidates.append(probe)

    stats.sitemap_urls_discovered = len(candidates)

    queue: list[tuple[str, int]] = [(u, 0) for u in candidates]

    while queue and stats.sitemap_documents_processed < MAX_SITEMAP_DOCS and len(accepted_urls) < MAX_SITEMAP_URLS:
        sm_url, depth = queue.pop(0)
        if sm_url in seen_sitemaps:
            continue
        seen_sitemaps.add(sm_url)

        # Validate same-origin / SSRF before fetching
        if not is_same_origin(sm_url, origin) and not is_https_upgrade(sm_url, origin):
            stats.failed_sitemaps += 1
            continue

        raw_xml = await _fetch_sitemap_xml(sm_url, origin, user_agent)
        if raw_xml is None:
            # Optional default/alternative probes missing are normal; count declared or child sitemaps as failed
            declared = {normalize_url(s, base_url=origin) for s in robots_policy.sitemaps}
            if (sm_url != default_sm and sm_url not in alt_sitemaps) or sm_url in declared:
                stats.failed_sitemaps += 1
            continue

        try:
            kind, locs = parse_sitemap_xml(raw_xml)
        except ET.ParseError as exc:
            logger.warning("Malformed sitemap XML at %s: %s", sm_url, exc)
            stats.failed_sitemaps += 1
            continue

        stats.sitemap_documents_processed += 1
        stats.sitemap_sources.append(sm_url)

        if kind == "sitemapindex" and depth < MAX_SITEMAP_DEPTH:
            for child_loc in locs:
                norm_child = normalize_url(child_loc, base_url=sm_url)
                if norm_child and norm_child not in seen_sitemaps:
                    stats.sitemap_urls_discovered += 1
                    queue.append((norm_child, depth + 1))
        elif kind == "urlset":
            for loc in locs:
                if len(accepted_urls) >= MAX_SITEMAP_URLS:
                    break
                stats.urls_extracted += 1
                norm_page = normalize_url(loc, base_url=sm_url)
                if not norm_page:
                    stats.urls_rejected += 1
                    continue
                if norm_page in seen_extracted:
                    stats.duplicate_urls += 1
                    continue
                seen_extracted.add(norm_page)

                allowed, _ = evaluate_url_policy(
                    norm_page,
                    origin,
                    robots_policy=robots_policy,
                    respect_robots_txt=respect_robots_txt,
                )
                if allowed:
                    accepted_urls.append(norm_page)
                    stats.urls_accepted += 1
                else:
                    stats.urls_rejected += 1

    return stats, accepted_urls
