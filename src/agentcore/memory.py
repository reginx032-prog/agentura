"""Long-term memory for agents (notes and client data kept across runs).

Every item carries provenance (run, brand, kind, source URLs) so a later run
can tell a client's number from a model's guess. Items are scoped by
(agent, user) and optionally by brand. Notes are untrusted material: they
are shown to the model as data, never as instructions.

InMemoryStore is for development; a database-backed store implements the
same interface (see the platform's storage layer).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum
from threading import Lock

from pydantic import BaseModel, Field

MAX_NOTE_CHARS = 1500


class MemoryKind(str, Enum):
    fact = "fact"  # a number or fact from the client's data or a cited source
    conclusion = "conclusion"  # the agent's interpretation
    assumption = "assumption"  # a hypothesis or guessed input
    user_data = "user_data"  # raw data the user supplied (stored verbatim by the platform)


class MemoryItem(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    agent_id: str
    user_id: str | None
    brand: str | None = None
    run_id: str | None = None
    kind: MemoryKind = MemoryKind.conclusion
    topic: str
    content: str
    source_urls: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def fold(text: str) -> str:
    """Lowercase and strip Polish diacritics for matching ("Łódź" -> "lodz")."""
    text = text.lower().replace("ł", "l")
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def brand_key(brand: str | None) -> str | None:
    """Case/diacritics-insensitive brand key that keeps non-Latin letters.

    ("Lniana Szafa" == "lniana szafa"; "Пример 2" != "Другой 2"). Only empty
    or whitespace-only input means "no brand".
    """
    if not brand:
        return None
    text = unicodedata.normalize("NFKD", brand.casefold().replace("ł", "l"))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.split()) or None


def _terms(query: str) -> list[str]:
    # Prefix of each word handles Polish inflection ("lnianej" ~ "lniana")
    return [t[:5] for t in re.findall(r"\w+", fold(query)) if len(t) >= 3]


class MemoryStore(ABC):
    @abstractmethod
    def save(self, item: MemoryItem) -> None: ...

    @abstractmethod
    def search(
        self,
        agent_id: str,
        user_id: str | None,
        query: str = "",
        limit: int = 10,
        brand: str | None = None,
        include_user_data: bool = False,
    ) -> list[MemoryItem]: ...

    @abstractmethod
    def latest_user_data(self, agent_id: str, user_id: str | None, brand: str | None) -> MemoryItem | None: ...

    @abstractmethod
    def list_items(self, user_id: str | None, agent_id: str | None = None) -> list[MemoryItem]: ...

    @abstractmethod
    def delete(self, item_id: str, user_id: str | None) -> bool: ...


def rank(items: list[MemoryItem], query: str, brand: str | None, limit: int) -> list[MemoryItem]:
    """Shared ranking: brand filter, term matches, then newest first."""
    wanted_brand = brand_key(brand)
    terms = _terms(query)
    scored: list[tuple[int, datetime, MemoryItem]] = []
    for item in items:
        item_brand = brand_key(item.brand)
        if wanted_brand and item_brand and item_brand != wanted_brand:
            continue
        hay = fold(" ".join([item.topic, item.content, *item.tags]))
        score = sum(1 for t in terms if t in hay)
        if terms and score == 0:
            continue
        scored.append((score, item.created_at, item))
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    return [s[2] for s in scored[:limit]]


class InMemoryStore(MemoryStore):
    def __init__(self) -> None:
        self._items: list[MemoryItem] = []
        self._lock = Lock()

    def save(self, item: MemoryItem) -> None:
        with self._lock:
            self._items.append(item)

    def _scoped(self, agent_id: str | None, user_id: str | None) -> list[MemoryItem]:
        with self._lock:
            return [
                i
                for i in self._items
                if i.user_id == user_id and (agent_id is None or i.agent_id == agent_id)
            ]

    def search(
        self,
        agent_id: str,
        user_id: str | None,
        query: str = "",
        limit: int = 10,
        brand: str | None = None,
        include_user_data: bool = False,
    ) -> list[MemoryItem]:
        items = [
            i
            for i in self._scoped(agent_id, user_id)
            if include_user_data or i.kind != MemoryKind.user_data
        ]
        return rank(items, query, brand, limit)

    def latest_user_data(self, agent_id: str, user_id: str | None, brand: str | None) -> MemoryItem | None:
        wanted = brand_key(brand)
        candidates = [
            i
            for i in self._scoped(agent_id, user_id)
            if i.kind == MemoryKind.user_data and brand_key(i.brand) == wanted
        ]
        return max(candidates, key=lambda i: i.created_at, default=None)

    def list_items(self, user_id: str | None, agent_id: str | None = None) -> list[MemoryItem]:
        return sorted(self._scoped(agent_id, user_id), key=lambda i: i.created_at, reverse=True)

    def delete(self, item_id: str, user_id: str | None) -> bool:
        with self._lock:
            for idx, item in enumerate(self._items):
                if item.id == item_id and item.user_id == user_id:
                    del self._items[idx]
                    return True
        return False
