"""Unit tests for Cloud IAP user attribution and admin authorization helpers."""

from src.web.auth import (
    extract_iap_user_email,
    get_iap_admin_emails,
    is_admin_authorized,
)


def test_extract_iap_user_email():
    assert extract_iap_user_email("accounts.google.com:Alice@Lab.Org") == "alice@lab.org"
    assert extract_iap_user_email("ACCOUNTS.GOOGLE.COM: bob@lab.org ") == "bob@lab.org"
    assert extract_iap_user_email("carol@lab.org") == "carol@lab.org"
    assert extract_iap_user_email(None) is None
    assert extract_iap_user_email("") is None
    assert extract_iap_user_email("accounts.google.com:not-an-email") is None
    assert extract_iap_user_email("@example.com") is None
    assert extract_iap_user_email("evil.com:admin@lab.org") is None
    assert extract_iap_user_email("accounts.google.com:bad user@lab.org") is None
    assert extract_iap_user_email("a@b@lab.org") is None
    assert extract_iap_user_email("user@localhost") is None


def test_get_iap_admin_emails(monkeypatch):
    monkeypatch.setenv(
        "IAP_ADMIN_EMAILS",
        " accounts.google.com:Admin1@Lab.Org , admin2@lab.org , invalid ",
    )
    assert get_iap_admin_emails() == {"admin1@lab.org", "admin2@lab.org"}


def test_is_admin_authorized_matrix(monkeypatch):
    # Neither configured -> open
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("IAP_ADMIN_EMAILS", raising=False)
    assert is_admin_authorized(None, None) == (True, "open")

    # ADMIN_API_KEY only
    monkeypatch.setenv("ADMIN_API_KEY", "top-secret")
    assert is_admin_authorized("alice@lab.org", None)[0] is False
    assert is_admin_authorized("alice@lab.org", "wrong")[0] is False
    assert is_admin_authorized(None, "top-secret") == (True, "admin_key")

    # IAP_ADMIN_EMAILS only
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("IAP_ADMIN_EMAILS", "boss@lab.org")
    assert is_admin_authorized("intern@lab.org", None)[0] is False
    assert is_admin_authorized("accounts.google.com:Boss@Lab.Org", None) == (True, "iap_admin")

    # Both configured -> either valid method succeeds
    monkeypatch.setenv("ADMIN_API_KEY", "top-secret")
    assert is_admin_authorized("intern@lab.org", "top-secret") == (True, "admin_key")
    assert is_admin_authorized("boss@lab.org", None) == (True, "iap_admin")
    assert is_admin_authorized("intern@lab.org", "wrong")[0] is False
