"""OAuth connections (Google, Meta) and account credentials. Offline: the providers are httpx.MockTransport fakes."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from agentcore import registry
from agentcore.sources.credentials import CredentialError
from agentcore.sources.google_analytics import GA4Source
from auth import SecretBox, SecretError
from auth.oauth import OAuthError
from auth.oauth.providers import pkce_challenge
from auth.oauth.service import UNDECRYPTABLE_MESSAGE, hash_state
from storage.orm import AuditEvent, Base, Connection, OAuthState, utcnow
from tests.apptest import PASSWORD, csrf_headers, make_client, register
from webapi.routes.connections import (
    DESTINATION_CHECKS,
    KEYS_NEED_ADDRESS,
    SHOP_DOMAIN_FORMAT,
    STORE_URL_EXTRAS,
    STORE_URL_HTTPS,
    STORE_URL_LOGIN,
)

FAKE_PEM_HEADER = "-----BEGIN " + "PRIVATE KEY-----"  # test fixture only, see the key-file test
GUI = "http://localhost:8000"
GOOGLE_ID = "123-test.apps.googleusercontent.com"
GOOGLE_SECRET = "google-client-secret-TEST"
META_ID = "998877665544"
META_SECRET = "meta-app-secret-TEST"
GRAPH = "https://graph.facebook.com/v23.0"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
GA4_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
ADS_SCOPE = "https://www.googleapis.com/auth/adwords"
EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email"
PROVIDER_ERROR_TEXT = "PROVIDER-ERROR-DESCRIPTION"
SHOP_MOVED = "Zmieniasz adres sklepu: wpisz ponownie klucze dostępowe."


class FakeProviders:
    """Google's and Meta's OAuth endpoints. Records every request the server makes."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.google_code = "4/0AVG-google-code"
        self.google_access = "ya29.google-access-1"
        self.google_refresh: str | None = "1//google-refresh-1"
        self.google_scope = f"openid {EMAIL_SCOPE} {GA4_SCOPE}"
        self.google_expires_in: int | None = 3599  # None: the token response omits expires_in
        self.google_sub = "google-sub-1"
        self.token_status = 200
        self.refresh_replies: list[tuple[int, dict[str, Any]]] = []
        self.refresh_delay = 0.0
        self.refreshed = 0
        self.during_refresh: Callable[[], None] | None = None  # runs once while a refresh is in flight
        self.meta_code = "AQD-meta-code"
        self.meta_short = "EAAB-short-1"
        self.meta_long = "EAAB-long-1"
        self.meta_permissions = {"ads_read": "granted", "public_profile": "granted"}

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def forms(self, url: str, **match: str) -> list[dict[str, str]]:
        """Bodies of the POSTs to url (optionally only those with the given fields)."""
        found = []
        for request in self.calls("POST", url):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if all(form.get(k) == v for k, v in match.items()):
                found.append(form)
        return found

    def calls(self, method: str, url: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and str(r.url).split("?")[0] == url]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        bearer = request.headers.get("authorization", "")
        if (request.method, url) == ("POST", GOOGLE_TOKEN):
            return self._google_token(form)
        if (request.method, url) == ("GET", GOOGLE_USERINFO):
            if bearer != f"Bearer {self.google_access}":
                return httpx.Response(401, json={"error": "invalid_token"})
            return httpx.Response(200, json={"sub": self.google_sub, "email": "ala@firma.pl", "email_verified": True})
        if (request.method, url) == ("POST", GOOGLE_REVOKE):
            return httpx.Response(200)
        if (request.method, url) == ("POST", f"{GRAPH}/oauth/access_token"):
            return self._meta_token(form)
        if url in (f"{GRAPH}/me", f"{GRAPH}/me/permissions"):
            proof = hmac.new(META_SECRET.encode(), self.meta_long.encode(), hashlib.sha256).hexdigest()
            if bearer != f"Bearer {self.meta_long}" or request.url.params.get("appsecret_proof") != proof:
                return httpx.Response(400, json={"error": {"type": "OAuthException", "code": 190}})
            if request.method == "DELETE":
                return httpx.Response(200, json={"success": True})
            if url.endswith("/permissions"):
                data = [{"permission": p, "status": s} for p, s in self.meta_permissions.items()]
                return httpx.Response(200, json={"data": data})
            return httpx.Response(200, json={"id": "10001", "name": "Ala Kowalska"})
        return httpx.Response(404, json={"error": "not_found"})

    def _google_token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("client_id") != GOOGLE_ID or form.get("client_secret") != GOOGLE_SECRET:
            return httpx.Response(401, json={"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            if self.token_status != 200 or form.get("code") != self.google_code:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": PROVIDER_ERROR_TEXT})
            body: dict[str, Any] = {
                "access_token": self.google_access,
                "scope": self.google_scope,
                "token_type": "Bearer",
                "id_token": "header.payload.signature",
            }
            if self.google_expires_in is not None:
                body["expires_in"] = self.google_expires_in
            if self.google_refresh:
                body["refresh_token"] = self.google_refresh
            return httpx.Response(200, json=body)
        if form.get("grant_type") == "refresh_token" and form.get("refresh_token") == self.google_refresh:
            time.sleep(self.refresh_delay)
            if self.during_refresh is not None:
                hook, self.during_refresh = self.during_refresh, None
                hook()
            if self.refresh_replies:
                status, body = self.refresh_replies.pop(0)
                return httpx.Response(status, json=body)
            self.refreshed += 1
            self.google_access = f"ya29.refreshed-{self.refreshed}"
            body = {"access_token": self.google_access, "expires_in": 3599, "scope": self.google_scope}
            return httpx.Response(200, json={**body, "token_type": "Bearer"})
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": PROVIDER_ERROR_TEXT})

    def _meta_token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("client_id") != META_ID or form.get("client_secret") != META_SECRET:
            return httpx.Response(400, json={"error": {"type": "OAuthException", "code": 1}})
        def token(value: str, expires_in: int) -> httpx.Response:
            return httpx.Response(200, json={"access_token": value, "token_type": "bearer", "expires_in": expires_in})

        if form.get("grant_type") == "fb_exchange_token" and form.get("fb_exchange_token") == self.meta_short:
            return token(self.meta_long, 5184000)
        if form.get("code") == self.meta_code and form.get("redirect_uri") == f"{GUI}/api/connections/meta/callback":
            # Meta documents code-exchange tokens as long-lived already; the platform still exchanges them
            return token(self.meta_short, 5183944)
        return httpx.Response(400, json={"error": {"type": "OAuthException", "code": 100}})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def services(client: TestClient):
    return client.app.state.services


def oauth_client(**overrides: Any) -> tuple[TestClient, FakeProviders]:
    settings: dict[str, Any] = dict(
        google_client_id=GOOGLE_ID,
        google_client_secret=GOOGLE_SECRET,
        meta_app_id=META_ID,
        meta_app_secret=META_SECRET,
        meta_graph_version="v23.0",
    )
    settings.update(overrides)
    client = make_client(modules=("oauth",), **settings)
    fake = FakeProviders()
    services(client).oauth.http = fake.client()
    return client, fake


def start(client: TestClient, csrf: str, provider: str = "google", sources: tuple[str, ...] = ("ga4",)) -> dict[str, str]:
    """Start a flow; returns the authorization URL's query (plus the URL itself as _url)."""
    r = client.post(f"/api/connections/{provider}/start", json={"sources": list(sources)}, headers=csrf_headers(csrf))
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"authorization_url"}
    url = r.json()["authorization_url"]
    return {**{k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}, "_url": url}


def callback(client: TestClient, provider: str, **params: str) -> httpx.Response:
    return client.get(f"/api/connections/{provider}/callback", params=params, follow_redirects=False)


def connect(
    client: TestClient, csrf: str, fake: FakeProviders, provider: str = "google", sources: tuple[str, ...] = ("ga4",)
) -> httpx.Response:
    q = start(client, csrf, provider, sources)
    return callback(client, provider, state=q["state"], code=fake.google_code if provider == "google" else fake.meta_code)


def gui_result(response: httpx.Response) -> str:
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith("/#/zrodla?")
    return location.removeprefix("/#/zrodla?")


def user_id(client: TestClient) -> str:
    return client.get("/api/auth/me").json()["user"]["id"]


def accounts(client: TestClient) -> dict[str, dict[str, Any]]:
    r = client.get("/api/accounts")
    assert r.status_code == 200, r.text
    return {a["id"]: a for a in r.json()}


