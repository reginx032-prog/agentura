"""Brute-force protection for login, re-authentication and registration.

Login attempts are recorded BEFORE the password is checked and counted
including the current one, so parallel requests cannot exceed the limits.
Limits: per (e-mail, IP), per e-mail and per IP in a sliding window. There
is no permanent lockout. A browser holding a valid device cookie (issued at
a successful login) is exempt from the e-mail-wide and IP-wide limits, so an
attacker hammering an account from elsewhere cannot lock its owner out.
E-mails are stored only as SHA-256 hashes (enough for counting attempts).
"""

from __future__ import annotations

import hashlib
import math
from datetime import timedelta

from sqlalchemy import delete, func, select, update

from storage.db import Database
from storage.orm import LoginAttempt, new_id, utcnow

LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_LIMITS = {"email_ip": 5, "email": 20, "ip": 50}
REAUTH_LIMIT = 5
REGISTER_WINDOW = timedelta(hours=1)
REGISTER_PER_IP = 10
KEEP_FOR = timedelta(days=2)


def email_hash(email: str) -> str:
    return hashlib.sha256(("login:" + email).encode()).hexdigest()


def _reauth_key(user_id: str) -> str:
    return hashlib.sha256(("reauth:" + user_id).encode()).hexdigest()


class Throttle:
    def __init__(self, db: Database) -> None:
        self.db = db

    def _wait(self, conditions, limit: int, window: timedelta, kind: str, *, inclusive: bool) -> int | None:
        """Seconds to wait when the failures in the window exceed the limit.

        inclusive: the current attempt is already recorded (count may reach limit + 1).
        """
        since = utcnow() - window
        with self.db.session() as s:
            count, oldest = s.execute(
                select(func.count(LoginAttempt.id), func.min(LoginAttempt.created_at)).where(
                    LoginAttempt.kind == kind,
                    LoginAttempt.success.is_(False),
                    LoginAttempt.created_at > since,
                    *conditions,
                )
            ).one()
        over = count > limit if inclusive else count >= limit
        if not over or oldest is None:
            return None
        return max(1, math.ceil((oldest + window - utcnow()).total_seconds()))

    # -- login ---------------------------------------------------------------

    def begin_login(self, email: str, ip: str | None) -> str:
        """Record the attempt as failed until finish_login() says otherwise."""
        attempt_id = new_id()
        with self.db.session() as s:
            s.add(LoginAttempt(id=attempt_id, kind="login", email_hash=email_hash(email), ip=ip, success=False))
        return attempt_id

    def login_retry_after(self, email: str, ip: str | None, *, trusted_device: bool = False) -> int | None:
        h = email_hash(email)
        checks = [([LoginAttempt.email_hash == h, LoginAttempt.ip == ip], LOGIN_LIMITS["email_ip"])]
        if not trusted_device:
            checks += [
                ([LoginAttempt.email_hash == h], LOGIN_LIMITS["email"]),
                ([LoginAttempt.ip == ip], LOGIN_LIMITS["ip"]),
            ]
        waits = [w for cond, limit in checks if (w := self._wait(cond, limit, LOGIN_WINDOW, "login", inclusive=True))]
        return max(waits) if waits else None

    def finish_login(self, attempt_id: str, email: str, ip: str | None, success: bool) -> None:
        if not success:
            return
        with self.db.session() as s:
            s.execute(update(LoginAttempt).where(LoginAttempt.id == attempt_id).values(success=True))
            # A correct password clears this (e-mail, IP) pair's failures
            s.execute(
                delete(LoginAttempt).where(
                    LoginAttempt.kind == "login",
                    LoginAttempt.email_hash == email_hash(email),
                    LoginAttempt.ip == ip,
                    LoginAttempt.success.is_(False),
                )
            )

    # -- re-authentication (password change, account deletion) ---------------

    def reauth_retry_after(self, user_id: str) -> int | None:
        return self._wait(
            [LoginAttempt.email_hash == _reauth_key(user_id)], REAUTH_LIMIT, LOGIN_WINDOW, "reauth", inclusive=False
        )

    def record_reauth_failure(self, user_id: str, ip: str | None) -> None:
        with self.db.session() as s:
            s.add(LoginAttempt(kind="reauth", email_hash=_reauth_key(user_id), ip=ip, success=False))

    # -- registration ----------------------------------------------------------

    def register_retry_after(self, ip: str | None) -> int | None:
        return self._wait([LoginAttempt.ip == ip], REGISTER_PER_IP, REGISTER_WINDOW, "register", inclusive=False)

    def record_register(self, ip: str | None) -> None:
        # Every registration attempt counts toward the per-IP limit
        with self.db.session() as s:
            s.add(LoginAttempt(kind="register", ip=ip, success=False))

    def prune(self) -> None:
        with self.db.session() as s:
            s.execute(delete(LoginAttempt).where(LoginAttempt.created_at < utcnow() - KEEP_FOR))
