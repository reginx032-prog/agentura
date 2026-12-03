"""Security audit log. Never pass secrets (passwords, tokens, keys) as details."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select

from storage.db import Database
from storage.orm import AuditEvent

log = logging.getLogger(__name__)


class AuditLog:
    def __init__(self, db: Database) -> None:
        self.db = db

    def record(
        self,
        event: str,
        *,
        user_id: str | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        **details: Any,
    ) -> None:
        try:
            with self.db.session() as s:
                s.add(
                    AuditEvent(
                        user_id=user_id,
                        event=event,
                        ip=ip,
                        user_agent=(user_agent or "")[:255] or None,
                        details=json.dumps(details, ensure_ascii=False, default=str) if details else None,
                    )
                )
        except Exception:  # auditing must never break the request it describes
            log.exception("audit write failed for event %s", event)

    def recent(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as s:
            rows = s.scalars(
                select(AuditEvent).where(AuditEvent.user_id == user_id).order_by(AuditEvent.created_at.desc()).limit(limit)
            ).all()
            return [
                {"event": r.event, "ip": r.ip, "at": r.created_at.isoformat(), "details": json.loads(r.details or "{}")}
                for r in rows
            ]
