"""Wikipedia pageviews: how much attention a topic gets over time.

Two tools:
  * wikipedia_find_articles - full-text search returning exact article titles
    (pageviews need them; opensearch matches descriptive phrases poorly),
  * wikipedia_pageviews - monthly or daily human pageviews per article from the
    Wikimedia Analytics REST API, as series ready for calculate_trend.

How the pageviews API behaves (observed live):
  * a day is stored only when the article had any traffic that day (bots
    included), so a quiet day comes back as an explicit 0 or not at all,
  * days that are not published yet are missing as well (usually ~1 day lag),
  * monthly values are sums of the stored days inside [start, end], so a
    partial month comes back silently as a smaller number.
Hence: request whole months, treat recent missing days as possibly unpublished
and older missing days as zero.

Access: Wikimedia answers scripted clients whose User-Agent carries no contact
information with HTTP 403 ("Please respect our robot policy"). Operators set
SOURCES_USER_AGENT, e.g. "agent-platform/0.1 (https://example.com; ops@example.com)".
After such a rejection the source stops sending requests and reports itself
unavailable for BLOCK_SECONDS.
"""

from __future__ import annotations

import calendar
import html
import logging
import re
import statistics
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote, unquote, urlencode, urlsplit

from ..tools import Tool, ToolContext, ToolError
from .base import DataSource, SourceKind, SourceStatus, source_result
from .http import HttpJson

if TYPE_CHECKING:
    from .credentials import CredentialStore

_log = logging.getLogger(__name__)

PAGEVIEWS_API = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article"
PAGEVIEWS_UI = "https://pageviews.wmcloud.org/"
DATA_START = date(2015, 7, 1)  # first day of the human/bot split in the pageviews data

MAX_ARTICLES = 5
MAX_MONTHS = 60
MAX_DAILY_MONTHS = 3
MAX_DAILY_DAYS = 92
MAX_POINTS = 300  # series points per call (all articles), to keep the output cheap for the model
DEFAULT_MONTHS_BACK = {"monthly": 24, "daily": 3}
DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_LIMIT = 10
MAX_QUERY_CHARS = 300  # CirrusSearch rejects longer queries
SNIPPET_CHARS = 160
RECENT_DAYS = 3  # data for the last 3 complete days may still be unpublished
BLOCK_SECONDS = 3600  # pause after Wikimedia rejected our User-Agent

_LANG_PATTERN = r"^(?:[a-z]{2,3}(?:-[a-z]{2,10}){0,2}|simple)$"
_BOUND_PATTERN = "^[0-9]{4}(?:-[0-9]{1,2}(?:-[0-9]{1,2})?)?$"
_LANG_RE = re.compile(_LANG_PATTERN)
_BOUND_RE = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$")
_TAG_RE = re.compile(r"<[^>]*>")
_INVISIBLE_RE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")  # soft hyphen, zero-width chars, BOM
_ARTICLE_URL_RE = re.compile(r"^https?://([a-z0-9-]+)\.(?:m\.)?wikipedia\.org/wiki/([^?#]+)", re.IGNORECASE)
_PERCENT_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_BAD_TITLE_CHARS = frozenset("<>[]{}|")

_FORBIDDEN = (
    "Wikimedia odrzuciła zapytanie (HTTP 403): jej polityka User-Agent wymaga danych "
    "kontaktowych klienta. Administrator platformy musi ustawić zmienną SOURCES_USER_AGENT, "
    "np. 'agent-platform/0.1 (https://twoja-domena.pl; kontakt@twoja-domena.pl)', i zrestartować "
    "serwer. Do tego czasu pomiń narzędzia wikipedia_* i oprzyj analizę na innych źródłach."
)
_NO_DATA = (
    "Brak danych o odsłonach dla tego tytułu w wybranym okresie (artykuł nie istnieje pod "
    "tym tytułem albo powstał później). Znajdź dokładny tytuł przez wikipedia_find_articles."
)
_FIND_NOTES = [
    "Do wikipedia_pageviews podawaj dokładne title z wyników i wybieraj artykuł o samym temacie, "
    "a nie strony, które tylko wspominają frazę; jeśli go brak, wyszukaj sam rzeczownik "
    "(np. 'len' zamiast 'odzież lniana').",
]
_PAGEVIEWS_NOTES = [
    "Odsłony (tylko ludzie, wszystkie urządzenia) mierzą uwagę, nie sprzedaż ani intencję zakupu.",
    "Skoki często wynikają z wydarzeń medialnych lub sezonu; sprawdź szczyt w trybie daily, "
    "zanim uznasz go za trend.",
    "Ogólny ruch na Wikipedii maleje (m.in. przez odpowiedzi AI w wyszukiwarkach), więc "
    "porównuj z powiązanym tematem bazowym w tym samym języku.",
    "Odsłony przez przekierowania nie są wliczone; series można przekazać wprost do calculate_trend.",
]

