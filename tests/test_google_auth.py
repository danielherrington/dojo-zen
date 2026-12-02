"""DAN-637: Sign in with Google for the portal and MCP OAuth for connectors (no real Google calls)."""

import base64
import hashlib
import re
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from dojo import google_auth
from dojo.config import settings
from dojo.server import app

ALLOWED = "parent.one@example.test"
REDIRECT = "https://client.example.test/callback"


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "dojo_access_token", "")
    monkeypatch.setattr(settings, "google_oauth_client_id", "test-client.apps.example.test")
    monkeypatch.setattr(settings, "google_oauth_client_secret", "test-client-secret")
    monkeypatch.setattr(settings, "session_key", "test-session-key-0123456789")
    monkeypatch.setattr(settings, "allowed_emails", f"{ALLOWED}, Parent.Two@example.test")
    monkeypatch.setattr(google_auth, "_used_codes", {})
    return monkeypatch


@pytest.fixture
def client():
    return TestClient(app, follow_redirects=False)


def _google_says(monkeypatch, email, **extra):
    """Stand-in for Google's token endpoint: returns claims echoing the nonce from the state."""
    def fake(code, s=None):
        nonce = google_auth.verify(fake.state, "gstate")["nonce"]
        return {"aud": settings.google_oauth_client_id, "iss": "https://accounts.google.com", "nonce": nonce,
                "exp": time.time() + 300, "email": email, "email_verified": True, **extra}
    monkeypatch.setattr(google_auth, "exchange_google_code", fake)
    return fake


def _sign_in(client, monkeypatch, email=ALLOWED, start="/auth/google?next=/", **extra):
    res = client.get(start)
    assert res.status_code == 303 and res.headers["location"].startswith(google_auth.GOOGLE_AUTH)
    q = parse_qs(urlparse(res.headers["location"]).query)
    assert q["scope"] == ["openid email"] and q["redirect_uri"] == ["https://dojo.herrington.ai/auth/google/callback"]
    fake = _google_says(monkeypatch, email, **extra)
    fake.state = q["state"][0]
    return client.get("/auth/google/callback", params={"code": "google-code", "state": fake.state})


# --- Signed tokens ---

def test_signed_tokens_reject_tampering_wrong_type_and_expiry(google):
    tok = google_auth.sign({"typ": "session", "email": ALLOWED, "exp": time.time() + 60})
    assert google_auth.verify(tok, "session")["email"] == ALLOWED
    assert google_auth.verify(tok, "access") is None
    head, body, mac = tok.split(".")
    assert google_auth.verify(f"{head}.{body}x.{mac}", "session") is None
    assert google_auth.verify(google_auth.sign({"typ": "session", "exp": time.time() - 1}), "session") is None
    google.setattr(settings, "session_key", "rotated-key")
    assert google_auth.verify(tok, "session") is None


# --- Portal ---

def test_login_page_offers_google_and_hides_code_form_without_codes(client, google):
    page = client.get("/login?next=/x").text
    assert 'href="/auth/google?next=%2Fx"' in page and 'name="token"' not in page
    google.setattr(settings, "dojo_access_token", "legacy-code")
    assert 'name="token"' in client.get("/login").text  # rollout: codes still accepted


def test_google_sign_in_sets_session_that_opens_the_portal(client, google):
    assert client.get("/api/feed?limit=1").status_code == 401
    res = _sign_in(client, google, start="/auth/google?next=/api/feed")
    assert res.status_code == 303 and res.headers["location"] == "/api/feed"
    assert client.get("/api/feed?limit=1").status_code == 200
    session = client.cookies.get("__session")
    # A session cookie isn't an API bearer token.
    assert TestClient(app).get("/api/feed", headers={"Authorization": f"Bearer {session}"}).status_code == 401


def test_google_account_not_on_allowlist_is_refused(client, google):
    res = _sign_in(client, google, email="stranger@example.test")
    assert res.status_code == 403 and "have access to DojoZen" in res.text
    assert client.get("/api/feed").status_code == 401


@pytest.mark.parametrize("extra", [{"email_verified": False}, {"aud": "someone-else"}, {"nonce": "wrong"}])
def test_bad_google_claims_are_refused(client, google, extra):
    assert _sign_in(client, google, **extra).status_code == 403


def test_callback_needs_the_same_browser(client, google):
    res = client.get("/auth/google")
    state = parse_qs(urlparse(res.headers["location"]).query)["state"][0]
    other = TestClient(app, follow_redirects=False)
    _google_says(google, ALLOWED).state = state
    assert other.get("/auth/google/callback", params={"code": "c", "state": state}).status_code == 400


def test_removing_an_address_ends_its_session(client, google):
    _sign_in(client, google)
    google.setattr(settings, "allowed_emails", "parent.two@example.test")
    assert client.get("/api/feed").status_code == 401


def test_legacy_code_still_works_during_rollout(client, google):
    google.setattr(settings, "dojo_access_token", "legacy-code")
    assert client.get("/api/feed", headers={"Authorization": "Bearer legacy-code"}).status_code == 200


# --- MCP OAuth ---

def _pkce():
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(client, uris=(REDIRECT,)):
    return client.post("/oauth/register", json={"client_name": "Test Bot", "redirect_uris": list(uris)})