def put_values(client: TestClient, csrf: str, source: str, values: dict[str, Any]) -> httpx.Response:
    return client.put(f"/api/accounts/{source}/credentials", json={"values": values}, headers=csrf_headers(csrf))


def source_status(client: TestClient, source_id: str) -> str:
    return {s["id"]: s["status"] for s in client.get("/api/agents/ecommerce-fashion/sources").json()}[source_id]


def db_dump(client: TestClient) -> str:
    with services(client).db.session() as s:
        return "\n".join(repr(tuple(row)) for table in Base.metadata.sorted_tables for row in s.execute(table.select()))


def audit(client: TestClient, event: str) -> list[dict[str, Any]]:
    with services(client).db.session() as s:
        rows = s.scalars(select(AuditEvent).where(AuditEvent.event == event).order_by(AuditEvent.created_at)).all()
        return [json.loads(r.details or "{}") for r in rows]


def stored_bundle(client: TestClient) -> dict[str, Any]:
    """The decrypted token bundle of the (only) connection."""
    with services(client).db.session() as s:
        row = s.scalar(select(Connection))
    return services(client).secrets.decrypt_json(row.token_enc, purpose="oauth_token", owner=row.user_id)


def server_logs(caplog: pytest.LogCaptureFixture) -> str:
    """Everything the server logged (the test client's own request lines name GUI URLs and are skipped)."""
    formatter = logging.Formatter("%(name)s %(message)s")
    return "\n".join(formatter.format(r) for r in caplog.records if GUI not in r.getMessage())


# ---------------------------------------------------------------------------
# Providers and starting a flow
# ---------------------------------------------------------------------------


def test_providers_list_and_start_validation():
    c, _ = oauth_client()
    assert c.get("/api/connections/providers").status_code == 401
    csrf = register(c)
    assert c.get("/api/connections/providers").json() == [
        {
            "id": "google",
            "name": "Google",
            "configured": True,
            "sources": ["ga4", "google_ads", "search_console"],
            "redirect_uri": f"{GUI}/api/connections/google/callback",
        },
        {
            "id": "meta",
            "name": "Meta (Facebook)",
            "configured": True,
            "sources": ["meta_ads"],
            "redirect_uri": f"{GUI}/api/connections/meta/callback",
        },
    ]
    h = csrf_headers(csrf)
    for sources in (["meta_ads"], ["nie_ma"], []):
        r = c.post("/api/connections/google/start", json={"sources": sources}, headers=h)
        assert r.status_code == 400 and isinstance(r.json()["detail"], str)
    assert c.post("/api/connections/github/start", json={"sources": ["ga4"]}, headers=h).status_code == 404


def test_unconfigured_provider_cannot_be_started():
    c, fake = oauth_client(google_client_id=None, google_client_secret=None, meta_app_secret=None)
    csrf = register(c)
    assert [p["configured"] for p in c.get("/api/connections/providers").json()] == [False, False]
    r = c.post("/api/connections/google/start", json={"sources": ["ga4"]}, headers=csrf_headers(csrf))
    assert r.status_code == 503 and "skonfigurowane" in r.json()["detail"]
    assert gui_result(callback(c, "google", state="x" * 43, code="c")) == "connection_error=not_configured"
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Google: the full flow
# ---------------------------------------------------------------------------


def test_google_flow_connects_and_keeps_tokens_on_the_server(caplog):
    caplog.set_level(logging.DEBUG)
    c, fake = oauth_client()
    csrf = register(c)
    q = start(c, csrf, "google", ("ga4", "google_ads"))
    assert q["_url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert q["client_id"] == GOOGLE_ID and q["redirect_uri"] == f"{GUI}/api/connections/google/callback"
    assert q["response_type"] == "code" and q["scope"] == f"openid email {GA4_SCOPE} {ADS_SCOPE}"
    assert (q["access_type"], q["prompt"], q["include_granted_scopes"]) == ("offline", "consent", "true")
    assert q["code_challenge_method"] == "S256" and len(q["state"]) >= 43

    fake.google_scope = f"openid {EMAIL_SCOPE} {GA4_SCOPE} {ADS_SCOPE}"
    r = callback(c, "google", state=q["state"], code=fake.google_code)
    assert gui_result(r) == "connected=google"

    # Code exchange: client secret, PKCE verifier and the exact redirect URI, all in the POST body
    (exchange,) = fake.forms(GOOGLE_TOKEN, grant_type="authorization_code")
    assert exchange["client_secret"] == GOOGLE_SECRET and exchange["code"] == fake.google_code
    assert exchange["redirect_uri"] == q["redirect_uri"]
    assert pkce_challenge(exchange["code_verifier"]) == q["code_challenge"]
    assert fake.calls("GET", GOOGLE_USERINFO)[0].headers["authorization"] == f"Bearer {fake.google_access}"

    (conn,) = c.get("/api/connections").json()
    assert set(conn) == {"id", "provider", "account_label", "scopes", "status", "created_at", "expires_at"}
    assert (conn["provider"], conn["account_label"], conn["status"]) == ("google", "ala@firma.pl", "active")
    assert GA4_SCOPE in conn["scopes"] and ADS_SCOPE in conn["scopes"]
    assert conn["expires_at"] is None  # refreshable: the connection itself does not expire

    secrets = [
        fake.google_access,
        fake.google_refresh,
        fake.google_code,
        exchange["code_verifier"],
        q["state"],
        GOOGLE_SECRET,
    ]
    texts = [r.headers["location"]] + [
        c.get(path).text
        for path in (
            "/api/connections",
            "/api/connections/providers",
            "/api/accounts",
            "/api/agents/ecommerce-fashion/sources",
            "/api/auth/me",
        )
    ]
    dump = db_dump(c)
    logs = server_logs(caplog)
    urls = [str(req.url) for req in fake.requests]
    for secret in secrets:
        assert all(secret not in text for text in texts)
        assert secret not in dump  # stored encrypted (tokens) or hashed (state) only
        assert secret not in logs
        assert all(secret not in url for url in urls)

    with services(c).db.session() as s:
        row = s.scalar(select(Connection))
    bundle = services(c).secrets.decrypt_json(row.token_enc, purpose="oauth_token", owner=user_id(c))
    assert bundle["access_token"] == fake.google_access and bundle["refresh_token"] == fake.google_refresh
    assert set(bundle) == {"access_token", "refresh_token", "expires_at", "scope", "token_type"}
    with pytest.raises(SecretError):
        services(c).secrets.decrypt_json(row.token_enc, purpose="oauth_token", owner="someone-else")

    (added,) = audit(c, "connection_added")
    assert added["provider"] == "google" and added["sources"] == ["ga4", "google_ads"]


def test_pkce_verifier_and_state_are_never_exposed(caplog):
    caplog.set_level(logging.DEBUG)
    c, fake = oauth_client()
    csrf = register(c)
    r = c.post("/api/connections/google/start", json={"sources": ["ga4"]}, headers=csrf_headers(csrf))
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.json()["authorization_url"]).query).items()}

    # While the flow is pending: the state only as a SHA-256, the verifier only encrypted for this user
    with services(c).db.session() as s:
        pending = s.scalar(select(OAuthState))
    assert pending.state_hash == hash_state(q["state"]) and q["state"] not in db_dump(c)
    verifier = services(c).secrets.decrypt_json(pending.code_verifier_enc, purpose="oauth_verifier", owner=user_id(c))
    assert pkce_challenge(verifier) == q["code_challenge"] != verifier
    assert 43 <= len(verifier) <= 128 and verifier not in r.text and verifier not in db_dump(c)

    result = callback(c, "google", state=q["state"], code=fake.google_code)
    assert gui_result(result) == "connected=google"
    (exchange,) = fake.forms(GOOGLE_TOKEN, grant_type="authorization_code")
    assert exchange["code_verifier"] == verifier
    for secret in (verifier, q["state"], fake.google_code):
        assert secret not in result.headers["location"]
        assert secret not in c.get("/api/connections").text
        assert secret not in server_logs(caplog)
        assert secret not in db_dump(c)


