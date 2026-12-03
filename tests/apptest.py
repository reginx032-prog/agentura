"""Helpers to build an isolated app (in-memory DB, demo model) and log users in."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from agentcore.llm import FakeProvider
from auth import SecretBox
from storage import Database
from webapi.app import create_app
from webapi.config import Settings

PASSWORD = "dlugie-haslo-123!"


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
        database_url="sqlite://",
        encryption_keys=[SecretBox.generate_key()],
        public_base_url="http://localhost:8000",
    )
    base.update(overrides)
    return Settings(**base)


def make_client(modules: tuple[str, ...] = (), database_url: str = "sqlite://", **settings_overrides: Any) -> TestClient:
    """database_url: in-memory by default; use a file (tmp_path) for tests with concurrent requests,
    because the in-memory database shares one SQLite connection between threads."""
    settings = make_settings(database_url=database_url, **settings_overrides)
    app = create_app(settings, provider=FakeProvider(), database=Database(database_url), optional_modules=modules)
    return TestClient(app, base_url="http://localhost:8000")


def register(client: TestClient, email: str = "ala@example.com", password: str = PASSWORD) -> str:
    """Register (which logs in) and return the CSRF token."""
    response = client.post("/api/auth/register", json={"email": email, "password": password})
    assert response.status_code == 201, response.text
    return response.json()["csrf_token"]


def csrf_headers(token: str) -> dict[str, str]:
    return {"X-CSRF-Token": token}
