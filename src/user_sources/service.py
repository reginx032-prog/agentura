"""User-defined data sources: validation, storage, test fetches and the agents' resolver.

Every row is read and written by (id, user_id): another user's source behaves as
if it did not exist (404). Secrets (an API key for a json_api source) are stored
encrypted, bound to the purpose "user_source_secret" and to one destination (the
user, the source row and the origin of its address, see secret_owner), are never
returned (has_secret only), never logged or audited, only sent over https and
never follow a redirect or an address change to another server.

own_data is the user's declaration that a CSV/JSON API source holds their own
data (e.g. a shop export); only then do agents treat it as client data
(SourceKind.user_data). It is off by default and refused for websites and feeds.
"""

from __future__ import annotations

import logging
import threading
import time
import unicodedata
from collections import defaultdict, deque
from datetime import datetime
from typing import Any, Callable

import httpx
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentcore.sources import DataSource
from auth.audit import AuditLog
from auth.crypto import SecretBox, SecretError
from storage.db import Database
from storage.orm import UserSourceRow, new_id, utcnow

from .adapters import (
    OWN_DATA_TYPES,
    SOURCE_TYPES,
    LoadedSource,
    SourceLoadError,
    SourceSpec,
    UserSourceAdapter,
    host_of,
    load_source,
    scrub_text,
    source_id_for,
)
from .safe_http import BlockedUrl, SafeHttpClient, auth_header_problem, check_url, origin_text, secret_problem

log = logging.getLogger(__name__)

SECRET_PURPOSE = "user_source_secret"
MAX_SOURCES = 20
MAX_NAME_CHARS = 80
MAX_DESCRIPTION_CHARS = 300
MAX_ERROR_CHARS = 500
DEFAULT_AUTH_HEADER = "Authorization"
TESTS_PER_MINUTE = 10
# A test holds a web worker thread for up to ~25 s (the fetch deadline) and the
# remote server decides how long. Sync endpoints share one small thread pool (40
# threads by default), so a few accounts testing slow-drip URLs could otherwise
# stall the whole API: cap tests at a few at once, and one per user.
MAX_CONCURRENT_TESTS = 4
TEST_BUSY_RETRY_AFTER = 10

ONLY_JSON_API = "Nagłówek i sekret można ustawić tylko dla źródła typu json_api."
ONLY_DATA_TYPES = "Oznaczenie „To są moje dane” można ustawić tylko dla źródła typu csv albo json_api."
NOT_FOUND = "Nie ma takiego źródła."


