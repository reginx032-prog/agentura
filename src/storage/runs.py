"""Run history: interface, in-memory store (tests) and database store."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from threading import Lock

from sqlalchemy import func, select

from agentcore import AgentRun, RunSummary

from .db import Database
from .orm import RunRow


class RunStore(ABC):
    @abstractmethod
    def save(self, run: AgentRun) -> None: ...

    @abstractmethod
    def get(self, run_id: str, user_id: str | None) -> AgentRun | None:
        """Only the owner gets the run; anyone else gets None."""

    @abstractmethod
    def list_summaries(self, user_id: str | None, limit: int = 50) -> list[RunSummary]: ...

    @abstractmethod
    def count_since(self, since: datetime, user_id: str | None = None, *, all_users: bool = False) -> int:
        """Runs started after `since` for one user (or for everyone with all_users=True)."""


class InMemoryRunStore(RunStore):
    def __init__(self) -> None:
        self._runs: dict[str, AgentRun] = {}
        self._lock = Lock()

    def save(self, run: AgentRun) -> None:
        with self._lock:
            self._runs[run.id] = run

    def get(self, run_id: str, user_id: str | None) -> AgentRun | None:
        run = self._runs.get(run_id)
        return run if run is not None and run.task.user_id == user_id else None

    def list_summaries(self, user_id: str | None, limit: int = 50) -> list[RunSummary]:
        with self._lock:
            runs = [r for r in self._runs.values() if r.task.user_id == user_id]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return [RunSummary.of(r) for r in runs[:limit]]

    def count_since(self, since: datetime, user_id: str | None = None, *, all_users: bool = False) -> int:
        with self._lock:
            return sum(
                1 for r in self._runs.values() if r.started_at > since and (all_users or r.task.user_id == user_id)
            )


class DbRunStore(RunStore):
    def __init__(self, db: Database) -> None:
        self.db = db

    def save(self, run: AgentRun) -> None:
        with self.db.session() as s:
            row = s.get(RunRow, run.id) or RunRow(id=run.id)
            row.user_id = run.task.user_id
            row.agent_id = run.agent_id
            row.status = run.status.value
            row.query = run.task.query
            row.started_at = run.started_at
            row.finished_at = run.finished_at
            row.data = run.model_dump_json()
            s.add(row)

    def get(self, run_id: str, user_id: str | None) -> AgentRun | None:
        with self.db.session() as s:
            row = s.scalar(select(RunRow).where(RunRow.id == run_id, RunRow.user_id == user_id))
            return AgentRun.model_validate_json(row.data) if row else None

    def list_summaries(self, user_id: str | None, limit: int = 50) -> list[RunSummary]:
        with self.db.session() as s:
            rows = s.scalars(
                select(RunRow).where(RunRow.user_id == user_id).order_by(RunRow.started_at.desc()).limit(limit)
            ).all()
            return [
                RunSummary(
                    id=r.id,
                    agent_id=r.agent_id,
                    query=r.query,
                    status=r.status,
                    started_at=r.started_at,
                    finished_at=r.finished_at,
                )
                for r in rows
            ]

    def count_since(self, since: datetime, user_id: str | None = None, *, all_users: bool = False) -> int:
        q = select(func.count(RunRow.id)).where(RunRow.started_at > since)
        if not all_users:
            q = q.where(RunRow.user_id == user_id)
        with self.db.session() as s:
            return s.scalar(q) or 0
