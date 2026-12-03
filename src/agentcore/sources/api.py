"""JSON calls to a provider's API on behalf of one user (account connectors).

Unlike HttpJson (public data), ApiClient carries the user's secrets:
  * the access token goes only in the Authorization header, never in a URL
    (httpx logs request URLs); query parameters the provider wants next to it
    (Meta's appsecret_proof, an HMAC of the token) go in the query;
  * redirects are never followed: a redirect would carry the token elsewhere;
  * nothing is cached: every response is one user's private data;
  * one retry on 429/5xx/timeouts, honouring a short Retry-After;
  * every failure is a ToolError with a Polish message; the provider's own
    error text is added only scrubbed of the token and clipped, so neither
    secrets nor long bodies reach the model.

`transport=` lets tests plug in httpx.MockTransport (no network). The httpx
client is created on the first request, so building a source (the accounts API
does it for every listed account) costs nothing.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import httpx

from ..tools import ToolError
from .credentials import AccessToken
from .http import DEFAULT_USER_AGENT

RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_RETRY_AFTER = 5.0  # seconds; when asked to wait longer, fail fast instead of holding the analysis
MAX_RESPONSE_BYTES = 20_000_000
MAX_PROVIDER_MESSAGE = 300
HIDDEN = "[ukryte]"
MIN_SECRET_CHARS = 6  # shorter values would mask ordinary words

# (HTTP status, decoded JSON body or None) -> Polish message, or None for the generic one
ErrorExplainer = Callable[[int, Any], "str | None"]

# A secret-looking value right after its parameter name ("access_token=...", "client_secret: ...")
# or after "Bearer"; ordinary words after these names (in explanations) are left alone
_TOKEN_IN_TEXT = re.compile(
    r"(?i)\b(access_token|appsecret_proof|refresh_token|client_secret)(\s*[=:]\s*)[^\s&\"',;]+"
    r"|\b(bearer)(\s+)[A-Za-z0-9._~+/=-]{8,}"
)
_SPACES = re.compile(r"\s+")


class ApiClient:
    def __init__(
        self,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        retry_delay: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._timeout = timeout
        self._transport = transport
        self._retry_delay = retry_delay
        self._sleep = sleep
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    @property
    def client(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                ua = os.getenv("SOURCES_USER_AGENT") or DEFAULT_USER_AGENT
                self._client = httpx.Client(
                    timeout=httpx.Timeout(self._timeout, connect=10.0),
                    follow_redirects=False,
                    transport=self._transport,
                    headers={"User-Agent": ua, "Accept": "application/json"},
                )
            return self._client

    def request(
        self,
        method: str,
        url: str,
        *,
        label: str,
        token: AccessToken | None = None,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        explain: ErrorExplainer | None = None,
    ) -> Any:
        """One call; returns the decoded JSON. Raises ToolError with a Polish message on any failure.

        label: the source's name, prefixed to every error. explain: the connector's
        mapping of a provider error to a clearer message (None: the generic one).
        """
        send_headers = dict(headers or {})
        query = {k: v for k, v in (params or {}).items() if v is not None}
        secrets: list[str] = []
        if token is not None:
            send_headers["Authorization"] = f"Bearer {token.token}"
            query.update(token.params)
            secrets = [token.token, *token.params.values()]

        response: httpx.Response | None = None
        for attempt in (1, 2):
            try:
                response = self.client.request(method, url, params=query or None, json=json, headers=send_headers)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise ToolError(
                        f"{label}: brak odpowiedzi (przekroczony czas). Spróbuj później lub zawęź zapytanie."
                    ) from None
                self._sleep(self._retry_delay)
                continue
            except httpx.HTTPError as e:
                raise ToolError(f"{label}: błąd połączenia ({type(e).__name__}).") from None
            if response.status_code in RETRY_STATUSES and attempt == 1:
                wait = _retry_after(response, self._retry_delay)
                if wait is None:  # the provider asks for a long pause: one more call now would only fail too
                    break
                self._sleep(wait)
                continue
            break

        assert response is not None
        status = response.status_code
        if 300 <= status < 400:
            raise ToolError(f"{label}: nieoczekiwane przekierowanie (HTTP {status}).")
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise ToolError(f"{label}: odpowiedź jest za duża. Zawęź zakres dat albo liczbę wierszy.")
        if status >= 400:
            # Scrubbed before the connector sees it, so clipping the provider's text cannot cut a
            # secret in half where the final scrub would no longer recognise it
            body = scrub_data(_json_or_none(response), secrets)
            message = explain(status, body) if explain is not None else None
            raise ToolError(clip(scrub(message, secrets)) if message else generic_error(label, status, body, secrets))
        try:
            return response.json()
        except ValueError:
            raise ToolError(f"{label}: odpowiedź nie jest poprawnym JSON.") from None

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None


def provider_message(body: Any) -> str | None:
    """The provider's own short error text: Google and Meta put it in error.message."""
    if isinstance(body, list) and body:  # Google's streaming endpoints answer errors as a list
        return provider_message(body[0])
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        return message if isinstance(message, str) and message.strip() else None
    if isinstance(error, str) and error.strip():  # OAuth style: {"error": "...", "error_description": "..."}
        description = body.get("error_description")
        return description if isinstance(description, str) and description.strip() else error
    return None


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """Hide secrets (and anything token-like after access_token=, Bearer...) in a text."""
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= MIN_SECRET_CHARS:
            text = text.replace(secret, HIDDEN)
    return _TOKEN_IN_TEXT.sub(lambda m: f"{m.group(1) or m.group(3)}{m.group(2) or m.group(4)}{HIDDEN}", text)


