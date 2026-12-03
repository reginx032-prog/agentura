"""Connected accounts: OAuth connections (Google, Meta) and credentials of account sources.

The account sources are those of the mother (Google, Meta) and of every
registered industry agent (e.g. the shops of e-commerce agents), read from one
AccountCatalog that the OAuth service and the credential store share.

Responses carry connection metadata, statuses and credential key names only:
tokens, authorization codes, states, PKCE verifiers and stored values never
leave the server. Installed by auth.oauth.install().

Invalid request bodies get {"detail": "<Polish message>"} like every other
error here, never FastAPI's default 422 list: that list echoes the submitted
input back, and bodies here can hold secrets (tokens, key files).

Destination fields of account sources (AccountSource.destination_fields: the
shop's own address, where a connector will send the stored keys) are checked
on input, and moving them to another address needs every stored secret typed
again in the same request: the stored keys can never be re-pointed at a host
chosen by someone who does not know them (a hijacked session, a forged request).
The other way round, new keys are saved only together with the address they
will go to whenever one is stored: the API never shows the stored address, and
whoever set it may have deleted the keys first (or typed throwaway ones), so
keys typed later must never silently follow an address their owner did not type.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Coroutine, Hashable
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from agentcore.sources.accounts import AccountSource, CredentialField
from auth import PublicUser
from auth.credentials import DbCredentialStore
from auth.oauth.service import ERROR_REDIRECT, OAuthService
from user_sources.safe_http import BlockedUrl, check_url, origin_of

from ..deps import AuthContext, client_ip, current_user, get_services, require_csrf, user_agent
from ..services import Services

log = logging.getLogger(__name__)

INVALID_REQUEST = "Niepoprawne dane żądania. Wartości pól podaj jako tekst, a źródła jako listę identyfikatorów."
SHOP_MOVED = "Zmieniasz adres sklepu: wpisz ponownie klucze dostępowe."
KEYS_NEED_ADDRESS = "Zapisujesz klucze dostępowe: wpisz też adres sklepu, na który mają trafiać."
STORE_URL_HTTPS = (
    "Adres sklepu musi zaczynać się od https:// (klucze dostępowe wysyłamy tylko szyfrowanym połączeniem), "
    "np. https://sklep.pl."
)
STORE_URL_LOGIN = (
    "Adres sklepu nie może zawierać loginu ani hasła (użytkownik:hasło@). Klucze dostępowe wpisz w ich polach."
)
STORE_URL_EXTRAS = "Podaj sam adres sklepu, bez parametrów po znaku „?” i bez „#”, np. https://sklep.pl."
SHOP_DOMAIN_FORMAT = (
    "Domena sklepu musi mieć postać nazwa-sklepu.myshopify.com (bez https:// i ukośników), "
    "a nie własną domenę sklepu."
)


class _NoEchoRoute(APIRoute):
    """Validation errors as a Polish {"detail": str} that never repeats the submitted values."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse({"detail": INVALID_REQUEST}, status_code=422)

        return route_handler


router = APIRouter(prefix="/api", tags=["connections"], route_class=_NoEchoRoute)

MAX_VALUE_CHARS = 2000
# A Google service-account key file (JSON with a PEM private key) is ~2.4 KB
MAX_VALUE_CHARS_BY_KEY = {"service_account_json": 8000}
_PRINTABLE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ProviderView(BaseModel):
    id: str
    name: str
    configured: bool
    sources: list[str]
    redirect_uri: str


class ConnectionView(BaseModel):
    id: str
    provider: str
    account_label: str | None
    scopes: list[str]
    status: str
    created_at: datetime
    expires_at: datetime | None


class StartRequest(BaseModel):
    sources: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=20)


class StartResponse(BaseModel):
    authorization_url: str


class AccountView(BaseModel):
    """An account source for this user: what to fill in and what is connected. Never values."""

    id: str
    name: str
    kind: str
    description: str
    capabilities: list[str]
    status: str
    credential_fields: list[CredentialField]
    missing_credentials: list[str]
    stored_keys: list[str]
    oauth_provider: str | None
    oauth_fields: list[str]
    connected: bool
    planned_tools: list[str]
    tools: list[str]  # the agent's tools for this account ("<name>: what it returns") once implemented
    docs_url: str
    implemented: bool
    origin: str  # "base": every agent has it (the mother's); "industry": added by an industry agent
    origin_label: str  # "Agent matka", "E-commerce", ...
    used_by: list[str]  # names of the agents that use it
    used_by_all: bool  # every registered agent uses it (false when a profile narrowed the mother's sources)


