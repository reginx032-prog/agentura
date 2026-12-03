"""Accounts: registration, login, logout, password change, account deletion."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from storage.db import Database
from storage.orm import AppFlag, User, utcnow

from .audit import AuditLog
from .crypto import SecretBox
from .passwords import burn_time, hash_password, needs_rehash, password_problems, verify_password
from .sessions import SessionService
from .throttle import Throttle, email_hash

GENERIC_LOGIN_ERROR = "Nieprawidłowy e-mail lub hasło."
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s.]+(\.[^@\s.]+)+$")
ADMIN_BOOTSTRAP_FLAG = "admin_bootstrap"


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.retry_after = retry_after


class PublicUser(BaseModel):
    """What the API returns about a user (no hashes, no internal flags)."""

    id: str
    email: str
    display_name: str | None
    plan: str
    is_admin: bool
    email_verified: bool
    created_at: datetime

    @classmethod
    def of(cls, user: User) -> "PublicUser":
        return cls(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            plan=user.plan,
            is_admin=user.is_admin,
            email_verified=user.email_verified,
            created_at=user.created_at,
        )


class LoginResult(BaseModel):
    user: PublicUser
    session_id: str
    csrf_token: str
    token: str  # goes only into the HttpOnly session cookie, never into a response body
    device_token: str | None = None  # goes only into the HttpOnly device cookie


def normalize_email(email: str) -> str:
    value = (email or "").strip().lower()
    if len(value) > 254 or not _EMAIL.match(value):
        raise AuthError("Niepoprawny adres e-mail.")
    return value


class UserService:
    def __init__(
        self,
        db: Database,
        sessions: SessionService,
        throttle: Throttle,
        audit: AuditLog,
        secret_box: SecretBox,
        *,
        admin_emails: list[str] | tuple[str, ...] = (),
        auto_first_admin: bool = False,
    ) -> None:
        self.db = db
        self.sessions = sessions
        self.throttle = throttle
        self.audit = audit
        self._device_key = secret_box.derive_key("device-cookie")
        self.admin_emails = {e.lower() for e in admin_emails}
        self.auto_first_admin = auto_first_admin

    # -- device cookies ------------------------------------------------------

    def _device_sig(self, email: str, device_id: str) -> str:
        msg = f"{email_hash(email)}|{device_id}".encode()
        return hmac.new(self._device_key, msg, hashlib.sha256).hexdigest()[:40]

    def issue_device_token(self, email: str) -> str:
        device_id = secrets.token_urlsafe(16)
        return f"{device_id}.{self._device_sig(email, device_id)}"

    def device_trusted(self, email: str, token: str | None) -> bool:
        if not token or len(token) > 100 or "." not in token:
            return False
        device_id, sig = token.split(".", 1)
        return hmac.compare_digest(sig, self._device_sig(email, device_id))

    # -- registration ----------------------------------------------------------

    def _claim_admin_bootstrap(self) -> bool:
        """Only one registration can ever claim this (primary-key insert)."""
        try:
            with self.db.session() as s:
                if (s.scalar(select(func.count(User.id))) or 0) > 0:
                    return False
                s.add(AppFlag(key=ADMIN_BOOTSTRAP_FLAG))
            return True
        except IntegrityError:
            return False

    def register(
        self, email: str, password: str, display_name: str | None, ip: str | None, user_agent: str | None
    ) -> LoginResult:
        if (wait := self.throttle.register_retry_after(ip)) is not None:
            raise AuthError("Zbyt wiele rejestracji z tego adresu. Spróbuj później.", 429, wait)
        self.throttle.record_register(ip)
        email = normalize_email(email)
        if problems := password_problems(password, email):
            raise AuthError(" ".join(problems))
        name = (display_name or "").strip()[:100] or None
        with self.db.session() as s:
            if s.scalar(select(User.id).where(User.email == email)):
                raise AuthError("Konto z tym adresem już istnieje.", 409)
        password_hash = hash_password(password)
        is_admin = email in self.admin_emails or (self.auto_first_admin and self._claim_admin_bootstrap())
        try:
            with self.db.session() as s:
                user = User(email=email, password_hash=password_hash, display_name=name, is_admin=is_admin)
                s.add(user)
                s.flush()
                token, row = self.sessions.create(s, user.id, ip, user_agent)
                result = LoginResult(
                    user=PublicUser.of(user),
                    session_id=row.id,
                    csrf_token=row.csrf_token,
                    token=token,
                    device_token=self.issue_device_token(email),
                )
        except IntegrityError:  # the same e-mail registered concurrently
            raise AuthError("Konto z tym adresem już istnieje.", 409) from None
        self.audit.record("register", user_id=result.user.id, ip=ip, user_agent=user_agent, admin=is_admin)
        return result

    # -- login / logout --------------------------------------------------------

    def login(
        self,
        email: str,
        password: str,
        ip: str | None,
        user_agent: str | None,
        device_token: str | None = None,
    ) -> LoginResult:
        try:
            email = normalize_email(email)
        except AuthError:
            # No account can have such an address: answer at once, without hashing work
            raise AuthError(GENERIC_LOGIN_ERROR, 401) from None
        trusted = self.device_trusted(email, device_token)
        attempt = self.throttle.begin_login(email, ip)
        if (wait := self.throttle.login_retry_after(email, ip, trusted_device=trusted)) is not None:
            raise AuthError("Zbyt wiele nieudanych prób logowania. Spróbuj ponownie za chwilę.", 429, wait)

        with self.db.session() as s:
            user = s.scalar(select(User).where(User.email == email))
            verified_hash = user.password_hash if user else None
        if user is None:
            burn_time(password)
            ok = False
        else:
            ok = verify_password(verified_hash, password) and user.is_active

        result: LoginResult | None = None
        if ok:
            values: dict = {"last_login_at": utcnow()}
            if needs_rehash(verified_hash):
                values["password_hash"] = hash_password(password)
            with self.db.session() as s:
                # Compare-and-swap: if the password changed (or the account was disabled)
                # while we were verifying, this login must not produce a session.
                swapped = s.execute(
                    update(User)
                    .where(User.id == user.id, User.password_hash == verified_hash, User.is_active.is_(True))
                    .values(**values)
                    .execution_options(synchronize_session=False)
                ).rowcount
                if swapped == 1:
                    token, row = self.sessions.create(s, user.id, ip, user_agent)
                    result = LoginResult(
                        user=PublicUser.of(user),
                        session_id=row.id,
                        csrf_token=row.csrf_token,
                        token=token,
                        device_token=device_token if trusted else self.issue_device_token(email),
                    )

        self.throttle.finish_login(attempt, email, ip, success=result is not None)
        if result is None:
            self.audit.record("login_failure", user_id=user.id if user else None, ip=ip, user_agent=user_agent)
            raise AuthError(GENERIC_LOGIN_ERROR, 401)
        self.audit.record("login_success", user_id=result.user.id, ip=ip, user_agent=user_agent)
        return result

    def logout(self, session_id: str, user_id: str, ip: str | None, user_agent: str | None) -> None:
        self.sessions.revoke(session_id, user_id)
        self.audit.record("logout", user_id=user_id, ip=ip, user_agent=user_agent)

    # -- re-authenticated actions ----------------------------------------------

    def _reauthenticate(self, user_id: str, password: str, ip: str | None) -> User:
        if (wait := self.throttle.reauth_retry_after(user_id)) is not None:
            raise AuthError("Zbyt wiele prób podania hasła. Spróbuj ponownie za chwilę.", 429, wait)
        with self.db.session() as s:
            user = s.get(User, user_id)
        if user is None or not verify_password(user.password_hash, password):
            self.throttle.record_reauth_failure(user_id, ip)
            raise AuthError("Obecne hasło jest nieprawidłowe.", 403)
        return user

    def change_password(
        self,
        user_id: str,
        current_password: str,
        new_password: str,
        ip: str | None,
        user_agent: str | None,
    ) -> LoginResult:
        """Changes the password, ends every session and returns a fresh one."""
        user = self._reauthenticate(user_id, current_password, ip)
        if problems := password_problems(new_password, user.email):
            raise AuthError(" ".join(problems))
        if verify_password(user.password_hash, new_password):
            raise AuthError("Nowe hasło musi się różnić od obecnego.")
        new_hash = hash_password(new_password)
        with self.db.session() as s:
            swapped = s.execute(
                update(User)
                .where(User.id == user_id, User.password_hash == user.password_hash)
                .values(password_hash=new_hash, password_changed_at=utcnow())
                .execution_options(synchronize_session=False)
            ).rowcount
            if swapped != 1:
                raise AuthError("Hasło zostało w międzyczasie zmienione. Zaloguj się ponownie.", 409)
            self.sessions.revoke_all(s, user_id)
            s.flush()
            token, row = self.sessions.create(s, user_id, ip, user_agent)
            fresh = s.get(User, user_id)
            result = LoginResult(user=PublicUser.of(fresh), session_id=row.id, csrf_token=row.csrf_token, token=token)
        self.audit.record("password_changed", user_id=user_id, ip=ip, user_agent=user_agent)
        return result

    def delete_account(
        self,
        user_id: str,
        password: str,
        ip: str | None,
        user_agent: str | None,
        before_delete: Callable[[str], None] | None = None,
    ) -> None:
        """Deletes the account and everything it owns (cascade).

        before_delete runs first, e.g. to revoke OAuth grants at the providers.
        """
        self._reauthenticate(user_id, password, ip)
        if before_delete is not None:
            before_delete(user_id)
        with self.db.session() as s:
            s.execute(delete(User).where(User.id == user_id))
        self.audit.record("account_deleted", user_id=user_id, ip=ip, user_agent=user_agent)
