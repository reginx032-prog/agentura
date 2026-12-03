"""Server-side sessions: opaque random tokens, only their SHA-256 is stored."""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from storage.db import Database
from storage.orm import AuthSession, User, new_id, utcnow

TOKEN_BYTES = 32
TOUCH_EVERY = timedelta(minutes=5)
MAX_TOKEN_LENGTH = 200


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SessionService:
    def __init__(self, db: Database, *, idle: timedelta, absolute: timedelta) -> None:
        self.db = db
        self.idle = idle
        self.absolute = absolute

    def create(self, s: Session, user_id: str, ip: str | None, user_agent: str | None) -> tuple[str, AuthSession]:
        """New session inside the caller's transaction. Returns (cookie token, row)."""
        token = secrets.token_urlsafe(TOKEN_BYTES)
        now = utcnow()
        row = AuthSession(
            id=new_id(),  # set now: callers read it before the flush
            user_id=user_id,
            token_hash=hash_token(token),
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            last_seen_at=now,
            expires_at=now + self.absolute,
            ip=ip,
            user_agent=(user_agent or "")[:255] or None,
        )
        s.add(row)
        return token, row

    def resolve(self, token: str | None) -> tuple[User, AuthSession] | None:
        """The live session for a cookie token, or None (expired, idle, revoked, unknown)."""
        if not token or len(token) > MAX_TOKEN_LENGTH:
            return None
        with self.db.session() as s:
            row = s.scalar(select(AuthSession).where(AuthSession.token_hash == hash_token(token)))
            if row is None or row.revoked_at is not None:
                return None
            now = utcnow()
            if now >= row.expires_at or now - row.last_seen_at > self.idle:
                return None
            user = s.get(User, row.user_id)
            if user is None or not user.is_active or row.created_at < user.password_changed_at:
                return None
            if now - row.last_seen_at > TOUCH_EVERY:
                row.last_seen_at = now
            return user, row

    def revoke(self, session_id: str, user_id: str) -> bool:
        with self.db.session() as s:
            result = s.execute(
                update(AuthSession)
                .where(AuthSession.id == session_id, AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
                .values(revoked_at=utcnow())
            )
            return result.rowcount > 0

    def revoke_all(self, s: Session, user_id: str, keep_session_id: str | None = None) -> None:
        q = update(AuthSession).where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        if keep_session_id:
            q = q.where(AuthSession.id != keep_session_id)
        s.execute(q.values(revoked_at=utcnow()))

    def purge(self, older_than: timedelta = timedelta(days=1)) -> None:
        """Delete sessions that are revoked or expired (housekeeping)."""
        cutoff = utcnow() - older_than
        with self.db.session() as s:
            s.execute(
                delete(AuthSession).where(
                    (AuthSession.expires_at < cutoff)
                    | (AuthSession.revoked_at < cutoff)
                    | (AuthSession.last_seen_at < cutoff - self.idle)
                )
            )

    def list_active(self, user_id: str) -> list[AuthSession]:
        now = utcnow()
        with self.db.session() as s:
            rows = s.scalars(
                select(AuthSession)
                .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None), AuthSession.expires_at > now)
                .order_by(AuthSession.last_seen_at.desc())
            ).all()
            return [r for r in rows if now - r.last_seen_at <= self.idle]
