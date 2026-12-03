"""Database-backed agent memory (same behaviour as agentcore.InMemoryStore)."""

from __future__ import annotations

import json

from sqlalchemy import delete, select

from agentcore.memory import MemoryItem, MemoryKind, MemoryStore, brand_key, rank

from .db import Database
from .orm import MemoryRow

MAX_SCAN = 500  # newest items considered per search


def _to_item(row: MemoryRow) -> MemoryItem:
    return MemoryItem(
        id=row.id,
        agent_id=row.agent_id,
        user_id=row.user_id,
        brand=row.brand,
        run_id=row.run_id,
        kind=MemoryKind(row.kind),
        topic=row.topic,
        content=row.content,
        source_urls=json.loads(row.source_urls or "[]"),
        tags=json.loads(row.tags or "[]"),
        created_at=row.created_at,
    )


class DbMemoryStore(MemoryStore):
    def __init__(self, db: Database) -> None:
        self.db = db

    def save(self, item: MemoryItem) -> None:
        with self.db.session() as s:
            s.add(
                MemoryRow(
                    id=item.id,
                    user_id=item.user_id,
                    agent_id=item.agent_id,
                    brand=item.brand,
                    brand_key=brand_key(item.brand),
                    run_id=item.run_id,
                    kind=item.kind.value,
                    topic=item.topic[:200],
                    content=item.content,
                    source_urls=json.dumps(item.source_urls, ensure_ascii=False),
                    tags=json.dumps(item.tags, ensure_ascii=False),
                    created_at=item.created_at,
                )
            )

    def _scoped(
        self, agent_id: str | None, user_id: str | None, *, user_data: bool | None, brand: str | None = None
    ) -> list[MemoryItem]:
        q = select(MemoryRow).where(MemoryRow.user_id == user_id)
        if agent_id is not None:
            q = q.where(MemoryRow.agent_id == agent_id)
        if (wanted := brand_key(brand)) is not None:
            # Filter the brand in SQL, before the scan limit, so a flood of notes
            # for other brands cannot push this brand's notes out of reach
            q = q.where((MemoryRow.brand_key == wanted) | MemoryRow.brand_key.is_(None))
        if user_data is True:
            q = q.where(MemoryRow.kind == MemoryKind.user_data.value)
        elif user_data is False:
            q = q.where(MemoryRow.kind != MemoryKind.user_data.value)
        with self.db.session() as s:
            rows = s.scalars(q.order_by(MemoryRow.created_at.desc()).limit(MAX_SCAN)).all()
            return [_to_item(r) for r in rows]

    def search(
        self,
        agent_id: str,
        user_id: str | None,
        query: str = "",
        limit: int = 10,
        brand: str | None = None,
        include_user_data: bool = False,
    ) -> list[MemoryItem]:
        items = self._scoped(agent_id, user_id, user_data=None if include_user_data else False, brand=brand)
        return rank(items, query, brand, limit)

    def latest_user_data(self, agent_id: str, user_id: str | None, brand: str | None) -> MemoryItem | None:
        wanted = brand_key(brand)
        q = select(MemoryRow).where(
            MemoryRow.user_id == user_id,
            MemoryRow.agent_id == agent_id,
            MemoryRow.kind == MemoryKind.user_data.value,
            MemoryRow.brand_key.is_(None) if wanted is None else MemoryRow.brand_key == wanted,
        )
        with self.db.session() as s:
            row = s.scalars(q.order_by(MemoryRow.created_at.desc()).limit(1)).first()
            return _to_item(row) if row else None

    def list_items(self, user_id: str | None, agent_id: str | None = None) -> list[MemoryItem]:
        return self._scoped(agent_id, user_id, user_data=None)

    def delete(self, item_id: str, user_id: str | None) -> bool:
        with self.db.session() as s:
            result = s.execute(delete(MemoryRow).where(MemoryRow.id == item_id, MemoryRow.user_id == user_id))
            return result.rowcount > 0