class CredentialsUpdate(BaseModel):
    values: dict[str, str] = Field(max_length=50)


def _oauth(services: Services) -> OAuthService:
    if not isinstance(services.oauth, OAuthService):
        raise HTTPException(503, "Łączenie kont jest niedostępne.")
    return services.oauth


def _store(services: Services) -> DbCredentialStore:
    if not isinstance(services.credentials, DbCredentialStore):
        raise HTTPException(503, "Zapisywanie danych dostępowych jest niedostępne.")
    return services.credentials


def _account_source(services: Services, source_id: str) -> type[AccountSource]:
    cls = _store(services).catalog.get(source_id)
    if cls is None:
        raise HTTPException(404, "Nie ma takiego konta do połączenia.")
    return cls


def _account_view(services: Services, user_id: str, cls: type[AccountSource]) -> AccountView:
    store = _store(services)
    info = cls().info(user_id, store)  # status and missing keys with OAuth-filled values merged in
    state = store.account_state(user_id, cls.id)
    binding = cls.oauth
    origin, origin_label = services.agents.source_origin(cls.id) or ("base", "Agent matka")
    users = services.agents.agents_using(cls.id)
    return AccountView(
        id=info.id,
        name=info.name,
        kind=info.kind.value,
        description=info.description,
        capabilities=info.capabilities,
        status=info.status.value,
        credential_fields=info.credential_fields,
        missing_credentials=info.missing_credentials,
        stored_keys=[f.key for f in cls.credential_fields if f.key in state.stored_keys],
        oauth_provider=binding.provider if binding else None,
        oauth_fields=list(binding.fields) if binding else [],
        connected=state.connected,
        planned_tools=info.planned_tools,
        tools=info.tools,
        docs_url=info.docs_url,
        implemented=info.implemented,
        origin=origin,
        origin_label=origin_label,
        used_by=[agent.profile.name for agent in users],
        used_by_all=bool(users) and len(users) == len(services.agents.agents()),
    )


# ---------------------------------------------------------------------------
# OAuth connections
# ---------------------------------------------------------------------------


