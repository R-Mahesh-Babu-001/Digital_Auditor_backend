"""Internal link discovery from rendered Playwright DOM."""
from dataclasses import dataclass
import logging
from playwright.async_api import Page

from app.modules.crawler.url_normalizer import is_same_origin, normalize_url

logger = logging.getLogger(__name__)


@dataclass
class LinkDiscoveryResult:
    internal_links: list[str]
    external_links: list[str]


async def discover_links(page: Page, final_url: str, origin: str) -> LinkDiscoveryResult:
    """
    Extract all anchor hrefs from the rendered DOM, resolve against final_url,
    normalize, deduplicate, and classify as internal or external.
    """
    try:
        raw_hrefs: list[str] = await page.evaluate(
            """() => {
                const anchors = Array.from(document.querySelectorAll('a[href]'));
                return anchors.map(a => a.getAttribute('href') || '').filter(Boolean);
            }"""
        )
    except Exception as exc:
        logger.warning("Link discovery failed on %s: %s", final_url, exc)
        return LinkDiscoveryResult(internal_links=[], external_links=[])

    seen_internal: set[str] = set()
    seen_external: set[str] = set()
    internal_links: list[str] = []
    external_links: list[str] = []

    for raw_href in raw_hrefs:
        normalized = normalize_url(raw_href, base_url=final_url)
        if not normalized:
            continue

        if is_same_origin(normalized, origin):
            if normalized not in seen_internal:
                seen_internal.add(normalized)
                internal_links.append(normalized)
        else:
            if normalized not in seen_external:
                seen_external.add(normalized)
                external_links.append(normalized)

    return LinkDiscoveryResult(
        internal_links=internal_links,
        external_links=external_links,
    )