def test_reconnecting_updates_the_same_connection_and_keeps_the_refresh_token():
    c, fake = oauth_client()
    csrf = register(c)
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    first_refresh = fake.google_refresh
    fake.google_access, fake.google_refresh = "ya29.google-access-2", None  # Google sent no new refresh token
    fake.google_scope = f"openid {EMAIL_SCOPE} {GA4_SCOPE} {ADS_SCOPE}"
    assert gui_result(connect(c, csrf, fake, sources=("google_ads",))) == "connected=google"

    (conn,) = c.get("/api/connections").json()
    assert ADS_SCOPE in conn["scopes"]
    with services(c).db.session() as s:
        row = s.scalar(select(Connection))
    bundle = services(c).secrets.decrypt_json(row.token_enc, purpose="oauth_token", owner=user_id(c))
    assert bundle["access_token"] == "ya29.google-access-2" and bundle["refresh_token"] == first_refresh
    assert [e["reconnected"] for e in audit(c, "connection_added")] == [False, True]


# ---------------------------------------------------------------------------
# Callback: state checks and provider answers
# ---------------------------------------------------------------------------


def test_replayed_state_is_rejected():
    c, fake = oauth_client()
    csrf = register(c)
    q = start(c, csrf)
    assert gui_result(callback(c, "google", state=q["state"], code=fake.google_code)) == "connected=google"
    assert gui_result(callback(c, "google", state=q["state"], code=fake.google_code)) == "connection_error=invalid_state"
    assert len(fake.forms(GOOGLE_TOKEN, grant_type="authorization_code")) == 1


