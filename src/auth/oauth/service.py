"""OAuth connections: start, callback, fresh access tokens, disconnect.

Security model (providers.py covers the provider side):
  * state: 32 random bytes; only its SHA-256 is stored, bound to the user who
    started the flow and to the provider, valid 10 minutes, single use: it is
    marked used atomically before the code is exchanged.
  * the callback needs the same user's session cookie (SameSite=Lax cookies
    arrive on the provider's top-level redirect). A state started by another
    user is rejected, so nobody can link their external account to someone
    else's platform account, or slip a victim's account into their own
    (login-CSRF / account-linking attacks). Whoever presents a pending state
    uses it up, also another user's session or a browser without a session:
    when an attacker phishes a victim with the attacker's own authorization
    link, the victim's browser brings the response back here first, so that
    response (its code) can never be completed in the attacker's session
    later, e.g. after it leaked from a proxy log. With PKCE the code also
    stays bound to the flow that is now void.
  * PKCE S256 where the provider supports it; the verifier is stored encrypted
    (purpose "oauth_verifier", owner = user id). It is generated for every flow
    so the state row looks the same for every provider.
  * token bundles {access_token, refresh_token, expires_at, scope, token_type}
    are stored only encrypted (purpose "oauth_token", owner = user id).
  * the callback always answers with a 303 to the GUI carrying a fixed result
    code. Tokens, codes, states, verifiers and provider error text never reach
    a URL, an API response, the audit log or the application logs.

Connection.expires_at is set only when the connection itself runs out: Meta's
long-lived token (~60 days, no refresh). Google connections renew their access
tokens with the refresh token, so their column stays empty; the access-token
expiry lives in the encrypted bundle.

A token bundle that does not decrypt (the server's encryption keys changed,
e.g. APP_ENCRYPTION_KEYS lost the old key) is a server problem, not the
connection's: access_token answers 503 and writes nothing, so restoring the
key brings every connection back as it was. Only a bundle that decrypts but is
not a token bundle marks the connection "error" (the user must reconnect).

Multiple processes: the refresh lock is per process. Two workers refreshing the
same Google connection at once both succeed (Google keeps the refresh token
valid), so the worst case is one extra token request. Every write after a
refresh is guarded by the token ciphertext read before it: when a reconnect
(or another worker's refresh) lands meanwhile, the newer tokens win, and a
rejected refresh of the old tokens never marks the fresh connection broken.
"""

from __future__ import annotations

import hashlib
import logging
import secrets as pysecrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from storage.db import Database
from storage.orm import Connection, OAuthState, new_id, utcnow

from ..audit import AuditLog
from ..credentials import TOKEN_PURPOSE, AccountCatalog
from ..crypto import SecretBox, SecretError
from ..users import AuthError
from .providers import Identity, OAuthProvider, ProviderError, TokenSet, build_providers, pkce_challenge

if TYPE_CHECKING:
    from webapi.config import Settings

log = logging.getLogger(__name__)

VERIFIER_PURPOSE = "oauth_verifier"
STATE_BYTES = 32
VERIFIER_BYTES = 64  # 86 characters, inside RFC 7636's 43-128
STATE_TTL = timedelta(minutes=10)
MAX_PENDING_STATES = 10  # per user; the oldest pending flows are dropped beyond that
REFRESH_MARGIN = timedelta(minutes=2)
MAX_STATE_CHARS = 128
MAX_CODE_CHARS = 4096
USER_AGENT = "agent-platform/0.2 (oauth connections)"

SUCCESS_REDIRECT = "/#/zrodla?connected={provider}"
ERROR_REDIRECT = "/#/zrodla?connection_error={code}"
CALLBACK_ERRORS = frozenset({"denied", "invalid_state", "expired", "exchange_failed", "not_configured"})

