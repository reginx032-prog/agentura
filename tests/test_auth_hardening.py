"""Hardening from the final security review: throttling, races, quotas, production."""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

import auth.passwords as passwords
import auth.users as users_mod
from agentcore.llm import FakeProvider
from auth import SecretBox
from storage import Database
from storage.orm import MemoryRow, RunRow, User
from tests.apptest import PASSWORD, csrf_headers, make_client, register
from webapi.app import create_app
from webapi.config import Settings

BAD = "zle-haslo-123456"


def services(client):
    return client.app.state.services


def from_ip(app, ip: str) -> TestClient:
    return TestClient(app, base_url="http://localhost:8000", client=(ip, 50000))


def login(client, email="a@example.com", password=PASSWORD):
    return client.post("/api/auth/login", json={"email": email, "password": password})


# ---------------------------------------------------------------------------
# Throttling and client identity
# ---------------------------------------------------------------------------


def test_client_ip_ignores_forwarded_headers():
    c = make_client()
    register(c)
    sessions = c.get("/api/auth/sessions", headers={"X-Forwarded-For": "6.6.6.6"}).json()
    assert sessions[0]["ip"] == "testclient"


def test_known_device_is_not_locked_out_by_attacks_from_elsewhere():
    owner = make_client()
    register(owner, "a@example.com")  # this browser now holds a device cookie
    assert "agent_device" in owner.cookies
    for i in range(22):  # account-wide limit (20) exceeded from many addresses
        login(from_ip(owner.app, f"10.0.0.{i}"), password=BAD)
    assert login(from_ip(owner.app, "10.0.1.1")).status_code == 429  # unknown browser: slowed down
    assert login(owner).status_code == 200  # the owner's known browser still gets in


