"""Per-user credentials for account sources (GA4, ads, shops).

Interface only + an in-memory store for development. A production store must
encrypt secrets at rest and live next to the future login/billing backend;
agents only ever ask "does this user have credentials for source X".
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from threading import Lock


class CredentialStore(ABC):
    @abstractmethod
    def get(self, user_id: str | None, source_id: str) -> dict[str, str] | None: ...

    @abstractmethod
    def set(self, user_id: str, source_id: str, values: dict[str, str]) -> None: ...

    @abstractmethod
    def delete(self, user_id: str, source_id: str) -> None: ...


class InMemoryCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._data: dict[tuple[str, str], dict[str, str]] = {}
        self._lock = Lock()

    def get(self, user_id: str | None, source_id: str) -> dict[str, str] | None:
        if user_id is None:
            return None
        with self._lock:
            values = self._data.get((user_id, source_id))
            return dict(values) if values else None

    def set(self, user_id: str, source_id: str, values: dict[str, str]) -> None:
        with self._lock:
            self._data[(user_id, source_id)] = dict(values)

    def delete(self, user_id: str, source_id: str) -> None:
        with self._lock:
            self._data.pop((user_id, source_id), None)