# Polish texts stored in Connection.last_error / raised to callers (never contain secrets)
EXPIRED_MESSAGE = "Dostęp wygasł. Połącz konto ponownie."
REJECTED_MESSAGE = "Dostawca odrzucił odnowienie dostępu (zgoda cofnięta lub wygasła). Połącz konto ponownie."
NO_REFRESH_MESSAGE = "Brak tokenu odświeżania. Połącz konto ponownie."
UNREADABLE_MESSAGE = "Nie można odczytać zapisanego dostępu. Połącz konto ponownie."
UNDECRYPTABLE_MESSAGE = (
    "Serwer nie może teraz odczytać zapisanego dostępu do konta. Spróbuj ponownie później, "
    "a jeśli problem się powtarza, zgłoś go administratorowi."
)
TEMPORARY_MESSAGE = "Nie udało się teraz odnowić dostępu u dostawcy. Spróbuj ponownie za chwilę."
STATUS_MESSAGES = {
    "expired": EXPIRED_MESSAGE,
    "revoked": "Dostęp został cofnięty. Połącz konto ponownie.",
    "error": "Połączenie wymaga ponownego zalogowania. Połącz konto ponownie.",
}


class OAuthError(AuthError):
    """A user-facing error: Polish message + HTTP status (the app's AuthError handler renders it)."""


@dataclass(frozen=True)
class ProviderInfo:
    id: str
    name: str
    configured: bool
    sources: list[str]
    redirect_uri: str


@dataclass(frozen=True)
class ConnectionInfo:
    """A connection as the API shows it: no tokens."""

    id: str
    provider: str
    account_label: str | None
    scopes: list[str]
    status: str
    created_at: datetime
    expires_at: datetime | None


@dataclass(frozen=True)
class _PendingFlow:
    verifier_enc: str
    scopes: list[str]
    source_ids: list[str]


@dataclass(frozen=True)
class _Claim:
    """What presenting a state gave: the pending flow, or the callback error code."""

    flow: _PendingFlow | None = None
    reason: str = "invalid_state"
    other_owner: str | None = None  # owner of a pending flow another session presented (now void)


