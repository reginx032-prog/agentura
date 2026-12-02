"""Run history storage. Swap InMemoryRunStore for a DB-backed one later."""

from __future__ import annotations

from abc import ABC, abstractmethod
from threading import Lock

from agentcore import AgentRun


class RunStore(ABC):
    @abstractmethod
    def save(self, run: AgentRun) -> None: ...

    @abstractmethod
    def get(self, run_id: str) -> AgentRun | None: ...

    @abstractmethod
    def list_for_user(self, user_id: str, limit: int = 50) -> list[AgentRun]: ...


class InMemoryRunStore(RunStore):
    def __init__(self) -> None:
        self._runs: dict[str, AgentRun] = {}
        self._lock = Lock()

    def save(self, run: AgentRun) -> None:
        with self._lock:
            self._runs[run.id] = run

    def get(self, run_id: str) -> AgentRun | None:
        return self._runs.get(run_id)

    def list_for_user(self, user_id: str, limit: int = 50) -> list[AgentRun]:
        with self._lock:
            runs = [r for r in self._runs.values() if r.task.user_id == user_id]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return runs[:limit]
