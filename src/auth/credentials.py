"""Credentials of the user's account sources: typed values (encrypted) + what OAuth connections fill in.

DbCredentialStore is the agentcore CredentialStore of the web app. For one user
and one account source, get() returns the values the user typed (one
AccountCredential row, encrypted with purpose "account_credentials" and owner
"<user_id>:<source_id>") merged with values taken from the user's OAuth
connections, and access_token() a fresh access token of the connection serving
the source (through OAuthService, which refreshes it).

AccountCatalog says which account sources exist and how OAuth serves them. The
sources declare it themselves (AccountSource.oauth: provider, scopes, the
credential keys a connection fills) and the agent registry collects them from
every agent, so an account source an industry agent adds is connectable like
the mother's. The OAuth service (scopes to request, sources per provider), this
store and the /api/accounts endpoints all read the same catalog. Keys an OAuth
binding fills are never typed by the user and never stored in
AccountCredential: they come from a live connection.

Everything get() and access_token() return is secret material for connectors
only: never log it, return it from the API or show it to the model.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentcore.sources.accounts import AccountSource, OAuthBinding
from agentcore.sources.credentials import AccessToken, CredentialError, CredentialStore
from storage.db import Database
from storage.orm import AccountCredential, Connection, new_id, utcnow

from .crypto import SecretBox, SecretError
from .users import AuthError

log = logging.getLogger(__name__)

CREDENTIALS_PURPOSE = "account_credentials"
TOKEN_PURPOSE = "oauth_token"  # OAuth token bundles of connections (owner = user id)

class AccountCatalog:
    """The account sources users can connect, by id, with their OAuth bindings.

    Built from a callable so it follows the agent registry (see from_registry):
    an agent registered later is seen at the next call.
    """

    def __init__(self, sources: Callable[[], Iterable[type[AccountSource]]] | Iterable[type[AccountSource]]) -> None:
        if callable(sources):
            self._load = sources
        else:
            fixed = tuple(sources)
            self._load = lambda: fixed

    @classmethod
    def from_registry(cls, registry: object | None = None) -> "AccountCatalog":
        """The account sources of the mother and of every agent in the registry (default: the global one)."""
        if registry is None:
            from agentcore import registry as default_registry

            registry = default_registry
        return cls(registry.account_sources)  # type: ignore[attr-defined]

    def all(self) -> list[type[AccountSource]]:
        return list(self._load())

    def get(self, source_id: str) -> type[AccountSource] | None:
        return next((cls for cls in self._load() if cls.id == source_id), None)

    def binding(self, source_id: str) -> OAuthBinding | None:
        cls = self.get(source_id)
        return cls.oauth if cls is not None else None

    def oauth_fields(self, source_id: str) -> list[str]:
        """Credential keys of this source that only an OAuth connection fills."""
        binding = self.binding(source_id)
        return list(binding.fields) if binding else []

    def for_provider(self, provider_id: str) -> list[str]:
        """Ids of the sources a connection to this provider serves, in catalog order."""
        return [cls.id for cls in self._load() if cls.oauth is not None and cls.oauth.provider == provider_id]

    def scopes_for(self, base_scopes: Iterable[str], source_ids: Iterable[str]) -> list[str]:
        """The provider's base scopes plus what each source needs, without repeats."""
        scopes = list(dict.fromkeys(base_scopes))
        for source_id in source_ids:
            binding = self.binding(source_id)
            for scope in binding.scopes if binding else ():
                if scope not in scopes:
                    scopes.append(scope)
        return scopes


class TokenSource(Protocol):
    """What DbCredentialStore needs from the OAuth service (auth.oauth.OAuthService)."""

    def access_token(self, user_id: str, connection_id: str) -> str: ...

    def api_params(self, provider_id: str, access_token: str) -> dict[str, str]: ...


def credential_owner(user_id: str, source_id: str) -> str:
    """Encryption owner of a user's typed credentials for one source."""
    return f"{user_id}:{source_id}"


@dataclass(frozen=True)
class AccountState:
    """What the accounts API may show about stored credentials: key names, never values."""

    stored_keys: frozenset[str]
    connected: bool  # an active connection fills this source's OAuth keys
    connection_id: str | None


