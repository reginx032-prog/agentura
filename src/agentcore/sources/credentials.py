"""Per-user credentials of account sources and fresh access tokens for their APIs.

Interface + an in-memory store for development and tests. The web app's store
(auth.credentials.DbCredentialStore) encrypts typed values at rest and takes
access tokens from the user's live OAuth connections.

A connector asks two things at call time (through ToolContext, see tools.py):
  * credentials(source_id): the values the user typed (IDs, keys) merged with
    what a connection fills in;
  * access_token(source_id): a valid OAuth access token for the provider's API
    (refreshed when needed) or CredentialError with a Polish message the model
    can pass on to the user.

Both answers are secret material: never log them, return them from the API or
put them in a tool result.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from threading import Lock
from types import MappingProxyType

NO_OAUTH_MESSAGE = "Na tym serwerze nie można łączyć kont przez logowanie (OAuth)."


@dataclass(frozen=True)
class AccessToken:
    """A short-lived token for one user's API calls. Secret: kept out of repr, logs and results."""

    token: str = field(repr=False)
    # Query parameters the provider requires with this token (Meta: appsecret_proof)
    params: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    provider: str = ""  # "google" | "meta" | "" (not from an OAuth connection)


class CredentialError(Exception):
    """No usable access for this user and source. The message is Polish and safe to show."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.temporary = temporary  # the provider is unreachable now: worth trying again later


class CredentialStore(ABC):
    @abstractmethod
    def get(self, user_id: str | None, source_id: str) -> dict[str, str] | None: ...

    @abstractmethod
    def set(self, user_id: str, source_id: str, values: dict[str, str]) -> None: ...

    @abstractmethod
    def delete(self, user_id: str, source_id: str) -> None: ...

    def access_token(self, user_id: str | None, source_id: str) -> AccessToken:
        """A valid access token of this user's OAuth connection serving the source.

        Raises CredentialError when there is none (no connection, expired, provider down).
        Stores without OAuth connections keep this default.
        """
        raise CredentialError(NO_OAUTH_MESSAGE)


class InMemoryCredentialStore(CredentialStore):
    """Development/test store. Access tokens are set directly (no OAuth flow, no refresh)."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], dict[str, str]] = {}
        self._tokens: dict[tuple[str, str], AccessToken] = {}
        self._lock = Lock()

    def get(self, user_id: str | None, source_id: str) -> dict[str, str] | None:
        if user_id is None:
            return None
        with self._lock:
            values = self._data.get((user_id, source_id))
            return dict(values) if values else None

    def set(self, user_id: str, source_id: str, values: dict[str, str]) -> None:
        with self._lock:
            self._data[(user_id, source_id)] = dict(values)

    def delete(self, user_id: str, source_id: str) -> None:
        with self._lock:
            self._data.pop((user_id, source_id), None)
            self._tokens.pop((user_id, source_id), None)

    def set_access_token(self, user_id: str, source_id: str, token: AccessToken | str) -> None:
        """Pretend this user connected an account serving the source (tests, local experiments)."""
        with self._lock:
            self._tokens[(user_id, source_id)] = token if isinstance(token, AccessToken) else AccessToken(token)

    def access_token(self, user_id: str | None, source_id: str) -> AccessToken:
        with self._lock:
            token = self._tokens.get((user_id, source_id)) if user_id is not None else None
        if token is None:
            raise CredentialError("Brak połączonego konta dla tego źródła. Połącz konto w zakładce Źródła.")
        return token
