"""Cloud IAP identity extraction, JWT verification, and admin authorization helpers."""

import hmac
import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger("eeg_agent.web.auth")

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_ISSUER = "https://cloud.google.com/iap"

_GOOGLE_AUTH_REQUEST: Any = None


def _get_google_auth_request() -> Any:
    global _GOOGLE_AUTH_REQUEST
    if _GOOGLE_AUTH_REQUEST is None:
        from google.auth.transport import requests as google_auth_requests

        _GOOGLE_AUTH_REQUEST = google_auth_requests.Request()
    return _GOOGLE_AUTH_REQUEST


def extract_iap_user_email(header_value: Optional[str]) -> Optional[str]:
    """
    Parse Cloud IAP's `X-Goog-Authenticated-User-Email` header.

    IAP formats the value as `accounts.google.com:user@example.org`. Strips the
    optional `accounts.google.com:` prefix, trims whitespace, lowercases, and
    returns None if malformed or carrying an untrusted issuer prefix.
    """
    if not isinstance(header_value, str):
        return None
    raw = header_value.strip()
    if not raw:
        return None
    if ":" in raw:
        prefix, remainder = raw.split(":", 1)
        if prefix.strip().lower() != "accounts.google.com":
            return None
        raw = remainder.strip()
    if not raw or ":" in raw or any(ch.isspace() for ch in raw):
        return None
    email = raw.lower()
    if email.count("@") != 1:
        return None
    local_part, domain = email.split("@", 1)
    if (
        not local_part
        or not domain
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
    ):
        return None
    return email


def get_iap_expected_audience() -> str:
    """Return configured expected audience for Cloud IAP JWT assertions."""
    return os.environ.get("IAP_EXPECTED_AUDIENCE", "").strip()


def is_iap_jwt_required() -> bool:
    """Return True when signed `X-Goog-IAP-JWT-Assertion` verification is mandatory."""
    if get_iap_expected_audience():
        return True
    raw_flag = os.environ.get("REQUIRE_IAP_JWT", "").strip().lower()
    return raw_flag in {"1", "true", "yes", "on"}


def verify_iap_jwt_email(
    jwt_assertion: Optional[str],
    expected_audience: Optional[str] = None,
    verify_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> Optional[str]:
    """
    Cryptographically verify Cloud IAP's `X-Goog-IAP-JWT-Assertion` token and
    return the normalized lowercase email claim, or None on failure.
    """
    if not isinstance(jwt_assertion, str) or not jwt_assertion.strip():
        return None
    audience = (
        expected_audience if expected_audience is not None else get_iap_expected_audience()
    ).strip()
    if not audience:
        return None

    try:
        if verify_fn is not None:
            claims = verify_fn(
                jwt_assertion.strip(),
                None,
                audience=audience,
                certs_url=IAP_CERTS_URL,
            )
        else:
            from google.oauth2 import id_token

            claims = id_token.verify_token(
                jwt_assertion.strip(),
                _get_google_auth_request(),
                audience=audience,
                certs_url=IAP_CERTS_URL,
            )
    except Exception as exc:
        logger.warning("Rejected invalid IAP JWT assertion: %s", exc)
        return None

    if not isinstance(claims, dict):
        return None
    if claims.get("iss") != IAP_ISSUER:
        logger.warning("Rejected IAP JWT assertion with unexpected issuer: %r", claims.get("iss"))
        return None
    return extract_iap_user_email(claims.get("email"))


def resolve_authenticated_user(
    email_header: Optional[str],
    jwt_header: Optional[str],
    verify_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> Optional[str]:
    """
    Resolve the authenticated researcher email.

    When `IAP_EXPECTED_AUDIENCE` (or `REQUIRE_IAP_JWT=true`) is configured,
    strictly requires a cryptographically verified `X-Goog-IAP-JWT-Assertion`
    and never falls back to the plaintext `X-Goog-Authenticated-User-Email`
    header. Otherwise (local dev/tests), parses `email_header` directly.
    """
    if is_iap_jwt_required():
        return verify_iap_jwt_email(jwt_header, verify_fn=verify_fn)
    if isinstance(jwt_header, str) and jwt_header.strip() and get_iap_expected_audience():
        return verify_iap_jwt_email(jwt_header, verify_fn=verify_fn)
    return extract_iap_user_email(email_header)


def get_iap_admin_emails() -> set[str]:
    """Return normalized lowercase admin emails configured via `IAP_ADMIN_EMAILS`."""
    raw = os.environ.get("IAP_ADMIN_EMAILS", "")
    admins: set[str] = set()
    for part in raw.split(","):
        parsed = extract_iap_user_email(part)
        if parsed:
            admins.add(parsed)
    return admins


def is_admin_authorized(
    iap_email: Optional[str],
    admin_key_header: Optional[str],
) -> tuple[bool, str]:
    """
    Authorize a destructive/admin action using `ADMIN_API_KEY` or `IAP_ADMIN_EMAILS`.

    Returns `(allowed, method)` where `method` is one of `"open"`, `"admin_key"`,
    `"iap_admin"`, or `"denied: ..."`.
    """
    admin_key = os.environ.get("ADMIN_API_KEY", "").strip()
    iap_admins = get_iap_admin_emails()

    if not admin_key and not iap_admins:
        return True, "open"

    if admin_key and admin_key_header:
        if hmac.compare_digest(admin_key_header, admin_key):
            return True, "admin_key"

    normalized_email = extract_iap_user_email(iap_email)
    if iap_admins and normalized_email and normalized_email in iap_admins:
        return True, "iap_admin"

    return False, "Admin authorization required (valid IAP admin email or X-Admin-Key)."


def is_owner_or_admin(
    resource_creator: Optional[str],
    iap_email: Optional[str],
    admin_key_header: Optional[str],
) -> bool:
    """
    Allow mutation/cancellation when the caller is:
    - an admin (`is_admin_authorized`),
    - running in open local dev mode (no IAP identity and no admin key/list configured), or
    - the run creator (case-insensitive email match).
    """
    allowed_admin, method = is_admin_authorized(iap_email, admin_key_header)
    if allowed_admin and method in {"admin_key", "iap_admin"}:
        return True
    normalized_caller = extract_iap_user_email(iap_email)
    if not normalized_caller and method == "open":
        return True
    normalized_creator = extract_iap_user_email(resource_creator)
    if not normalized_creator:
        # Legacy/unowned run created before IAP identity tracking
        return True
    return bool(normalized_caller and normalized_caller == normalized_creator)
