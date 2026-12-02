"""Small JSON-over-HTTP client shared by public data sources.

* generic User-Agent (override with SOURCES_USER_AGENT; no personal data by default)
* timeouts, one retry on 429/5xx/timeouts
* in-process TTL cache, so repeated questions in one analysis cost nothing
* every failure becomes a ToolError with a Polish message the model can act on
* `transport=` lets tests plug in httpx.MockTransport (no network)
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from ..tools import ToolError

DEFAULT_USER_AGENT = "agent-platform/0.1 (marketing trend analysis)"


def _cache_key(url: str, params: dict[str, Any] | None) -> str:
    if not params:
        return url
    items = sorted((k, v) for k, v in params.items() if v is not None)
    return url + "?" + urlencode(items, doseq=True)


class HttpJson:
    def __init__(
        self,
        *,
        timeout: float = 20.0,
        ttl_seconds: float = 3600.0,
        headers: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        retry_delay: float = 1.5,
    ) -> None:
        ua = os.getenv("SOURCES_USER_AGENT") or DEFAULT_USER_AGENT
        self._client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": ua, "Accept": "application/json", **(headers or {})},
            transport=transport,
            follow_redirects=True,
        )
        self._ttl = ttl_seconds
        self._retry_delay = retry_delay
        self._cache: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, url: str, params: dict[str, Any] | None = None, *, label: str = "źródło") -> Any:
        """GET and decode JSON. Raises ToolError on any failure."""
        key = _cache_key(url, params)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self._ttl:
                return hit[1]

        clean = {k: v for k, v in (params or {}).items() if v is not None}
        response: httpx.Response | None = None
        for attempt in (1, 2):
            try:
                response = self._client.get(url, params=clean)
            except httpx.TimeoutException:
                if attempt == 2:
                    raise ToolError(f"{label}: brak odpowiedzi (przekroczony czas). Spróbuj później lub zawęź zapytanie.")
                time.sleep(self._retry_delay)
                continue
            except httpx.HTTPError as e:
                raise ToolError(f"{label}: błąd połączenia ({type(e).__name__}).")
            if response.status_code in (429, 500, 502, 503, 504) and attempt == 1:
                time.sleep(self._retry_delay)
                continue
            break

        assert response is not None
        if response.status_code == 404:
            raise ToolError(f"{label}: nie znaleziono (HTTP 404). Sprawdź identyfikator lub nazwę.")
        if response.status_code == 429:
            raise ToolError(f"{label}: przekroczony limit zapytań (HTTP 429). Spróbuj później.")
        if response.status_code >= 400:
            raise ToolError(f"{label}: błąd HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError:
            raise ToolError(f"{label}: odpowiedź nie jest poprawnym JSON.")

        with self._lock:
            self._cache[key] = (time.monotonic(), data)
        return data

    def close(self) -> None:
        self._client.close()