@router.get("/connections/providers", response_model=list[ProviderView])
def list_providers(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    return [ProviderView(**asdict(p)) for p in _oauth(services).providers_info()]


@router.get("/connections", response_model=list[ConnectionView])
def list_connections(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    return [ConnectionView(**asdict(c)) for c in _oauth(services).list_connections(user.id)]


@router.post("/connections/{provider}/start", response_model=StartResponse)
def start_connection(
    provider: str,
    body: StartRequest,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    return StartResponse(authorization_url=_oauth(services).start(auth.user.id, provider, body.sources))


@router.get("/connections/{provider}/callback", include_in_schema=False)
def connection_callback(provider: str, request: Request, services: Services = Depends(get_services)):
    """The provider sends the browser here. Always answers 303 to the GUI with a fixed result code."""
    params = request.query_params  # parsed (and cached) before the query is dropped below
    # uvicorn writes its access-log line from this same scope when the response starts: without the
    # query, the authorization code and the state (with error texts) never reach the server logs
    request.scope["query_string"] = b""
    oauth = _oauth(services)
    try:
        resolved = services.sessions.resolve(request.cookies.get(services.settings.session_cookie_name))
        location = oauth.complete(
            provider,
            user_id=resolved[0].id if resolved else None,
            state=params.get("state"),
            code=params.get("code"),
            error=params.get("error"),
            ip=client_ip(request),
            user_agent=user_agent(request),
        )
    except Exception:
        log.exception("OAuth callback failed unexpectedly")
        location = ERROR_REDIRECT.format(code="exchange_failed")
    return RedirectResponse(location, status_code=303)


@router.delete("/connections/{connection_id}", status_code=204)
def delete_connection(
    connection_id: str,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    removed = _oauth(services).disconnect(
        auth.user.id, connection_id, ip=client_ip(request), user_agent=user_agent(request)
    )
    if not removed:
        raise HTTPException(404, "Nie ma takiego połączenia.")
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Account sources: typed credentials (API keys, IDs) next to OAuth connections
# ---------------------------------------------------------------------------


@router.get("/accounts", response_model=list[AccountView])
def list_accounts(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    return [_account_view(services, user.id, cls) for cls in _store(services).catalog.all()]


@router.put("/accounts/{source_id}/credentials", response_model=AccountView)
def put_credentials(
    source_id: str,
    body: CredentialsUpdate,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    """Merge typed values into the stored ones; an empty string deletes a key.

    Moving a destination field (the shop's address) to another address while
    typed secrets are stored needs all of them again, non-empty, in this same
    request (400 SHOP_MOVED otherwise). Removing the address needs nothing:
    setting one later counts as a move. Typing a secret while an address is
    stored needs that address typed in the same request too (400
    KEYS_NEED_ADDRESS), so the keys go where their owner says, never to an
    address someone else left behind.
    """
    cls = _account_source(services, source_id)
    store = _store(services)
    declared = {f.key: f for f in cls.credential_fields}
    filled_by_oauth = set(store.catalog.oauth_fields(source_id))
    for key, value in body.values.items():
        field = declared.get(key)
        if field is None:
            what = f"pola „{key}”" if _PRINTABLE_KEY.match(key) else "takiego pola"
            raise HTTPException(400, f"Źródło {cls.name} nie ma {what}.")
        if key in filled_by_oauth:
            raise HTTPException(400, _oauth_field_message(services, cls, field))
        limit = MAX_VALUE_CHARS_BY_KEY.get(key, MAX_VALUE_CHARS)
        if len(value) > limit:
            raise HTTPException(400, f"Wartość pola „{field.label}” jest za długa (maks. {limit} znaków).")
        if not _is_text(value):  # a lone surrogate ("\ud800" in the JSON) cannot be encrypted: 400, not a 500
            raise HTTPException(400, f"Wartość pola „{field.label}” zawiera niedozwolone znaki. Wpisz ją ponownie.")

    updates: dict[str, str] = {}
    new_destinations: dict[str, Hashable] = {}  # key -> comparable form of the new address
    for key, value in body.values.items():
        value = value.strip()
        if value and key in cls.destination_fields:
            try:
                value, new_destinations[key] = _destination(key, value)
            except InvalidDestination as e:
                raise HTTPException(400, e.message) from None
        updates[key] = value

    # Keep only declared, typed keys (drops leftovers of fields that no longer exist)
    stored = {
        k: v
        for k, v in store.stored_values(auth.user.id, source_id).items()
        if k in declared and k not in filled_by_oauth
    }
    moved = sorted(k for k, new in new_destinations.items() if new != _stored_destination(k, stored.get(k)))
    if moved and any(declared[k].secret and not updates.get(k) for k in stored):
        raise HTTPException(400, SHOP_MOVED)
    # The stored address is never shown back: it may have been set by someone else after deleting the
    # keys (no keys to re-type then) or together with throwaway keys of their own. New keys therefore
    # follow only an address typed with them; a removed address (sent as "") leaves none to follow.
    if any(declared[k].secret and v for k, v in updates.items()) and any(
        stored.get(k) and k not in updates for k in cls.destination_fields
    ):
        raise HTTPException(400, KEYS_NEED_ADDRESS)

    current = dict(stored)
    set_keys: list[str] = []
    removed_keys: list[str] = []
    for key, value in updates.items():
        if value:
            current[key] = value
            set_keys.append(key)
        elif key in current:
            del current[key]
            removed_keys.append(key)
    if set_keys or removed_keys:
        store.set(auth.user.id, source_id, current)
        services.audit.record(
            "account_credentials_updated",
            user_id=auth.user.id,
            ip=client_ip(request),
            user_agent=user_agent(request),
            source_id=source_id,
            set_keys=sorted(set_keys),
            removed_keys=sorted(removed_keys),
            changed_destinations=moved,  # key names only, never the addresses
        )
    return _account_view(services, auth.user.id, cls)


@router.delete("/accounts/{source_id}/credentials", status_code=204)
def delete_credentials(
    source_id: str,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    """Forget the typed values of this source (OAuth connections stay: remove them separately)."""
    _account_source(services, source_id)
    if _store(services).remove(auth.user.id, source_id):
        services.audit.record(
            "account_credentials_deleted",
            user_id=auth.user.id,
            ip=client_ip(request),
            user_agent=user_agent(request),
            source_id=source_id,
        )
    return Response(status_code=204)


def _is_text(value: str) -> bool:
    """False for a string UTF-8 cannot encode (lone surrogates, which JSON escapes like "\\ud800" produce)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _oauth_field_message(services: Services, cls: type[AccountSource], field: CredentialField) -> str:
    binding = cls.oauth
    provider = (
        services.oauth.providers.get(binding.provider) if binding and binding.provider and services.oauth else None
    )
    head = f"Pola „{field.label}” nie wpisuje się ręcznie"
    if provider is not None:
        return f"{head}: uzupełnia się samo po połączeniu konta {provider.name}."
    return f"{head}: uzupełni je połączenie konta, gdy będzie dostępne."


# ---------------------------------------------------------------------------
# Destination fields: where a connector will send the stored keys
# ---------------------------------------------------------------------------
# Input checks only. Connectors must still fetch shop hosts through
# user_sources.safe_http.SafeHttpClient: its connect-time address policy also
# stops DNS rebinding and redirects to internal addresses, which no check of
# the typed text can. They should also re-check a stored address with
# DESTINATION_CHECKS before use: values saved before these checks existed were
# never validated. Keys an OAuth connection fills (SOURCE_OAUTH) are not
# guarded here at all: send them only to the host of the account or shop they
# were issued for (e.g. a future Shopify install binds its token to the
# installed shop), never to a typed address. An industry agent's account source
# with a typed address field must add its check to DESTINATION_CHECKS (a test
# enforces it for every registered agent).


class InvalidDestination(ValueError):
    """A destination value the accounts API refuses; `message` is Polish and safe to show."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


_SHOP_DOMAIN = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com$")


def _check_store_url(value: str) -> tuple[str, Hashable]:
    """A shop's base address: https, no login, a public host under the user-sources URL policy."""
    try:
        typed = httpx.URL(value)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        typed = None  # check_url names the problem below
    if typed is not None:  # clearer messages for these two than check_url's generic ones
        if typed.scheme != "https":
            raise InvalidDestination(STORE_URL_HTTPS)
        if typed.userinfo:
            raise InvalidDestination(STORE_URL_LOGIN)
    try:
        url = check_url(value)
    except BlockedUrl as e:
        raise InvalidDestination(f"Niepoprawny adres sklepu. {e.message}") from None
    if url.scheme != "https":
        raise InvalidDestination(STORE_URL_HTTPS)
    if url.userinfo:
        raise InvalidDestination(STORE_URL_LOGIN)
    if "?" in value or "#" in value:  # a base address: connectors append the API paths to it
        raise InvalidDestination(STORE_URL_EXTRAS)
    scheme, host, port = origin_of(url)
    # The same shop however it is spelled (case, default port, trailing dot or slash); any other
    # host, port or path is a move. The path as sent on the wire (raw_path), not decoded: decoding
    # would make /a%2Fb equal /a/b, and every invalid sequence (%FF, %FE...) equal each other
    return value, (scheme, host, port, url.raw_path.rstrip(b"/"))


def _check_shop_domain(value: str) -> tuple[str, Hashable]:
    """<name>.myshopify.com only: the tokens can then reach nothing but Shopify's own hosts."""
    domain = value.strip().lower()
    if not _SHOP_DOMAIN.fullmatch(domain):
        raise InvalidDestination(SHOP_DOMAIN_FORMAT)
    return domain, domain


# Every key in some AccountSource.destination_fields needs its check here (a test enforces it)
DESTINATION_CHECKS: dict[str, Callable[[str], tuple[str, Hashable]]] = {
    "store_url": _check_store_url,
    "shop_domain": _check_shop_domain,
}


def _destination(key: str, value: str) -> tuple[str, Hashable]:
    """(value to store, comparable form) of a typed destination; raises InvalidDestination."""
    check = DESTINATION_CHECKS.get(key)
    return check(value) if check is not None else (value, value)


def _stored_destination(key: str, value: str | None) -> Hashable | None:
    """Comparable form of the stored destination; None when unset or no longer valid (any new value moves it)."""
    if not value:
        return None
    try:
        return _destination(key, value)[1]
    except InvalidDestination:
        return None