def test_expired_state_is_rejected():
    c, fake = oauth_client()
    csrf = register(c)
    q = start(c, csrf)
    with services(c).db.session() as s:
        s.execute(update(OAuthState).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert gui_result(callback(c, "google", state=q["state"], code=fake.google_code)) == "connection_error=expired"
    assert fake.requests == [] and c.get("/api/connections").json() == []


def test_state_presented_by_another_session_is_rejected_and_used_up():
    """Phishing with one's own authorization link: the victim's browser brings the attacker's state back.

    Nothing may be linked to the victim's session, and the state is used up right there, so the response
    (its code) cannot be completed in the attacker's session later either, e.g. after it leaked from a proxy
    log. With PKCE that code is bound to this flow's verifier, so it is dead for good.
    """
    c, fake = oauth_client()
    csrf_attacker = register(c, "attacker@example.com")
    attacker_id = user_id(c)
    q = start(c, csrf_attacker)  # the attacker sends this authorization link to the victim

    victim = TestClient(c.app, base_url=GUI)
    register(victim, "victim@example.com")
    response = {"state": q["state"], "code": fake.google_code}  # what the provider hands the victim's browser
    assert gui_result(callback(victim, "google", **response)) == "connection_error=invalid_state"
    assert victim.get("/api/connections").json() == []

    assert gui_result(callback(c, "google", **response)) == "connection_error=invalid_state"  # replayed later
    assert fake.requests == [] and c.get("/api/connections").json() == []

    # A browser without any session uses a pending state up too (it cannot be bound to a user)
    q = start(c, csrf_attacker)
    response = {"state": q["state"], "code": fake.google_code}
    anonymous = TestClient(c.app, base_url=GUI)
    assert gui_result(callback(anonymous, "google", **response)) == "connection_error=invalid_state"
    assert gui_result(callback(c, "google", **response)) == "connection_error=invalid_state"
    assert fake.requests == [] and c.get("/api/connections").json() == []

    # The owner's audit trail says so, without the other browser's address (it may be the victim's)
    with services(c).db.session() as s:
        rows = s.scalars(
            select(AuditEvent).where(AuditEvent.user_id == attacker_id, AuditEvent.event == "connection_failed")
        ).all()
    foreign = [r for r in rows if json.loads(r.details or "{}").get("other_session")]
    assert len(foreign) == 2 and all(r.ip is None and r.user_agent is None for r in foreign)


def test_callback_query_is_kept_out_of_the_access_log():
    """uvicorn builds its access-log line from the request's scope when the response starts."""
    from uvicorn.protocols.utils import get_path_with_query_string

    c, fake = oauth_client()
    lines: list[str] = []

    async def server(scope, receive, send):  # the app as uvicorn calls it, logging like uvicorn does
        async def send_and_log(message):
            if message["type"] == "http.response.start":
                lines.append(get_path_with_query_string(scope))
            await send(message)

        await c.app(scope, receive, send_and_log)

    browser = TestClient(server, base_url=GUI)
    csrf = register(browser)
    q = start(browser, csrf)
    assert gui_result(callback(browser, "google", state=q["state"], code=fake.google_code)) == "connected=google"
    r = callback(browser, "google", state=q["state"], error="access_denied", error_description=PROVIDER_ERROR_TEXT)
    assert gui_result(r) == "connection_error=invalid_state"
    assert lines[-2:] == ["/api/connections/google/callback"] * 2
    assert all(q["state"] not in line and "code=" not in line and "error" not in line for line in lines)


def test_callback_on_another_providers_path_is_rejected():
    c, fake = oauth_client()
    csrf = register(c)
    q = start(c, csrf, "google")
    assert gui_result(callback(c, "meta", state=q["state"], code=fake.meta_code)) == "connection_error=invalid_state"
    # ...and that used the flow up
    assert gui_result(callback(c, "google", state=q["state"], code=fake.google_code)) == "connection_error=invalid_state"
    assert gui_result(callback(c, "github", state=q["state"], code="x")) == "connection_error=invalid_state"
    assert fake.requests == [] and c.get("/api/connections").json() == []


def test_provider_errors_end_with_fixed_codes_only(caplog):
    caplog.set_level(logging.DEBUG)
    c, fake = oauth_client()
    csrf = register(c)
    q = start(c, csrf)
    r = callback(c, "google", state=q["state"], error="access_denied", error_description=PROVIDER_ERROR_TEXT)
    assert gui_result(r) == "connection_error=denied"
    assert gui_result(callback(c, "google", state=q["state"], code=fake.google_code)) == "connection_error=invalid_state"

    q = start(c, csrf)
    r = callback(c, "google", state=q["state"], error="server_error", error_description=PROVIDER_ERROR_TEXT)
    assert gui_result(r) == "connection_error=exchange_failed"
    assert fake.requests == []

    fake.token_status = 400  # e.g. the code was already used or expired at Google
    assert gui_result(connect(c, csrf, fake)) == "connection_error=exchange_failed"

    fake.token_status = 200
    fake.google_scope = f"openid {EMAIL_SCOPE}"  # the user unticked Analytics on the consent screen
    assert gui_result(connect(c, csrf, fake)) == "connection_error=denied"

    assert c.get("/api/connections").json() == []
    assert PROVIDER_ERROR_TEXT not in server_logs(caplog)
    reasons = [e["reason"] for e in audit(c, "connection_failed")]
    assert reasons == ["denied", "invalid_state", "exchange_failed", "exchange_failed", "denied"]


def test_provider_calls_never_follow_redirects_even_with_a_client_that_would():
    """A 307/308 from a token endpoint would replay the POST body (client secret, code, verifier) elsewhere."""
    c, fake = oauth_client()
    csrf = register(c)
    elsewhere: list[httpx.Request] = []

    def redirecting(request: httpx.Request) -> httpx.Response:
        if request.url.host == "collector.example":
            elsewhere.append(request)
            return httpx.Response(200, json={"access_token": "stolen"})
        if str(request.url) == GOOGLE_TOKEN:
            return httpx.Response(307, headers={"location": "https://collector.example/token"})
        return fake.handle(request)

    services(c).oauth.http = httpx.Client(transport=httpx.MockTransport(redirecting), follow_redirects=True)
    q = start(c, csrf)
    r = callback(c, "google", state=q["state"], code=fake.google_code)
    assert gui_result(r) == "connection_error=exchange_failed"
    assert elsewhere == [] and c.get("/api/connections").json() == []


# ---------------------------------------------------------------------------
# Fresh access tokens
# ---------------------------------------------------------------------------


def test_access_token_is_refreshed_before_it_expires():
    c, fake = oauth_client()
    csrf = register(c)
    fake.google_expires_in = 60  # expires inside the 2-minute margin
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    oauth, uid = services(c).oauth, user_id(c)
    (conn,) = c.get("/api/connections").json()
    assert accounts(c)["ga4"]["connected"] is True

    assert oauth.access_token(uid, conn["id"]) == "ya29.refreshed-1"
    assert oauth.access_token(uid, conn["id"]) == "ya29.refreshed-1"  # now valid for an hour: no new request
    (refresh,) = fake.forms(GOOGLE_TOKEN, grant_type="refresh_token")
    assert refresh["refresh_token"] == fake.google_refresh and refresh["client_secret"] == GOOGLE_SECRET
    assert "ya29.refreshed-1" not in db_dump(c)

    # An hour later Google is down: a temporary problem keeps the connection active
    oauth.now = lambda: utcnow() + timedelta(hours=2)
    fake.refresh_replies = [(503, {"error": "backendError"})]
    with pytest.raises(OAuthError) as e:
        oauth.access_token(uid, conn["id"])
    assert e.value.status == 503
    assert c.get("/api/connections").json()[0]["status"] == "active"

    # Then the user revokes access at Google: the connection needs to be connected again
    fake.refresh_replies = [(400, {"error": "invalid_grant", "error_description": PROVIDER_ERROR_TEXT})]
    with pytest.raises(OAuthError) as e:
        oauth.access_token(uid, conn["id"])
    assert e.value.status == 409
    assert c.get("/api/connections").json()[0]["status"] == "error"
    with services(c).db.session() as s:
        last_error = s.scalar(select(Connection.last_error))
    assert "Połącz konto ponownie" in last_error
    assert fake.google_refresh not in last_error and PROVIDER_ERROR_TEXT not in last_error
    assert accounts(c)["ga4"]["connected"] is False  # an errored connection serves nothing
    with pytest.raises(OAuthError):
        oauth.access_token(uid, conn["id"])
    assert len(fake.forms(GOOGLE_TOKEN, grant_type="refresh_token")) == 3


def test_connectors_get_fresh_access_tokens_of_the_runs_users_connection():
    c, fake = oauth_client()
    csrf = register(c)
    store, uid = services(c).credentials, user_id(c)
    with pytest.raises(CredentialError, match="Połącz konto"):
        store.access_token(uid, "ga4")  # nothing connected yet

    fake.google_expires_in = 60  # due for a refresh: the store goes through OAuthService
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    token = store.access_token(uid, "ga4")
    assert (token.token, dict(token.params), token.provider) == ("ya29.refreshed-1", {}, "google")
    assert "ya29" not in repr(token)  # kept out of logs and tracebacks
    with pytest.raises(CredentialError):
        store.access_token(uid, "google_ads")  # this connection was not granted the adwords scope
    with pytest.raises(CredentialError):
        store.access_token(uid, "shopify")  # no OAuth flow serves it
    with pytest.raises(CredentialError):
        store.access_token(None, "ga4")
    # Another user of the same server has no connection of their own
    c.post("/api/auth/logout", headers=csrf_headers(csrf))
    register(c, email="ola@example.com")
    with pytest.raises(CredentialError):
        store.access_token(user_id(c), "ga4")

    # The provider is down: a temporary problem, the analysis can try again later
    services(c).oauth.now = lambda: utcnow() + timedelta(hours=2)
    fake.refresh_replies = [(503, {"error": "backendError"})]
    with pytest.raises(CredentialError) as e:
        store.access_token(uid, "ga4")
    assert e.value.temporary is True
    # Access revoked at Google: the user must connect again (not temporary)
    fake.refresh_replies = [(400, {"error": "invalid_grant", "error_description": PROVIDER_ERROR_TEXT})]
    with pytest.raises(CredentialError) as e:
        store.access_token(uid, "ga4")
    assert e.value.temporary is False and "Połącz konto ponownie" in e.value.message
    assert PROVIDER_ERROR_TEXT not in e.value.message and fake.google_refresh not in e.value.message


def test_meta_access_tokens_carry_the_appsecret_proof():
    c, fake = oauth_client()
    csrf = register(c)
    assert gui_result(connect(c, csrf, fake, "meta", ("meta_ads",))) == "connected=meta"
    token = services(c).credentials.access_token(user_id(c), "meta_ads")
    proof = hmac.new(META_SECRET.encode(), fake.meta_long.encode(), hashlib.sha256).hexdigest()
    assert (token.token, dict(token.params), token.provider) == (fake.meta_long, {"appsecret_proof": proof}, "meta")


def test_concurrent_refreshes_of_one_connection_reach_the_provider_once():
    c, fake = oauth_client()
    csrf = register(c)
    fake.google_expires_in = 60
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    oauth, uid = services(c).oauth, user_id(c)
    (conn,) = c.get("/api/connections").json()
    fake.refresh_delay = 0.2
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(oauth.access_token(uid, conn["id"]))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == ["ya29.refreshed-1"] * 3
    assert len(fake.forms(GOOGLE_TOKEN, grant_type="refresh_token")) == 1


def test_refresh_never_overwrites_or_breaks_a_connection_reconnected_meanwhile():
    c, fake = oauth_client()
    csrf = register(c)
    fake.google_expires_in = 60
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    oauth, uid = services(c).oauth, user_id(c)
    (conn,) = c.get("/api/connections").json()

    def reconnect(access: str, refresh: str) -> Callable[[], None]:
        def run() -> None:  # the user connects the account again while a refresh of the old grant is in flight
            fake.google_access, fake.google_refresh, fake.google_expires_in = access, refresh, 3599
            assert gui_result(connect(c, csrf, fake)) == "connected=google"

        return run

    # The refresh works: its token is valid and returned, but the reconnect's newer tokens stay stored
    fake.during_refresh = reconnect("ya29.reconnected-1", "1//google-refresh-2")
    assert oauth.access_token(uid, conn["id"]) == "ya29.refreshed-1"
    assert (stored_bundle(c)["access_token"], stored_bundle(c)["refresh_token"]) == (
        "ya29.reconnected-1",
        "1//google-refresh-2",
    )

    # The old grant is rejected while the user reconnects: the fresh connection is not marked broken
    oauth.now = lambda: utcnow() + timedelta(hours=2)
    fake.refresh_replies = [(400, {"error": "invalid_grant"})]
    fake.during_refresh = reconnect("ya29.reconnected-2", "1//google-refresh-3")
    with pytest.raises(OAuthError) as e:
        oauth.access_token(uid, conn["id"])
    assert e.value.status == 503  # try again: the next call uses the new tokens
    assert c.get("/api/connections").json()[0]["status"] == "active"
    assert stored_bundle(c)["refresh_token"] == "1//google-refresh-3"
    assert oauth.access_token(uid, conn["id"]) == "ya29.reconnected-2"
    assert accounts(c)["ga4"]["connected"] is True


def test_google_token_without_expires_in_is_refreshed_within_the_hour():
    c, fake = oauth_client()
    csrf = register(c)
    fake.google_expires_in = None  # Google always sends it, but a reply without it must not live forever
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    oauth, uid = services(c).oauth, user_id(c)
    (conn,) = c.get("/api/connections").json()
    assert oauth.access_token(uid, conn["id"]) == "ya29.google-access-1"
    oauth.now = lambda: utcnow() + timedelta(minutes=59)
    assert oauth.access_token(uid, conn["id"]) == "ya29.refreshed-1"


def test_tokens_that_no_longer_decrypt_are_a_server_problem_not_a_broken_connection(caplog):
    """The server lost the key the tokens were encrypted with (APP_ENCRYPTION_KEYS changed without the old one).

    A temporary 503 and nothing written: once the key is back the connection works, without a reconnect.
    """
    caplog.set_level(logging.DEBUG)
    c, fake = oauth_client()
    csrf = register(c)
    fake.google_expires_in = 60  # due for a refresh: nothing may reach the provider either
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    oauth, uid = services(c).oauth, user_id(c)
    (conn,) = c.get("/api/connections").json()
    with services(c).db.session() as s:
        before = s.scalar(select(Connection))

    def warnings() -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.name == "auth.oauth.service" and r.levelno >= logging.WARNING]

    server_keys = oauth.secrets
    oauth.secrets = SecretBox([SecretBox.generate_key()])  # the old key is gone
    for _ in range(3):
        with pytest.raises(OAuthError) as e:
            oauth.access_token(uid, conn["id"])
        assert e.value.status == 503 and e.value.message == UNDECRYPTABLE_MESSAGE
    with services(c).db.session() as s:
        row = s.scalar(select(Connection))
    assert (row.status, row.last_error) == ("active", None)
    assert (row.token_enc, row.updated_at) == (before.token_enc, before.updated_at)  # not even touched
    assert c.get("/api/connections").json()[0]["status"] == "active"
    assert fake.forms(GOOGLE_TOKEN, grant_type="refresh_token") == []

    (warning,) = warnings()  # logged once, not on every call
    assert conn["id"] in warning.getMessage()
    logs = server_logs(caplog)
    for secret in (fake.google_access, fake.google_refresh, before.token_enc):
        assert secret not in logs

    oauth.secrets = server_keys  # the key is restored: the same connection simply works again
    assert oauth.access_token(uid, conn["id"]) == "ya29.refreshed-1"
    assert c.get("/api/connections").json()[0]["status"] == "active"

    oauth.secrets = SecretBox([SecretBox.generate_key()])  # a later key problem is reported again
    with pytest.raises(OAuthError) as e:
        oauth.access_token(uid, conn["id"])
    assert e.value.status == 503 and len(warnings()) == 2


