"""Service container built once per app (no import-time side effects)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select

import industry_agents  # noqa: F401  (registers industry agents)
from agentcore import AgentRegistry, CredentialStore, MemoryStore
from agentcore import registry as default_registry
from agentcore.llm import LLMProvider, make_provider
from agentcore.sources import InMemoryCredentialStore
from auth import AuditLog, SecretBox, SessionService, Throttle, UserService
from storage import Database, DbMemoryStore, DbRunStore, RunStore
from storage.orm import AccountCredential, Connection, UserSourceRow

from .config import Settings

log = logging.getLogger(__name__)


class RunBusy(Exception):
    pass


class RunSlots:
    """Caps paid model runs: N at a time globally and one at a time per user."""

    def __init__(self, total: int) -> None:
        self._sem = threading.BoundedSemaphore(max(1, total))
        self._users: set[str] = set()
        self._lock = threading.Lock()

    @contextmanager
    def acquire(self, user_id: str) -> Iterator[None]:
        with self._lock:
            if user_id in self._users:
                raise RunBusy("Masz już trwającą analizę. Poczekaj na jej wynik.")
            if not self._sem.acquire(blocking=False):
                raise RunBusy("Serwer wykonuje teraz maksymalną liczbę analiz. Spróbuj za chwilę.")
            self._users.add(user_id)
        try:
            yield
        finally:
            with self._lock:
                self._users.discard(user_id)
            self._sem.release()


@dataclass
class Services:
    settings: Settings
    db: Database
    secrets: SecretBox
    audit: AuditLog
    throttle: Throttle
    sessions: SessionService
    users: UserService
    runs: RunStore
    memory: MemoryStore
    credentials: CredentialStore
    provider: LLMProvider
    agents: AgentRegistry
    run_slots: RunSlots
    # Optional modules plug in here (see webapi.app.create_app)
    oauth: Any = None  # OAuth connections service
    user_sources: Any = None  # user-defined sources service: .resolver(user_id) -> list[DataSource]
    _last_housekeeping: float = 0.0

    def agent_for(self, cls):
        """Instantiate an agent with this app's memory, credentials and user sources."""
        resolver = self.user_sources.resolver if self.user_sources is not None else None
        return cls(self.provider, memory=self.memory, credentials=self.credentials, user_sources=resolver)

    def housekeeping(self, *, force: bool = False) -> None:
        """Prune old login attempts and dead sessions (at most once an hour)."""
        now = time.monotonic()
        if not force and now - self._last_housekeeping < 3600:
            return
        self._last_housekeeping = now
        try:
            self.throttle.prune()
            self.sessions.purge()
        except Exception:
            log.exception("housekeeping failed")

    def disconnect_all(self, user_id: str) -> None:
        """Revoke every OAuth grant of a user at the providers (before account deletion)."""
        if self.oauth is None:
            return
        for connection in self.oauth.list_connections(user_id):
            try:
                self.oauth.disconnect(user_id, connection.id)
            except Exception:
                log.exception("revoking connection %s failed", connection.id)


def build_services(
    settings: Settings,
    *,
    provider: LLMProvider | None = None,
    database: Database | None = None,
    agents: AgentRegistry | None = None,
    credentials: CredentialStore | None = None,
) -> Services:
    db = database or Database(settings.database_url)
    db.create_all()
    secret_box = SecretBox.from_settings(settings)
    _check_encryption_keys(db, secret_box, settings)
    audit = AuditLog(db)
    throttle = Throttle(db)
    sessions = SessionService(
        db,
        idle=timedelta(hours=settings.session_idle_hours),
        absolute=timedelta(days=settings.session_absolute_days),
    )
    users = UserService(
        db,
        sessions,
        throttle,
        audit,
        secret_box,
        admin_emails=settings.admin_emails,
        # Development convenience: the first account becomes an administrator.
        # In production, administrators come only from ADMIN_EMAILS.
        auto_first_admin=not settings.is_production,
    )
    services = Services(
        settings=settings,
        db=db,
        secrets=secret_box,
        audit=audit,
        throttle=throttle,
        sessions=sessions,
        users=users,
        runs=DbRunStore(db),
        memory=DbMemoryStore(db),
        credentials=credentials or InMemoryCredentialStore(),
        provider=provider or make_provider(settings.provider),
        agents=agents or default_registry,
        run_slots=RunSlots(settings.max_concurrent_runs),
    )
    services.housekeeping(force=True)
    return services


def _check_encryption_keys(db: Database, secret_box: SecretBox, settings: Settings) -> None:
    """Fail loudly when stored secrets exist but no configured key opens them."""
    samples: list[str] = []
    with db.session() as s:
        for column in (Connection.token_enc, AccountCredential.values_enc, UserSourceRow.secret_enc):
            value = s.scalar(select(column).where(column.is_not(None)).limit(1))
            if value:
                samples.append(value)
    if samples and not any(secret_box.can_open(v) for v in samples):
        message = (
            "None of the configured encryption keys opens the stored secrets "
            "(APP_ENCRYPTION_KEYS changed or the key file was lost)."
        )
        if settings.is_production:
            raise RuntimeError(message)
        log.error(message)
