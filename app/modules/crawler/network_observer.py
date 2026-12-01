"""Live Playwright network observability, redaction, and third-party integration detection."""
from collections import defaultdict
import logging
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from playwright.async_api import Page, Request, Response

from app.modules.crawler.models import NetworkEventRecord, NetworkSummary

logger = logging.getLogger(__name__)

MAX_EVENTS_PER_PAGE = 200

SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "refresh_token", "id_token", "auth", "authorization",
    "key", "api_key", "apikey", "secret", "client_secret", "password", "passwd",
    "pwd", "session", "sessionid", "sid", "jwt", "code", "email", "phone", "ssn",
}

# Strict (service_name, category, host_suffixes, path_substrings) signatures
INTEGRATION_SIGNATURES: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("Google Analytics / GA4", ("google-analytics.com", "analytics.google.com"), ("/g/collect", "/analytics.js", "/gtag/js")),
    ("Google Tag Manager", ("googletagmanager.com",), ("/gtm.js", "/gtag/js")),
    ("Meta Pixel", ("connect.facebook.net", "facebook.com"), ("/fbevents.js", "/tr")),
    ("Microsoft Clarity", ("clarity.ms",), ("/tag/", "clarity.js")),
    ("Hotjar", ("static.hotjar.com", "script.hotjar.com", "vars.hotjar.com"), ()),
    ("LinkedIn Insight", ("snap.licdn.com",), ("insight.min.js",)),
    ("TikTok Pixel", ("analytics.tiktok.com",), ()),
    ("Stripe", ("js.stripe.com", "checkout.stripe.com", "api.stripe.com"), ()),
    ("PayPal", ("paypal.com", "paypalobjects.com"), ("/sdk/js",)),
    ("HubSpot", ("js.hs-scripts.com", "js.hsforms.net", "js.hs-analytics.net", "track.hubspot.com"), ()),
    ("Salesforce / Pardot", ("pardot.com", "force.com", "salesforce.com"), ()),
    ("Intercom", ("widget.intercom.io", "js.intercomcdn.com", "api-iam.intercom.io"), ()),
    ("Zendesk", ("static.zdassets.com", "ekr.zdassets.com"), ()),
    ("Crisp Chat", ("client.crisp.chat",), ()),
    ("Tawk.to", ("embed.tawk.to",), ()),
    ("Google Fonts", ("fonts.googleapis.com", "fonts.gstatic.com"), ()),
    ("Cloudflare CDN", ("cdnjs.cloudflare.com",), ()),
    ("jsDelivr CDN", ("cdn.jsdelivr.net",), ()),
    ("unpkg CDN", ("unpkg.com",), ()),
    ("Google Maps", ("maps.googleapis.com",), ()),
    ("YouTube Embed", ("youtube.com", "youtube-nocookie.com"), ("/embed/", "/iframe_api")),
    ("Vimeo Embed", ("player.vimeo.com",), ()),
]


def redact_url(raw_url: str) -> str:
    """Mask sensitive query parameter values before storing or reporting a URL."""
    if not raw_url or raw_url.startswith(("data:", "blob:")):
        return raw_url[:80]
    try:
        parsed = urlparse(raw_url)
        if not parsed.query:
            return raw_url
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        redacted_pairs = [
            (k, "[REDACTED]" if k.lower() in SENSITIVE_QUERY_KEYS else v)
            for k, v in pairs
        ]
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", urlencode(redacted_pairs, doseq=True), ""))
    except Exception:
        return raw_url


def detect_integration_for_url(host: str, path: str) -> Optional[str]:
    """Strictly match host (and optional path) against known third-party integrations."""
    h = host.lower()
    p = path.lower()
    for name, host_suffixes, path_hints in INTEGRATION_SIGNATURES:
        if any(h == suf or h.endswith("." + suf) for suf in host_suffixes):
            if not path_hints or any(hint in p for hint in path_hints):
                return name
    return None


def _is_third_party(req_host: str, page_host: str) -> bool:
    if not req_host or not page_host:
        return False
    rh = req_host.lower()
    ph = page_host.lower()
    if rh == ph or rh.endswith("." + ph) or ph.endswith("." + rh):
        return False
    return True


