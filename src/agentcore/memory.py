"""Long-term memory for agents (insights saved across runs).

Only an in-memory implementation for now. A database-backed store can
implement the same interface later without touching any agent.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from threading import Lock

from pydantic import BaseModel, Field


class MemoryItem(BaseModel):
    agent_id: str
    user_id: str | None
    topic: str
    content: str
    tags: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MemoryStore(ABC):
    @abstractmethod
    def save(self, item: MemoryItem) -> None: ...

    @abstractmethod
    def search(
        self, agent_id: str, user_id: str | None, query: str = "", limit: int = 10
    ) -> list[MemoryItem]: ...


class InMemoryStore(MemoryStore):
    def __init__(self) -> None:
        self._items: list[MemoryItem] = []
        self._lock = Lock()

    def save(self, item: MemoryItem) -> None:
        with self._lock:
            self._items.append(item)

    def search(
        self, agent_id: str, user_id: str | None, query: str = "", limit: int = 10
    ) -> list[MemoryItem]:
        q = query.lower().strip()
        with self._lock:
            hits = [
                i
                for i in self._items
                if i.agent_id == agent_id
                and i.user_id == user_id
                and (
                    not q
                    or q in i.topic.lower()
                    or q in i.content.lower()
                    or any(q in t.lower() for t in i.tags)
                )
            ]
        return list(reversed(hits))[:limit]