def hash_state(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def _epoch(value: datetime | None) -> int | None:
    return int(value.timestamp()) if value is not None else None


def _from_epoch(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc)


class OAuthService:
    def __init__(
        self,
        settings: "Settings",
        db: Database,
        secrets: SecretBox,
        audit: AuditLog,
        *,
        providers: dict[str, OAuthProvider] | None = None,
        catalog: AccountCatalog | None = None,
        http: httpx.Client | None = None,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.db = db
        self.secrets = secrets
        self.audit = audit
        self.providers = providers if providers is not None else build_providers(settings)
        # Which account sources each provider serves and the scopes they need
        self.catalog = catalog or AccountCatalog.from_registry()
        self.now = now
        self._http = http
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        # Connections whose tokens did not decrypt, already logged (cleared when they decrypt again)
        self._undecryptable: set[str] = set()

    # -- HTTP client (injectable: tests use httpx.MockTransport) ---------------

    @property
    def http(self) -> httpx.Client:
        with self._guard:
            if self._http is None:
                self._http = httpx.Client(
                    timeout=httpx.Timeout(10.0, connect=5.0),
                    follow_redirects=False,
                    headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                )
            return self._http

    @http.setter
    def http(self, client: httpx.Client) -> None:
        with self._guard:
            self._http = client

    # -- Providers -------------------------------------------------------------

    def providers_info(self) -> list[ProviderInfo]:
        return [
            ProviderInfo(
                id=p.id,
                name=p.name,
                configured=p.configured,
                sources=self.catalog.for_provider(p.id),
                redirect_uri=p.redirect_uri,
            )
            for p in self.providers.values()
        ]

    def _configured(self, provider_id: str) -> OAuthProvider:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise OAuthError("Nieznany dostawca logowania.", 404)
        if not provider.configured:
            raise OAuthError(f"Łączenie z kontem {provider.name} nie jest skonfigurowane na tym serwerze.", 503)
        return provider

    # -- Start -----------------------------------------------------------------

    def start(self, user_id: str, provider_id: str, source_ids: list[str]) -> str:
        """Create a pending flow and return the provider's authorization URL."""
        provider = self._configured(provider_id)
        wanted = list(dict.fromkeys(source_ids))
        if not wanted:
            raise OAuthError("Wybierz co najmniej jedno źródło do połączenia.")
        served = self.catalog.for_provider(provider.id)
        foreign = [s for s in wanted if s not in served]
        if foreign:
            known = [cls.name for cls in (self.catalog.get(s) for s in foreign) if cls is not None]
            if len(known) < len(foreign):
                raise OAuthError("Nieznane źródło danych.")
            raise OAuthError(f"Przez {provider.name} nie połączysz: {', '.join(known)}.")

        scopes = self.catalog.scopes_for(provider.base_scopes, wanted)
        state = pysecrets.token_urlsafe(STATE_BYTES)
        verifier = pysecrets.token_urlsafe(VERIFIER_BYTES)
        now = self.now()
        with self.db.session() as s:
            self._prune_states(s, user_id, now)
            s.add(
                OAuthState(
                    id=new_id(),
                    state_hash=hash_state(state),
                    user_id=user_id,
                    provider=provider.id,
                    code_verifier_enc=self.secrets.encrypt_json(verifier, purpose=VERIFIER_PURPOSE, owner=user_id),
                    scopes=" ".join(scopes),
                    source_ids=" ".join(wanted),
                    created_at=now,
                    expires_at=now + STATE_TTL,
                )
            )
        return provider.authorization_url(state=state, scopes=scopes, code_challenge=pkce_challenge(verifier))

    @staticmethod
    def _prune_states(s: Session, user_id: str, now: datetime) -> None:
        """Drop this user's finished flows and cap the pending ones."""
        s.execute(
            delete(OAuthState).where(
                OAuthState.user_id == user_id,
                or_(OAuthState.used_at.is_not(None), OAuthState.expires_at <= now),
            )
        )
        pending = s.scalars(
            select(OAuthState.id).where(OAuthState.user_id == user_id).order_by(OAuthState.created_at.desc())
        ).all()
        if len(pending) >= MAX_PENDING_STATES:
            s.execute(delete(OAuthState).where(OAuthState.id.in_(pending[MAX_PENDING_STATES - 1 :])))

    # -- Callback --------------------------------------------------------------

    def complete(
        self,
        provider_id: str,
        *,
        user_id: str | None,
        state: str | None,
        code: str | None,
        error: str | None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> str:
        """Finish a flow; returns where to send the browser (always a fixed GUI address)."""
        provider = self.providers.get(provider_id)
        if provider is None:
            return self._fail(None, "invalid_state", user_id, ip, user_agent)
        if not provider.configured:
            return self._fail(provider, "not_configured", user_id, ip, user_agent)
        if not state or len(state) > MAX_STATE_CHARS:
            return self._fail(provider, "invalid_state", user_id, ip, user_agent)

        # user_id is None when the session cookie did not come back (logged out, other browser...):
        # the state is still used up, see _claim_state
        claim = self._claim_state(user_id, provider.id, state)
        if claim.other_owner is not None:
            self._record_foreign_use(provider, claim.other_owner)
        flow = claim.flow
        if flow is None or user_id is None:  # (a flow is only ever handed to its owner's session)
            return self._fail(provider, claim.reason, user_id, ip, user_agent)
        if error:  # the provider's error text is never echoed: one of two fixed codes
            reason = "denied" if error == "access_denied" else "exchange_failed"
            return self._fail(provider, reason, user_id, ip, user_agent)
        if not code or len(code) > MAX_CODE_CHARS:
            return self._fail(provider, "exchange_failed", user_id, ip, user_agent)

        try:
            verifier = self.secrets.decrypt_json(flow.verifier_enc, purpose=VERIFIER_PURPOSE, owner=user_id)
        except SecretError:
            log.warning("OAuth %s: the stored PKCE verifier cannot be decrypted", provider.id)
            return self._fail(provider, "exchange_failed", user_id, ip, user_agent)
        try:
            tokens = provider.exchange_code(self.http, code=code, code_verifier=str(verifier))
            granted = provider.granted_scopes(self.http, tokens, flow.scopes)
            identity = provider.identity(self.http, tokens)
        except ProviderError as e:
            log.warning("OAuth %s: authorization could not be completed: %s", provider.id, e)
            return self._fail(provider, "exchange_failed", user_id, ip, user_agent)

        # Users can untick permissions on the consent screen: keep only what serves a requested source
        bindings = {source_id: self.catalog.binding(source_id) for source_id in flow.source_ids}
        served = [
            source_id
            for source_id, binding in bindings.items()
            if binding is not None and binding.provider == provider.id and set(binding.scopes) <= set(granted)
        ]
        if not served:
            return self._fail(provider, "denied", user_id, ip, user_agent)

        connection_id, reconnected = self._save_connection(user_id, provider, identity, tokens, granted)
        self.audit.record(
            "connection_added",
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            provider=provider.id,
            connection_id=connection_id,
            sources=served,
            scopes=granted,
            reconnected=reconnected,
        )
        return SUCCESS_REDIRECT.format(provider=provider.id)

    def _fail(
        self,
        provider: OAuthProvider | None,
        code: str,
        user_id: str | None,
        ip: str | None,
        user_agent: str | None,
    ) -> str:
        assert code in CALLBACK_ERRORS
        provider_id = provider.id if provider else None
        log.info("OAuth callback for %s ended with %s", provider_id or "unknown provider", code)
        if user_id:  # unauthenticated noise is not worth an audit row
            self.audit.record(
                "connection_failed", user_id=user_id, ip=ip, user_agent=user_agent, provider=provider_id, reason=code
            )
        return ERROR_REDIRECT.format(code=code)

    def _record_foreign_use(self, provider: OAuthProvider, owner_id: str) -> None:
        """Someone else's session brought this user's pending flow back (phishing, or a leaked URL)."""
        log.warning("OAuth %s: a pending authorization came back in another session and is now void", provider.id)
        # The presenting browser's address stays out of the owner's audit trail: it may be a victim's
        self.audit.record(
            "connection_failed", user_id=owner_id, provider=provider.id, reason="invalid_state", other_session=True
        )

    def _claim_state(self, user_id: str | None, provider_id: str, state: str) -> _Claim:
        """Single use: whoever presents a pending state uses it up before anything else is checked.

        That includes another user's session and a browser without a session
        (user_id None): an authorization response that reached the wrong browser
        (the owner phished a victim with the owner's own authorization link) or
        leaked from a log can then never be completed in the owner's session.
        """
        now = self.now()
        with self.db.session() as s:
            row = s.scalar(select(OAuthState).where(OAuthState.state_hash == hash_state(state)))
            if row is None:
                return _Claim()  # unknown (never issued, or pruned)
            claimed = s.execute(
                update(OAuthState)
                .where(OAuthState.id == row.id, OAuthState.used_at.is_(None))
                .values(used_at=now)
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                return _Claim()  # replayed
            if row.user_id != user_id:
                return _Claim(other_owner=row.user_id)
            if row.provider != provider_id:
                return _Claim()
            if row.expires_at <= now:
                return _Claim(reason="expired")
            return _Claim(flow=_PendingFlow(row.code_verifier_enc, row.scopes.split(), row.source_ids.split()))

    def _token_expiry(self, provider: OAuthProvider, tokens: TokenSet, now: datetime) -> datetime | None:
        if tokens.expires_in:
            return now + timedelta(seconds=tokens.expires_in)
        return now + provider.default_lifetime if provider.default_lifetime else None

    def _save_connection(
        self, user_id: str, provider: OAuthProvider, identity: Identity, tokens: TokenSet, granted: list[str]
    ) -> tuple[str, bool]:
        """Insert or update the user's connection to this external account. Returns (id, existed)."""
        now = self.now()
        token_expires = self._token_expiry(provider, tokens, now)
        scope = " ".join(granted)
        for attempt in (1, 2):
            try:
                with self.db.session() as s:
                    row = s.scalar(
                        select(Connection).where(
                            Connection.user_id == user_id,
                            Connection.provider == provider.id,
                            Connection.account_id == identity.account_id,
                        )
                    )
                    refresh_token = tokens.refresh_token
                    if refresh_token is None and row is not None:
                        refresh_token = self._bundle(row).get("refresh_token")  # keep the one we had
                    bundle = {
                        "access_token": tokens.access_token,
                        "refresh_token": refresh_token,
                        "expires_at": _epoch(token_expires),
                        "scope": scope,
                        "token_type": tokens.token_type,
                    }
                    values = {
                        "account_label": identity.label,
                        "scopes": scope,
                        "token_enc": self.secrets.encrypt_json(bundle, purpose=TOKEN_PURPOSE, owner=user_id),
                        "status": "active",
                        "last_error": None,
                        "expires_at": None if provider.refreshable else token_expires,
                    }
                    if row is None:
                        row = Connection(
                            id=new_id(), user_id=user_id, provider=provider.id, account_id=identity.account_id, **values
                        )
                        s.add(row)
                        return row.id, False
                    for key, value in values.items():
                        setattr(row, key, value)
                    return row.id, True
            except IntegrityError:
                # The same account was connected concurrently (two tabs): update that row instead
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def _bundle(self, row: Connection) -> dict[str, Any]:
        try:
            bundle = self.secrets.decrypt_json(row.token_enc, purpose=TOKEN_PURPOSE, owner=row.user_id)
        except SecretError:
            log.warning("tokens of connection %s cannot be decrypted", row.id)
            return {}
        return bundle if isinstance(bundle, dict) else {}

    # -- Listing ---------------------------------------------------------------

    def list_connections(self, user_id: str) -> list[ConnectionInfo]:
        now = self.now()
        with self.db.session() as s:
            self._expire_due(s, user_id, now)
            rows = s.scalars(
                select(Connection).where(Connection.user_id == user_id).order_by(Connection.created_at, Connection.id)
            ).all()
            return [
                ConnectionInfo(
                    id=r.id,
                    provider=r.provider,
                    account_label=r.account_label,
                    scopes=r.scopes.split(),
                    status=r.status,
                    created_at=r.created_at,
                    expires_at=r.expires_at,
                )
                for r in rows
            ]

    @staticmethod
    def _expire_due(s: Session, user_id: str, now: datetime) -> None:
        """Mark connections whose non-refreshable token ran out as expired."""
        s.execute(
            update(Connection)
            .where(
                Connection.user_id == user_id,
                Connection.status == "active",
                Connection.expires_at.is_not(None),
                Connection.expires_at <= now,
            )
            .values(status="expired", last_error=EXPIRED_MESSAGE)
            .execution_options(synchronize_session=False)
        )

    # -- Fresh access tokens (for connectors) ----------------------------------

    def _lock(self, connection_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(connection_id)
            if lock is None:
                lock = self._locks[connection_id] = threading.Lock()
            return lock

    def _undecryptable_once(self, connection_id: str, provider_id: str) -> None:
        """Warn once per connection (until it decrypts again) that its tokens do not decrypt. No token material."""
        with self._guard:
            if connection_id in self._undecryptable:
                return
            self._undecryptable.add(connection_id)
        log.warning(
            "OAuth %s: the tokens of connection %s cannot be decrypted (were the encryption keys changed?); "
            "answering 503 and leaving the connection as it is",
            provider_id,
            connection_id,
        )

    def api_params(self, provider_id: str, access_token: str) -> dict[str, str]:
        """Query parameters the provider's data APIs want next to this token (Meta: appsecret_proof)."""
        provider = self.providers.get(provider_id)
        return provider.api_params(access_token) if provider is not None else {}

    def _decrypts_again(self, connection_id: str) -> None:
        with self._guard:
            self._undecryptable.discard(connection_id)

    def access_token(self, user_id: str, connection_id: str) -> str:
        """A valid access token for this user's connection, refreshed when it expires within 2 minutes.

        Raises OAuthError: 404 unknown connection; 409 the user must reconnect
        (expired, revoked, refresh rejected, tokens unusable); 503 the provider is
        unreachable or not configured right now, or the stored tokens do not
        decrypt with the server's keys (status stays active, try again later).
        """
        with self._lock(connection_id):
            now = self.now()
            problem: OAuthError | None = None
            bundle: dict[str, Any] = {}
            provider_id = token_enc = ""
            with self.db.session() as s:
                row = s.scalar(select(Connection).where(Connection.id == connection_id, Connection.user_id == user_id))
                if row is None:
                    raise OAuthError("Nie ma takiego połączenia.", 404)
                if row.status != "active":
                    raise OAuthError(STATUS_MESSAGES.get(row.status, STATUS_MESSAGES["error"]), 409)
                provider_id, token_enc = row.provider, row.token_enc
                if row.expires_at is not None and row.expires_at <= now:
                    row.status, row.last_error = "expired", EXPIRED_MESSAGE
                    problem = OAuthError(EXPIRED_MESSAGE, 409)
                else:
                    try:
                        decrypted = self.secrets.decrypt_json(row.token_enc, purpose=TOKEN_PURPOSE, owner=user_id)
                    except SecretError:
                        # The server's keys changed (or the ciphertext is not this user's): nothing is
                        # written, so the connection works again as soon as the key is restored
                        self._undecryptable_once(row.id, row.provider)
                        problem = OAuthError(UNDECRYPTABLE_MESSAGE, 503)
                    else:
                        self._decrypts_again(row.id)
                        if isinstance(decrypted, dict) and isinstance(decrypted.get("access_token"), str):
                            bundle = decrypted
                        else:  # decrypts, but holds no usable tokens: only a reconnect fixes that
                            row.status, row.last_error = "error", UNREADABLE_MESSAGE
                            problem = OAuthError(UNREADABLE_MESSAGE, 409)
            if problem is not None:  # raised after the commit, so a new status is kept
                raise problem

            provider = self.providers.get(provider_id)
            token_expires = _from_epoch(bundle.get("expires_at"))
            if (
                provider is None
                or not provider.refreshable
                or token_expires is None
                or token_expires - now > REFRESH_MARGIN
            ):
                return bundle["access_token"]
            return self._refresh(user_id, connection_id, provider, bundle, token_enc)

    def _refresh(
        self, user_id: str, connection_id: str, provider: OAuthProvider, bundle: dict[str, Any], token_enc: str
    ) -> str:
        """token_enc: the stored ciphertext the bundle came from; writes happen only while it is unchanged."""
        refresh_token = bundle.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise self._give_up(user_id, connection_id, token_enc, "error", NO_REFRESH_MESSAGE)
        if not provider.configured:
            raise OAuthError(f"Łączenie z kontem {provider.name} nie jest skonfigurowane na tym serwerze.", 503)
        try:
            fresh = provider.refresh(self.http, refresh_token)
        except ProviderError as e:
            log.warning("OAuth %s: refreshing connection %s failed: %s", provider.id, connection_id, e)
            if e.temporary:  # network trouble or provider outage: keep the connection active
                self._set_problem(user_id, connection_id, token_enc, None, TEMPORARY_MESSAGE)
                raise OAuthError(TEMPORARY_MESSAGE, 503) from None
            raise self._give_up(user_id, connection_id, token_enc, "error", REJECTED_MESSAGE) from None

        updated = {
            **bundle,
            "access_token": fresh.access_token,
            "refresh_token": fresh.refresh_token or refresh_token,  # Google may rotate it
            "expires_at": _epoch(self._token_expiry(provider, fresh, self.now())),
            "token_type": fresh.token_type,
        }
        if fresh.scopes is not None:
            updated["scope"] = " ".join(fresh.scopes)
        with self.db.session() as s:
            row = s.scalar(select(Connection).where(Connection.id == connection_id, Connection.user_id == user_id))
            if row is None:  # disconnected while we were refreshing
                raise OAuthError("Nie ma takiego połączenia.", 404)
            if row.token_enc != token_enc:
                # Reconnected (or refreshed by another worker) meanwhile: the newer tokens stay. The
                # access token minted here belongs to the same external account and is still valid.
                return fresh.access_token
            row.token_enc = self.secrets.encrypt_json(updated, purpose=TOKEN_PURPOSE, owner=user_id)
            row.status, row.last_error = "active", None
            if fresh.scopes is not None:
                row.scopes = " ".join(fresh.scopes)
        return fresh.access_token

    def _give_up(self, user_id: str, connection_id: str, token_enc: str, status: str, message: str) -> OAuthError:
        """Mark the connection as needing a reconnect, unless its tokens were replaced meanwhile."""
        if self._set_problem(user_id, connection_id, token_enc, status, message):
            return OAuthError(message, 409)
        return OAuthError(TEMPORARY_MESSAGE, 503)  # newer tokens arrived meanwhile: the next try uses them

    def _set_problem(
        self, user_id: str, connection_id: str, token_enc: str, status: str | None, message: str
    ) -> bool:
        """Record a problem on the connection while it still holds these tokens. True when recorded."""
        values: dict[str, Any] = {"last_error": message}
        if status is not None:
            values["status"] = status
        with self.db.session() as s:
            result = s.execute(
                update(Connection)
                .where(
                    Connection.id == connection_id,
                    Connection.user_id == user_id,
                    Connection.token_enc == token_enc,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            return result.rowcount == 1

    # -- Disconnect ------------------------------------------------------------

    def disconnect(
        self, user_id: str, connection_id: str, *, ip: str | None = None, user_agent: str | None = None
    ) -> bool:
        """Revoke at the provider (best effort), delete the row. False when the user has no such connection."""
        with self.db.session() as s:
            row = s.scalar(select(Connection).where(Connection.id == connection_id, Connection.user_id == user_id))
            if row is None:
                return False
            provider_id, account_id = row.provider, row.account_id
            bundle = self._bundle(row)
            # Revoking ends the provider-side grant of that external account for this app, which would
            # also cut off another connection to the same account (e.g. a colleague's platform account).
            # Only existence is checked here; nothing about that other row reaches this user.
            shared = (
                s.scalar(
                    select(Connection.id)
                    .where(
                        Connection.provider == provider_id,
                        Connection.account_id == account_id,
                        Connection.id != connection_id,
                    )
                    .limit(1)
                )
                is not None
            )

        revoked = False
        provider = self.providers.get(provider_id)
        if provider is not None and bundle and not shared:
            try:
                provider.revoke(self.http, bundle)
                revoked = True
            except ProviderError as e:
                log.warning(
                    "OAuth %s: revoking connection %s failed, removed locally: %s", provider_id, connection_id, e
                )
            except Exception as e:  # best effort: nothing may keep the user's tokens stored after they asked
                log.warning(  # the type only: an unexpected exception's text could quote a token
                    "OAuth %s: revoking connection %s failed unexpectedly (%s), removed locally",
                    provider_id,
                    connection_id,
                    type(e).__name__,
                )

        with self.db.session() as s:
            s.execute(
                delete(Connection)
                .where(Connection.id == connection_id, Connection.user_id == user_id)
                .execution_options(synchronize_session=False)
            )
        with self._guard:
            self._locks.pop(connection_id, None)
            self._undecryptable.discard(connection_id)
        self.audit.record(
            "connection_removed",
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            provider=provider_id,
            connection_id=connection_id,
            revoked_at_provider=revoked,
        )
        return True
