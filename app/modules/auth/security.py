"""Password hashing (PBKDF2-HMAC-SHA256) and HS256 JWT token utilities."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
import secrets
from typing import Any, Optional
import uuid

logger = logging.getLogger(__name__)

_EPHEMERAL_DEV_SECRET: Optional[str] = None
PBKDF2_ITERATIONS = 260_000


class TokenError(ValueError):
    """Raised when a JWT is malformed, invalid, or expired."""


def _get_secret_key() -> str:
    global _EPHEMERAL_DEV_SECRET
    key = os.getenv("AUTH_SECRET_KEY", "").strip()
    if key:
        return key
    if _EPHEMERAL_DEV_SECRET is None:
        _EPHEMERAL_DEV_SECRET = secrets.token_urlsafe(48)
        logger.warning(
            "AUTH_SECRET_KEY is not set; using an ephemeral per-process secret. "
            "Set AUTH_SECRET_KEY in .env for persistent sessions."
        )
    return _EPHEMERAL_DEV_SECRET


def hash_password(password: str) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${base64.urlsafe_b64encode(salt).decode('ascii')}${base64.urlsafe_b64encode(dk).decode('ascii')}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    try:
        alg, iters_str, salt_b64, dk_b64 = stored_hash.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        iterations = int(iters_str)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected_dk = base64.urlsafe_b64decode(dk_b64.encode("ascii"))
        actual_dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def create_jwt_token(
    *,
    subject: str,
    email: str,
    role: str,
    token_type: str = "access",
    expires_delta: Optional[timedelta] = None,
) -> tuple[str, str, int]:
    """Create a signed HS256 JWT token. Returns (token, jti, exp_timestamp)."""
    now = datetime.now(timezone.utc)
    if expires_delta is None:
        minutes = int(os.getenv("AUTH_ACCESS_TOKEN_EXPIRE_MINUTES", "60")) if token_type == "access" else int(
            os.getenv("AUTH_REFRESH_TOKEN_EXPIRE_MINUTES", str(60 * 24 * 7))
        )
        expires_delta = timedelta(minutes=minutes)

    exp = int((now + expires_delta).timestamp())
    iat = int(now.timestamp())
    jti = str(uuid.uuid4())

    header = {"alg": "HS256", "typ": "JWT"}
    payload: dict[str, Any] = {
        "sub": subject,
        "email": email,
        "role": role,
        "type": token_type,
        "jti": jti,
        "iat": iat,
        "exp": exp,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(_get_secret_key().encode("utf-8"), signing_input, hashlib.sha256).digest()
    token = f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"
    return token, jti, exp


def decode_jwt_token(token: str, expected_type: Optional[str] = "access") -> dict[str, Any]:
    """Verify signature, expiration, and token type of an HS256 JWT."""
    if not token or not isinstance(token, str):
        raise TokenError("Missing authentication token.")
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise TokenError("Malformed authentication token.")

    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(_get_secret_key().encode("utf-8"), signing_input, hashlib.sha256).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise TokenError("Invalid token signature encoding.") from exc

    if not hmac.compare_digest(actual_sig, expected_sig):
        raise TokenError("Invalid token signature.")

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise TokenError("Invalid token payload.") from exc

    if header.get("alg") != "HS256":
        raise TokenError("Unsupported token algorithm.")

    exp = payload.get("exp")
    if not isinstance(exp, int) or int(datetime.now(timezone.utc).timestamp()) >= exp:
        raise TokenError("Authentication token has expired.")

    if expected_type and payload.get("type") != expected_type:
        raise TokenError(f"Expected '{expected_type}' token.")

    if not payload.get("sub") or not payload.get("jti"):
        raise TokenError("Token missing required claims.")

    return payload