class UserSourceError(Exception):
    """A request about user sources cannot be fulfilled (Polish message + HTTP status)."""

    def __init__(self, message: str, status: int = 400, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------


class UserSourceView(BaseModel):
    """What the API returns about a source. Never the secret itself."""

    id: str
    source_id: str  # the DataSource id agents see, e.g. "user_ab12cd34"
    name: str
    type: str
    url: str
    description: str | None
    auth_header: str | None
    has_secret: bool
    enabled: bool
    own_data: bool  # marked by the user as their own data: agents treat it as client data
    last_test_at: datetime | None
    last_test_ok: bool | None
    last_error: str | None
    created_at: datetime


class UserSourceCreate(BaseModel):
    # Plain types only: semantic checks live in the service, with Polish messages
    name: str
    type: str
    url: str
    description: str | None = None
    auth_header: str | None = None
    secret: SecretStr | None = None
    enabled: bool = True
    own_data: bool = False  # csv/json_api only; never assumed


class UserSourceUpdate(BaseModel):
    """Partial update: absent fields stay unchanged; secret "" removes the stored secret."""

    name: str | None = None
    type: str | None = None
    url: str | None = None
    description: str | None = None
    auth_header: str | None = None
    secret: SecretStr | None = None
    enabled: bool | None = None
    own_data: bool | None = None


class UserSourceTestResult(BaseModel):
    ok: bool
    summary: str | None = None
    error: str | None = None
    preview: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Input validation (Polish messages, HTTP 400 unless stated otherwise)
# ---------------------------------------------------------------------------


def _has_control(text: str, allowed: str = "") -> bool:
    return any(unicodedata.category(ch) == "Cc" and ch not in allowed for ch in text)


def _clean_type(value: Any) -> str:
    source_type = value.strip().lower() if isinstance(value, str) else ""
    if source_type not in SOURCE_TYPES:
        raise UserSourceError("Nieznany typ źródła. Wybierz: website, rss, csv albo json_api.")
    return source_type


def _clean_name(value: Any) -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name:
        raise UserSourceError("Podaj nazwę źródła.")
    if len(name) > MAX_NAME_CHARS:
        raise UserSourceError(f"Nazwa może mieć najwyżej {MAX_NAME_CHARS} znaków.")
    if _has_control(name):
        raise UserSourceError("Nazwa zawiera niedozwolone znaki.")
    return name


def _clean_description(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > MAX_DESCRIPTION_CHARS:
        raise UserSourceError(f"Opis może mieć najwyżej {MAX_DESCRIPTION_CHARS} znaków.")
    if _has_control(text, allowed="\n\t"):
        raise UserSourceError("Opis zawiera niedozwolone znaki.")
    return text or None


def _clean_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UserSourceError("Podaj adres URL źródła.")
    try:
        check_url(value)
    except BlockedUrl as e:
        raise UserSourceError(e.message) from None
    return value.strip()


def _clean_header(value: Any) -> str | None:
    name = value.strip() if isinstance(value, str) else ""
    if not name:
        return None
    if problem := auth_header_problem(name):
        raise UserSourceError(problem)
    return name


def _clean_secret(value: SecretStr) -> str:
    """The new secret, or "" to remove the stored one."""
    secret = value.get_secret_value().strip()
    if secret and (problem := secret_problem(secret)):
        raise UserSourceError(problem)
    return secret


def _require_https(url: str) -> None:
    if httpx.URL(url).scheme != "https":
        raise UserSourceError("Sekret wysyłamy tylko szyfrowanym połączeniem. Użyj adresu zaczynającego się od https://.")


def secret_owner(user_id: str, row_id: str, url: str) -> str:
    """The owner a source's secret is encrypted for: "<user id>:<row id>:<origin of the URL>".

    SecretBox authenticates purpose and owner inside the ciphertext, so a stored
    secret decrypts only for the same user's same source still pointing at the same
    server: copied into another row (even the user's own) or re-pointed at another
    server (directly in the database, past the update check), it fails to decrypt
    and is never sent anywhere. The origin is origin_text(): scheme, lower-case
    host and the port only when it is not the scheme's default, so
    https://api.example.com/v1 and https://API.example.com:443/v2 share a binding
    while https://api.example.com:8443/ does not. _same_origin() uses the same
    function, so an address change the update allows without the secret never
    breaks the binding. Raises ValueError for a URL without an origin.

    No migration: secrets stored before this binding (owner = user id only) would
    simply fail to decrypt with the "enter the secret again" message, and there is
    no production data yet.
    """
    return f"{user_id}:{row_id}:{origin_text(url)}"


def _same_origin(a: str, b: str) -> bool:
    try:
        return origin_text(a) == origin_text(b)
    except ValueError:
        return False


def _ensure_unique_name(name: str, rows: list[UserSourceRow], exclude_id: str | None = None) -> None:
    key = name.casefold()
    if any(r.name.casefold() == key and r.id != exclude_id for r in rows):
        raise UserSourceError("Masz już źródło o tej nazwie. Wybierz inną nazwę.", 409)


def _view(row: UserSourceRow) -> UserSourceView:
    return UserSourceView(
        id=row.id,
        source_id=source_id_for(row.id),
        name=row.name,
        type=row.type,
        url=row.url,
        description=row.description,
        auth_header=row.auth_header,
        has_secret=bool(row.secret_enc),
        enabled=bool(row.enabled),
        own_data=bool(row.own_data),
        last_test_at=row.last_test_at,
        last_test_ok=row.last_test_ok,
        last_error=row.last_error,
        created_at=row.created_at,
    )


def _fetch_config(spec: SourceSpec) -> tuple[str, str, str | None, str | None]:
    """What decides the outcome of a fetch (name and description do not)."""
    return spec.type, spec.url, spec.auth_header, spec.secret_enc


def _spec(row: UserSourceRow) -> SourceSpec:
    return SourceSpec(
        row_id=row.id,
        user_id=row.user_id,
        name=row.name,
        type=row.type,
        url=row.url,
        description=row.description,
        auth_header=row.auth_header,
        own_data=bool(row.own_data),
        secret_enc=row.secret_enc,
    )


class _RateLimit:
    """Sliding-window limit per key (in-process; enough for one worker)."""

    def __init__(self, limit: int, window: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limit
        self._window = window
        self._clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> int | None:
        """Record a hit; return seconds to wait instead when the limit is reached."""
        now = self._clock()
        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= now - self._window:
                hits.popleft()
            if len(hits) >= self._limit:
                return max(1, int(hits[0] + self._window - now) + 1)
            hits.append(now)
            return None


class _Slots:
    """At most `total` operations at once and one per key (in-process, like _RateLimit)."""

    def __init__(self, total: int) -> None:
        self._total = max(1, total)
        self._active: set[str] = set()
        self._lock = threading.Lock()

    def try_acquire(self, key: str) -> str | None:
        """Take a slot; return why not (Polish) when none is free."""
        with self._lock:
            if key in self._active:
                return "Poprzedni test źródła jeszcze trwa. Poczekaj na jego wynik."
            if len(self._active) >= self._total:
                return "Serwer testuje teraz zbyt wiele źródeł naraz. Spróbuj ponownie za chwilę."
            self._active.add(key)
            return None

    def release(self, key: str) -> None:
        with self._lock:
            self._active.discard(key)


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class UserSourceService:
    def __init__(
        self,
        db: Database,
        secrets: SecretBox,
        audit: AuditLog,
        *,
        http: SafeHttpClient | None = None,
        max_sources: int = MAX_SOURCES,
        tests_per_minute: int = TESTS_PER_MINUTE,
        max_concurrent_tests: int = MAX_CONCURRENT_TESTS,
    ) -> None:
        self.db = db
        self.secrets = secrets
        self.audit = audit
        self.http = http or SafeHttpClient()  # tests swap in a client with a mock transport
        self.max_sources = max_sources
        self._test_limit = _RateLimit(tests_per_minute, 60.0)
        self._test_slots = _Slots(max_concurrent_tests)
        # The source-count and unique-name checks and the write they guard happen as
        # one step (in-process: run a single worker, as for the other limits)
        self._write_lock = threading.Lock()

    # -- reading -----------------------------------------------------------------

    @staticmethod
    def _owned(s: Session, user_id: str, item_id: str) -> UserSourceRow:
        row = s.scalar(select(UserSourceRow).where(UserSourceRow.id == item_id, UserSourceRow.user_id == user_id))
        if row is None:
            raise UserSourceError(NOT_FOUND, 404)
        return row

    @staticmethod
    def _rows(s: Session, user_id: str) -> list[UserSourceRow]:
        query = (
            select(UserSourceRow)
            .where(UserSourceRow.user_id == user_id)
            .order_by(UserSourceRow.created_at, UserSourceRow.id)
        )
        return list(s.scalars(query).all())

    def list_sources(self, user_id: str) -> list[UserSourceView]:
        with self.db.session() as s:
            return [_view(r) for r in self._rows(s, user_id)]

    def get_source(self, user_id: str, item_id: str) -> UserSourceView:
        with self.db.session() as s:
            return _view(self._owned(s, user_id, item_id))

    # -- writing -----------------------------------------------------------------

    def _encrypt(self, secret: str, user_id: str, row_id: str, url: str) -> str:
        """Encrypt for this user's source `row_id` sending it to the origin of `url` only."""
        return self.secrets.encrypt_json(secret, purpose=SECRET_PURPOSE, owner=secret_owner(user_id, row_id, url))

    def create(
        self, user_id: str, body: UserSourceCreate, *, ip: str | None = None, user_agent: str | None = None
    ) -> UserSourceView:
        source_type = _clean_type(body.type)
        name = _clean_name(body.name)
        url = _clean_url(body.url)
        description = _clean_description(body.description)
        header = _clean_header(body.auth_header)
        secret = _clean_secret(body.secret) if body.secret is not None else ""
        own_data = bool(body.own_data)
        if source_type != "json_api" and (secret or header):
            raise UserSourceError(ONLY_JSON_API)
        if own_data and source_type not in OWN_DATA_TYPES:
            raise UserSourceError(ONLY_DATA_TYPES)
        if secret:
            header = header or DEFAULT_AUTH_HEADER
            _require_https(url)

        with self._write_lock, self.db.session() as s:
            existing = self._rows(s, user_id)
            if len(existing) >= self.max_sources:
                raise UserSourceError(
                    f"Możesz mieć najwyżej {self.max_sources} własnych źródeł. Usuń nieużywane, zanim dodasz nowe."
                )
            _ensure_unique_name(name, existing)
            taken = {source_id_for(r.id) for r in existing}
            row_id = new_id()
            while source_id_for(row_id) in taken:  # tool names must stay unique per user
                row_id = new_id()
            row = UserSourceRow(
                id=row_id,
                user_id=user_id,
                name=name,
                type=source_type,
                url=url,
                description=description,
                auth_header=header,
                # The row id is chosen above, before the insert, so the secret is bound to it
                secret_enc=self._encrypt(secret, user_id, row_id, url) if secret else None,
                enabled=bool(body.enabled),
                own_data=own_data,
            )
            s.add(row)
            s.flush()
            view = _view(row)
        self.audit.record(
            "user_source_created",
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            source_id=row_id,
            type=source_type,
            host=host_of(url),
            has_secret=bool(secret),
            own_data=own_data,
        )
        return view

    def update(
        self,
        user_id: str,
        item_id: str,
        body: UserSourceUpdate,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> UserSourceView:
        given = body.model_fields_set
        with self._write_lock, self.db.session() as s:
            row = self._owned(s, user_id, item_id)
            source_type = _clean_type(body.type) if "type" in given and body.type is not None else row.type
            name = _clean_name(body.name) if "name" in given else row.name
            url = _clean_url(body.url) if "url" in given else row.url
            description = _clean_description(body.description) if "description" in given else row.description
            header = _clean_header(body.auth_header) if "auth_header" in given else row.auth_header
            new_secret = _clean_secret(body.secret) if "secret" in given and body.secret is not None else None
            # new_secret: None = keep the stored one, "" = remove it, otherwise replace it
            own_data_given = "own_data" in given and body.own_data is not None
            own_data = bool(body.own_data) if own_data_given else bool(row.own_data)

            if source_type != "json_api":
                if new_secret or ("auth_header" in given and header):
                    raise UserSourceError(ONLY_JSON_API)
                header = None
                if row.secret_enc:
                    new_secret = ""  # meaningless for other types: never send it anywhere
            if source_type not in OWN_DATA_TYPES:
                if own_data_given and own_data:
                    raise UserSourceError(ONLY_DATA_TYPES)
                own_data = False  # e.g. a CSV turned into a website: the declaration does not carry over
            has_secret = bool(new_secret) if new_secret is not None else bool(row.secret_enc)
            if has_secret:
                header = header or DEFAULT_AUTH_HEADER
                # The stored secret is bound to the old origin (secret_owner): it may
                # move within that origin, anything else needs the secret again
                if new_secret is None and not _same_origin(url, row.url):
                    raise UserSourceError(
                        "To źródło ma zapisany sekret, a zmieniasz adres serwera. Wpisz sekret ponownie "
                        "(albo usuń go), żeby nie trafił pod nowy adres bez Twojej wiedzy."
                    )
                _require_https(url)
            if name != row.name:
                _ensure_unique_name(name, self._rows(s, user_id), exclude_id=row.id)

            changed = [
                f
                for f, new, old in (
                    ("name", name, row.name),
                    ("type", source_type, row.type),
                    ("url", url, row.url),
                    ("description", description, row.description),
                    ("auth_header", header, row.auth_header),
                )
                if new != old
            ]
            row.name, row.type, row.url, row.description, row.auth_header = name, source_type, url, description, header
            if new_secret is not None and (new_secret or row.secret_enc):
                # A new secret is bound to this row and the (possibly new) origin of its address
                row.secret_enc = self._encrypt(new_secret, user_id, row.id, url) if new_secret else None
                changed.append("secret")
            if "enabled" in given and body.enabled is not None and body.enabled != row.enabled:
                row.enabled = body.enabled
                changed.append("enabled")
            if own_data != bool(row.own_data):
                row.own_data = own_data
                changed.append("own_data")
            if {"type", "url", "auth_header", "secret"} & set(changed):
                # The last test no longer describes this configuration
                row.last_test_at = row.last_test_ok = row.last_error = None
            s.flush()
            view = _view(row)
        if changed:
            # Who marked which source as client data (it changes how agents weigh it)
            marked = {"own_data": view.own_data} if "own_data" in changed else {}
            self.audit.record(
                "user_source_updated",
                user_id=user_id,
                ip=ip,
                user_agent=user_agent,
                source_id=item_id,
                fields=changed,
                host=host_of(view.url),
                **marked,
            )
        return view

    def delete(self, user_id: str, item_id: str, *, ip: str | None = None, user_agent: str | None = None) -> None:
        with self.db.session() as s:
            row = self._owned(s, user_id, item_id)
            host = host_of(row.url)
            s.delete(row)
        self.audit.record("user_source_deleted", user_id=user_id, ip=ip, user_agent=user_agent, source_id=item_id, host=host)

    # -- fetching ----------------------------------------------------------------

    def _secret_of(self, spec: SourceSpec) -> str | None:
        """The source's secret, decrypted for this row and the origin it points at now.

        A ciphertext copied from another row, or a row re-pointed at another server,
        does not decrypt: the fetch fails with a clean, actionable error (a failed
        test or a tool error for the model, never a 500) and nothing is sent.
        """
        if spec.type != "json_api" or not spec.secret_enc:
            return None
        try:
            owner = secret_owner(spec.user_id, spec.row_id, spec.url)
            value = self.secrets.decrypt_json(spec.secret_enc, purpose=SECRET_PURPOSE, owner=owner)
        except (SecretError, ValueError):
            log.warning("user source %s: the stored secret does not decrypt for this source and address", spec.source_id)
            # Name the server it points at now: after a re-pointed row the natural fix
            # (typing the secret again) must not hand it to that server unnoticed
            host = host_of(spec.url)
            check = f"Sprawdź, czy {host} to właściwy serwer, i wpisz" if host else "Sprawdź adres źródła i wpisz"
            raise SourceLoadError(
                f"Źródło „{spec.name}”: nie można odczytać zapisanego sekretu (np. po zmianie klucza "
                f"szyfrowania albo adresu serwera). {check} sekret ponownie w ustawieniach źródła."
            ) from None
        return value if isinstance(value, str) else None

    def load(self, spec: SourceSpec) -> LoadedSource:
        """Fetch and parse one source now (decrypting its secret only for this call)."""
        secret = self._secret_of(spec)
        try:
            return load_source(spec, self.http, secret)
        except SourceLoadError as e:
            e.message = scrub_text(e.message, secret)  # defence in depth: messages never echo input
            raise

    def test(
        self, user_id: str, item_id: str, *, ip: str | None = None, user_agent: str | None = None
    ) -> UserSourceTestResult:
        """Fetch once, remember the outcome on the row and report it."""
        if (wait := self._test_limit.hit(user_id)) is not None:
            raise UserSourceError("Zbyt wiele testów źródeł w krótkim czasie. Spróbuj ponownie za chwilę.", 429, wait)
        if (busy := self._test_slots.try_acquire(user_id)) is not None:
            raise UserSourceError(busy, 429, TEST_BUSY_RETRY_AFTER)
        try:
            return self._run_test(user_id, item_id, ip=ip, user_agent=user_agent)
        finally:
            self._test_slots.release(user_id)

    def _run_test(
        self, user_id: str, item_id: str, *, ip: str | None, user_agent: str | None
    ) -> UserSourceTestResult:
        with self.db.session() as s:
            spec = _spec(self._owned(s, user_id, item_id))
        try:
            loaded = self.load(spec)
            result = UserSourceTestResult(ok=True, summary=loaded.summary, preview=loaded.preview)
        except SourceLoadError as e:
            result = UserSourceTestResult(ok=False, error=e.message)
        except Exception:
            log.exception("testing user source %s failed unexpectedly", spec.source_id)
            result = UserSourceTestResult(
                ok=False, error="Nie udało się przetestować źródła (błąd wewnętrzny). Spróbuj ponownie później."
            )
        with self._write_lock, self.db.session() as s:
            row = s.scalar(select(UserSourceRow).where(UserSourceRow.id == item_id, UserSourceRow.user_id == user_id))
            # It may have been deleted meanwhile, or re-pointed: a result for the old
            # address or secret must not be shown as the outcome of the new one
            if row is not None and _fetch_config(_spec(row)) == _fetch_config(spec):
                row.last_test_at = utcnow()
                row.last_test_ok = result.ok
                row.last_error = None if result.ok else (result.error or "")[:MAX_ERROR_CHARS]
        self.audit.record(
            "user_source_tested",
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            source_id=item_id,
            host=host_of(spec.url),
            ok=result.ok,
        )
        return result

    # -- agents ------------------------------------------------------------------

    def resolver(self, user_id: str | None) -> list[DataSource]:
        """The user's enabled sources as DataSources (plugged into every agent run)."""
        if not user_id:
            return []
        with self.db.session() as s:
            query = (
                select(UserSourceRow)
                .where(UserSourceRow.user_id == user_id, UserSourceRow.enabled.is_(True))
                .order_by(UserSourceRow.created_at, UserSourceRow.id)
            )
            specs = [_spec(r) for r in s.scalars(query).all()]
        return [UserSourceAdapter(spec, self.load) for spec in specs if spec.type in SOURCE_TYPES]


__all__ = [
    "SECRET_PURPOSE",
    "UserSourceCreate",
    "UserSourceError",
    "UserSourceService",
    "UserSourceTestResult",
    "UserSourceUpdate",
    "UserSourceView",
    "secret_owner",
]
