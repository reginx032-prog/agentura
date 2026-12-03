"""Account sources: connectors to the user's own accounts (analytics, ads, shops).

This module holds the base class; the connectors live next to it (Google and
Meta, inherited by every agent: google_analytics.py, google_ads.py,
search_console.py, meta_ads.py) or with the industry agent that adds them
(e.g. the shops of e-commerce agents in industry_agents/sources/shops.py).

Each class declares what the connector measures (for the model), which
credentials the user provides (for the GUI form), how an OAuth connection
fills some of them (`oauth`) and its tools.

Status for a given user (see AccountSource.status):
  * needs_connection - nothing stored, or a required credential is missing
  * unavailable      - credentials complete, but the connector is not built yet
  * ready            - credentials complete and the connector is implemented

To build a connector: set `implemented = True` and override `connector_tools()`;
`tools()` exposes them only when implemented. Inside a tool, take this run's
user's values with `credential_values(ctx)` and an OAuth access token with
`access(ctx)`, call the API through `self.api` (ApiClient) and return
`source_result(...)`.

Secrets: values of fields flagged `secret` must be masked in the GUI and never
shown to the model or written to logs. `info()` exposes field definitions and
missing keys only, never stored values. App-level OAuth client IDs/secrets of
the platform itself (Google, Meta, Shopify apps) are deployment config, not
per-user credentials, so they are not listed here.

Fields sharing a `group` are alternatives (e.g. an OAuth login OR a pasted key);
fields an OAuth connection fills (`oauth.fields`) are never typed by the user.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..tools import Tool, ToolContext, ToolError
from .api import ApiClient
from .base import DataSource, SourceInfo, SourceKind, SourceStatus
from .credentials import AccessToken, CredentialError

if TYPE_CHECKING:
    from .credentials import CredentialStore

_FIRST_SENTENCE = re.compile(r"^(.+?[.!?])(\s|$)", re.S)


class CredentialField(BaseModel):
    """One value the user provides to connect an account (the GUI renders a form from these)."""

    # Shared class-level constants: forbid accidental mutation
    model_config = ConfigDict(frozen=True)

    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$")  # key in the CredentialStore values
    label: str  # Polish, short
    secret: bool  # mask in the GUI; never show to the model or log
    help: str  # Polish: where to find the value / which permission it needs
    required: bool = True
    # Alternatives (e.g. OAuth login OR a service-account key): at least one field
    # of the group must be filled; a grouped field is never required on its own.
    group: str | None = None

    @model_validator(mode="after")
    def _grouped_field_is_not_required_alone(self) -> CredentialField:
        if self.group is not None and self.required:
            raise ValueError(f"{self.key}: a field of an alternative group must set required=False")
        return self


@dataclass(frozen=True)
class OAuthBinding:
    """How an OAuth connection serves an account source (read by the platform's auth layer)."""

    provider: str | None  # "google" | "meta"; None = filled by a flow the platform does not offer yet
    scopes: tuple[str, ...]  # what the connection must have been granted for this source
    fields: Mapping[str, str]  # credential key -> token in the connection's bundle that fills it


def oauth_binding(provider: str | None, scopes: Iterable[str] = (), **fields: str) -> OAuthBinding:
    """OAuthBinding with an immutable field map, e.g. oauth_binding("google", [SCOPE], oauth_refresh_token="refresh_token")."""
    return OAuthBinding(provider, tuple(scopes), MappingProxyType(dict(fields)))


class AccountSourceInfo(SourceInfo):
    """SourceInfo plus what the GUI needs to connect the account. Never holds stored values."""

    credential_fields: list[CredentialField]
    missing_credentials: list[str]  # keys still needed from this user
    planned_tools: list[str]
    tools: list[str] = Field(default_factory=list)  # "<name>: what it returns" of an implemented connector
    docs_url: str
    implemented: bool


class AccountSource(DataSource):
    """Base for connectors to the user's own accounts; subclasses set the class attributes."""

    kind: ClassVar[SourceKind] = SourceKind.account
    requires_credentials: ClassVar[bool] = True
    credential_fields: ClassVar[list[CredentialField]] = []
    # Which credential keys an OAuth connection fills, from which provider and with which scopes.
    # None: only typed credentials.
    oauth: ClassVar[OAuthBinding | None] = None
    # Keys of the (non-secret) credential fields that decide WHERE the connector sends the stored
    # secrets: the shop's own address. Empty when the API host is fixed (Google, Meta). The accounts
    # API validates them on input and refuses to point them elsewhere unless every stored secret is
    # typed again in the same request, so stored keys cannot be redirected to another host; and new
    # secrets are accepted only together with the stored address, so they never follow one set by
    # someone else.
    # Connectors must fetch these user-given hosts only through user_sources.safe_http.SafeHttpClient
    # (SSRF policy re-checked at connect time, no redirects carrying the keys), never a plain client.
    destination_fields: ClassVar[tuple[str, ...]] = ()
    # Polish one-liners "<tool_name>: what it returns" of tools still to build; names follow the "<id>_" rule
    planned_tools: ClassVar[list[str]] = []
    docs_url: ClassVar[str] = ""  # API documentation the connector is built against
    implemented: ClassVar[bool] = False

    def __init__(self, api: ApiClient | None = None) -> None:
        # Calls to the provider's fixed API hosts (tests inject a client with a MockTransport)
        self.api = api or ApiClient()

    @classmethod
    def definition_problems(cls) -> list[str]:
        problems = super().definition_problems()
        keys = {f.key: f for f in cls.credential_fields}
        if len(keys) != len(cls.credential_fields):
            problems.append("credential field keys repeat")
        if cls.oauth is not None:
            for key in cls.oauth.fields:
                if key not in keys or not keys[key].secret:
                    problems.append(f"OAuth field {key!r} must be a declared secret credential field")
            if (cls.oauth.provider is None) != (not cls.oauth.scopes):
                problems.append("an OAuth binding names scopes exactly when it names a provider")
        for key in cls.destination_fields:
            if key not in keys or keys[key].secret:
                problems.append(f"destination field {key!r} must be a declared non-secret credential field")
        return problems

    @classmethod
    def missing_credentials(cls, values: dict[str, str] | None) -> list[str]:
        """Keys still needed, in declaration order. Blank values count as missing.

        Lists every required field not provided and, for an alternative group with
        no member provided, every key of that group (any one of them is enough).
        """
        provided = {k for k, v in (values or {}).items() if v is not None and str(v).strip()}
        satisfied_groups = {f.group for f in cls.credential_fields if f.group and f.key in provided}
        missing: list[str] = []
        for f in cls.credential_fields:
            if f.key in provided:
                continue
            if f.group is not None:
                if f.group not in satisfied_groups:
                    missing.append(f.key)
            elif f.required:
                missing.append(f.key)
        return missing

    def stored_credentials(
        self, user_id: str | None, credentials: CredentialStore | None
    ) -> dict[str, str] | None:
        """This user's stored values for this source (None when nothing is stored)."""
        if credentials is None:
            return None
        return credentials.get(user_id, self.id)

    def _status_for(self, values: dict[str, str] | None) -> SourceStatus:
        if not values or self.missing_credentials(values):
            return SourceStatus.needs_connection
        return SourceStatus.ready if self.implemented else SourceStatus.unavailable

    def status(self, user_id: str | None, credentials: CredentialStore | None) -> SourceStatus:
        """needs_connection until every needed credential is stored, then unavailable until implemented."""
        return self._status_for(self.stored_credentials(user_id, credentials))

    def tools(self) -> list[Tool]:
        return self.connector_tools() if self.implemented else []

    def connector_tools(self) -> list[Tool]:
        """Override in an implemented connector (tool names must start with f"{id}_")."""
        return []

    # -- Helpers for connector tools --------------------------------------------

    def credential_values(self, ctx: ToolContext) -> dict[str, str]:
        """This run's user's values for the source; ToolError (Polish) when a needed one is missing."""
        values = ctx.credentials(self.id) if ctx.credentials is not None else None
        missing = self.missing_credentials(values)
        if not values or missing:
            labels = [f.label for f in self.credential_fields if f.key in missing]
            raise ToolError(
                f"{self.name}: brakuje danych dostępowych ({', '.join(labels) or 'konto niepołączone'}). "
                "Poproś użytkownika o uzupełnienie ich w zakładce Źródła."
            )
        return values  # type: ignore[return-value]

    def access(self, ctx: ToolContext) -> AccessToken:
        """A fresh OAuth access token of this run's user; ToolError with the reason when there is none.

        Only for sources with an OAuth binding (`oauth` names a provider): sources with typed API keys
        read them with credential_values(). The web app's store refuses other sources, so this check
        keeps a connector that works in tests from failing in production.
        """
        if self.oauth is None or self.oauth.provider is None:
            raise ToolError(f"{self.name}: to źródło nie łączy się przez logowanie do konta (brak powiązania OAuth).")
        if ctx.access_token is None:
            raise ToolError(f"{self.name}: połączenia kont są niedostępne w tej analizie.")
        try:
            return ctx.access_token(self.id)
        except CredentialError as e:
            raise ToolError(f"{self.name}: {e.message}") from None

    def info(self, user_id: str | None, credentials: CredentialStore | None) -> AccountSourceInfo:
        values = self.stored_credentials(user_id, credentials)
        tools = [f"{t.name}: {_first_sentence(t.description)}" for t in self.tools()]
        return AccountSourceInfo(
            **super().info(user_id, credentials).model_dump(),
            credential_fields=list(self.credential_fields),
            missing_credentials=self.missing_credentials(values),
            planned_tools=list(self.planned_tools),
            tools=tools,
            docs_url=self.docs_url,
            implemented=self.implemented,
        )


def _first_sentence(text: str) -> str:
    match = _FIRST_SENTENCE.match(text.strip())
    return match.group(1) if match else text.strip()


__all__ = [
    "AccountSource",
    "AccountSourceInfo",
    "CredentialField",
    "OAuthBinding",
    "oauth_binding",
]