def scrub_data(data: Any, secrets: Iterable[str] = ()) -> Any:
    """A decoded JSON value with every string scrubbed (see scrub)."""
    secrets = list(secrets)
    if isinstance(data, str):
        return scrub(data, secrets)
    if isinstance(data, list):
        return [scrub_data(item, secrets) for item in data]
    if isinstance(data, dict):
        return {key: scrub_data(value, secrets) for key, value in data.items()}
    return data


def clip(text: str, limit: int = MAX_PROVIDER_MESSAGE) -> str:
    text = _SPACES.sub(" ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def generic_error(label: str, status: int, body: Any, secrets: Iterable[str] = ()) -> str:
    """The Polish message for a provider error the connector did not explain itself."""
    detail = provider_message(body)
    said = f" Komunikat dostawcy: {clip(scrub(detail, secrets))}" if detail else ""
    if status == 400:
        return f"{label}: dostawca odrzucił zapytanie (HTTP 400).{said}"
    if status == 401:
        return (
            f"{label}: dostęp wygasł lub został cofnięty (HTTP 401). Poproś użytkownika o ponowne "
            "połączenie konta w zakładce Źródła."
        )
    if status == 403:
        return (
            f"{label}: brak uprawnień do tych danych (HTTP 403).{said} Sprawdź, czy połączone konto ma "
            "dostęp do wskazanego konta lub usługi."
        )
    if status == 404:
        return f"{label}: nie znaleziono (HTTP 404).{said} Sprawdź identyfikator konta lub usługi."
    if status == 429:
        return f"{label}: przekroczony limit zapytań API (HTTP 429). Spróbuj później albo zawęź zapytanie."
    if status >= 500:
        return f"{label}: serwer dostawcy jest chwilowo niedostępny (HTTP {status}). Spróbuj później."
    return f"{label}: błąd HTTP {status}.{said}"


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _retry_after(response: httpx.Response, default: float) -> float | None:
    """Seconds to wait before the one retry; None when the provider asks for longer than we wait."""
    value = response.headers.get("retry-after", "")
    try:
        seconds = float(value)
    except ValueError:
        return default
    if seconds > MAX_RETRY_AFTER:
        return None
    return max(seconds, 0.0)
