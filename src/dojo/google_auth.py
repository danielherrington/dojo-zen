"""Sign in with Google for the portal and MCP connectors (DAN-637).

Only Google accounts listed in ``DOJO_ALLOWED_EMAILS`` get in. Google is asked for ``openid email``
and nothing else.

* Portal: ``/login`` → ``/auth/google`` → Google → ``/auth/google/callback``. That sets a signed
  ``__session`` cookie (30 days). Firebase Hosting forwards no other cookie, so the pre-login nonce
  rides in the same cookie.
* MCP connectors (Grok Bot, Claude, ChatGPT) use the MCP authorization flow: protected-resource and
  authorization-server metadata, dynamic client registration, ``/oauth/authorize`` with PKCE (S256),
  Google sign-in, a consent screen, then ``/oauth/token``. The access token lasts 1 hour and the
  refresh token 30 days.

Everything is stateless: client ids, codes and tokens are HMAC-signed with ``DOJO_SESSION_KEY``.
There is no database table. Every request checks the allowlist again, so removing an address cuts
that person off at once. Changing the key signs everyone out. Codes are single-use per instance and
expire after 2 minutes; PKCE binds them to the client that asked.
"""

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from dojo.config import Settings, settings as default_settings

logger = logging.getLogger(__name__)

PREFIX = "dz1"
SESSION_TTL = 30 * 24 * 3600
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 120
FLOW_TTL = 600
SCOPE = "dojo"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
SESSION_COOKIE = "__session"


# --- Config ---

def allowed_emails(s: Optional[Settings] = None) -> List[str]:
    s = s or default_settings
    return [e.strip().lower() for e in (s.allowed_emails or "").split(",") if e.strip()]


def email_allowed(email: Optional[str], s: Optional[Settings] = None) -> bool:
    return bool(email) and email.strip().lower() in allowed_emails(s)


def google_enabled(s: Optional[Settings] = None) -> bool:
    s = s or default_settings
    return bool(s.google_oauth_client_id and s.google_oauth_client_secret and s.session_key and allowed_emails(s))


def base_url(s: Optional[Settings] = None) -> str:
    return (s or default_settings).app_base_url.rstrip("/")


# --- Signed tokens: dz1.<payload>.<hmac> ---

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _mac(key: str, msg: str) -> str:
    return _b64(hmac.new(key.encode(), msg.encode(), hashlib.sha256).digest())


def sign(payload: Dict[str, Any], s: Optional[Settings] = None) -> str:
    key = (s or default_settings).session_key
    if not key:
        raise RuntimeError("DOJO_SESSION_KEY is not set")
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return f"{PREFIX}.{body}.{_mac(key, PREFIX + '.' + body)}"


def verify(token: Optional[str], typ: str, s: Optional[Settings] = None) -> Optional[Dict[str, Any]]:
    """The payload if ``token`` is ours, of type ``typ``, and not expired; otherwise None."""
    key = (s or default_settings).session_key
    if not key or not token or not token.startswith(PREFIX + "."):
        return None
    try:
        _, body, mac = token.split(".")
        if not hmac.compare_digest(mac, _mac(key, PREFIX + "." + body)):
            return None
        payload = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("typ") != typ:
        return None
    exp = payload.get("exp")
    if exp is not None and time.time() > float(exp):
        return None
    return payload


def principal(candidate: Optional[str], from_cookie: bool, s: Optional[Settings] = None) -> Optional[str]:
    """Allowlisted email for a portal session cookie or an MCP access token, else None."""
    claims = verify(candidate, "session" if from_cookie else "access", s)
    if claims and email_allowed(claims.get("email"), s):
        return claims["email"]
    return None