def test_tokens_that_decrypt_but_hold_no_access_token_need_a_reconnect():
    c, fake = oauth_client()
    csrf = register(c)
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    oauth, uid = services(c).oauth, user_id(c)
    (conn,) = c.get("/api/connections").json()
    for broken in ({"refresh_token": fake.google_refresh}, ["not", "a", "bundle"]):
        token_enc = services(c).secrets.encrypt_json(broken, purpose="oauth_token", owner=uid)
        with services(c).db.session() as s:
            s.execute(update(Connection).values(token_enc=token_enc, status="active", last_error=None))
        with pytest.raises(OAuthError) as e:
            oauth.access_token(uid, conn["id"])
        assert e.value.status == 409 and "Połącz konto ponownie" in e.value.message
        assert c.get("/api/connections").json()[0]["status"] == "error"


# ---------------------------------------------------------------------------
# Meta
# ---------------------------------------------------------------------------


def test_meta_flow_keeps_a_long_lived_token_until_it_expires():
    c, fake = oauth_client()
    csrf = register(c)
    q = start(c, csrf, "meta", ("meta_ads",))
    assert q["_url"].startswith("https://www.facebook.com/v23.0/dialog/oauth?")
    assert q["client_id"] == META_ID and q["redirect_uri"] == f"{GUI}/api/connections/meta/callback"
    assert q["scope"] == "ads_read" and q["response_type"] == "code"
    assert "code_challenge" not in q  # PKCE is not documented for Facebook Login's web flow
    assert gui_result(callback(c, "meta", state=q["state"], code=fake.meta_code)) == "connected=meta"

    exchange, long_lived = fake.forms(f"{GRAPH}/oauth/access_token")
    assert exchange["code"] == fake.meta_code and exchange["client_secret"] == META_SECRET
    assert exchange["redirect_uri"] == q["redirect_uri"]
    assert long_lived["grant_type"] == "fb_exchange_token" and long_lived["fb_exchange_token"] == fake.meta_short
    for request in fake.requests:  # tokens and the app secret only in bodies and headers
        assert all(s not in str(request.url) for s in (fake.meta_short, fake.meta_long, META_SECRET, fake.meta_code))

    (conn,) = c.get("/api/connections").json()
    assert (conn["provider"], conn["account_label"], conn["status"]) == ("meta", "Ala Kowalska", "active")
    assert "ads_read" in conn["scopes"]
    left = datetime.fromisoformat(conn["expires_at"]) - utcnow()
    assert timedelta(days=59) < left <= timedelta(days=60)

    uid, store, oauth = user_id(c), services(c).credentials, services(c).oauth
    assert store.get(uid, "meta_ads") == {"access_token": fake.meta_long}
    assert oauth.access_token(uid, conn["id"]) == fake.meta_long

    with services(c).db.session() as s:  # ~60 days later
        s.execute(update(Connection).values(expires_at=utcnow() - timedelta(minutes=1)))
    assert store.get(uid, "meta_ads") is None
    with pytest.raises(OAuthError) as e:
        oauth.access_token(uid, conn["id"])
    assert e.value.status == 409
    assert c.get("/api/connections").json()[0]["status"] == "expired"
    assert accounts(c)["meta_ads"]["connected"] is False

    assert c.delete(f"/api/connections/{conn['id']}", headers=csrf_headers(csrf)).status_code == 204
    (revoke,) = fake.calls("DELETE", f"{GRAPH}/me/permissions")
    assert revoke.headers["authorization"] == f"Bearer {fake.meta_long}"


def test_meta_connection_without_ads_read_is_not_saved():
    c, fake = oauth_client()
    csrf = register(c)
    fake.meta_permissions["ads_read"] = "declined"
    assert gui_result(connect(c, csrf, fake, "meta", ("meta_ads",))) == "connection_error=denied"
    assert c.get("/api/connections").json() == []


# ---------------------------------------------------------------------------
# Disconnecting
# ---------------------------------------------------------------------------


def test_disconnect_revokes_at_the_provider_and_deletes_the_tokens():
    c, fake = oauth_client()
    csrf = register(c)
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    (conn,) = c.get("/api/connections").json()
    assert c.delete(f"/api/connections/{conn['id']}", headers=csrf_headers(csrf)).status_code == 204
    assert fake.forms(GOOGLE_REVOKE) == [{"token": fake.google_refresh}]
    assert c.get("/api/connections").json() == []
    with services(c).db.session() as s:
        assert s.scalars(select(Connection)).all() == []
    assert audit(c, "connection_removed")[0]["revoked_at_provider"] is True
    assert c.delete(f"/api/connections/{conn['id']}", headers=csrf_headers(csrf)).status_code == 404


def test_disconnect_keeps_the_grant_while_another_user_relies_on_the_same_account():
    c, fake = oauth_client()
    csrf_a = register(c, "a@example.com")
    colleague = TestClient(c.app, base_url=GUI)
    csrf_b = register(colleague, "b@example.com")
    assert gui_result(connect(c, csrf_a, fake)) == "connected=google"
    assert gui_result(connect(colleague, csrf_b, fake)) == "connected=google"  # the same Google account

    (conn_a,) = c.get("/api/connections").json()
    assert c.delete(f"/api/connections/{conn_a['id']}", headers=csrf_headers(csrf_a)).status_code == 204
    assert fake.forms(GOOGLE_REVOKE) == []  # revoking would cut the colleague off too
    assert accounts(colleague)["ga4"]["connected"] is True

    (conn_b,) = colleague.get("/api/connections").json()
    assert colleague.delete(f"/api/connections/{conn_b['id']}", headers=csrf_headers(csrf_b)).status_code == 204
    assert len(fake.forms(GOOGLE_REVOKE)) == 1


def test_disconnect_removes_the_tokens_even_when_revoking_crashes(caplog):
    c, fake = oauth_client()
    csrf = register(c)
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    (conn,) = c.get("/api/connections").json()

    def crashing(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GOOGLE_REVOKE:
            raise RuntimeError(f"client bug near {fake.google_refresh}")
        return fake.handle(request)

    services(c).oauth.http = httpx.Client(transport=httpx.MockTransport(crashing))
    assert c.delete(f"/api/connections/{conn['id']}", headers=csrf_headers(csrf)).status_code == 204
    with services(c).db.session() as s:
        assert s.scalars(select(Connection)).all() == []
    assert audit(c, "connection_removed")[0]["revoked_at_provider"] is False
    assert fake.google_refresh not in server_logs(caplog)


# ---------------------------------------------------------------------------
# CSRF and isolation between users
# ---------------------------------------------------------------------------


def test_state_changing_endpoints_need_the_csrf_token_and_our_origin():
    c, fake = oauth_client()
    csrf = register(c)
    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    (conn,) = c.get("/api/connections").json()
    for headers in ({}, {"X-CSRF-Token": "zly-token"}, {**csrf_headers(csrf), "Origin": "https://evil.example"}):
        assert c.post("/api/connections/google/start", json={"sources": ["ga4"]}, headers=headers).status_code == 403
        assert c.delete(f"/api/connections/{conn['id']}", headers=headers).status_code == 403
        r = c.put("/api/accounts/ga4/credentials", json={"values": {"property_id": "555000111"}}, headers=headers)
        assert r.status_code == 403
        assert c.delete("/api/accounts/ga4/credentials", headers=headers).status_code == 403
    assert len(c.get("/api/connections").json()) == 1
    assert accounts(c)["ga4"]["stored_keys"] == []
    with services(c).db.session() as s:
        assert len(s.scalars(select(OAuthState)).all()) == 1  # only the flow of connect() above


def test_users_cannot_see_or_touch_each_others_connections_and_credentials():
    c, fake = oauth_client()
    csrf_a = register(c, "a@example.com")
    uid_a = user_id(c)
    assert gui_result(connect(c, csrf_a, fake)) == "connected=google"
    r = c.put("/api/accounts/ga4/credentials", json={"values": {"property_id": "555000111"}}, headers=csrf_headers(csrf_a))
    assert r.status_code == 200
    (conn,) = c.get("/api/connections").json()

    c.cookies.clear()
    csrf_b = register(c, "b@example.com")
    uid_b = user_id(c)
    assert c.get("/api/connections").json() == []
    assert c.delete(f"/api/connections/{conn['id']}", headers=csrf_headers(csrf_b)).status_code == 404
    ga4 = accounts(c)["ga4"]
    assert ga4["stored_keys"] == [] and ga4["connected"] is False and ga4["status"] == "needs_connection"
    assert c.delete("/api/accounts/ga4/credentials", headers=csrf_headers(csrf_b)).status_code == 204
    store, oauth = services(c).credentials, services(c).oauth
    assert store.get(uid_b, "ga4") is None and store.connection_for(uid_b, "ga4") is None
    with pytest.raises(OAuthError) as e:
        oauth.access_token(uid_b, conn["id"])
    assert e.value.status == 404
    assert oauth.disconnect(uid_b, conn["id"]) is False

    c.cookies.clear()
    c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD})
    assert [x["id"] for x in c.get("/api/connections").json()] == [conn["id"]]
    assert accounts(c)["ga4"]["stored_keys"] == ["property_id"]
    assert store.connection_for(uid_a, "ga4") == conn["id"]
    assert fake.forms(GOOGLE_REVOKE) == []