def test_parallel_wrong_passwords_cannot_exceed_the_limit(tmp_path):
    c = make_client(database_url=f"sqlite:///{(tmp_path / 'race.db').as_posix()}")
    register(c, "a@example.com")
    c.cookies.clear()
    codes: list[int] = []
    threads = [threading.Thread(target=lambda: codes.append(login(c, password=BAD).status_code)) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes.count(401) <= 5 and codes.count(429) >= 7


def test_reauthentication_is_throttled():
    c = make_client()
    csrf = register(c)
    body = {"current_password": BAD, "new_password": "zupelnie-nowe-haslo-456"}
    codes = [c.post("/api/auth/password", json=body, headers=csrf_headers(csrf)).status_code for _ in range(6)]
    assert codes[:5] == [403] * 5 and codes[5] == 429


def test_overlong_password_is_rejected_before_any_lookup():
    c = make_client()
    assert login(c, password="x" * 200).status_code == 422


def test_hashing_overload_returns_503(monkeypatch):
    c = make_client()
    register(c, "a@example.com")
    c.cookies.clear()
    busy = threading.BoundedSemaphore(1)
    busy.acquire()
    monkeypatch.setattr(passwords, "_SLOTS", busy)
    monkeypatch.setattr(passwords, "_SLOT_WAIT_SECONDS", 0.01)
    r = login(c)
    assert r.status_code == 503 and r.headers["retry-after"]


def test_login_does_not_survive_a_concurrent_password_change(monkeypatch):
    c = make_client()
    register(c, "a@example.com")
    c.cookies.clear()
    db = services(c).db
    real_verify = users_mod.verify_password

    def racing_verify(password_hash, password):
        ok = real_verify(password_hash, password)
        with db.session() as s:  # the owner changes the password meanwhile
            s.execute(update(User).values(password_hash="argon2-hash-of-the-new-password"))
        return ok

    monkeypatch.setattr(users_mod, "verify_password", racing_verify)
    assert login(c).status_code == 401
    assert c.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------------------
# Account deletion
# ---------------------------------------------------------------------------


def test_account_deletion_needs_the_password_and_removes_everything():
    c = make_client()
    csrf = register(c, "a@example.com")
    task = {"query": "Diagnoza", "context": {"data": {"series": [{"period": "2026-01", "value": 1}, {"period": "2026-02", "value": 2}]}}}
    assert c.post("/api/agents/ecommerce-fashion/runs", json=task, headers=csrf_headers(csrf)).status_code == 200

    wrong = c.request("DELETE", "/api/auth/account", json={"password": BAD}, headers=csrf_headers(csrf))
    assert wrong.status_code == 403
    no_csrf = c.request("DELETE", "/api/auth/account", json={"password": PASSWORD})
    assert no_csrf.status_code == 403
    ok = c.request("DELETE", "/api/auth/account", json={"password": PASSWORD}, headers=csrf_headers(csrf))
    assert ok.status_code == 204
    assert c.get("/api/auth/me").status_code == 401
    assert login(c).status_code == 401
    with services(c).db.session() as s:
        assert s.scalar(select(func.count(User.id))) == 0
        assert s.scalar(select(func.count(RunRow.id))) == 0
        assert s.scalar(select(func.count(MemoryRow.id))) == 0


# ---------------------------------------------------------------------------
# Paid runs: access and quotas
# ---------------------------------------------------------------------------


class PaidProvider(FakeProvider):
    name = "paid-test"  # anything but "demo" counts as the real (paid) model


def test_daily_run_quota_per_user():
    c = make_client(max_runs_per_user_per_day=1)
    csrf = register(c)
    run = {"query": "Skan trendów"}
    assert c.post("/api/agents/ecommerce-fashion/runs", json=run, headers=csrf_headers(csrf)).status_code == 200
    second = c.post("/api/agents/ecommerce-fashion/runs", json=run, headers=csrf_headers(csrf))
    assert second.status_code == 429 and second.headers["retry-after"]


def test_paid_runs_can_be_limited_to_administrators():
    settings = Settings(
        database_url="sqlite://", encryption_keys=[SecretBox.generate_key()],
        public_base_url="http://localhost:8000", run_access="admins",
    )
    app = create_app(settings, provider=PaidProvider(), database=Database("sqlite://"), optional_modules=())
    admin, member = (TestClient(app, base_url="http://localhost:8000") for _ in range(2))
    admin_csrf = register(admin, "admin@example.com")  # first account in development
    member_csrf = register(member, "member@example.com")
    run = {"query": "Skan trendów"}
    assert admin.post("/api/agents/ecommerce-fashion/runs", json=run, headers=csrf_headers(admin_csrf)).status_code == 200
    assert member.post("/api/agents/ecommerce-fashion/runs", json=run, headers=csrf_headers(member_csrf)).status_code == 403


# ---------------------------------------------------------------------------
# Production settings
# ---------------------------------------------------------------------------


def _prod(**overrides) -> Settings:
    base = dict(
        environment="production",
        database_url="sqlite://",
        encryption_keys=[SecretBox.generate_key()],
        public_base_url="https://app.example.pl",
        registration_open=True,
        registration_explicit=True,
    )
    base.update(overrides)
    return Settings(**base)


def test_production_hides_api_docs_and_does_not_auto_promote_admins():
    app = create_app(_prod(admin_emails=["boss@example.pl"]), provider=FakeProvider(), database=Database("sqlite://"), optional_modules=())
    c = TestClient(app, base_url="https://app.example.pl")
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert c.get(path).status_code == 404
    first = c.post("/api/auth/register", json={"email": "first@example.pl", "password": PASSWORD}).json()
    assert first["user"]["is_admin"] is False
    c.cookies.clear()
    boss = c.post("/api/auth/register", json={"email": "Boss@Example.pl", "password": PASSWORD}).json()
    assert boss["user"]["is_admin"] is True
    assert TestClient(app, base_url="http://localhost").get("/api/health").status_code == 400  # dev hosts not allowed


@pytest.mark.parametrize(
    "overrides",
    [
        {"environment": "prod"},  # unknown value must not fall back to development
        {"registration_explicit": False},
        {"cors_origins": ["*"]},
        {"cors_origins": ["http://app.example.pl"]},
        {"public_base_url": "http://app.example.pl"},
        {"encryption_keys": []},
        {"run_access": "everyone"},
    ],
)
def test_unsafe_or_unknown_settings_refuse_to_start(overrides):
    with pytest.raises(RuntimeError):
        _prod(**overrides).validate()


def test_dev_key_fallback_only_for_local_addresses(tmp_path):
    from auth.crypto import SecretError

    remote = Settings(database_url="sqlite://", public_base_url="https://staging.example.pl", dev_key_file=tmp_path / "k")
    with pytest.raises(SecretError):
        SecretBox.from_settings(remote)
    local = Settings(database_url="sqlite://", dev_key_file=tmp_path / "k2")
    assert SecretBox.from_settings(local).decrypt_json(
        SecretBox.from_settings(local).encrypt_json(1, purpose="p", owner="o"), purpose="p", owner="o"
    ) == 1  # created once, then re-read


def _db_with_secrets(box: SecretBox) -> Database:
    from storage.orm import AccountCredential, Connection, UserSourceRow

    db = Database("sqlite://")
    db.create_all()
    with db.session() as s:
        user = User(email="a@example.com", password_hash="x")
        s.add(user)
        s.flush()
        s.add(Connection(user_id=user.id, provider="google", account_id="1",
                         token_enc=box.encrypt_json({"t": 1}, purpose="oauth_token", owner=user.id)))
        s.add(AccountCredential(user_id=user.id, source_id="shopify",
                                values_enc=box.encrypt_json({"k": "v"}, purpose="account_credentials", owner=f"{user.id}:shopify")))
        s.add(UserSourceRow(user_id=user.id, name="n", type="json_api", url="https://x.example",
                            secret_enc=box.encrypt_json("s", purpose="user_source_secret", owner="o")))
    return db


def test_rekey_moves_every_secret_to_the_new_key():
    from auth.rekey import rekey
    from storage.orm import AccountCredential, Connection, UserSourceRow

    old, new = SecretBox.generate_key(), SecretBox.generate_key()
    db = _db_with_secrets(SecretBox([old]))
    report = rekey(db, SecretBox([new, old]))
    assert report.ok and report.rotated == {"connections": 1, "account_credentials": 1, "user_sources": 1}
    only_new = SecretBox([new])
    with db.session() as s:
        for column in (Connection.token_enc, AccountCredential.values_enc, UserSourceRow.secret_enc):
            assert only_new.can_open(s.scalar(select(column)))


def test_startup_refuses_keys_that_open_no_stored_secret():
    from webapi.services import build_services

    db = _db_with_secrets(SecretBox([SecretBox.generate_key()]))
    with pytest.raises(RuntimeError):
        build_services(_prod(), provider=FakeProvider(), database=db)


def test_env_file_quotes_and_comments(tmp_path, monkeypatch):
    from webapi.config import load_env_file

    env = tmp_path / ".env"
    env.write_text(
        '﻿export A_KEY="value # not a comment"  # comment\nB_KEY=plain # comment\nC_KEY=\'x\'\n', encoding="utf-8"
    )
    for k in ("A_KEY", "B_KEY", "C_KEY"):
        monkeypatch.delenv(k, raising=False)
    load_env_file(env)
    import os

    assert (os.environ["A_KEY"], os.environ["B_KEY"], os.environ["C_KEY"]) == ("value # not a comment", "plain", "x")
