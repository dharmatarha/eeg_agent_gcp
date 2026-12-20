"""Unit tests for Cloud IAP user attribution and admin authorization helpers."""

from src.web.auth import (
    IAP_CERTS_URL,
    IAP_ISSUER,
    extract_iap_user_email,
    get_iap_admin_emails,
    is_admin_authorized,
    resolve_authenticated_user,
    verify_iap_jwt_email,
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


def test_verify_iap_jwt_and_resolve_authenticated_user(monkeypatch):
    aud = "/projects/123456/locations/europe-west4/services/eeg-agent-dev"
    monkeypatch.setenv("IAP_EXPECTED_AUDIENCE", aud)

    seen_calls = []

    def fake_verify(token, _request, audience, certs_url):
        seen_calls.append((token, audience, certs_url))
        if token == "valid-token":
            return {"iss": IAP_ISSUER, "email": "Boss@Lab.Org"}
        if token == "bad-issuer":
            return {"iss": "https://evil.example", "email": "boss@lab.org"}
        raise ValueError("signature invalid")

    assert verify_iap_jwt_email("valid-token", verify_fn=fake_verify) == "boss@lab.org"
    assert seen_calls[0] == ("valid-token", aud, IAP_CERTS_URL)
    assert verify_iap_jwt_email("bad-issuer", verify_fn=fake_verify) is None
    assert verify_iap_jwt_email("forged", verify_fn=fake_verify) is None
    assert verify_iap_jwt_email(None, verify_fn=fake_verify) is None

    # When IAP_EXPECTED_AUDIENCE is configured, plaintext email header alone is rejected
    assert resolve_authenticated_user("accounts.google.com:boss@lab.org", None, verify_fn=fake_verify) is None
    assert resolve_authenticated_user("accounts.google.com:boss@lab.org", "forged", verify_fn=fake_verify) is None
    assert resolve_authenticated_user("accounts.google.com:other@lab.org", "valid-token", verify_fn=fake_verify) == "boss@lab.org"

    # When IAP_EXPECTED_AUDIENCE is unset and REQUIRE_IAP_JWT is off, local fallback parses email header
    monkeypatch.delenv("IAP_EXPECTED_AUDIENCE", raising=False)
    monkeypatch.delenv("REQUIRE_IAP_JWT", raising=False)
    assert resolve_authenticated_user("accounts.google.com:alice@lab.org", None, verify_fn=fake_verify) == "alice@lab.org"


def test_is_owner_or_admin(monkeypatch):
    from src.web.auth import is_owner_or_admin

    monkeypatch.setenv("ADMIN_API_KEY", "top-secret")
    monkeypatch.setenv("IAP_ADMIN_EMAILS", "pi@lab.org")

    assert is_owner_or_admin("alice@lab.org", "alice@lab.org", None) is True
    assert is_owner_or_admin("alice@lab.org", "ALICE@lab.org", None) is True
    assert is_owner_or_admin("alice@lab.org", "bob@lab.org", None) is False
    assert is_owner_or_admin("alice@lab.org", "pi@lab.org", None) is True
    assert is_owner_or_admin("alice@lab.org", "bob@lab.org", "top-secret") is True
    assert is_owner_or_admin(None, "bob@lab.org", None) is True

    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("IAP_ADMIN_EMAILS", raising=False)
    assert is_owner_or_admin("alice@lab.org", None, None) is True