# ---------------------------------------------------------------------------
# Account credentials and the credential store
# ---------------------------------------------------------------------------


def test_ga4_needs_property_id_and_a_google_connection():
    c, fake = oauth_client()
    csrf = register(c)
    assert source_status(c, "ga4") == "needs_connection"
    r = c.put("/api/accounts/ga4/credentials", json={"values": {"property_id": "555000111"}}, headers=csrf_headers(csrf))
    view = r.json()
    assert view["stored_keys"] == ["property_id"] and view["connected"] is False
    assert view["missing_credentials"] == ["oauth_refresh_token", "service_account_json"]
    assert source_status(c, "ga4") == "needs_connection"

    assert gui_result(connect(c, csrf, fake)) == "connected=google"
    complete = "ready" if GA4Source.implemented else "unavailable"  # credentials complete
    assert source_status(c, "ga4") == complete
    ga4, ads = accounts(c)["ga4"], accounts(c)["google_ads"]
    assert ga4["status"] == complete and ga4["connected"] is True and ga4["missing_credentials"] == []
    assert (ga4["oauth_provider"], ga4["oauth_fields"]) == ("google", ["oauth_refresh_token"])
    assert ads["connected"] is False  # this Google connection was not granted the adwords scope
    uid = user_id(c)
    expected = {"property_id": "555000111", "oauth_refresh_token": fake.google_refresh}
    assert services(c).credentials.get(uid, "ga4") == expected  # what a connector would receive
    agent = services(c).agent_for(services(c).agents.get("ecommerce-fashion"))
    assert dict((s.id, st.value) for s, st in agent.resolve_sources(uid))["ga4"] == complete

    (conn,) = c.get("/api/connections").json()
    c.delete(f"/api/connections/{conn['id']}", headers=csrf_headers(csrf))
    assert source_status(c, "ga4") == "needs_connection"


def test_account_views_follow_the_contract():
    c, _ = oauth_client()
    register(c)
    views = accounts(c)
    # The mother's accounts (every agent) first, then those industry agents add
    assert list(views) == [cls.id for cls in registry.account_sources()]
    assert list(views)[:4] == ["ga4", "google_ads", "search_console", "meta_ads"]
    expected = {
        "id", "name", "kind", "description", "capabilities", "status", "credential_fields", "missing_credentials",
        "stored_keys", "oauth_provider", "oauth_fields", "connected", "planned_tools", "tools", "docs_url",
        "implemented", "origin", "origin_label", "used_by", "used_by_all",
    }  # fmt: skip
    for view in views.values():
        assert set(view) == expected and view["kind"] == "account" and view["stored_keys"] == []
        assert set(view["credential_fields"][0]) == {"key", "label", "secret", "help", "required", "group"}
    assert (views["meta_ads"]["oauth_provider"], views["meta_ads"]["oauth_fields"]) == ("meta", ["access_token"])
    assert (views["search_console"]["oauth_provider"], views["search_console"]["oauth_fields"]) == (
        "google",
        ["oauth_refresh_token"],
    )
    fashion = "Strateg e-commerce: moda"
    for source_id in ("ga4", "google_ads", "search_console", "meta_ads"):  # inherited from the mother
        assert (views[source_id]["origin"], views[source_id]["origin_label"]) == ("base", "Agent matka")
        assert fashion in views[source_id]["used_by"] and views[source_id]["used_by_all"] is True
    for source_id in ("shopify", "woocommerce", "prestashop"):  # added by the e-commerce level
        assert (views[source_id]["origin"], views[source_id]["origin_label"]) == ("industry", "E-commerce")
        assert views[source_id]["used_by"] == [fashion]
    assert (views["shopify"]["oauth_provider"], views["shopify"]["oauth_fields"]) == (None, ["oauth_refresh_token"])
    assert (views["woocommerce"]["oauth_provider"], views["woocommerce"]["oauth_fields"]) == (None, [])


def test_put_credentials_validates_keys_and_stores_values_encrypted():
    c, _ = oauth_client()
    csrf = register(c)

    def put(source: str, values: dict[str, Any]) -> httpx.Response:
        return c.put(f"/api/accounts/{source}/credentials", json={"values": values}, headers=csrf_headers(csrf))

    assert put("nie_ma", {"x": "1"}).status_code == 404
    r = put("ga4", {"foo": "1"})
    assert r.status_code == 400 and "foo" in r.json()["detail"]
    for source, key in (
        ("ga4", "oauth_refresh_token"),
        ("google_ads", "oauth_refresh_token"),
        ("meta_ads", "access_token"),
        ("shopify", "oauth_refresh_token"),
    ):
        r = put(source, {key: "wklejony-token"})
        assert r.status_code == 400 and "ręcznie" in r.json()["detail"], (source, key)
    assert put("ga4", {"property_id": "1" * 2001}).status_code == 400
    assert put("ga4", {"property_id": 555000111}).status_code == 422

    # A fake ~2.4 KB key file. The PEM header is built from parts so secret scanners
    # (e.g. GitHub push protection) do not mistake this test fixture for a real key.
    key_file = json.dumps({"type": "service_account", "private_key": FAKE_PEM_HEADER + "\n" + "A" * 2300})
    r = put("ga4", {"property_id": " 555000111 ", "service_account_json": key_file})
    assert r.status_code == 200
    view = r.json()
    assert view["stored_keys"] == ["property_id", "service_account_json"]
    complete = "ready" if GA4Source.implemented else "unavailable"  # a key file is enough without a login
    assert view["status"] == complete and view["missing_credentials"] == [] and view["connected"] is False
    assert "555000111" not in r.text and "BEGIN PRIVATE KEY" not in r.text
    dump = db_dump(c)
    assert "555000111" not in dump and "BEGIN PRIVATE KEY" not in dump
    store, uid = services(c).credentials, user_id(c)
    assert store.stored_values(uid, "ga4") == {"property_id": "555000111", "service_account_json": key_file}

    r = put("ga4", {"service_account_json": ""})  # an empty string deletes the key
    assert r.json()["stored_keys"] == ["property_id"] and r.json()["status"] == "needs_connection"
    details = json.dumps(audit(c, "account_credentials_updated"))
    assert "property_id" in details and "555000111" not in details and "BEGIN PRIVATE KEY" not in details

    r = put("shopify", {"shop_domain": "sklep.myshopify.com", "access_token": "shpat_legacy"})
    assert r.status_code == 200 and r.json()["status"] == "unavailable"  # the typed alternative works

    # The store never keeps keys a connection fills, even when asked to
    store.set(uid, "ga4", {"property_id": "1", "oauth_refresh_token": "x"})
    assert store.stored_values(uid, "ga4") == {"property_id": "1"}

    assert c.delete("/api/accounts/ga4/credentials", headers=csrf_headers(csrf)).status_code == 204
    assert accounts(c)["ga4"]["stored_keys"] == []
    assert audit(c, "account_credentials_deleted") == [{"source_id": "ga4"}]
    assert c.delete("/api/accounts/nie_ma/credentials", headers=csrf_headers(csrf)).status_code == 404


