"""Security and SSRF validation for browser operations."""
import ipaddress
import logging
import re
import socket
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Cloud metadata and internal hostnames
BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata.google.internal",
    "instance-data",
    "metadata.internal",
    "169.254.169.254",
    "metadata",
}

# Regex to detect raw IPv4/IPv6 in host
IPV4_REGEX = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")


def is_ip_forbidden(ip_str: str) -> tuple[bool, str]:
    """Check if an IP address is internal, private, loopback, or cloud metadata."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True, f"Invalid IP address format: {ip_str}"

    if ip.is_loopback:
        return True, f"Loopback address rejected: {ip_str}"
    if ip.is_private:
        return True, f"Private network address rejected: {ip_str}"
    if ip.is_link_local:
        return True, f"Link-local address rejected: {ip_str}"
    if ip.is_multicast:
        return True, f"Multicast address rejected: {ip_str}"
    if ip.is_reserved:
        return True, f"Reserved address rejected: {ip_str}"
    if ip.is_unspecified:
        return True, f"Unspecified address rejected: {ip_str}"

    # Specific cloud metadata checks
    if ip_str == "169.254.169.254" or ip_str == "100.100.100.200":
        return True, f"Cloud metadata endpoint rejected: {ip_str}"

    return False, ""


def validate_url_security(raw_url: str) -> tuple[bool, str, str]:
    """
    Validate a user-supplied URL for scheme, format, and SSRF restrictions.
    Returns: (is_valid: bool, error_message: str, normalized_url: str)
    """
    if not raw_url or not isinstance(raw_url, str):
        return False, "URL must be a non-empty string", ""

    url_str = raw_url.strip()

    # If an explicit scheme delimiter is present, check scheme directly
    if "://" in url_str:
        scheme = url_str.split("://", 1)[0].lower()
        if scheme not in ("http", "https"):
            return False, f"Unsupported protocol '{scheme}'. Only HTTP and HTTPS are allowed.", ""
    elif not (url_str.startswith("http://") or url_str.startswith("https://")):
        url_str = f"https://{url_str}"

    try:
        parsed = urlparse(url_str)
    except Exception as e:
        return False, f"Failed to parse URL: {e}", ""

    # 1. Scheme validation: HTTP and HTTPS only
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"Unsupported protocol '{parsed.scheme}'. Only HTTP and HTTPS are allowed.", ""

    # 2. Hostname validation
    hostname = parsed.hostname
    if not hostname:
        return False, "URL must contain a valid host name", ""

    hostname_lower = hostname.lower()

    # Disallow userinfo (http://user:pass@host)
    if parsed.username or parsed.password:
        return False, "URLs with embedded credentials (username/password) are not allowed", ""

    # Blocked known metadata/internal hostnames
    if hostname_lower in BLOCKED_HOSTNAMES or hostname_lower.endswith(".local") or hostname_lower.endswith(".internal"):
        return False, f"Host '{hostname}' points to an internal or metadata domain and is blocked", ""

    # 3. Direct IP check
    if IPV4_REGEX.match(hostname_lower) or ":" in hostname_lower:
        forbidden, reason = is_ip_forbidden(hostname_lower)
        if forbidden:
            return False, f"Direct access to internal IP address blocked: {reason}", ""

    # 4. DNS Resolution & Resolution-time SSRF Check
    try:
        # Resolve hostname to all addresses
        addr_info = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        if not addr_info:
            return False, f"DNS resolution failed for host '{hostname}': No addresses returned", ""

        for family, _, _, _, sockaddr in addr_info:
            ip_str = sockaddr[0]
            forbidden, reason = is_ip_forbidden(ip_str)
            if forbidden:
                logger.warning(f"SSRF attempt blocked: host '{hostname}' resolved to {ip_str} ({reason})")
                return False, f"Access blocked: host '{hostname}' resolved to non-public address ({reason})", ""

    except socket.gaierror as e:
        return False, f"DNS resolution failed for '{hostname}': {e}", ""
    except Exception as e:
        return False, f"Failed to verify host network security: {e}", ""

    return True, "", url_str
