"""HTTP API: authentication, sessions, CSRF, hardening, runs and isolation."""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from auth import SecretBox, SecretError
from auth.sessions import hash_token
from storage.orm import AuditEvent, AuthSession, User
from tests.apptest import PASSWORD, csrf_headers, make_client, register


def services(client):
    return client.app.state.services


# ---------------------------------------------------------------------------
# Accounts and sessions
# ---------------------------------------------------------------------------


def test_register_logs_in_with_a_safe_cookie_and_first_user_is_admin():
    c = make_client()
    r = c.post("/api/auth/register", json={"email": " Ala@Example.COM ", "password": PASSWORD})
    assert r.status_code == 201
    body = r.json()
    assert body["user"]["email"] == "ala@example.com" and body["user"]["is_admin"] is True
    assert "token" not in body  # the session token only travels in the cookie
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert c.get("/api/auth/me").json()["user"]["email"] == "ala@example.com"

    c2 = make_client()
    register(c2, "first@example.com")
    r = c2.post("/api/auth/register", json={"email": "second@example.com", "password": PASSWORD})
    assert r.json()["user"]["is_admin"] is False


def test_https_deployments_use_secure_host_prefixed_cookie():
    c = make_client(public_base_url="https://app.example.pl")
    c.base_url = "https://app.example.pl"
    r = c.post("/api/auth/register", json={"email": "a@example.com", "password": PASSWORD})
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-session=") and "Secure" in cookie


def test_only_a_hash_of_the_session_token_is_stored():
    c = make_client()
    register(c)
    token = c.cookies.get("agent_session")
    with services(c).db.session() as s:
        stored = s.scalars(select(AuthSession.token_hash)).all()
    assert token not in stored and hash_token(token) in stored


def test_password_policy_and_duplicate_email():
    c = make_client()
    assert c.post("/api/auth/register", json={"email": "a@example.com", "password": "krotkie"}).status_code == 400
    assert c.post("/api/auth/register", json={"email": "nie-email", "password": PASSWORD}).status_code == 400
    register(c, "a@example.com")
    assert c.post("/api/auth/register", json={"email": "A@example.com", "password": PASSWORD}).status_code == 409


def test_login_errors_are_generic_and_throttled():
    c = make_client()
    register(c, "a@example.com")
    c.cookies.clear()
    unknown = c.post("/api/auth/login", json={"email": "nobody@example.com", "password": PASSWORD})
    wrong = c.post("/api/auth/login", json={"email": "a@example.com", "password": "zle-haslo-123456"})
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json()
    for _ in range(4):
        c.post("/api/auth/login", json={"email": "a@example.com", "password": "zle-haslo-123456"})
    blocked = c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD})
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    with services(c).db.session() as s:
        events = s.scalars(select(AuditEvent.event)).all()
    assert events.count("login_failure") == 6  # the unknown e-mail is audited too


def test_registration_can_be_closed():
    c = make_client(registration_open=False)
    assert c.post("/api/auth/register", json={"email": "a@example.com", "password": PASSWORD}).status_code == 403


def test_logout_and_password_change_end_sessions():
    c = make_client()
    csrf = register(c)
    other = TestClient(c.app, base_url="http://localhost:8000")  # second browser of the same user
    other_csrf = other.post("/api/auth/login", json={"email": "ala@example.com", "password": PASSWORD}).json()["csrf_token"]
    assert len(c.get("/api/auth/sessions").json()) == 2

    new_password = "zupelnie-nowe-haslo-456"
    r = c.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": new_password}, headers=csrf_headers(csrf))
    assert r.status_code == 200
    assert other.get("/api/auth/me").status_code == 401  # the other browser is logged out
    new_csrf = r.json()["csrf_token"]
    assert c.get("/api/auth/me").status_code == 200  # this browser got a fresh session
    assert c.post("/api/auth/logout", headers=csrf_headers(new_csrf)).status_code == 204
    assert c.get("/api/auth/me").status_code == 401
    assert other_csrf  # (used above)


def test_idle_and_absolute_session_expiry():
    c = make_client()
    register(c)
    with services(c).db.session() as s:
        for row in s.scalars(select(AuthSession)):
            row.last_seen_at = row.last_seen_at - timedelta(hours=73)
    assert c.get("/api/auth/me").status_code == 401

    c2 = make_client()
    register(c2)
    with services(c2).db.session() as s:
        for row in s.scalars(select(AuthSession)):
            row.expires_at = row.created_at
    assert c2.get("/api/auth/me").status_code == 401


def test_deactivated_user_is_logged_out():
    c = make_client()
    register(c)
    with services(c).db.session() as s:
        s.execute(update(User).values(is_active=False))
    assert c.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------------------
# CSRF, origin, hosts, size, headers
# ---------------------------------------------------------------------------


def test_state_changing_requests_need_csrf_and_our_origin():
    c = make_client()
    csrf = register(c)
    run = {"query": "Skan trendów"}
    assert c.post("/api/agents/ecommerce-fashion/runs", json=run).status_code == 403
    assert c.post("/api/agents/ecommerce-fashion/runs", json=run, headers={"X-CSRF-Token": "zly"}).status_code == 403
    evil = {**csrf_headers(csrf), "Origin": "https://evil.example"}
    assert c.post("/api/agents/ecommerce-fashion/runs", json=run, headers=evil).status_code == 403
    ok = c.post("/api/agents/ecommerce-fashion/runs", json=run, headers={**csrf_headers(csrf), "Origin": "http://localhost:8000"})
    assert ok.status_code == 200 and ok.json()["status"] == "succeeded"