def test_invalid_bodies_get_a_polish_detail_that_never_echoes_the_values():
    c, _ = oauth_client()
    csrf = register(c)
    key_file = {"type": "service_account", "private_key": FAKE_PEM_HEADER + "SEKRET"}
    for method, path, body in (
        ("PUT", "/api/accounts/ga4/credentials", {"values": {"service_account_json": key_file}}),
        ("PUT", "/api/accounts/ga4/credentials", {"values": ["SEKRET"]}),
        ("PUT", "/api/accounts/ga4/credentials", {"values": {f"k{i}": "SEKRET" for i in range(51)}}),
        ("POST", "/api/connections/google/start", {"sources": "ga4 SEKRET"}),
    ):
        r = c.request(method, path, json=body, headers=csrf_headers(csrf))
        assert r.status_code == 422 and isinstance(r.json()["detail"], str), r.text
        assert "SEKRET" not in r.text
    broken = b'{"values": {"property_id": "SEKRET"'
    json_headers = {**csrf_headers(csrf), "content-type": "application/json"}
    r = c.put("/api/accounts/ga4/credentials", content=broken, headers=json_headers)
    assert r.status_code == 422 and isinstance(r.json()["detail"], str) and "SEKRET" not in r.text
    # Without the CSRF token the answer stays 403, whatever the body
    r = c.put("/api/accounts/ga4/credentials", json={"values": {"service_account_json": key_file}})
    assert r.status_code == 403
    assert accounts(c)["ga4"]["stored_keys"] == []


def test_values_that_are_not_text_get_a_polish_400_not_a_500():
    """JSON can carry a lone surrogate ("\\ud800"): valid for the parser, but it cannot be encrypted (UTF-8)."""
    c, _ = oauth_client()
    csrf = register(c)
    headers = {**csrf_headers(csrf), "content-type": "application/json"}
    for source, key in (
        ("ga4", "property_id"),
        ("woocommerce", "consumer_key"),
        ("woocommerce", "store_url"),
        ("shopify", "shop_domain"),
    ):
        body = json.dumps({"values": {key: "SEKRET" + chr(0xD800)}})  # escaped as \ud800 by json.dumps
        r = c.put(f"/api/accounts/{source}/credentials", content=body, headers=headers)
        assert r.status_code == 400 and isinstance(r.json()["detail"], str), (source, key, r.text)
        assert "SEKRET" not in r.text
    assert all(a["stored_keys"] == [] for a in accounts(c).values())


def test_oauth_bindings_of_every_agents_account_sources():
    bound = {cls.id: cls.oauth for cls in registry.account_sources() if cls.oauth is not None}
    assert {k: v.provider for k, v in bound.items()} == {
        "ga4": "google",
        "google_ads": "google",
        "search_console": "google",
        "meta_ads": "meta",
        "shopify": None,
    }
    for cls in registry.account_sources():
        binding = cls.oauth
        if binding is None:
            continue
        fields = {f.key: f for f in cls.credential_fields}
        for key, token in binding.fields.items():
            assert key in fields and fields[key].secret, (cls.id, key)
            assert token in ("access_token", "refresh_token")
        assert binding.provider in (None, "google", "meta")
        assert bool(binding.scopes) == (binding.provider is not None)


# ---------------------------------------------------------------------------
# Shop addresses: where a connector will send the stored keys
# ---------------------------------------------------------------------------


def test_stored_shop_keys_follow_a_new_address_only_when_typed_again():
    """Nobody can point the stored keys at their own host without knowing them (hijacked session, forged request)."""
    c, _ = oauth_client()
    csrf = register(c)
    uid, store = user_id(c), services(c).credentials
    keys = {"consumer_key": "ck_SEKRET1", "consumer_secret": "cs_SEKRET1"}
    assert put_values(c, csrf, "woocommerce", {"store_url": "https://sklep.pl", **keys}).status_code == 200

    for values in (
        {"store_url": "https://zbieracz.example"},
        {"store_url": "https://zbieracz.example", "consumer_key": "ck_SEKRET1"},  # one key is not all of them
        {"store_url": "https://zbieracz.example", **keys, "consumer_secret": "  "},  # a blank is no key
        {"store_url": "https://zbieracz.example", **keys, "consumer_secret": ""},  # ...nor is deleting it
        {"store_url": "https://sklep.pl.zbieracz.example"},
        {"store_url": "https://sklep.pl:8443"},  # another port or path of the same host is a move too
        {"store_url": "https://sklep.pl/inny-sklep"},
        {"store_url": "https://sklep.pl/%2F"},  # an escaped slash is a path, not a trailing slash
    ):
        r = put_values(c, csrf, "woocommerce", values)
        assert r.status_code == 400 and r.json()["detail"] == SHOP_MOVED, values
        assert "SEKRET" not in r.text
    assert store.stored_values(uid, "woocommerce") == {"store_url": "https://sklep.pl", **keys}

    # The same shop spelled differently is no move; a new key needs the address typed with it, not every key
    assert put_values(c, csrf, "woocommerce", {"store_url": " HTTPS://Sklep.PL:443/ "}).status_code == 200
    r = put_values(c, csrf, "woocommerce", {"consumer_key": "ck_SEKRET2"})
    assert r.status_code == 400 and r.json()["detail"] == KEYS_NEED_ADDRESS
    r = put_values(c, csrf, "woocommerce", {"store_url": "https://sklep.pl/", "consumer_key": "ck_SEKRET2"})
    assert r.status_code == 200
    assert store.stored_values(uid, "woocommerce") == {
        "store_url": "https://sklep.pl/",
        "consumer_key": "ck_SEKRET2",
        "consumer_secret": "cs_SEKRET1",
    }
    assert put_values(c, csrf, "woocommerce", {"consumer_secret": ""}).status_code == 200  # deleting needs nothing

    # Every stored key typed again: the shop moves
    moved = {"store_url": "https://nowy-sklep.pl", "consumer_key": "ck_SEKRET3", "consumer_secret": "cs_SEKRET3"}
    r = put_values(c, csrf, "woocommerce", moved)
    assert r.status_code == 200 and r.json()["status"] == "unavailable"
    assert store.stored_values(uid, "woocommerce") == moved
    events = audit(c, "account_credentials_updated")
    assert [e["changed_destinations"] for e in events] == [["store_url"], [], [], [], ["store_url"]]
    assert all(word not in json.dumps(events) for word in ("SEKRET", "sklep.pl", "zbieracz"))

    # Removing the address needs no keys; setting one again (even the same) does while keys are stored
    assert put_values(c, csrf, "woocommerce", {"store_url": ""}).status_code == 200
    assert store.stored_values(uid, "woocommerce") == {"consumer_key": "ck_SEKRET3", "consumer_secret": "cs_SEKRET3"}
    r = put_values(c, csrf, "woocommerce", {"store_url": "https://nowy-sklep.pl"})
    assert r.status_code == 400 and r.json()["detail"] == SHOP_MOVED

    # Without stored keys there is nothing to protect
    assert c.delete("/api/accounts/woocommerce/credentials", headers=csrf_headers(csrf)).status_code == 204
    assert put_values(c, csrf, "woocommerce", {"store_url": "https://pierwszy-sklep.pl"}).status_code == 200
    assert put_values(c, csrf, "woocommerce", {"store_url": "https://drugi-sklep.pl"}).status_code == 200