class PageNetworkCollector:
    """Attaches once to a Playwright Page and collects sanitized per-page network events."""

    def __init__(self, page: Page):
        self._page = page
        self._page_host = ""
        self._records_by_url: dict[str, NetworkEventRecord] = {}
        self._order: list[str] = []
        self._total_requests = 0
        self._attached = False

        self._on_request_cb = self._on_request
        self._on_response_cb = self._on_response
        self._on_failed_cb = self._on_request_failed

    def attach(self) -> None:
        if self._attached:
            return
        self._page.on("request", self._on_request_cb)
        self._page.on("response", self._on_response_cb)
        self._page.on("requestfailed", self._on_failed_cb)
        self._attached = True

    def detach(self) -> None:
        if not self._attached:
            return
        try:
            self._page.remove_listener("request", self._on_request_cb)
            self._page.remove_listener("response", self._on_response_cb)
            self._page.remove_listener("requestfailed", self._on_failed_cb)
        except Exception:
            pass
        self._attached = False

    def reset_for_page(self, page_host: str) -> None:
        self._page_host = page_host.lower()
        self._records_by_url.clear()
        self._order.clear()
        self._total_requests = 0

    def _on_request(self, request: Request) -> None:
        url = request.url
        if url.startswith(("data:", "blob:")):
            return
        self._total_requests += 1
        if len(self._order) >= MAX_EVENTS_PER_PAGE:
            return
        redacted = redact_url(url)
        parsed = urlparse(redacted)
        host = (parsed.hostname or "").lower()
        key = f"{request.method}:{redacted}"
        if key not in self._records_by_url:
            rec_from = redact_url(request.redirected_from.url) if request.redirected_from else None
            self._records_by_url[key] = NetworkEventRecord(
                url=redacted,
                host=host,
                method=request.method,
                resource_type=request.resource_type,
                is_third_party=_is_third_party(host, self._page_host),
                redirected_from_url=rec_from,
            )
            self._order.append(key)

    def _on_response(self, response: Response) -> None:
        req = response.request
        url = req.url
        if url.startswith(("data:", "blob:")):
            return
        redacted = redact_url(url)
        key = f"{req.method}:{redacted}"
        rec = self._records_by_url.get(key)
        if not rec:
            return
        hdrs = {k.lower(): v for k, v in response.headers.items()}
        rec.status = response.status
        rec.content_type = hdrs.get("content-type")
        rec.cache_control = hdrs.get("cache-control")
        rec.expires = hdrs.get("expires")
        rec.etag = hdrs.get("etag")
        rec.last_modified = hdrs.get("last-modified")
        rec.content_encoding = hdrs.get("content-encoding")
        rec.vary = hdrs.get("vary")
        if response.status >= 400:
            rec.failed = True
            rec.failure_reason = f"HTTP {response.status}"

    def _on_request_failed(self, request: Request) -> None:
        url = request.url
        if url.startswith(("data:", "blob:")):
            return
        redacted = redact_url(url)
        key = f"{request.method}:{redacted}"
        rec = self._records_by_url.get(key)
        if not rec:
            parsed = urlparse(redacted)
            host = (parsed.hostname or "").lower()
            rec = NetworkEventRecord(
                url=redacted,
                host=host,
                method=request.method,
                resource_type=request.resource_type,
                is_third_party=_is_third_party(host, self._page_host),
            )
            if len(self._order) < MAX_EVENTS_PER_PAGE:
                self._records_by_url[key] = rec
                self._order.append(key)
        rec.failed = True
        rec.failure_reason = request.failure or "Request failed"

    def build_summary(self) -> NetworkSummary:
        events = [self._records_by_url[k] for k in self._order if k in self._records_by_url]
        first_hosts = sorted({e.host for e in events if e.host and not e.is_third_party})
        third_hosts = sorted({e.host for e in events if e.host and e.is_third_party})
        failed_count = sum(1 for e in events if e.failed)
        third_count = sum(1 for e in events if e.is_third_party)

        integrations: dict[str, list[str]] = defaultdict(list)
        for e in events:
            if not e.is_third_party:
                continue
            parsed = urlparse(e.url)
            svc = detect_integration_for_url(e.host, parsed.path)
            if svc and e.url not in integrations[svc] and len(integrations[svc]) < 5:
                integrations[svc].append(e.url)

        return NetworkSummary(
            total_requests=self._total_requests,
            failed_requests=failed_count,
            third_party_requests=third_count,
            first_party_hosts=first_hosts,
            third_party_hosts=third_hosts,
            events=events,
            detected_integrations=dict(integrations),
        )
