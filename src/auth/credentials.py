"""Credentials of the user's account sources: typed values (encrypted) + what OAuth connections fill in.

DbCredentialStore is the agentcore CredentialStore of the web app. For one user
and one account source, get() returns the values the user typed (one
AccountCredential row, encrypted with purpose "account_credentials" and owner
"<user_id>:<source_id>") merged with values taken from the user's OAuth
connections.

SOURCE_OAUTH is the single table saying which provider and scopes serve an
account source and which credential keys the connection fills. The OAuth
providers (scopes to request, sources per provider), this store and the
/api/accounts endpoints all read it. Keys listed there are never typed by the
user and never stored in AccountCredential: they come from a live connection.

Everything get() returns is secret material for connectors only: never log it,
return it from the API or show it to the model.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentcore.sources.accounts import ACCOUNT_SOURCES, AccountSource
from agentcore.sources.credentials import CredentialStore
from storage.db import Database
from storage.orm import AccountCredential, Connection, new_id, utcnow

from .crypto import SecretBox, SecretError

log = logging.getLogger(__name__)

CREDENTIALS_PURPOSE = "account_credentials"
TOKEN_PURPOSE = "oauth_token"  # OAuth token bundles of connections (owner = user id)

GOOGLE_ANALYTICS_READONLY = "https://www.googleapis.com/auth/analytics.readonly"
GOOGLE_ADWORDS = "https://www.googleapis.com/auth/adwords"
META_ADS_READ = "ads_read"


@dataclass(frozen=True)
class OAuthBinding:
    """How an OAuth connection serves one account source."""

    provider: str | None  # "google" | "meta"; None = filled by a flow the platform does not offer yet
    scopes: tuple[str, ...]  # what the connection must have been granted for this source
    fields: Mapping[str, str]  # credential key -> token in the connection's bundle that fills it


def _fills(**fields: str) -> Mapping[str, str]:
    return MappingProxyType(dict(fields))


# The one mapping between account sources (agentcore.sources.accounts) and OAuth connections
SOURCE_OAUTH: dict[str, OAuthBinding] = {
    # Data API calls need an access token; the refresh token lets the connector mint them
    "ga4": OAuthBinding("google", (GOOGLE_ANALYTICS_READONLY,), _fills(oauth_refresh_token="refresh_token")),
    "google_ads": OAuthBinding("google", (GOOGLE_ADWORDS,), _fills(oauth_refresh_token="refresh_token")),
    # Meta has no refresh tokens: the connection holds a long-lived (~60 days) user token
    "meta_ads": OAuthBinding("meta", (META_ADS_READ,), _fills(access_token="access_token")),
    # Filled by installing the platform's Shopify app (not built yet); the typed
    # access_token of a legacy custom app is the alternative until then
    "shopify": OAuthBinding(None, (), _fills(oauth_refresh_token="refresh_token")),
}

ACCOUNT_SOURCE_BY_ID: dict[str, type[AccountSource]] = {cls.id: cls for cls in ACCOUNT_SOURCES}


def oauth_fields(source_id: str) -> list[str]:
    """Credential keys of this source that only an OAuth connection fills."""
    binding = SOURCE_OAUTH.get(source_id)
    return list(binding.fields) if binding else []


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
    def __init__(self, db: Database, secrets: SecretBox, *, now: Callable[[], datetime] = utcnow) -> None:
        self.db = db
        self.secrets = secrets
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

    def set(self, user_id: str, source_id: str, values: dict[str, str]) -> None:
        """Replace the typed values; blank values and keys filled by OAuth are dropped."""
        skip = set(oauth_fields(source_id))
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
        skip = set(oauth_fields(source_id))
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v and k not in skip}

    def _from_connection(self, s: Session, user_id: str, source_id: str) -> tuple[dict[str, str], str | None]:
        """Values for the OAuth keys from the newest usable connection, and its id."""
        binding = SOURCE_OAUTH.get(source_id)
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