# --- Pages ---

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body{{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#f8fafc;color:#0f172a;
       display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px;box-sizing:border-box}}
  .card{{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:24px;width:100%;max-width:380px}}
  h1{{font-size:20px;margin:0 0 8px}} p{{color:#475569;font-size:14px;margin:0 0 16px;overflow-wrap:anywhere}}
  button,.btn{{display:block;box-sizing:border-box;text-align:center;text-decoration:none;margin-top:12px;width:100%;
       padding:10px;border:0;border-radius:8px;background:#4f46e5;color:#fff;font-size:16px;cursor:pointer}}
  .secondary{{background:#e2e8f0;color:#0f172a}} .err{{color:#dc2626}}
</style></head><body><div class="card">{body}</div></body></html>"""


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=html.escape(title), body=body), status_code=status,
                        headers={"Cache-Control": "no-store"})


def _error_page(message: str, status: int = 400) -> HTMLResponse:
    return page("DojoZen Sign In", f'<h1>🎒 DojoZen</h1><p class="err">{html.escape(message)}</p>'
                '<a class="btn secondary" href="/login">Back to sign in</a>', status)


def _secure(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https" or bool(os.getenv("K_SERVICE"))


def set_session(response: Response, request: Request, value: str, max_age: int) -> None:
    response.set_cookie(SESSION_COOKIE, value, max_age=max_age, httponly=True, secure=_secure(request),
                        samesite="lax", path="/")


# --- Google ---

def google_redirect(request: Request, flow: Dict[str, Any], s: Optional[Settings] = None) -> RedirectResponse:
    """Send the browser to Google, binding the round trip to this browser via the __session cookie."""
    s = s or default_settings
    nonce = secrets.token_urlsafe(16)
    exp = int(time.time()) + FLOW_TTL
    state = sign({"typ": "gstate", "nonce": nonce, "flow": flow, "exp": exp}, s)
    url = GOOGLE_AUTH + "?" + urlencode({
        "client_id": s.google_oauth_client_id, "redirect_uri": base_url(s) + "/auth/google/callback",
        "response_type": "code", "scope": "openid email", "state": state, "nonce": nonce,
        "prompt": "select_account",
    })
    response = RedirectResponse(url, status_code=303)
    # Keeps an existing session working if the sign-in is abandoned (see verify_pre below).
    existing = request.cookies.get(SESSION_COOKIE)
    keep = existing if verify(existing, "session", s) else None
    set_session(response, request, sign({"typ": "pre", "nonce": nonce, "keep": keep, "exp": exp}, s), FLOW_TTL)
    return response


def exchange_google_code(code: str, s: Optional[Settings] = None) -> Dict[str, Any]:
    """Claims from Google's ID token. It comes straight from Google's token endpoint over TLS, so the
    signature check can be skipped (OpenID Connect Core 3.1.3.7); audience, issuer and expiry are checked."""
    s = s or default_settings
    resp = httpx.post(GOOGLE_TOKEN, timeout=20, data={
        "code": code, "client_id": s.google_oauth_client_id, "client_secret": s.google_oauth_client_secret,
        "redirect_uri": base_url(s) + "/auth/google/callback", "grant_type": "authorization_code",
    })
    resp.raise_for_status()
    id_token = resp.json()["id_token"]
    return json.loads(_unb64(id_token.split(".")[1]))


def _claims_ok(claims: Dict[str, Any], nonce: str, s: Settings) -> bool:
    return (claims.get("aud") == s.google_oauth_client_id and claims.get("iss") in GOOGLE_ISSUERS
            and claims.get("nonce") == nonce and float(claims.get("exp", 0)) > time.time()
            and claims.get("email_verified") in (True, "true"))


# --- MCP OAuth helpers ---

def _redirect_ok(uri: str) -> bool:
    p = urlparse(uri)
    if p.fragment or not p.netloc:
        return False
    if p.scheme == "https":
        return True
    return p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")


def client_info(client_id: Optional[str], s: Optional[Settings] = None) -> Optional[Dict[str, Any]]:
    return verify(client_id, "client", s)


def _with_params(uri: str, params: Dict[str, str]) -> str:
    return uri + ("&" if "?" in uri else "?") + urlencode({k: v for k, v in params.items() if v})


def _consent(request: Request, email: str, req: Dict[str, Any], s: Settings) -> HTMLResponse:
    client = client_info(req["client_id"], s) or {}
    name = html.escape(client.get("name") or "An app")
    host = html.escape(urlparse(req["redirect_uri"]).netloc)
    blob = sign({"typ": "consent", "email": email, "req": req, "exp": int(time.time()) + FLOW_TTL}, s)
    return page("Allow access to DojoZen", f"""<h1>🎒 Allow access?</h1>
<p><b>{name}</b> wants to read DojoZen (school updates, dates and pickups) as <b>{html.escape(email)}</b>.</p>
<p>It will be sent back to <b>{host}</b>. Only allow apps you set up yourself.</p>
<form method="post" action="/oauth/approve"><input type="hidden" name="req" value="{html.escape(blob, quote=True)}">
<button name="decision" value="allow">Allow</button>
<button name="decision" value="deny" class="secondary">Deny</button></form>""")


def _tokens(email: str, client_id: str, resource: str, s: Settings) -> Dict[str, Any]:
    now = int(time.time())
    access = sign({"typ": "access", "email": email, "cid": client_id, "aud": resource, "exp": now + ACCESS_TTL}, s)
    refresh = sign({"typ": "refresh", "email": email, "cid": client_id, "aud": resource,
                    "exp": now + REFRESH_TTL, "jti": secrets.token_urlsafe(8)}, s)
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
            "refresh_token": refresh, "scope": SCOPE}


def _oauth_error(error: str, desc: str = "", status: int = 400) -> JSONResponse:
    body = {"error": error, **({"error_description": desc} if desc else {})}
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


_used_codes: Dict[str, float] = {}


def _consume_code(code: str) -> bool:
    now = time.time()
    for k in [k for k, exp in _used_codes.items() if exp < now]:
        del _used_codes[k]
    digest = hashlib.sha256(code.encode()).hexdigest()
    if digest in _used_codes:
        return False
    _used_codes[digest] = now + CODE_TTL
    return True


# --- Routes ---

def build_router(get_settings=lambda: default_settings) -> APIRouter:
    router = APIRouter()

    @router.get("/auth/google", include_in_schema=False)
    async def auth_google(request: Request, next: str = "/"):
        from dojo.auth import safe_next
        s = get_settings()
        if not google_enabled(s):
            return _error_page("Google sign-in isn't set up yet.", 503)
        return google_redirect(request, {"kind": "web", "next": safe_next(next)}, s)

    @router.get("/auth/google/callback", include_in_schema=False)
    async def auth_google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        s = get_settings()
        st = verify(state, "gstate", s)
        pre = verify(request.cookies.get(SESSION_COOKIE), "pre", s)
        if not st or not pre or not hmac.compare_digest(pre.get("nonce", ""), st.get("nonce", "")):
            return _error_page("That sign-in link expired. Please try again.")
        if error or not code:
            return _error_page("Google sign-in was cancelled.")
        try:
            claims = exchange_google_code(code, s)
        except Exception as e:  # noqa: BLE001 - never echo Google's response
            logger.warning("Google code exchange failed (%s).", type(e).__name__)
            return _error_page("Google sign-in failed. Please try again.", 502)
        email = str(claims.get("email", "")).lower()
        if not _claims_ok(claims, st["nonce"], s) or not email_allowed(email, s):
            logger.warning("Google sign-in refused for an account that isn't on the allowlist.")
            response = _error_page("This Google account doesn't have access to DojoZen.", 403)
            if pre.get("keep"):
                set_session(response, request, pre["keep"], SESSION_TTL)
            else:
                response.delete_cookie(SESSION_COOKIE, path="/")
            return response

        flow = st["flow"]
        if flow.get("kind") == "mcp":
            response = _consent(request, email, flow["req"], s)
        else:
            response = RedirectResponse(flow.get("next") or "/", status_code=303)
        session = sign({"typ": "session", "email": email, "exp": int(time.time()) + SESSION_TTL}, s)
        set_session(response, request, session, SESSION_TTL)
        return response

    # --- MCP OAuth (authorization server + protected resource metadata) ---

    @router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
    @router.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
    async def protected_resource():
        b = base_url(get_settings())
        return {"resource": b + "/mcp", "authorization_servers": [b], "scopes_supported": [SCOPE],
                "bearer_methods_supported": ["header"], "resource_name": "DojoZen"}

    @router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
    @router.get("/.well-known/oauth-authorization-server/mcp", include_in_schema=False)
    async def authorization_server():
        b = base_url(get_settings())
        return {
            "issuer": b, "authorization_endpoint": b + "/oauth/authorize", "token_endpoint": b + "/oauth/token",
            "registration_endpoint": b + "/oauth/register", "scopes_supported": [SCOPE],
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "service_documentation": b + "/privacy",
        }

    @router.post("/oauth/register", include_in_schema=False)
    async def register(request: Request):
        s = get_settings()
        if not google_enabled(s):
            return _oauth_error("temporarily_unavailable", "sign-in is not configured", 503)
        try:
            meta = await request.json()
        except Exception:  # noqa: BLE001
            return _oauth_error("invalid_client_metadata", "body must be JSON")
        uris = meta.get("redirect_uris") if isinstance(meta, dict) else None
        if (not isinstance(uris, list) or not 1 <= len(uris) <= 5
                or not all(isinstance(u, str) and len(u) <= 512 and _redirect_ok(u) for u in uris)):
            return _oauth_error("invalid_redirect_uri", "1-5 https (or localhost http) redirect URIs")
        name = str(meta.get("client_name") or "MCP client")[:80]
        now = int(time.time())
        client_id = sign({"typ": "client", "uris": uris, "name": name, "iat": now, "n": secrets.token_urlsafe(6)}, s)
        return JSONResponse({
            "client_id": client_id, "client_id_issued_at": now, "client_name": name, "redirect_uris": uris,
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "scope": SCOPE,
        }, status_code=201, headers={"Cache-Control": "no-store"})

    @router.get("/oauth/authorize", include_in_schema=False)
    async def authorize(request: Request, client_id: str = "", redirect_uri: str = "", response_type: str = "",
                        code_challenge: str = "", code_challenge_method: str = "", state: str = "",
                        resource: str = ""):
        s = get_settings()
        if not google_enabled(s):
            return _error_page("Google sign-in isn't set up yet.", 503)
        client = client_info(client_id, s)
        if not client:
            return _error_page("Unknown app. Remove the DojoZen connector and add it again.")
        if redirect_uri not in client["uris"]:
            return _error_page("This app's return address doesn't match its registration.")
        if response_type != "code" or code_challenge_method != "S256" or not 43 <= len(code_challenge) <= 128:
            return RedirectResponse(_with_params(redirect_uri, {
                "error": "invalid_request", "error_description": "PKCE S256 and response_type=code required",
                "state": state}), status_code=303)
        req = {"client_id": client_id, "redirect_uri": redirect_uri, "challenge": code_challenge,
               "state": state, "resource": resource or base_url(s) + "/mcp"}
        email = principal(request.cookies.get(SESSION_COOKIE), True, s)
        if email:
            return _consent(request, email, req, s)
        return google_redirect(request, {"kind": "mcp", "req": req}, s)

    @router.post("/oauth/approve", include_in_schema=False)
    async def approve(request: Request, req: str = Form(""), decision: str = Form("")):
        s = get_settings()
        consent = verify(req, "consent", s)
        email = principal(request.cookies.get(SESSION_COOKIE), True, s)
        if not consent or not email or not hmac.compare_digest(email, consent["email"]):
            return _error_page("That approval expired. Start again from the app.")
        r = consent["req"]
        if decision != "allow":
            return RedirectResponse(_with_params(r["redirect_uri"], {
                "error": "access_denied", "state": r["state"]}), status_code=303)
        code = sign({"typ": "code", "email": email, "cid": r["client_id"], "uri": r["redirect_uri"],
                     "challenge": r["challenge"], "aud": r["resource"], "exp": int(time.time()) + CODE_TTL}, s)
        return RedirectResponse(_with_params(r["redirect_uri"], {
            "code": code, "state": r["state"], "iss": base_url(s)}), status_code=303)

    @router.post("/oauth/token", include_in_schema=False)
    async def token(grant_type: str = Form(""), code: str = Form(""), redirect_uri: str = Form(""),
                    client_id: str = Form(""), code_verifier: str = Form(""), refresh_token: str = Form("")):
        s = get_settings()
        if not client_info(client_id, s):
            return _oauth_error("invalid_client", status=401)
        if grant_type == "authorization_code":
            c = verify(code, "code", s)
            if not c or c["cid"] != client_id or c["uri"] != redirect_uri:
                return _oauth_error("invalid_grant")
            expected = _b64(hashlib.sha256(code_verifier.encode()).digest())
            if not code_verifier or not hmac.compare_digest(expected, c["challenge"]):
                return _oauth_error("invalid_grant", "PKCE verification failed")
            if not _consume_code(code):
                return _oauth_error("invalid_grant", "code already used")
            claims = c
        elif grant_type == "refresh_token":
            claims = verify(refresh_token, "refresh", s)
            if not claims or claims["cid"] != client_id:
                return _oauth_error("invalid_grant")
        else:
            return _oauth_error("unsupported_grant_type")
        if not email_allowed(claims["email"], s):
            return _oauth_error("invalid_grant", "account no longer has access")
        return JSONResponse(_tokens(claims["email"], client_id, claims["aud"], s),
                            headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    return router
