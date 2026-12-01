"""URL normalization and origin helpers for the crawler."""
import posixpath
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
}

UNSUPPORTED_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "blob:", "ftp:", "sms:")


def normalize_url(raw_url: str, base_url: Optional[str] = None) -> Optional[str]:
    """
    Resolve relative URLs against base_url, strip fragments and tracking params,
    normalize scheme/host/port/path, and return canonical HTTP/HTTPS URL or None.
    """
    if not raw_url or not isinstance(raw_url, str):
        return None

    candidate = raw_url.strip()
    if not candidate or candidate.startswith("#"):
        return None

    lower_candidate = candidate.lower()
    if lower_candidate.startswith(UNSUPPORTED_SCHEMES):
        return None

    if base_url:
        candidate = urljoin(base_url, candidate)
    elif "://" not in candidate:
        candidate = f"https://{candidate}"

    try:
        parsed = urlparse(candidate)
    except Exception:
        return None

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None

    hostname = parsed.hostname
    if not hostname:
        return None
    hostname = hostname.lower()

    # Reconstruct netloc without default ports
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    netloc = f"{hostname}:{port}" if port else hostname

    # Normalize path
    path = parsed.path or "/"
    # Collapse duplicate slashes and resolve dot segments
    normalized_path = posixpath.normpath(path)
    if path.endswith("/") and not normalized_path.endswith("/"):
        normalized_path += "/"
    if not normalized_path.startswith("/"):
        normalized_path = "/" + normalized_path

    # Filter tracking query parameters and sort remaining for deduplication
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
    ]
    query_pairs.sort()
    query = urlencode(query_pairs, doseq=True)

    # Fragment is always removed
    return urlunparse((scheme, netloc, normalized_path, "", query, ""))


def get_origin(url: str) -> str:
    """Return lowercase scheme://netloc origin for a normalized URL."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{hostname}:{port}" if port else hostname
    return f"{scheme}://{netloc}"


def is_same_origin(url: str, origin: str) -> bool:
    """Return True if url belongs to the exact target origin."""
    return get_origin(url) == origin


def is_https_upgrade(url: str, origin: str) -> bool:
    """
    Return True if url is an HTTP -> HTTPS protocol upgrade for the exact same
    hostname and equivalent default/explicit port as origin.
    """
    u = urlparse(url)
    o = urlparse(origin)
    if o.scheme.lower() != "http" or u.scheme.lower() != "https":
        return False
    if (u.hostname or "").lower() != (o.hostname or "").lower():
        return False
    u_port = u.port or 443
    o_port = o.port or 80
    return (o_port == 80 and u_port == 443) or (u_port == o_port)
