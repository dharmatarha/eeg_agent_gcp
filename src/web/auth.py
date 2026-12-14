"""Cloud IAP identity extraction and admin authorization helpers."""

import hmac
import os
from typing import Optional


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
