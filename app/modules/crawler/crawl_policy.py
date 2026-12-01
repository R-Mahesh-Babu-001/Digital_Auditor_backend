"""Crawl policy: origin enforcement, robots.txt, trap detection, and SSRF validation."""
import asyncio
from collections import Counter
import logging
import re
from urllib.parse import parse_qs, urlparse
import urllib.request
from urllib.robotparser import RobotFileParser

from app.modules.browser.security import validate_url_security
from app.modules.crawler.url_normalizer import is_same_origin

logger = logging.getLogger(__name__)

# Path or query tokens indicating state-changing or destructive actions
STATE_CHANGING_PATTERNS = re.compile(
    r"(^|/|_|-)(logout|log-out|signout|sign-out|sign_out|delete|remove|destroy|"
    r"purchase|checkout|payment|pay|billing|add-to-cart|cart/add|unsubscribe|"
    r"cancel-subscription|reset-password|forgot-password)(/|$|\?|&|=)",
    re.IGNORECASE,
)

# Non-HTML asset extensions to skip
SKIP_EXTENSIONS = (
    ".pdf", ".zip", ".tar", ".gz", ".xz", ".bz2", ".tgz", ".tbz2", ".rar", ".7z",
    ".exe", ".dmg", ".pkg", ".deb", ".rpm", ".msi", ".msix", ".whl", ".apk", ".iso", ".bin", ".appimage",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".tiff",
    ".mp4", ".mp3", ".wav", ".avi", ".mov", ".webm", ".ogg",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".css", ".js", ".mjs", ".map", ".json", ".xml", ".rss", ".atom",
    ".csv", ".xls", ".xlsx", ".doc", ".docx", ".ppt", ".pptx",
)

# Query parameters often associated with infinite search/calendar/filter traps
TRAP_QUERY_KEYS = {
    "q", "s", "query", "search", "keyword", "keywords",
    "sort", "order", "orderby", "filter", "facet",
    "calendar", "year", "month", "day", "date", "week",
    "replytocom", "share", "print",
}

MAX_URL_LENGTH = 500
MAX_QUERY_PARAMS = 6


class RobotsPolicy:
    """Fetches and evaluates robots.txt rules for a target origin."""

    def __init__(self, origin: str, user_agent: str = "AuditCopilot"):
        self.origin = origin
        self.user_agent = user_agent
        self._parser = RobotFileParser()
        self._loaded = False
        self.sitemaps: list[str] = []

    async def load(self) -> None:
        robots_url = f"{self.origin}/robots.txt"
        self.sitemaps = []
        is_valid, reason, _ = validate_url_security(robots_url)
        if not is_valid:
            logger.warning("Skipping robots.txt fetch due to security check: %s", reason)
            self._loaded = False
            return

        def _fetch() -> str:
            req = urllib.request.Request(
                robots_url,
                headers={"User-Agent": self.user_agent},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status >= 400:
                    return ""
                raw = resp.read(200_000)
                return raw.decode("utf-8", errors="replace")

        try:
            content = await asyncio.to_thread(_fetch)
            if content:
                lines = content.splitlines()
                self._parser.parse(lines)
                for line in lines:
                    stripped = line.strip()
                    if stripped.lower().startswith("sitemap:"):
                        sm_url = stripped.split(":", 1)[1].strip()
                        if sm_url and sm_url not in self.sitemaps:
                            self.sitemaps.append(sm_url)
                self._loaded = True
                logger.info("Loaded robots.txt from %s (sitemaps=%d)", robots_url, len(self.sitemaps))
        except Exception as exc:
            logger.debug("Could not fetch robots.txt from %s: %s", robots_url, exc)
            self._loaded = False

    def is_allowed(self, url: str) -> bool:
        if not self._loaded:
            return True
        try:
            return self._parser.can_fetch(self.user_agent, url)
        except Exception:
            return True


def evaluate_url_policy(
    url: str,
    origin: str,
    robots_policy: RobotsPolicy | None = None,
    respect_robots_txt: bool = True,
) -> tuple[bool, str]:
    """
    Determine whether a normalized URL is eligible to be crawled.
    Returns (allowed: bool, skip_reason: str).
    """
    if len(url) > MAX_URL_LENGTH:
        return False, "URL exceeds maximum length"

    # 1. Origin restriction
    if not is_same_origin(url, origin):
        return False, "External origin excluded"

    parsed = urlparse(url)
    path_lower = (parsed.path or "/").lower()

    # 2. Non-HTML asset extensions
    if any(path_lower.endswith(ext) for ext in SKIP_EXTENSIONS):
        return False, "Non-HTML asset extension skipped"

    # 3. State-changing / destructive URLs
    full_path_and_query = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    if STATE_CHANGING_PATTERNS.search(full_path_and_query):
        return False, "State-changing or transactional URL excluded"

    # 4. Infinite calendar / search / query traps
    query_dict = parse_qs(parsed.query, keep_blank_values=True)
    if len(query_dict) > MAX_QUERY_PARAMS:
        return False, "Excessive query parameters (potential trap)"

    for key in query_dict:
        if key.lower() in TRAP_QUERY_KEYS:
            return False, f"Query parameter '{key}' excluded as search/calendar/filter trap"

    # Repeated path segment trap (e.g. /news/news/news/...)
    segments = [seg for seg in path_lower.split("/") if seg]
    if segments:
        counts = Counter(segments)
        if any(count >= 3 for count in counts.values()):
            return False, "Repeated path segments (potential infinite loop)"

    # 5. Robots.txt policy
    if respect_robots_txt and robots_policy is not None:
        if not robots_policy.is_allowed(url):
            return False, "Disallowed by robots.txt"

    # 6. SSRF / DNS / IP security validation
    is_safe, sec_reason, _ = validate_url_security(url)
    if not is_safe:
        return False, f"Security policy blocked URL: {sec_reason}"

    return True, ""