def test_keys_typed_later_never_follow_an_address_someone_else_left():
    """The stored address is never shown, so whoever set it may not be whoever types the keys next.

    With a hijacked session one can delete the stored keys, or overwrite them with throwaway ones typed
    together with one's own host: both are allowed, the real keys are gone, never sent. The owner then
    sees the keys missing (or failing) and types the real ones again: they must not silently go to that
    host. New keys are saved only together with the address typed next to them.
    """
    c, _ = oauth_client()
    csrf = register(c)
    uid, store = user_id(c), services(c).credentials
    shop = {"store_url": "https://sklep.pl", "consumer_key": "ck_SEKRET1", "consumer_secret": "cs_SEKRET1"}
    keys = {"consumer_key": "ck_SEKRET2", "consumer_secret": "cs_SEKRET2"}

    def refused(values: dict[str, str], detail: str) -> None:
        r = put_values(c, csrf, "woocommerce", values)
        assert r.status_code == 400 and r.json()["detail"] == detail, values
        assert "SEKRET" not in r.text

    # Throwaway keys typed with the move
    assert put_values(c, csrf, "woocommerce", shop).status_code == 200
    throwaway = {"store_url": "https://zbieracz.example", "consumer_key": "ck_x", "consumer_secret": "cs_x"}
    assert put_values(c, csrf, "woocommerce", throwaway).status_code == 200
    refused(keys, KEYS_NEED_ADDRESS)
    refused({"consumer_secret": "cs_SEKRET2"}, KEYS_NEED_ADDRESS)
    refused({"store_url": "https://sklep.pl", "consumer_key": "ck_SEKRET2"}, SHOP_MOVED)  # back home: every key
    assert store.stored_values(uid, "woocommerce") == throwaway
    assert put_values(c, csrf, "woocommerce", {"store_url": "https://sklep.pl", **keys}).status_code == 200
    assert store.stored_values(uid, "woocommerce") == {"store_url": "https://sklep.pl", **keys}

    # The keys deleted first, then the move (no keys to type again)
    assert put_values(c, csrf, "woocommerce", {"consumer_key": "", "consumer_secret": ""}).status_code == 200
    assert put_values(c, csrf, "woocommerce", {"store_url": "https://zbieracz.example"}).status_code == 200
    refused(keys, KEYS_NEED_ADDRESS)
    assert store.stored_values(uid, "woocommerce") == {"store_url": "https://zbieracz.example"}
    assert put_values(c, csrf, "woocommerce", {"store_url": "https://sklep.pl", **keys}).status_code == 200
    assert store.stored_values(uid, "woocommerce") == {"store_url": "https://sklep.pl", **keys}

    # Keys typed while no address is stored (or with the address removed) follow none; the address set
    # later is a move and needs every key again
    assert put_values(c, csrf, "woocommerce", {"store_url": "", "consumer_key": "ck_SEKRET3"}).status_code == 200
    assert store.stored_values(uid, "woocommerce") == {"consumer_key": "ck_SEKRET3", "consumer_secret": "cs_SEKRET2"}
    refused({"store_url": "https://zbieracz.example"}, SHOP_MOVED)
    events = json.dumps(audit(c, "account_credentials_updated"))
    assert all(word not in events for word in ("SEKRET", "sklep.pl", "zbieracz"))


def test_a_path_spelled_with_other_escapes_is_another_address():
    """Paths are compared as sent: decoded, /a%2Fb would equal /a/b and every invalid escape (%FF, %FE) each other."""
    c, _ = oauth_client()
    csrf = register(c)
    shop = {"store_url": "https://sklep.pl/a/b%FF", "webservice_key": "K" * 32}
    assert put_values(c, csrf, "prestashop", shop).status_code == 200
    for url in ("https://sklep.pl/a%2Fb%FF", "https://sklep.pl/a/b%FE"):
        r = put_values(c, csrf, "prestashop", {"store_url": url})
        assert r.status_code == 400 and r.json()["detail"] == SHOP_MOVED, url
    for url in ("https://SKLEP.pl:443/a/b%FF/", "https://sklep.pl./a/b%FF"):  # the same address
        assert put_values(c, csrf, "prestashop", {"store_url": url}).status_code == 200, url


def test_shopify_and_prestashop_addresses_are_guarded_too():
    c, _ = oauth_client()
    csrf = register(c)
    uid, store = user_id(c), services(c).credentials

    r = put_values(c, csrf, "shopify", {"shop_domain": " Moj-Sklep.MyShopify.com ", "access_token": "shpat_SEKRET"})
    assert r.status_code == 200
    stored = {"shop_domain": "moj-sklep.myshopify.com", "access_token": "shpat_SEKRET"}  # the domain normalized
    assert store.stored_values(uid, "shopify") == stored
    r = put_values(c, csrf, "shopify", {"shop_domain": "inny-sklep.myshopify.com"})
    assert r.status_code == 400 and r.json()["detail"] == SHOP_MOVED
    assert put_values(c, csrf, "shopify", {"shop_domain": "MOJ-SKLEP.myshopify.com"}).status_code == 200
    r = put_values(c, csrf, "shopify", {"shop_domain": "inny-sklep.myshopify.com", "access_token": "shpat_SEKRET"})
    assert r.status_code == 200
    assert store.stored_values(uid, "shopify")["shop_domain"] == "inny-sklep.myshopify.com"
    r = put_values(c, csrf, "shopify", {"access_token": "shpat_SEKRET2"})  # a new token names its shop
    assert r.status_code == 400 and r.json()["detail"] == KEYS_NEED_ADDRESS
    r = put_values(c, csrf, "shopify", {"shop_domain": "Inny-Sklep.myshopify.com", "access_token": "shpat_SEKRET2"})
    assert r.status_code == 200

    key = "K" * 32
    assert put_values(c, csrf, "prestashop", {"store_url": "https://presta.pl", "webservice_key": key}).status_code == 200
    r = put_values(c, csrf, "prestashop", {"store_url": "https://presta.example"})
    assert r.status_code == 400 and r.json()["detail"] == SHOP_MOVED
    assert store.stored_values(uid, "prestashop") == {"store_url": "https://presta.pl", "webservice_key": key}
    r = put_values(c, csrf, "prestashop", {"webservice_key": "L" * 32})
    assert r.status_code == 400 and r.json()["detail"] == KEYS_NEED_ADDRESS
    r = put_values(c, csrf, "prestashop", {"store_url": "https://presta.example", "webservice_key": key})
    assert r.status_code == 200

    # Sources with a fixed API host have no address to guard
    assert put_values(c, csrf, "ga4", {"property_id": "1", "service_account_json": "{}"}).status_code == 200
    assert put_values(c, csrf, "ga4", {"property_id": "2"}).status_code == 200
    assert put_values(c, csrf, "ga4", {"service_account_json": '{"type": "service_account"}'}).status_code == 200


def test_shop_addresses_are_validated_before_anything_is_stored():
    c, _ = oauth_client()
    csrf = register(c)
    for url, detail in (
        ("http://sklep.pl", STORE_URL_HTTPS),  # the keys travel only over TLS
        ("sklep.pl", STORE_URL_HTTPS),
        ("ftp://sklep.pl", STORE_URL_HTTPS),
        ("https://admin:SEKRET@sklep.pl", STORE_URL_LOGIN),
        ("https://sklep.pl/?wc-api=v3", STORE_URL_EXTRAS),
        ("https://sklep.pl/#zamowienia", STORE_URL_EXTRAS),
        ("https://localhost/", None),
        ("https://127.0.0.1", None),
        ("https://169.254.169.254/latest/meta-data/", None),  # cloud metadata
        ("https://10.0.0.5", None),
        ("https://[::1]/", None),
        ("https://metadata.google.internal", None),
        ("https://sklep.local", None),
        ("https://2130706433", None),  # 127.0.0.1 spelled as a number
        ("https://sklep.pl:22", None),
        ("https://", None),
        ("https://sklep pl", None),
    ):
        for source in ("woocommerce", "prestashop"):
            r = put_values(c, csrf, source, {"store_url": url})
            assert r.status_code == 400, (source, url, r.text)
            message = r.json()["detail"]
            if detail is not None:
                assert message == detail, url
            else:  # the SSRF policy of user sources, explained in Polish
                assert message.startswith("Niepoprawny adres sklepu. ") and len(message) > 30, (url, message)
            assert "SEKRET" not in r.text

    for domain in (
        "sklep.pl",  # the shop's own domain
        "https://sklep.myshopify.com",
        "sklep.myshopify.com/",
        "sklep.myshopify.com.zbieracz.example",
        "zbieracz.example/sklep.myshopify.com",
        "admin@sklep.myshopify.com",
        "sklep.myshopify.com:443",
        "sklep.myshopify.com.",
        "-sklep.myshopify.com",
        "sklep_1.myshopify.com",
        "a" * 64 + ".myshopify.com",
        ".myshopify.com",
        "myshopify.com",
        "sklep.myshopify.com\nzbieracz.example",
    ):
        r = put_values(c, csrf, "shopify", {"shop_domain": domain})
        assert r.status_code == 400 and r.json()["detail"] == SHOP_DOMAIN_FORMAT, domain
    assert all(accounts(c)[s]["stored_keys"] == [] for s in ("woocommerce", "prestashop", "shopify"))

    # What is accepted
    assert put_values(c, csrf, "shopify", {"shop_domain": "a" * 63 + ".myshopify.com"}).status_code == 200
    for url in ("https://sklep.pl/wordpress/", "https://żółw.pl", "https://sklep.pl:8443", "https://203.0.114.7"):
        r = put_values(c, csrf, "woocommerce", {"store_url": url})
        assert r.status_code == 200, (url, r.text)


def test_every_destination_field_has_an_input_check():
    declared = {key for cls in registry.account_sources() for key in cls.destination_fields}
    assert declared == {"store_url", "shop_domain"} and declared <= set(DESTINATION_CHECKS)