_LANG_SCHEMA = {
    "type": "string",
    "pattern": _LANG_PATTERN,
    "description": "Kod wersji językowej Wikipedii, np. 'pl', 'en', 'de'. Domyślnie 'pl'.",
}

FIND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_QUERY_CHARS,
            "description": (
                "Fraza lub nazwa tematu, np. 'len', 'tkanina lniana', 'Zara'. "
                "Krótkie rzeczowniki działają lepiej niż długie opisy."
            ),
        },
        "lang": _LANG_SCHEMA,
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_SEARCH_LIMIT,
            "description": f"Liczba wyników 1-{MAX_SEARCH_LIMIT}. Domyślnie {DEFAULT_SEARCH_LIMIT}.",
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}

PAGEVIEWS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "articles": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
            "maxItems": MAX_ARTICLES,
            "description": (
                f"1-{MAX_ARTICLES} dokładnych tytułów artykułów z jednej wersji językowej (lang), "
                "np. ['Len', 'Bawełna'], najlepiej z wikipedia_find_articles; można też podać adresy "
                "https://pl.wikipedia.org/wiki/... Przekierowania są rozwiązywane automatycznie."
            ),
        },
        "lang": _LANG_SCHEMA,
        "granularity": {
            "type": "string",
            "enum": ["monthly", "daily"],
            "description": (
                f"'monthly' (domyślnie) do trendów i sezonowości; 'daily' do wykrywania "
                f"skoków, maks. {MAX_DAILY_DAYS} dni (łącznie maks. {MAX_POINTS} punktów, np. "
                f"5 artykułów x {MAX_POINTS // MAX_ARTICLES} dni)."
            ),
        },
        "months_back": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_MONTHS,
            "description": (
                f"Ile miesięcy wstecz od ostatniego pełnego okresu. Domyślnie "
                f"{DEFAULT_MONTHS_BACK['monthly']} dla monthly (maks. {MAX_MONTHS}) i "
                f"{DEFAULT_MONTHS_BACK['daily']} dla daily (maks. {MAX_DAILY_MONTHS}). "
                "Ignorowane, gdy podasz start."
            ),
        },
        "start": {
            "type": "string",
            "pattern": _BOUND_PATTERN,
            "description": (
                "Opcjonalny początek zakresu: 'YYYY-MM' lub 'YYYY-MM-DD' (dane od 2015-07). "
                "Ma pierwszeństwo przed months_back."
            ),
        },
        "end": {
            "type": "string",
            "pattern": _BOUND_PATTERN,
            "description": (
                "Opcjonalny koniec zakresu (włącznie): 'YYYY-MM' lub 'YYYY-MM-DD'. Domyślnie "
                "ostatni pełny miesiąc/dzień; bieżący, niepełny okres jest zawsze pomijany."
            ),
        },
    },
    "required": ["articles"],
    "additionalProperties": False,
}


# -- dates ----------------------------------------------------------------------


def _utc_today() -> date:
    """Pageviews are aggregated in UTC days (tests monkeypatch this)."""
    return datetime.now(timezone.utc).date()


def _month_index(d: date) -> int:
    return d.year * 12 + d.month - 1