class DbCredentialStore(CredentialStore):
    def __init__(
        self,
        db: Database,
        secrets: SecretBox,
        *,
        catalog: AccountCatalog | None = None,
        tokens: TokenSource | None = None,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.db = db
        self.secrets = secrets
        self.catalog = catalog or AccountCatalog.from_registry()
        self.tokens = tokens  # the OAuth service; None: access_token() always refuses
        self.now = now

    # -- CredentialStore -------------------------------------------------------

    def get(self, user_id: str | None, source_id: str) -> dict[str, str] | None:
        """Typed values merged with the values a usable OAuth connection provides (None if nothing)."""
        if not user_id:
            return None
        with self.db.session() as s:
            values = self._stored(s, user_id, source_id)
            values.update(self._from_connection(s, user_id, source_id)[0])
        return values or None

    def access_token(self, user_id: str | None, source_id: str) -> AccessToken:
        """A fresh access token of the user's connection serving this source (refreshed when due).

        Raises CredentialError with a Polish message: no such connection, the
        user must reconnect, or the provider/encryption is unavailable right now.
        """
        binding = self.catalog.binding(source_id)
        if binding is None or binding.provider is None:
            raise CredentialError("To źródło nie łączy się przez logowanie do konta.")
        if not user_id:
            raise CredentialError("Brak zalogowanego użytkownika, więc nie ma połączonych kont.")
        if self.tokens is None:
            raise CredentialError("Na tym serwerze nie można łączyć kont przez logowanie (OAuth).")
        connection_id = self.connection_for(user_id, source_id)
        if connection_id is None:
            raise CredentialError(
                "Brak aktywnego połączenia konta z uprawnieniem do tych danych. Połącz konto w zakładce Źródła."
            )
        try:
            token = self.tokens.access_token(user_id, connection_id)
            params = self.tokens.api_params(binding.provider, token)
        except AuthError as e:  # OAuthError: Polish, safe to show; 503 = try again later
            raise CredentialError(e.message, temporary=e.status >= 500) from None
        return AccessToken(token=token, params=params, provider=binding.provider)

    def set(self, user_id: str, source_id: str, values: dict[str, str]) -> None:
        """Replace the typed values; blank values and keys filled by OAuth are dropped."""
        skip = set(self.catalog.oauth_fields(source_id))
        clean = {
            k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str) and v and k not in skip
        }
        for attempt in (1, 2):
            try:
                with self.db.session() as s:
                    row = self._row(s, user_id, source_id)
                    if not clean:
                        if row is not None:
                            s.delete(row)
                        return
                    enc = self.secrets.encrypt_json(
                        clean, purpose=CREDENTIALS_PURPOSE, owner=credential_owner(user_id, source_id)
                    )
                    if row is None:
                        s.add(AccountCredential(id=new_id(), user_id=user_id, source_id=source_id, values_enc=enc))
                    else:
                        row.values_enc = enc
                return
            except IntegrityError:
                # A concurrent first save of the same source won the insert: retry as an update
                if attempt == 2:
                    raise

    def delete(self, user_id: str, source_id: str) -> None:
        self.remove(user_id, source_id)

    # -- Helpers for the accounts API and connectors ---------------------------

    def remove(self, user_id: str, source_id: str) -> bool:
        """Delete the typed values; True when something was stored."""
        with self.db.session() as s:
            result = s.execute(
                delete(AccountCredential).where(
                    AccountCredential.user_id == user_id, AccountCredential.source_id == source_id
                )
            )
            return result.rowcount > 0

    def stored_values(self, user_id: str, source_id: str) -> dict[str, str]:
        """Only what the user typed (decrypted). For merging updates; never return it from the API."""
        with self.db.session() as s:
            return self._stored(s, user_id, source_id)

    def account_state(self, user_id: str, source_id: str) -> AccountState:
        with self.db.session() as s:
            stored = self._stored(s, user_id, source_id)
            filled, connection_id = self._from_connection(s, user_id, source_id)
        return AccountState(stored_keys=frozenset(stored), connected=bool(filled), connection_id=connection_id)

    def connection_for(self, user_id: str, source_id: str) -> str | None:
        """Id of the connection serving this source, for OAuthService.access_token()."""
        with self.db.session() as s:
            return self._from_connection(s, user_id, source_id)[1]

    # -- Internals -------------------------------------------------------------

    @staticmethod
    def _row(s: Session, user_id: str, source_id: str) -> AccountCredential | None:
        return s.scalar(
            select(AccountCredential).where(
                AccountCredential.user_id == user_id, AccountCredential.source_id == source_id
            )
        )

    def _stored(self, s: Session, user_id: str, source_id: str) -> dict[str, str]:
        row = self._row(s, user_id, source_id)
        if row is None:
            return {}
        try:
            data = self.secrets.decrypt_json(
                row.values_enc, purpose=CREDENTIALS_PURPOSE, owner=credential_owner(user_id, source_id)
            )
        except SecretError:
            log.warning("credentials of user %s for source %s cannot be decrypted; ignoring them", user_id, source_id)
            return {}
        if not isinstance(data, dict):
            return {}
        skip = set(self.catalog.oauth_fields(source_id))
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v and k not in skip}

    def _from_connection(self, s: Session, user_id: str, source_id: str) -> tuple[dict[str, str], str | None]:
        """Values for the OAuth keys from the newest usable connection, and its id."""
        binding = self.catalog.binding(source_id)
        if binding is None or binding.provider is None:
            return {}, None
        now = self.now()
        rows = s.scalars(
            select(Connection)
            .where(
                Connection.user_id == user_id,
                Connection.provider == binding.provider,
                Connection.status == "active",
            )
            .order_by(Connection.updated_at.desc(), Connection.created_at.desc())
        ).all()
        for row in rows:
            if row.expires_at is not None and row.expires_at <= now:
                continue  # a non-refreshable token ran out (OAuthService marks it expired)
            if not set(binding.scopes) <= set(row.scopes.split()):
                continue  # this account was not granted what the source needs
            try:
                bundle = self.secrets.decrypt_json(row.token_enc, purpose=TOKEN_PURPOSE, owner=user_id)
            except SecretError:
                log.warning("tokens of connection %s cannot be decrypted; skipping it", row.id)
                continue
            if not isinstance(bundle, dict):
                continue
            values = {key: bundle.get(token) for key, token in binding.fields.items()}
            if all(isinstance(v, str) and v for v in values.values()):
                return values, row.id  # type: ignore[return-value]
        return {}, None