def test_untrusted_host_oversized_body_and_security_headers():
    c = make_client(max_body_bytes=2000)
    assert c.get("/api/health", headers={"host": "evil.example"}).status_code == 400
    csrf = register(c)
    big = {"query": "x" * 3000}
    assert c.post("/api/agents/ecommerce-fashion/runs", json=big, headers=csrf_headers(csrf)).status_code == 413
    h = c.get("/api/health").headers
    assert "default-src 'self'" in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
    assert h["cache-control"] == "no-store"


def test_input_limits_are_validated():
    c = make_client()
    csrf = register(c)
    r = c.post("/api/agents/ecommerce-fashion/runs", json={"query": "q" * 5000}, headers=csrf_headers(csrf))
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Runs, memory, isolation between users
# ---------------------------------------------------------------------------


def test_runs_are_private_to_their_owner():
    c = make_client()
    csrf_a = register(c, "a@example.com")
    run = c.post("/api/agents/ecommerce-fashion/runs", json={"query": "Plan na sezon"}, headers=csrf_headers(csrf_a)).json()
    assert [r["id"] for r in c.get("/api/runs").json()] == [run["id"]]
    assert "report" not in c.get("/api/runs").json()[0]  # list returns summaries only

    c.cookies.clear()
    register(c, "b@example.com")
    assert c.get(f"/api/runs/{run['id']}").status_code == 404
    assert c.get("/api/runs").json() == []


def test_memory_can_be_listed_and_deleted_by_its_owner_only():
    c = make_client()
    csrf = register(c, "a@example.com")
    task = {"query": "Diagnoza", "context": {"brand": "B", "data": {"series": [{"period": "2026-01", "value": 1}, {"period": "2026-02", "value": 2}]}}}
    c.post("/api/agents/ecommerce-fashion/runs", json=task, headers=csrf_headers(csrf))
    items = c.get("/api/memory").json()
    assert [i["kind"] for i in items] == ["user_data"]

    c.cookies.clear()
    csrf_b = register(c, "b@example.com")
    assert c.delete(f"/api/memory/{items[0]['id']}", headers=csrf_headers(csrf_b)).status_code == 404
    c.cookies.clear()
    csrf_a = c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD}).json()["csrf_token"]
    assert c.delete(f"/api/memory/{items[0]['id']}", headers=csrf_headers(csrf_a)).status_code == 204


def test_agent_sources_endpoint_reports_status():
    c = make_client()
    register(c)
    sources = {s["id"]: s["status"] for s in c.get("/api/agents/ecommerce-fashion/sources").json()}
    assert sources["eurostat"] == "ready" and sources["ga4"] == "needs_connection"


def test_one_paid_run_per_user_at_a_time():
    c = make_client()
    csrf = register(c)
    slots = services(c).run_slots
    user_id = c.get("/api/auth/me").json()["user"]["id"]
    with slots.acquire(user_id):
        r = c.post("/api/agents/ecommerce-fashion/runs", json={"query": "Skan"}, headers=csrf_headers(csrf))
    assert r.status_code == 429


def test_request_urls_of_connectors_stay_out_of_the_logs():
    import logging

    from webapi.app import quiet_http_logs

    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    before = [logger.level for logger in loggers]
    try:
        for logger in loggers:
            logger.setLevel(logging.NOTSET)
        quiet_http_logs()  # app_factory runs it: httpx logs every request URL (ids, Meta's proof) at INFO
        assert all(logger.getEffectiveLevel() == logging.WARNING for logger in loggers)
    finally:
        for logger, level in zip(loggers, before):
            logger.setLevel(level)


def test_gui_is_served_and_always_revalidated():
    c = make_client()
    page = c.get("/")
    assert "Agent Platform" in page.text
    # ES modules import each other by name: a stale cached module would break the GUI after an update
    for path in ("/", "/app.js", "/views/sources.js", "/styles.css"):
        r = c.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", path
        etag = r.headers.get("etag")
        if etag:
            assert c.get(path, headers={"If-None-Match": etag}).status_code == 304, path


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


def test_secret_box_binds_owner_and_purpose_and_rotates():
    old, new = SecretBox.generate_key(), SecretBox.generate_key()
    box = SecretBox([old])
    token = box.encrypt_json({"t": "x"}, purpose="oauth_token", owner="u1")
    assert box.decrypt_json(token, purpose="oauth_token", owner="u1") == {"t": "x"}
    for purpose, owner in (("oauth_token", "u2"), ("account_credentials", "u1")):
        try:
            box.decrypt_json(token, purpose=purpose, owner=owner)
        except SecretError:
            pass
        else:
            raise AssertionError("decrypted with the wrong owner/purpose")
    rotated = SecretBox([new, old]).rotate(token)
    assert SecretBox([new]).decrypt_json(rotated, purpose="oauth_token", owner="u1") == {"t": "x"}