def _month_start(index: int) -> date:
    return date(index // 12, index % 12 + 1, 1)


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _shift_months(d: date, months: int) -> date:
    """The same day `months` later, clamped to the length of the target month."""
    first = _month_start(_month_index(d) + months)
    return first.replace(day=min(d.day, calendar.monthrange(first.year, first.month)[1]))


def _label(d: date, granularity: str) -> str:
    return f"{d.year:04d}-{d.month:02d}" if granularity == "monthly" else d.isoformat()


def _labels(granularity: str, start: date, end: date) -> list[str]:
    if granularity == "monthly":
        return [_label(_month_start(i), granularity) for i in range(_month_index(start), _month_index(end) + 1)]
    return [(start + timedelta(days=k)).isoformat() for k in range((end - start).days + 1)]


def _timestamp_label(timestamp: str, granularity: str) -> str:
    # API timestamps look like "2026110100" (YYYYMMDDHH)
    month = f"{timestamp[:4]}-{timestamp[4:6]}"
    return month if granularity == "monthly" else f"{month}-{timestamp[6:8]}"


# -- input parsing --------------------------------------------------------------


def _parse_lang(payload: dict[str, Any]) -> str:
    raw = payload.get("lang")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "pl"
    lang = raw.strip().lower() if isinstance(raw, str) else ""
    lang = lang.removesuffix(".org").removesuffix(".wikipedia")
    if not _LANG_RE.match(lang) or lang == "www":
        raise ToolError(
            f"Nieprawidłowy kod języka lang={raw!r}. Podaj kod wersji językowej Wikipedii, "
            "np. 'pl', 'en', 'de'."
        )
    return lang


def _parse_int(payload: dict[str, Any], key: str, default: int, low: int, high: int, hint: str) -> int:
    value = payload.get(key)
    if value is None:
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ToolError(f"{key} musi być liczbą całkowitą od {low} do {high} (podano {value!r}). {hint}")
    return value


def _parse_bound(value: Any, key: str, *, is_end: bool) -> date:
    """'YYYY', 'YYYY-MM' or 'YYYY-MM-DD'; a start snaps to the first day, an end to the last."""
    match = _BOUND_RE.match(value.strip()) if isinstance(value, str) else None
    try:
        if not match:
            raise ValueError(value)
        year, month = int(match[1]), int(match[2] or (12 if is_end else 1))
        day = int(match[3]) if match[3] else (calendar.monthrange(year, month)[1] if is_end else 1)
        return date(year, month, day)
    except ValueError:
        raise ToolError(
            f"{key}={value!r} nie jest poprawną datą. Użyj formatu 'YYYY-MM' (np. '2024-01') "
            "albo 'YYYY-MM-DD' (np. '2024-01-15')."
        ) from None


def _clean_title(raw: Any, lang: str) -> str:
    """A plain article title from a title, an underscored/URL-encoded title or an article URL."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if text.lower().startswith(("http://", "https://")):
        match = _ARTICLE_URL_RE.match(text)
        if not match:
            raise ToolError(
                f"Nie rozpoznano adresu {text[:120]!r} jako artykułu Wikipedii. Podaj sam tytuł "
                f"albo adres w formie https://{lang}.wikipedia.org/wiki/Tytuł."
            )
        url_lang = match[1].lower()
        if url_lang != lang:
            # Looking the title up in another edition would silently measure a different page
            raise ToolError(
                f"Adres {text[:120]!r} prowadzi do {url_lang}.wikipedia, a lang='{lang}'. Ustaw "
                f"lang='{url_lang}' albo podaj tytuły z {lang}.wikipedia (jedno wywołanie = jedna "
                "wersja językowa)."
            )
        text = unquote(match[2])
    elif _PERCENT_RE.search(text):
        # MediaWiki titles cannot contain %XX sequences, so this is URL encoding
        text = unquote(text)
    text = text.split("#", 1)[0]  # sections have no pageviews of their own
    return " ".join(text.replace("_", " ").split())


def _parse_titles(value: Any, lang: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ToolError(
            f"Podaj articles: listę 1-{MAX_ARTICLES} dokładnych tytułów artykułów, np. "
            "['Len', 'Bawełna']. Tytuły znajdziesz przez wikipedia_find_articles."
        )
    if len(value) > MAX_ARTICLES:
        raise ToolError(
            f"Za dużo artykułów ({len(value)}); maks. {MAX_ARTICLES} w jednym wywołaniu. "
            "Podziel porównanie na kilka wywołań."
        )
    titles: list[str] = []
    for raw in value:
        title = _clean_title(raw, lang)
        if not title:
            raise ToolError(
                f"Nieprawidłowy element articles: {raw!r}. Każdy element to niepusty tytuł "
                "artykułu, np. 'Len'."
            )
        if title not in titles:
            titles.append(title)
    return titles


def _window(
    payload: dict[str, Any], granularity: str, today: date, n_articles: int = 1
) -> tuple[date, date, list[str]]:
    """Requested range clipped to complete periods with data: (start, end, notes)."""
    notes: list[str] = []
    months_back = _parse_int(
        payload,
        "months_back",
        DEFAULT_MONTHS_BACK[granularity],
        1,
        MAX_MONTHS,
        "Albo podaj start/end.",
    )
    start_raw, end_raw = payload.get("start"), payload.get("end")

    if granularity == "monthly":
        last = _month_start(_month_index(today) - 1)  # the current month is unfinished
        end = last if end_raw is None else _parse_bound(end_raw, "end", is_end=True).replace(day=1)
        if end > last:
            end = last
            notes.append(f"Koniec zakresu przycięto do {_label(last, granularity)} (ostatni pełny miesiąc).")
        if start_raw is None:
            start = _month_start(_month_index(end) - months_back + 1)
        else:
            start = _parse_bound(start_raw, "start", is_end=False).replace(day=1)
    else:
        if months_back > MAX_DAILY_MONTHS:
            raise ToolError(
                f"Dla granularity='daily' months_back może wynosić 1-{MAX_DAILY_MONTHS} (maks. "
                f"{MAX_DAILY_DAYS} dni). Dla dłuższych okresów użyj granularity='monthly' albo "
                "podaj węższy zakres start/end."
            )
        last = today - timedelta(days=1)  # today is unfinished
        end = last if end_raw is None else _parse_bound(end_raw, "end", is_end=True)
        if end > last:
            end = last
            notes.append(f"Koniec zakresu przycięto do {last.isoformat()} (ostatni pełny dzień).")
        if start_raw is None:
            start = _shift_months(end, -months_back) + timedelta(days=1)
        else:
            start = _parse_bound(start_raw, "start", is_end=False)

    if end < DATA_START:
        raise ToolError("Dane o odsłonach Wikipedii są dostępne od 2015-07. Podaj end od 2015-07 wzwyż.")
    if start < DATA_START:
        start = DATA_START
        notes.append("Dane o odsłonach są dostępne od 2015-07; wcześniejszy okres pominięto.")
    if start > end:
        raise ToolError(
            f"start ({_label(start, granularity)}) jest późniejszy niż end ({_label(end, granularity)}). "
            "Podaj start przed end albo pomiń start i użyj months_back."
        )
    if granularity == "monthly":
        span = _month_index(end) - _month_index(start) + 1
        if span > MAX_MONTHS:
            raise ToolError(
                f"Zakres obejmuje {span} miesięcy; maks. {MAX_MONTHS} w jednym wywołaniu. "
                "Skróć zakres start/end."
            )
    else:
        span = (end - start).days + 1
        if span > MAX_DAILY_DAYS:
            raise ToolError(
                f"Zakres daily obejmuje {span} dni; maks. {MAX_DAILY_DAYS}. Zawęź start/end "
                "albo użyj granularity='monthly'."
            )
        budget = MAX_POINTS // max(n_articles, 1)  # days per article (monthly fits: 5 x 60)
        if span > budget:
            if start_raw is not None:
                raise ToolError(
                    f"Za dużo punktów: {n_articles} artykułów x {span} dni (limit {MAX_POINTS} na "
                    f"wywołanie). Przy {n_articles} artykułach podaj maks. {budget} dni albo podziel "
                    "artykuły na kilka wywołań."
                )
            start = end - timedelta(days=budget - 1)
            notes.append(
                f"Zakres daily skrócono do {budget} dni (od {start.isoformat()}): limit {MAX_POINTS} "
                f"punktów na wywołanie przy {n_articles} artykułach. Dłuższy okres: mniej artykułów naraz."
            )
    return start, end, notes


# -- output helpers -------------------------------------------------------------


def _article_url(lang: str, title: str) -> str:
    return f"https://{lang}.wikipedia.org/wiki/" + quote(title.replace(" ", "_"), safe="/:(),'!*")


def _search_page_url(lang: str, query: str) -> str:
    params = {"search": query, "title": "Special:Search", "profile": "advanced", "fulltext": 1, "ns0": 1}
    return f"https://{lang}.wikipedia.org/w/index.php?" + urlencode(params)


def _pageviews_url(lang: str, title: str, granularity: str, start: date, end: date) -> str:
    article = quote(title.replace(" ", "_"), safe="")
    return (
        f"{PAGEVIEWS_API}/{lang}.wikipedia/all-access/user/{article}/"
        f"{granularity}/{start:%Y%m%d}/{end:%Y%m%d}"
    )


def _pageviews_ui_url(lang: str, titles: list[str], start: date, end: date) -> str:
    """Interactive chart of the same data (human-checkable provenance)."""
    params = {
        "project": f"{lang}.wikipedia.org",
        "platform": "all-access",
        "agent": "user",
        "redirects": 0,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "pages": "|".join(t.replace(" ", "_") for t in titles),
    }
    return PAGEVIEWS_UI + "?" + urlencode(params, quote_via=quote, safe="|")


def _clean_snippet(raw: Any, limit: int = SNIPPET_CHARS) -> str:
    text = _TAG_RE.sub("", raw) if isinstance(raw, str) else ""
    text = " ".join(_INVISIBLE_RE.sub("", html.unescape(text)).split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:–-") + "…"


def _pct(value: float, base: float) -> float | None:
    return None if not base else round((value - base) / base * 100, 2)


def _monthly_comparison(series: list[dict[str, Any]]) -> dict[str, Any]:
    """Last month and last 3 months vs the same months a year earlier."""
    values = {p["period"]: p["value"] for p in series}
    last = series[-1]["period"]
    last_index = int(last[:4]) * 12 + int(last[5:7]) - 1

    def label(index: int) -> str:
        return f"{index // 12:04d}-{index % 12 + 1:02d}"

    out: dict[str, Any] = {}
    for key, n in (("last_month_yoy", 1), ("last_3_months_yoy", 3)):
        current = [label(last_index - k) for k in range(n - 1, -1, -1)]
        year_ago = [label(last_index - 12 - k) for k in range(n - 1, -1, -1)]
        if all(p in values for p in current + year_ago):
            value = sum(values[p] for p in current)
            base = sum(values[p] for p in year_ago)
            out[key] = {
                "period": current[0] if n == 1 else f"{current[0]}..{current[-1]}",
                "value": value,
                "year_ago": base,
                "change_pct": _pct(value, base),
            }
    return out


def _daily_comparison(series: list[dict[str, Any]]) -> dict[str, Any]:
    """Last 7 and 28 days vs the directly preceding 7 and 28 days (weekday-aligned)."""
    out: dict[str, Any] = {}
    for key, n in (("last_7_days", 7), ("last_28_days", 28)):
        if len(series) >= 2 * n:
            current, previous = series[-n:], series[-2 * n : -n]
            value = sum(p["value"] for p in current)
            base = sum(p["value"] for p in previous)
            out[key] = {
                "period": f"{current[0]['period']}..{current[-1]['period']}",
                "value": value,
                "previous": base,
                "change_pct": _pct(value, base),
            }
    return out


# -- the source -------------------------------------------------------------------


class WikipediaSource(DataSource):
    id: ClassVar[str] = "wikipedia"
    name: ClassVar[str] = "Wikipedia – zainteresowanie tematami"
    kind: ClassVar[SourceKind] = SourceKind.interest
    description: ClassVar[str] = (
        "Odsłony artykułów Wikipedii (tylko ludzie; miesięcznie od 2015-07 lub dziennie) jako "
        "sygnał zainteresowania tematem, materiałem, kategorią produktu lub marką. Używaj do "
        "oceny, czy zainteresowanie rośnie, sezonowości i porównań tematów (np. len vs bawełna), "
        "także między wersjami językowymi; zacznij od wikipedia_find_articles, by poznać dokładne "
        "tytuły. Ograniczenia: mierzy uwagę, nie sprzedaż; skoki często wynikają z wydarzeń "
        "medialnych, a ogólny ruch Wikipedii maleje, więc porównuj z powiązanym tematem bazowym."
    )
    capabilities: ClassVar[list[str]] = [
        "Wyszukiwanie dokładnych tytułów artykułów po frazie, w dowolnej wersji językowej",
        f"Miesięczne odsłony do {MAX_MONTHS} miesięcy wstecz (dane od 07.2015) z porównaniem rok do roku",
        f"Dzienne odsłony (do {MAX_DAILY_DAYS} dni) do wykrywania skoków zainteresowania",
        f"Porównanie do {MAX_ARTICLES} artykułów naraz; szeregi gotowe do calculate_trend",
    ]
    homepage: ClassVar[str] = PAGEVIEWS_UI

    def __init__(self, http: HttpJson | None = None) -> None:
        self._http = http or HttpJson()
        self._blocked_until = 0.0  # monotonic time until which Wikimedia is not contacted

    def status(self, user_id: str | None, credentials: "CredentialStore | None") -> SourceStatus:
        # After a robot-policy rejection every call would fail the same way until the UA is fixed
        return SourceStatus.unavailable if monotonic() < self._blocked_until else SourceStatus.ready

    def tools(self) -> list[Tool]:
        return [
            Tool(
                name="wikipedia_find_articles",
                description=(
                    "Wyszukuje artykuły Wikipedii pełnotekstowo i zwraca ich dokładne tytuły. "
                    "Użyj przed wikipedia_pageviews: odsłony wymagają dokładnego tytułu, a frazy "
                    "opisowe (np. 'odzież lniana') rzadko są tytułami, więc wybierz z wyników "
                    "artykuł o samym temacie (np. 'Len'). Wejście: query (wymagane), lang (kod "
                    f"języka, domyślnie 'pl'), limit (1-{MAX_SEARCH_LIMIT}, domyślnie "
                    f"{DEFAULT_SEARCH_LIMIT}). Wyjście: results [{{title, url, snippet}}] w "
                    "kolejności trafności oraz total_hits."
                ),
                input_schema=FIND_SCHEMA,
                handler=self._find_articles,
                tags=["source", "wikipedia"],
            ),
            Tool(
                name="wikipedia_pageviews",
                description=(
                    "Zwraca odsłony artykułów Wikipedii w czasie (tylko ludzie, dane od 2015-07) "
                    "jako sygnał zainteresowania tematem. Wejście: articles (1-5 dokładnych "
                    "tytułów, np. z wikipedia_find_articles; przekierowania są rozwiązywane), "
                    "lang (domyślnie 'pl'), granularity ('monthly' domyślnie; 'daily' do "
                    f"wykrywania skoków, maks. {MAX_DAILY_DAYS} dni, a przy 4-5 artykułach mniej), "
                    "months_back (domyślnie 24 dla monthly, 3 dla daily) albo start/end. "
                    "Liczy tylko pełne okresy. Wyjście "
                    "dla każdego artykułu: series [{period, value}] gotowe do calculate_trend, "
                    "total, mean, peak, peak_to_median i comparison (monthly: ostatni miesiąc "
                    "i ostatnie 3 miesiące rok do roku; daily: ostatnie 7 i 28 dni wobec "
                    "poprzednich). Brakujący artykuł nie przerywa wywołania: dostaje pole error "
                    "z podpowiedzią."
                ),
                input_schema=PAGEVIEWS_SCHEMA,
                handler=self._pageviews,
                tags=["source", "wikipedia"],
            ),
        ]

    # -- HTTP ---------------------------------------------------------------------

    def _get(self, url: str, params: dict[str, Any] | None = None, *, label: str) -> Any:
        if monotonic() < self._blocked_until:
            raise ToolError(_FORBIDDEN)  # Wikimedia said no; do not keep knocking
        try:
            return self._http.get(url, params, label=label)
        except ToolError as e:
            if "HTTP 403" not in str(e):
                raise
            self._blocked_until = monotonic() + BLOCK_SECONDS
            _log.warning(
                "%s answered HTTP 403 (Wikimedia robot policy). Set SOURCES_USER_AGENT to a User-Agent "
                "with contact information and restart; Wikipedia tools are paused for %d s.",
                urlsplit(url).hostname,
                BLOCK_SECONDS,
            )
            raise ToolError(_FORBIDDEN) from e

    def _action_api(self, lang: str, params: dict[str, Any], *, label: str) -> dict[str, Any]:
        """MediaWiki Action API of one language edition."""
        try:
            data = self._get(
                f"https://{lang}.wikipedia.org/w/api.php",
                {**params, "format": "json", "formatversion": 2, "utf8": 1},
                label=label,
            )
        except ToolError as e:
            if "połączenia" in str(e):  # an unknown language subdomain fails to resolve
                raise ToolError(f"{e} Sprawdź kod języka lang='{lang}' (np. 'pl', 'en', 'de').") from e
            raise
        if not isinstance(data, dict):
            raise ToolError(f"{label}: nieoczekiwana odpowiedź API.")
        if data.get("error"):
            error = data["error"] if isinstance(data["error"], dict) else {}
            raise ToolError(f"{label}: {error.get('info') or error.get('code') or 'błąd API'}. Popraw zapytanie.")
        return data

    # -- wikipedia_find_articles ----------------------------------------------------

    def _find_articles(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError("Podaj query: krótką frazę lub nazwę tematu, np. 'len' albo 'tkanina lniana'.")
        query = " ".join(query.split())
        if len(query) > MAX_QUERY_CHARS:
            raise ToolError(
                f"query jest za długie ({len(query)} znaków, maks. {MAX_QUERY_CHARS}). "
                "Skróć je do kluczowego rzeczownika lub nazwy."
            )
        lang = _parse_lang(payload)
        limit = _parse_int(payload, "limit", DEFAULT_SEARCH_LIMIT, 1, MAX_SEARCH_LIMIT, "Domyślnie 5.")

        data = self._action_api(
            lang,
            {
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srnamespace": 0,
                "srlimit": limit,
                "srprop": "snippet|redirecttitle",
            },
            label="Wikipedia (wyszukiwanie)",
        )
        found = data.get("query") or {}
        info = found.get("searchinfo") or {}
        results: list[dict[str, Any]] = []
        for hit in (found.get("search") or [])[:limit]:
            title = hit.get("title") if isinstance(hit, dict) else None
            if not isinstance(title, str) or not title:
                continue
            item = {"title": title, "url": _article_url(lang, title), "snippet": _clean_snippet(hit.get("snippet"))}
            if isinstance(hit.get("redirecttitle"), str):
                item["matched_redirect"] = hit["redirecttitle"]
            results.append(item)

        out: dict[str, Any] = {
            "query": query,
            "lang": lang,
            "total_hits": info.get("totalhits", len(results)),
            "results": results,
        }
        notes = list(_FIND_NOTES)
        if not results:
            if isinstance(info.get("suggestion"), str):
                out["did_you_mean"] = info["suggestion"]
            notes = [
                "Brak wyników: spróbuj krótszej frazy (sam rzeczownik, np. 'len' zamiast 'odzież "
                "lniana'), formy podstawowej albo innej wersji językowej (lang='en'). Podpowiedź "
                "did_you_mean bywa chybiona."
            ]
        return source_result(self, url=_search_page_url(lang, query), data=out, notes=notes)

    # -- wikipedia_pageviews ----------------------------------------------------------

    def _resolve_titles(self, lang: str, titles: list[str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Map requested titles to current article titles (normalization, redirects).

        Pageviews are counted per exact title, so a redirect or a lowercase title
        would show almost no views; resolving first avoids that silent error.
        """
        resolved: dict[str, dict[str, Any]] = {}
        to_query = []
        for title in titles:
            if _BAD_TITLE_CHARS & set(title):
                resolved[title] = {
                    "error": "Tytuł zawiera niedozwolone znaki (< > [ ] { } |). Podaj sam tytuł "
                    "artykułu, np. z wikipedia_find_articles."
                }
            else:
                to_query.append(title)
        if not to_query:
            return resolved, []

        try:
            data = self._action_api(
                lang,
                {
                    "action": "query",
                    "titles": "|".join(to_query),
                    "redirects": 1,
                    "prop": "pageprops",
                    "ppprop": "disambiguation",
                },
                label="Wikipedia (tytuły)",
            )
        except ToolError as e:
            if str(e) == _FORBIDDEN or "Sprawdź kod języka" in str(e):
                raise
            # Not fatal: query pageviews with the titles as given
            for title in to_query:
                resolved[title] = {"title": title[:1].upper() + title[1:]}
            return resolved, [f"Nie udało się zweryfikować tytułów i przekierowań ({e}); użyto tytułów w podanej postaci."]

        found = data.get("query") or {}

        def pairs(key: str) -> list[dict[str, Any]]:
            return [i for i in found.get(key) or [] if isinstance(i, dict) and "from" in i and "to" in i]

        renamed = {i["from"]: i["to"] for key in ("normalized", "converted") for i in pairs(key)}
        redirects = {r["from"]: r for r in pairs("redirects")}
        pages = {p["title"]: p for p in found.get("pages") or [] if isinstance(p, dict) and "title" in p}
        interwiki = {i.get("title") for i in found.get("interwiki") or [] if isinstance(i, dict)}

        for title in to_query:
            name = renamed.get(title, title)
            info: dict[str, Any] = {}
            hops = 0
            while name in redirects and hops < 3:
                info.setdefault("redirected_from", name)
                if redirects[name].get("tofragment"):
                    info["fragment"] = redirects[name]["tofragment"]
                name = redirects[name]["to"]
                hops += 1
            page = pages.get(name, {})
            info["title"] = name
            if title in interwiki or name in interwiki:
                info["error"] = "Tytuł wskazuje na inny projekt lub język. Podaj sam tytuł i ustaw lang."
            elif page.get("invalid"):
                info["error"] = "Nieprawidłowy tytuł. Znajdź dokładny tytuł przez wikipedia_find_articles."
            elif page.get("missing"):
                info["error"] = (
                    f"Brak artykułu '{name}' w {lang}.wikipedia. Znajdź dokładny tytuł przez "
                    "wikipedia_find_articles."
                )
            elif page and page.get("ns", 0) != 0:
                info["error"] = "To nie jest artykuł (np. kategoria lub strona specjalna). Podaj tytuł artykułu."
            elif "disambiguation" in (page.get("pageprops") or {}):
                info["disambiguation"] = True
            resolved[title] = info
        return resolved, []

    def _pageviews(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        lang = _parse_lang(payload)
        titles = _parse_titles(payload.get("articles"), lang)
        granularity = payload.get("granularity") or "monthly"
        granularity = granularity.strip().lower() if isinstance(granularity, str) else granularity
        if granularity not in ("monthly", "daily"):
            raise ToolError(
                f"granularity={payload.get('granularity')!r} jest nieobsługiwane. Użyj 'monthly' "
                "(trendy) albo 'daily' (skoki, maks. 92 dni)."
            )
        today = _utc_today()
        start, end, notes = _window(payload, granularity, today, len(titles))
        resolved, resolve_notes = self._resolve_titles(lang, titles)
        notes += resolve_notes

        # Days from `unsure` on may be unpublished, so missing data there is not a zero
        unsure = today - timedelta(days=RECENT_DAYS)
        fetch_start, api_end = start, end
        recheck_last_month = granularity == "monthly" and _month_end(end) >= unsure
        if granularity == "monthly":
            # Ask past the last month: data for the following days proves it is complete
            api_end = _month_end(end) + timedelta(days=1)
            if recheck_last_month:
                api_end = max(api_end, today - timedelta(days=1))
                if payload.get("start") is None:
                    # A spare month keeps months_back points if the last month has to go
                    fetch_start = max(_month_start(_month_index(start) - 1), DATA_START)

        records: list[dict[str, Any]] = []
        fetched: set[str] = set()
        hard_errors: list[str] = []
        for requested in titles:
            info = resolved[requested]
            record: dict[str, Any] = {"requested": requested, "info": info}
            records.append(record)
            if info.get("error"):
                record["error"] = info["error"]
                continue
            if info["title"] in fetched:
                record["same_as"] = info["title"]
                continue
            fetched.add(info["title"])
            url = _pageviews_url(lang, info["title"], granularity, fetch_start, api_end)
            try:
                data = self._get(url, label="Wikipedia (odsłony)")
            except ToolError as e:
                if str(e) == _FORBIDDEN:
                    raise  # every other article would be rejected the same way
                if "HTTP 404" in str(e):
                    record["error"] = _NO_DATA
                else:
                    record["error"] = str(e)
                    hard_errors.append(str(e))
                continue
            items: dict[str, int] = {}
            for item in (data.get("items") if isinstance(data, dict) else None) or []:
                if not isinstance(item, dict):
                    continue
                timestamp, views = item.get("timestamp"), item.get("views")
                if isinstance(timestamp, str) and len(timestamp) >= 8 and isinstance(views, (int, float)):
                    key = _timestamp_label(timestamp, granularity)
                    items[key] = items.get(key, 0) + int(views)
            record["items"] = items

        with_data = [r for r in records if "items" in r]
        if not with_data and hard_errors:
            raise ToolError(hard_errors[0])

        if recheck_last_month and with_data:
            probe = _label(_month_start(_month_index(end) + 1), granularity)
            if not any(probe in r["items"] for r in with_data):
                notes.append(
                    f"Pominięto {_label(end, granularity)}: dane za ostatnie dni tego miesiąca mogą nie "
                    f"być jeszcze opublikowane (opóźnienie do {RECENT_DAYS} dni)."
                )
                end = _month_start(_month_index(end) - 1)
                start = fetch_start
                if end < start:
                    raise ToolError(
                        "Dane za wybrany miesiąc nie są jeszcze kompletne. Wybierz wcześniejszy "
                        "end albo spróbuj za kilka dni."
                    )
        if granularity == "daily" and with_data:
            newest = max((max(r["items"]) for r in with_data if r["items"]), default=None)
            if newest and newest < _label(end, granularity):
                # Older missing days had no traffic at all (zero); only recent ones may be unpublished
                cut = max(date.fromisoformat(newest), unsure - timedelta(days=1))
                if cut < end:
                    notes.append(f"Dane dostępne do {cut.isoformat()}; nowsze dni mogą nie być jeszcze opublikowane.")
                    end = cut

        labels = _labels(granularity, start, end)
        articles = [self._article_summary(r, lang, granularity, labels) for r in records]
        shown = [a["title"] for a in articles if "series" in a] or titles
        ui_end = _month_end(end) if granularity == "monthly" else end
        return source_result(
            self,
            url=_pageviews_ui_url(lang, shown, start, ui_end),
            data={
                "lang": lang,
                "granularity": granularity,
                "range": {"start": labels[0], "end": labels[-1]},
                "articles": articles,
            },
            notes=notes + _PAGEVIEWS_NOTES,
        )

    def _article_summary(
        self, record: dict[str, Any], lang: str, granularity: str, labels: list[str]
    ) -> dict[str, Any]:
        requested, info = record["requested"], record["info"]
        if record.get("same_as"):
            return {"requested": requested, "same_as": record["same_as"]}
        if info.get("error"):
            return {"requested": requested, "error": info["error"]}
        title = info["title"]
        out: dict[str, Any] = {}
        if title != requested:
            out["requested"] = requested
        out["title"] = title
        if "error" in record:
            out["error"] = record["error"]
            return out

        items = record["items"]
        present = [label for label in labels if label in items]
        if not present:
            out["error"] = _NO_DATA
            return out
        # Missing days/months inside the range had no traffic at all: they are zeros
        series = [{"period": label, "value": items.get(label, 0)} for label in labels if label >= present[0]]

        notes = []
        if info.get("redirected_from"):
            out["redirected_from"] = info["redirected_from"]
        if info.get("fragment"):
            notes.append(f"Przekierowanie prowadzi do sekcji '{info['fragment']}'; odsłony dotyczą całego artykułu.")
        if info.get("disambiguation"):
            notes.append(
                "To strona ujednoznaczniająca: jej odsłony nie mierzą zainteresowania jednym "
                "tematem. Wybierz konkretny artykuł przez wikipedia_find_articles."
            )
        if present[0] > labels[0]:
            notes.append(
                f"Brak danych przed {present[0]} (artykuł powstał lub zmienił tytuł później); "
                "nie porównuj z wcześniejszym okresem."
            )

        values = [p["value"] for p in series]
        peak = max(series, key=lambda p: p["value"])
        median = statistics.median(values)
        comparison = _monthly_comparison(series) if granularity == "monthly" else _daily_comparison(series)
        if not comparison:
            notes.append(
                "Za krótki szereg do porównania rok do roku (potrzeba 13+ miesięcy)."
                if granularity == "monthly"
                else "Za krótki szereg do porównania 7-dniowego (potrzeba 14+ dni)."
            )
        out["url"] = _article_url(lang, title)
        out["total"] = sum(values)
        out["mean"] = round(sum(values) / len(values), 2)
        out["peak"] = {"period": peak["period"], "value": peak["value"]}
        out["peak_to_median"] = round(peak["value"] / median, 2) if median else None
        if comparison:
            out["comparison"] = comparison
        if notes:
            out["notes"] = notes
        out["series"] = series
        return out
