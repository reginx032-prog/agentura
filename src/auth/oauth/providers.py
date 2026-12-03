"""OAuth providers: Google (Authorization Code + PKCE S256) and Meta (Facebook Login).

A provider knows its endpoints, which scopes the account sources need (from
auth.credentials.SOURCE_OAUTH) and how to exchange, refresh, inspect and revoke
tokens. Every network call goes through the httpx.Client the caller passes in
(OAuthService owns it, tests inject httpx.MockTransport), with timeouts and no
redirects followed (a 307/308 would replay a POST body holding the client
secret to another host). _call() turns redirects off on every request, so this
holds whatever client is injected.

Secrets (client secrets, codes, verifiers, tokens) travel only in POST bodies
and Authorization headers, never in URLs (httpx logs every request URL at INFO
level). ProviderError carries an HTTP status and the provider's short OAuth
error code (e.g. invalid_grant) at most: never a response body or description.

Meta and PKCE: the Facebook Login manual-flow documentation (checked 2026-12)
lists no code_challenge / code_verifier parameters for the web dialog or the
code exchange. Meta documents PKCE only inside its separate "OIDC Code Flow
with PKCE", which needs the openid scope and a nonce and is marked "still in
testing" (also checked 2026-12). So Meta uses a confidential client (app
secret, server-side exchange) protected by the single-use, session-bound state
only. Residual risk: a Meta code that leaks before anyone redeems it (e.g. from
a reverse-proxy access log of the callback URL) could be injected into another
flow of this app; the callback keeps its query out of the app's own access log,
and proxies must not log it either. Revisit when Meta's PKCE leaves testing.
Graph calls made with a user token add appsecret_proof (an HMAC of the token,
not a secret), which Meta requires when the app enables "Require App Secret".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote, urlencode

import httpx

from ..credentials import SOURCE_OAUTH

if TYPE_CHECKING:
    from webapi.config import Settings

log = logging.getLogger(__name__)

REVOKE_TIMEOUT = 5.0  # seconds; revocation is best effort and must not hold the request long
_ERROR_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_GRAPH_VERSION = re.compile(r"^v\d{1,3}\.\d{1,2}$")


class ProviderError(Exception):
    """A provider call failed. Safe to log: no tokens, codes or response text inside."""

    def __init__(
        self, message: str, *, status: int | None = None, code: str | None = None, temporary: bool = False
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code  # the provider's OAuth error code, e.g. "invalid_grant"
        self.temporary = temporary  # network trouble, 5xx or 429: worth retrying later


@dataclass
class TokenSet:
    """Tokens from one token-endpoint response."""

    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None  # seconds, as the provider said
    scopes: list[str] | None = None  # None = not reported (RFC 6749: same as requested)
    token_type: str = "Bearer"


@dataclass(frozen=True)
class Identity:
    account_id: str  # stable id at the provider (Google "sub", Facebook user id)
    label: str | None  # shown to the user (e-mail or name)


def pkce_challenge(verifier: str) -> str:
    """S256 code challenge: BASE64URL(SHA256(verifier)) without padding (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _url(base: str, params: dict[str, str]) -> str:
    return f"{base}?{urlencode(params, quote_via=quote)}"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _error_code(response: httpx.Response) -> str | None:
    """The short OAuth error code of an error response, never its free-text description."""
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if isinstance(error, str):
        code = error
    elif isinstance(error, dict):  # Graph API: {"error": {"type": "OAuthException", "code": 190, ...}}
        code = f"{error.get('type', 'error')}:{error.get('code', '')}"
    else:
        return None
    return code if _ERROR_CODE.match(code) else None


def _call(
    http: httpx.Client, method: str, url: str, *, label: str, expect_json: bool = True, **kwargs: Any
) -> dict[str, Any]:
    """One provider call. Returns the JSON object (or {}); raises ProviderError."""
    try:
        response = http.request(method, url, follow_redirects=False, **kwargs)
    except httpx.TimeoutException:
        raise ProviderError(f"{label}: timeout", temporary=True) from None
    except httpx.HTTPError as e:
        raise ProviderError(f"{label}: {type(e).__name__}", temporary=True) from None
    if response.status_code >= 300:
        code = _error_code(response)
        raise ProviderError(
            f"{label}: HTTP {response.status_code}" + (f" ({code})" if code else ""),
            status=response.status_code,
            code=code,
            temporary=response.status_code >= 500 or response.status_code == 429,
        )
    if not expect_json:
        return {}
    try:
        data = response.json()
    except ValueError:
        raise ProviderError(f"{label}: response is not JSON", status=response.status_code) from None
    if not isinstance(data, dict):
        raise ProviderError(f"{label}: unexpected response", status=response.status_code)
    return data


def _token_set(data: dict[str, Any], *, label: str) -> TokenSet:
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        raise ProviderError(f"{label}: no access token in the response")
    refresh = data.get("refresh_token")
    expires_in = data.get("expires_in")
    if isinstance(expires_in, str) and expires_in.isdigit():
        expires_in = int(expires_in)
    if not isinstance(expires_in, int) or isinstance(expires_in, bool) or expires_in <= 0:
        expires_in = None
    scope = data.get("scope")
    token_type = data.get("token_type")
    return TokenSet(
        access_token=access,
        refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        expires_in=expires_in,
        scopes=scope.split() if isinstance(scope, str) else None,
        token_type=token_type[:32] if isinstance(token_type, str) and token_type else "Bearer",
    )


class OAuthProvider(ABC):
    id: ClassVar[str]
    name: ClassVar[str]
    base_scopes: ClassVar[tuple[str, ...]] = ()  # always requested (identity)
    uses_pkce: ClassVar[bool] = False
    refreshable: ClassVar[bool] = False  # can mint new access tokens without the user
    default_lifetime: ClassVar[timedelta | None] = None  # token lifetime when the response omits expires_in

    def __init__(self, *, client_id: str | None, client_secret: str | None, public_base_url: str) -> None:
        self.client_id = client_id or ""
        self.client_secret = client_secret or ""
        self.redirect_uri = f"{public_base_url.rstrip('/')}/api/connections/{self.id}/callback"

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def source_ids(self) -> list[str]:
        """Account sources this provider's connection serves."""
        return [source_id for source_id, b in SOURCE_OAUTH.items() if b.provider == self.id]

    def scopes_for(self, source_ids: Iterable[str]) -> list[str]:
        scopes = list(self.base_scopes)
        for source_id in source_ids:
            for scope in SOURCE_OAUTH[source_id].scopes:
                if scope not in scopes:
                    scopes.append(scope)
        return scopes

    @abstractmethod
    def authorization_url(self, *, state: str, scopes: list[str], code_challenge: str) -> str: ...

    @abstractmethod
    def exchange_code(self, http: httpx.Client, *, code: str, code_verifier: str) -> TokenSet: ...

    @abstractmethod
    def identity(self, http: httpx.Client, tokens: TokenSet) -> Identity: ...

    def granted_scopes(self, http: httpx.Client, tokens: TokenSet, requested: list[str]) -> list[str]:
        """What the user actually granted (users can untick permissions on the consent screen)."""
        return list(tokens.scopes) if tokens.scopes is not None else list(requested)

    def refresh(self, http: httpx.Client, refresh_token: str) -> TokenSet:
        raise ProviderError(f"{self.id}: tokens cannot be refreshed")

    @abstractmethod
    def revoke(self, http: httpx.Client, bundle: dict[str, Any]) -> None:
        """Best effort: end the grant at the provider."""


class GoogleProvider(OAuthProvider):
    id: ClassVar[str] = "google"
    name: ClassVar[str] = "Google"
    base_scopes: ClassVar[tuple[str, ...]] = ("openid", "email")
    uses_pkce: ClassVar[bool] = True
    refreshable: ClassVar[bool] = True
    # Google access tokens live an hour; without a lifetime a reply lacking expires_in
    # would leave a token that is never refreshed, failing every call once it ran out
    default_lifetime: ClassVar[timedelta | None] = timedelta(hours=1)

    AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    REVOKE_URL = "https://oauth2.googleapis.com/revoke"
    USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

    def authorization_url(self, *, state: str, scopes: list[str], code_challenge: str) -> str:
        return _url(
            self.AUTHORIZE_URL,
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",  # a refresh token: analyses run without the user present
                "prompt": "consent",  # issue a refresh token on every connection, also a repeated one
                "include_granted_scopes": "true",  # incremental: keep scopes granted earlier
            },
        )

    def exchange_code(self, http: httpx.Client, *, code: str, code_verifier: str) -> TokenSet:
        data = _call(
            http,
            "POST",
            self.TOKEN_URL,
            label="google token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code_verifier": code_verifier,
            },
        )
        return _token_set(data, label="google token")

    def identity(self, http: httpx.Client, tokens: TokenSet) -> Identity:
        data = _call(http, "GET", self.USERINFO_URL, label="google userinfo", headers=_bearer(tokens.access_token))
        sub = data.get("sub")
        if not isinstance(sub, str) or not sub:
            raise ProviderError("google userinfo: no subject")
        email = data.get("email")
        return Identity(account_id=sub[:255], label=email[:255] if isinstance(email, str) and email else None)

    def refresh(self, http: httpx.Client, refresh_token: str) -> TokenSet:
        data = _call(
            http,
            "POST",
            self.TOKEN_URL,
            label="google refresh",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        return _token_set(data, label="google refresh")

    def revoke(self, http: httpx.Client, bundle: dict[str, Any]) -> None:
        # Revoking the refresh token ends the whole grant (its access tokens included)
        token = bundle.get("refresh_token") or bundle.get("access_token")
        if isinstance(token, str) and token:
            _call(
                http,
                "POST",
                self.REVOKE_URL,
                label="google revoke",
                data={"token": token},
                timeout=REVOKE_TIMEOUT,
                expect_json=False,
            )


class MetaProvider(OAuthProvider):
    id: ClassVar[str] = "meta"
    name: ClassVar[str] = "Meta (Facebook)"
    uses_pkce: ClassVar[bool] = False  # not documented for this flow: see the module docstring
    refreshable: ClassVar[bool] = False  # long-lived user tokens (~60 days) cannot be refreshed server-side
    default_lifetime: ClassVar[timedelta | None] = timedelta(days=60)

    def __init__(self, *, graph_version: str | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        version = (graph_version or "").strip()
        self.graph_version = version if _GRAPH_VERSION.match(version) else ""
        if not self.graph_version:
            log.warning("META_GRAPH_VERSION must look like v23.0; Meta connections are disabled")

    @property
    def configured(self) -> bool:
        return super().configured and bool(self.graph_version)

    @property
    def graph_url(self) -> str:
        return f"https://graph.facebook.com/{self.graph_version}"

    def _proof(self, access_token: str) -> dict[str, str]:
        if not self.client_secret:
            return {}
        proof = hmac.new(self.client_secret.encode(), access_token.encode(), hashlib.sha256).hexdigest()
        return {"appsecret_proof": proof}

    def authorization_url(self, *, state: str, scopes: list[str], code_challenge: str) -> str:
        return _url(
            f"https://www.facebook.com/{self.graph_version}/dialog/oauth",
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "state": state,
                "response_type": "code",
                "scope": ",".join(scopes),
                "auth_type": "rerequest",  # ask again for permissions the user declined before
            },
        )

    def exchange_code(self, http: httpx.Client, *, code: str, code_verifier: str) -> TokenSet:
        url = f"{self.graph_url}/oauth/access_token"
        tokens = _token_set(
            _call(
                http,
                "POST",
                url,
                label="meta token",
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "redirect_uri": self.redirect_uri,
                    "code": code,
                },
            ),
            label="meta token",
        )
        try:
            data = _call(
                http,
                "POST",
                url,
                label="meta long-lived token",
                data={
                    "grant_type": "fb_exchange_token",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "fb_exchange_token": tokens.access_token,
                },
            )
            return _token_set(data, label="meta long-lived token")
        except ProviderError as e:
            # Meta documents tokens from the code exchange as long-lived already, so keep it
            log.warning("Meta long-lived token exchange failed, keeping the code-exchange token: %s", e)
            return tokens

    def granted_scopes(self, http: httpx.Client, tokens: TokenSet, requested: list[str]) -> list[str]:
        data = _call(
            http,
            "GET",
            f"{self.graph_url}/me/permissions",
            label="meta permissions",
            headers=_bearer(tokens.access_token),
            params=self._proof(tokens.access_token),
        )
        items = data.get("data")
        if not isinstance(items, list):
            raise ProviderError("meta permissions: unexpected response")
        return [
            item["permission"]
            for item in items
            if isinstance(item, dict) and item.get("status") == "granted" and isinstance(item.get("permission"), str)
        ]

    def identity(self, http: httpx.Client, tokens: TokenSet) -> Identity:
        data = _call(
            http,
            "GET",
            f"{self.graph_url}/me",
            label="meta me",
            headers=_bearer(tokens.access_token),
            params={"fields": "id,name", **self._proof(tokens.access_token)},
        )
        user_id = data.get("id")
        if not isinstance(user_id, (str, int)) or isinstance(user_id, bool) or not str(user_id):
            raise ProviderError("meta me: no user id")
        name = data.get("name")
        return Identity(account_id=str(user_id)[:255], label=name[:255] if isinstance(name, str) and name else None)

    def revoke(self, http: httpx.Client, bundle: dict[str, Any]) -> None:
        # De-authorizes the app for this Facebook user: every token of the grant stops working
        token = bundle.get("access_token")
        if isinstance(token, str) and token:
            _call(
                http,
                "DELETE",
                f"{self.graph_url}/me/permissions",
                label="meta revoke",
                headers=_bearer(token),
                params=self._proof(token),
                timeout=REVOKE_TIMEOUT,
                expect_json=False,
            )


def build_providers(settings: "Settings") -> dict[str, OAuthProvider]:
    """Providers in display order, configured from the operator's OAuth apps."""
    providers: list[OAuthProvider] = [
        GoogleProvider(
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            public_base_url=settings.public_base_url,
        ),
        MetaProvider(
            client_id=settings.meta_app_id,
            client_secret=settings.meta_app_secret,
            public_base_url=settings.public_base_url,
            graph_version=settings.meta_graph_version,
        ),
    ]
    return {p.id: p for p in providers}