def _authorize_params(client_id, challenge, **over):
    return {"client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
            "resource": "https://dojo.herrington.ai/mcp", **over}


def _connect(client, google):
    """Register, authorize through Google and the consent screen, and return (client_id, code, verifier)."""
    client_id = _register(client).json()["client_id"]
    verifier, challenge = _pkce()
    res = _sign_in(client, google, start="/oauth/authorize?" + "&".join(
        f"{k}={v}" for k, v in _authorize_params(client_id, challenge).items()))
    assert res.status_code == 200 and "Test Bot" in res.text and "client.example.test" in res.text
    blob = re.search(r'name="req" value="([^"]+)"', res.text).group(1)
    res = client.post("/oauth/approve", data={"req": blob, "decision": "allow"})
    assert res.status_code == 303
    q = parse_qs(urlparse(res.headers["location"]).query)
    assert res.headers["location"].startswith(REDIRECT) and q["state"] == ["xyz"]
    return client_id, q["code"][0], verifier


def test_metadata_and_401_point_clients_at_oauth(client, google):
    prm = client.get("/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == "https://dojo.herrington.ai/mcp"
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["code_challenge_methods_supported"] == ["S256"] and asm["registration_endpoint"].endswith("/oauth/register")
    res = client.post("/api/ask", json={"query": "x"})
    assert 'resource_metadata="https://dojo.herrington.ai/.well-known/oauth-protected-resource"' in \
        res.headers["www-authenticate"]


def test_full_connector_flow_gives_a_working_access_token(client, google):
    client_id, code, verifier = _connect(client, google)
    tok = client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                           "redirect_uri": REDIRECT, "code_verifier": verifier})
    assert tok.status_code == 200 and tok.headers["cache-control"] == "no-store"
    body = tok.json()
    bot = TestClient(app)
    assert bot.get("/api/feed", headers={"Authorization": f"Bearer {body['access_token']}"}).status_code == 200
    # The code is single-use.
    again = client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                             "client_id": client_id, "redirect_uri": REDIRECT,
                                             "code_verifier": verifier})
    assert again.json()["error"] == "invalid_grant"
    # Refresh works until the address is removed.
    fresh = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                             "refresh_token": body["refresh_token"]})
    assert fresh.status_code == 200 and fresh.json()["access_token"]
    google.setattr(settings, "allowed_emails", "parent.two@example.test")
    gone = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                            "refresh_token": body["refresh_token"]})
    assert gone.status_code == 400
    assert bot.get("/api/feed", headers={"Authorization": f"Bearer {body['access_token']}"}).status_code == 401


def test_token_needs_the_right_verifier_and_redirect(client, google):
    client_id, code, verifier = _connect(client, google)
    for data in ({"code_verifier": "w" * 50, "redirect_uri": REDIRECT},
                 {"code_verifier": verifier, "redirect_uri": REDIRECT + "x"}):
        res = client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                               "client_id": client_id, **data})
        assert res.json()["error"] == "invalid_grant"
    other = _register(client).json()["client_id"]
    res = client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": other,
                                           "redirect_uri": REDIRECT, "code_verifier": verifier})
    assert res.json()["error"] == "invalid_grant"


def test_authorize_refuses_unregistered_redirects_and_missing_pkce(client, google):
    client_id = _register(client).json()["client_id"]
    _, challenge = _pkce()
    bad = client.get("/oauth/authorize", params=_authorize_params(client_id, challenge,
                                                                   redirect_uri="https://evil.example.test/cb"))
    assert bad.status_code == 400 and "location" not in bad.headers
    nopkce = client.get("/oauth/authorize", params=_authorize_params(client_id, "", code_challenge_method=""))
    assert nopkce.status_code == 303 and "error=invalid_request" in nopkce.headers["location"]
    assert client.get("/oauth/authorize", params=_authorize_params("forged", challenge)).status_code == 400


def test_register_rejects_plain_http_redirects(client, google):
    assert _register(client, ["http://client.example.test/cb"]).status_code == 400
    assert _register(client, ["http://127.0.0.1:5555/cb"]).status_code == 201


def test_deny_and_approval_without_session(client, google):
    client_id = _register(client).json()["client_id"]
    _, challenge = _pkce()
    res = _sign_in(client, google, start="/oauth/authorize?" + "&".join(
        f"{k}={v}" for k, v in _authorize_params(client_id, challenge).items()))
    blob = re.search(r'name="req" value="([^"]+)"', res.text).group(1)
    assert TestClient(app, follow_redirects=False).post(
        "/oauth/approve", data={"req": blob, "decision": "allow"}).status_code == 400
    denied = client.post("/oauth/approve", data={"req": blob, "decision": "deny"})
    assert "error=access_denied" in denied.headers["location"]


def test_signed_in_browser_skips_google_and_goes_to_consent(client, google):
    _sign_in(client, google)
    client_id = _register(client).json()["client_id"]
    _, challenge = _pkce()
    res = client.get("/oauth/authorize", params=_authorize_params(client_id, challenge))
    assert res.status_code == 200 and "Allow access?" in res.text


def test_google_routes_are_off_until_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "google_oauth_client_id", "")
    assert client.get("/auth/google").status_code == 503
    assert client.post("/oauth/register", json={"redirect_uris": [REDIRECT]}).status_code == 503
