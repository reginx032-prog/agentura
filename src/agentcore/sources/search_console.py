"""Google Search Console (Search Analytics API): the user's organic Google search. Inherited by every agent.

Two read-only tools, both on POST {API_ROOT}/sites/{siteUrl}/searchAnalytics/query:
  * search_console_series - clicks, impressions, CTR or average position over time
    (day, week, month), built from daily rows, as a series for calculate_trend;
  * search_console_top - the top queries, pages, countries or devices by clicks,
    compared with the previous period or with the same days a year earlier.

API facts this module relies on (Search Analytics reference, the searchconsole v1
discovery document and Search Console Help, checked Dec 2026):
  * host searchconsole.googleapis.com (rootUrl of the discovery document; the
    reference still shows the legacy www.googleapis.com host with the same path);
    siteUrl is a path parameter, sent percent-encoded as one segment
    ("sc-domain%3Aexample.pl", "https%3A%2F%2Fwww.example.pl%2F"); the scope
    webmasters.readonly is enough;
  * body: startDate/endDate (YYYY-MM-DD, inclusive, Pacific time), dimensions,
    type ("web" by default; image, video, news, discover, googleNews; the old
    searchType is deprecated), dimensionFilterGroups [{groupType: "and",
    filters: [{dimension, operator, expression}]}] where "contains" is not
    case-sensitive and an expression has at most 4096 characters, rowLimit
    1-25000 (default 1000), dataState "final" (default) or "all" (fresh data);
  * rows {keys, clicks, impressions, ctr (0-1), position}, sorted by clicks
    descending, or by date ascending when grouped by date; days without data are
    omitted (no "rows" at all when nothing matches); responseAggregationType
    tells byProperty from byPage (grouping or filtering by page aggregates by
    page); with dataState "all" and date grouping, metadata.firstIncompleteDate
    is the first day whose values may still change;
  * anonymized queries (not issued by more than a few dozen users in 2-3 months)
    have no rows, and any query filter leaves them out of the totals as well;
  * Discover and Google News are feeds: their reports have clicks, impressions
    and CTR, but no queries and no average position;
  * data covers the last 16 months; collected data is published in 2-3 days
    ("final"), the newest days only as preliminary ("fresh") data;
  * quotas: 1,200 queries per minute per site and per user plus a load quota
    (grouping or filtering by page and query over long ranges costs the most);
    once exceeded, wait about 15 minutes.
"""

from __future__ import annotations

import calendar
import math
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, ClassVar
from urllib.parse import quote, urlsplit

from ..tools import Tool, ToolContext, ToolError
from .accounts import AccountSource, CredentialField, OAuthBinding, oauth_binding
from .api import ErrorExplainer, clip, provider_message
from .base import source_result
from .credentials import AccessToken
from .periods import (
    GRANULARITIES,
    DateRange,
    all_periods,
    date_range,
    is_partial,
    parse_date,
    period_end,
    period_label,
    period_start,
)

WEBMASTERS_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
NAME = "Google Search Console"
API_ROOT = "https://searchconsole.googleapis.com/webmasters/v3"
REPORT_URL = "https://search.google.com/search-console/performance/search-analytics"

METRICS = ("clicks", "impressions", "ctr", "position")
ADDITIVE_METRICS = ("clicks", "impressions")
UNITS = {
    "clicks": "liczba kliknięć",
    "impressions": "liczba wyświetleń",
    "ctr": "% (kliknięcia / wyświetlenia)",
    "position": "średnia pozycja (1 = najwyżej)",
}
DIMENSIONS = ("query", "page", "country", "device")
SEARCH_TYPES = ("web", "image", "video", "news", "discover", "googleNews")
FEEDS = frozenset({"discover", "googleNews"})  # not searches: no queries and no average position
COMPARISONS = ("previous_period", "previous_year", "none")
GRANULARITY_ALIASES = {"daily": "day", "weekly": "week", "monthly": "month"}
FILTER_ARGS = {"query_contains": "query", "page_contains": "page"}  # tool argument -> filtered dimension

HISTORY_MONTHS = 16
EARLIEST_MARGIN_DAYS = 2  # the 16-month edge follows Pacific time: start safely inside it
FINAL_DATA_LAG = 3  # final data usually reaches today-3: the default end without fresh data
FINAL_UNSURE_DAYS = 4  # final data of the newest 4 days may still be unpublished
FRESH_UNSURE_DAYS = 1  # fresh data reaches yesterday
DEFAULT_DAYS, DEFAULT_WEEKS, DEFAULT_MONTHS = 90, 26, 12  # series span without start_date
MAX_DAILY_DAYS = 400  # calculate_trend takes up to 400 points
DAILY_ROW_LIMIT = 1000  # one row per day: 16 months fit
TOP_DEFAULT_DAYS = 28
TOP_DEFAULT_LIMIT = 20
TOP_MAX_LIMIT = 50
MATCH_ROW_LIMIT = 5000  # rows per period fetched to match keys between compared periods
DROPPED_MAX = 10
MAX_FILTER_CHARS = 200
MAX_SITE_CHARS = 200

SERIES_ARGS = (
    "metric",
    "granularity",
    "start_date",
    "end_date",
    "search_type",
    "query_contains",
    "page_contains",
    "include_fresh",
)
TOP_ARGS = (
    "dimension",
    "start_date",
    "end_date",
    "limit",
    "compare",
    "search_type",
    "query_contains",
    "page_contains",
)

# -- Polish texts -------------------------------------------------------------------

SERIES_DESCRIPTION = (
    "Zwraca kliknięcia, wyświetlenia, CTR albo średnią pozycję witryny w wynikach Google w czasie jako szereg "
    "z Google Search Console. "
    "Wejście: metric (clicks, impressions, ctr albo position; wymagane), granularity (day, week albo month; "
    "domyślnie week), start_date i end_date (RRRR-MM-DD; domyślnie 90 dni do ostatniego dnia z danymi "
    "ostatecznymi albo 26 pełnych tygodni lub 12 pełnych miesięcy; dane sięgają 16 miesięcy wstecz, przy day "
    f"maks. {MAX_DAILY_DAYS} dni), search_type (domyślnie web), query_contains (tylko zapytania z tym tekstem, "
    "np. z marką), page_contains (tylko adresy stron z tym tekstem), include_fresh (true: także wstępne dane "
    "z ostatnich 2-3 dni). "
    "Wyjście: series [{period, value}] dla calculate_trend (tydzień = data poniedziałku, miesiąc = RRRR-MM; "
    "partial: true to okres objęty tylko częściowo albo z danymi wstępnymi: nie czytaj go jako spadku i pomiń "
    "go w calculate_trend), total dla clicks i impressions, summary ze wszystkimi metrykami za cały zakres "
    "oraz notes. "
    "ctr jest w %, a position to średnia pozycja: 1 = najwyżej, mniejsza wartość = lepiej. "
    "Ograniczenia: dane ostateczne z opóźnieniem 2-3 dni; query_contains pomija anonimizowane rzadkie "
    "zapytania; discover i googleNews nie mają zapytań ani średniej pozycji."
)
TOP_DESCRIPTION = (
    "Zwraca najważniejsze zapytania, strony, kraje lub urządzenia z Google Search Console wg kliknięć, ze "
    "zmianą do poprzedniego okresu albo roku. "
    "Wejście: dimension (query, page, country albo device; wymagane), start_date i end_date (RRRR-MM-DD; "
    f"domyślnie {TOP_DEFAULT_DAYS} dni do ostatniego dnia z danymi ostatecznymi), limit (1-{TOP_MAX_LIMIT}, "
    f"domyślnie {TOP_DEFAULT_LIMIT}), compare (previous_period domyślnie, previous_year albo none), "
    "search_type, query_contains i page_contains (jak w search_console_series). "
    "Wyjście: rows [{rank, key, clicks, impressions, ctr, position, clicks_share_pct, previous, change}] "
    "(change: różnice clicks i impressions, także w %, ctr_pp w punktach procentowych, position: ujemna = "
    "poprawa), overall (cała usługa z filtrami w tym okresie), rows_clicks_share_pct, comparison (zakres "
    "porównawczy, jego overall i zmiana), dropped_out (pozycje z poprzedniego top N, które z niego wypadły, "
    "czyli największe spadki) oraz notes. "
    "Ograniczenia: rzadkie zapytania są anonimizowane, więc wiersze query nie sumują się do overall; "
    "porównanie musi mieścić się w 16 miesiącach danych; kraje to kody ISO 3166 alfa-3 (np. POL)."
)

_SITE_HELP = (
    "Podaj usługę dokładnie jak na liście usług w Search Console: sc-domain:twojadomena.pl (usługa domeny) "
    "albo https://www.twojadomena.pl/ (usługa z prefiksem URL)."
)
_PT_NOTE = "Dni liczone wg czasu pacyficznego (PT), jak w Search Console."
_CTR_NOTE = "ctr w % = kliknięcia / wyświetlenia × 100, liczone dla każdego okresu z sum dziennych."
_POSITION_NOTE = (
    "position to średnia pozycja ważona wyświetleniami (1 = najwyżej): spadek wartości oznacza poprawę "
    "widoczności, więc rosnący trend position w calculate_trend to pogorszenie."
)
_PARTIAL_NOTE = (
    "Punkty z partial=true obejmują tylko część okresu (zakres zaczyna się lub kończy w jego trakcie) albo "
    "dane wstępne: nie traktuj ich niższych wartości jako spadku i pomiń je w calculate_trend (przekaż tylko "
    "pozostałe punkty)."
)
_TREND_NOTE = "series można przekazać wprost do calculate_trend."
_WHOLE_PERIODS = {"week": ("tygodnie", "tydzień"), "month": ("miesiące", "miesiąc")}  # plural, singular
_QUERY_FILTER_NOTE = (
    "query_contains pomija zapytania anonimizowane (rzadkie frazy), więc wartości są niższe niż cały ruch "
    "z tymi słowami."
)
_BY_PAGE_NOTE = (
    "Przy filtrze lub podziale po stronie dane liczone są per adres URL: wyświetlenia i średnia pozycja różnią "
    "się od wartości całej usługi (kliknięcia się zgadzają)."
)
_QUERY_ROWS_NOTE = (
    "Rzadkie zapytania Google anonimizuje: nie mają wierszy, więc suma wierszy query jest mniejsza niż overall "
    "(overall je obejmuje, chyba że użyto query_contains)."
)
_COUNTRY_NOTE = "Kraje to kody ISO 3166-1 alfa-3, np. POL = Polska, DEU = Niemcy, GBR = Wielka Brytania."
_TOP_UNITS_NOTE = "ctr w %, position to średnia pozycja (1 = najwyżej)."
_COMPARE_NOTE = (
    "previous = null (a w dropped_out now = null): w tamtym okresie brak wiersza (brak wyświetleń, nowa "
    f"pozycja, anonimizacja albo poza {MATCH_ROW_LIMIT} pobranymi wierszami); change.position < 0 oznacza "
    "poprawę pozycji."
)


# -- the property (site_url) ----------------------------------------------------------

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_HOST_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{1,59}})")
_PATH = re.compile(r"(?:/(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+)*/?")


def normalize_site_url(raw: Any) -> str:
    """The Search Console property as the API names it; ToolError (Polish) for anything else.

    sc-domain:<host> (domain property) or http(s)://<host>[:port]/[path/] (URL-prefix
    property, trailing slash added). Hosts are lowercased and IDNA-encoded; user info,
    query, fragment and empty or dot path segments are refused. The value travels as
    one percent-encoded path segment, so it cannot point the request anywhere else.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if text.lower().startswith("sc-domain:"):
        host = _ascii_host(text[len("sc-domain:") :])
        site = f"sc-domain:{host}" if host else None
    else:
        site = _url_prefix(text)
    if site is None:
        shown = f" {clip(text, 80)!r}" if text else ""
        raise ToolError(f"{NAME}: nieprawidłowa usługa{shown}. {_SITE_HELP} Popraw ją w zakładce Źródła.")
    return site


def _url_prefix(text: str) -> str | None:
    if not text or len(text) > MAX_SITE_CHARS or any(c.isspace() or c in "?#@\\" for c in text):
        return None
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:  # not a number or out of range
        return None
    host = _ascii_host(parts.hostname or "")
    path = parts.path or "/"
    if parts.scheme not in ("http", "https") or host is None or not _PATH.fullmatch(path):
        return None
    if any(segment in (".", "..") for segment in path.split("/")):
        return None
    netloc = host if port is None else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}{path if path.endswith('/') else path + '/'}"


def _ascii_host(raw: str) -> str | None:
    host = raw.strip().lower().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")  # "łódź.pl" -> "xn--d-uga0v4h.pl"
    except UnicodeError:
        return None
    return host if len(host) <= 253 and _HOST.fullmatch(host) else None


def _report_url(site: str) -> str:
    """The property's Performance report in Search Console (to cite; no secrets in it)."""
    return f"{REPORT_URL}?resource_id={quote(site, safe='')}"


# -- provider errors -------------------------------------------------------------------

_QUOTA_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "RATE_LIMIT_EXCEEDED"})
_SCOPE_REASONS = frozenset({"ACCESS_TOKEN_SCOPE_INSUFFICIENT"})
_DISABLED_REASONS = frozenset({"SERVICE_DISABLED", "accessNotConfigured"})


def _explainer(site: str) -> ErrorExplainer:
    """Search Console errors in plain Polish: quota, scope, disabled API, property access, bad request.

    401 and 5xx keep ApiClient's generic messages (reconnect the account / try later).
    Google's own text is never clipped here: ApiClient hides the token in the whole
    message first and clips it afterwards, so no clip can leave part of a token behind.
    """
    shown = clip(site, 60)

    def explain(status: int, body: Any) -> str | None:
        detail = provider_message(body) or ""
        # Google echoes the property, whose name may hold any word ("sc-domain:quota.pl"): match without it
        text = detail.replace(site, " ").lower()
        reasons = _error_reasons(body)
        if status == 429 or (status == 403 and (reasons & _QUOTA_REASONS or "quota" in text)):
            return (
                f"{NAME}: przekroczony limit zapytań Search Console API (HTTP {status}). Odczekaj ok. 15 minut "
                "i zawęź zapytanie: najwięcej limitu zużywają frazy i strony z długim zakresem dat."
            )
        if status == 403 and (reasons & _SCOPE_REASONS or "authentication scopes" in text):
            return (
                f"{NAME}: połączenie z Google nie obejmuje Search Console (brak zakresu webmasters.readonly, "
                "HTTP 403). Poproś użytkownika o ponowne połączenie konta Google w zakładce Źródła."
            )
        if status == 403 and (reasons & _DISABLED_REASONS or "has not been used" in text or "is disabled" in text):
            return (
                f"{NAME}: Search Console API jest wyłączone w projekcie Google Cloud platformy (HTTP 403). "
                "Musi je włączyć administrator platformy; do tego czasu pomiń narzędzia search_console_*."
            )
        if status == 403:
            return (
                f"{NAME}: konto Google nie ma dostępu do usługi {shown} (HTTP 403) albo usługa ma w Search "
                "Console inną nazwę. Poproś użytkownika o sprawdzenie nazwy na liście usług (sc-domain:domena.pl "
                "albo https://www.domena.pl/) i uprawnień konta."
            )
        if status == 400:
            said = f" Komunikat Google: {detail}" if detail else ""  # last: ApiClient's final clip trims it
            return f"{NAME}: Google odrzucił zapytanie (HTTP 400). Sprawdź nazwę usługi {shown} i zakres dat.{said}"
        return None

    return explain


def _error_reasons(body: Any) -> set[str]:
    """Reasons of a Google error: errors[].reason (legacy) and details[].reason (ErrorInfo)."""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        items = error.get(key)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                reasons.add(item["reason"])
    return reasons


# -- tool input ------------------------------------------------------------------------


def _check_args(payload: Any, allowed: tuple[str, ...]) -> None:
    if not isinstance(payload, dict):
        raise ToolError(f"Wejście musi być obiektem z polami: {', '.join(allowed)}.")
    unknown = sorted(str(key)[:40] for key in payload if key not in allowed)
    if unknown:
        raise ToolError(f"Nieznane pole: {', '.join(unknown)}. Dozwolone: {', '.join(allowed)}.")


def _choice(
    payload: Mapping[str, Any],
    key: str,
    options: tuple[str, ...],
    default: str | None = None,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """One of the enumerated values (case-insensitive); the default when missing, if there is one."""
    raw = payload.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is None:
            raise ToolError(f"Brak pola {key}: wybierz jedną z wartości {', '.join(options)}.")
        return default
    known = {option.lower(): option for option in options}
    known.update(aliases or {})
    value = known.get(raw.strip().lower()) if isinstance(raw, str) else None
    if value is None:
        raise ToolError(f"{key}: nieznana wartość {clip(str(raw), 40)!r}. Wybierz jedną z: {', '.join(options)}.")
    return value


def _int(payload: Mapping[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = payload.get(key)
    if value is None:
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and value.strip().isdecimal():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ToolError(f"{key}: podaj liczbę całkowitą od {low} do {high} (domyślnie {default}).")
    return value


def _bool(payload: Mapping[str, Any], key: str) -> bool:
    value = payload.get(key)
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ToolError(f"{key}: podaj true albo false.")


def _filters(payload: Mapping[str, Any]) -> dict[str, str]:
    """Free-text filters by dimension. They only ever go into the JSON body as an expression."""
    filters: dict[str, str] = {}
    for arg, dimension in FILTER_ARGS.items():
        raw = payload.get(arg)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        if not isinstance(raw, str):
            raise ToolError(f"{arg}: podaj tekst, np. nazwę marki albo fragment adresu strony.")
        text = " ".join(raw.split())
        if len(text) > MAX_FILTER_CHARS:
            raise ToolError(f"{arg}: maks. {MAX_FILTER_CHARS} znaków (podano {len(text)}). Skróć tekst.")
        if any(unicodedata.category(c) == "Cc" for c in text):
            raise ToolError(f"{arg}: tekst zawiera znaki sterujące. Podaj zwykły tekst.")
        filters[dimension] = text
    return filters


def _filters_out(filters: Mapping[str, str]) -> dict[str, str]:
    """The filters as the tool's arguments, for the output."""
    return {arg: filters[dimension] for arg, dimension in FILTER_ARGS.items() if dimension in filters}


def _check_search_type(
    search_type: str, *, metric: str | None = None, dimension: str | None = None, query_filter: bool = False
) -> None:
    """Discover and Google News are feeds: no queries and no average position."""
    if search_type not in FEEDS:
        return
    if metric == "position":
        raise ToolError(
            f"search_type={search_type} nie ma średniej pozycji (to nie są wyniki wyszukiwania). "
            "Wybierz metric clicks, impressions albo ctr."
        )
    if dimension == "query":
        raise ToolError(
            f"search_type={search_type} nie ma zapytań (fraz). Wybierz dimension page, country albo device."
        )
    if query_filter:
        raise ToolError(
            f"search_type={search_type} nie ma zapytań (fraz), więc query_contains nie działa. Pomiń je albo "
            "użyj search_type web."
        )


# -- dates -----------------------------------------------------------------------------


def _months_back(d: date, months: int) -> date:
    """The same day `months` earlier, clamped to the length of that month."""
    year, month = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(year, month + 1, min(d.day, calendar.monthrange(year, month + 1)[1]))


def _earliest(today: date) -> date:
    """The first day Search Console still has: 16 months back, with a small margin."""
    return _months_back(today, HISTORY_MONTHS) + timedelta(days=EARLIEST_MARGIN_DAYS)


def _series_start(end: date, granularity: str) -> date:
    """Default series start: 90 days, or 26 weeks / 12 months counted in whole periods up to the end's one."""
    if granularity == "day":
        return end - timedelta(days=DEFAULT_DAYS - 1)
    if granularity == "week":
        return period_start(end, "week") - timedelta(weeks=DEFAULT_WEEKS - 1)
    return _months_back(period_start(end, "month"), DEFAULT_MONTHS - 1)


def _last_whole_end(day: date, granularity: str) -> date:
    """The last day of the newest whole week (Monday-Sunday) or month ending on or before `day`."""
    start = period_start(day, granularity)
    return day if period_end(start, granularity) == day else start - timedelta(days=1)


def _range(
    payload: Mapping[str, Any],
    today: date,
    *,
    fresh: bool,
    default_start: Callable[[date], date],
    max_days: int | None = None,
    whole: str | None = None,
) -> DateRange:
    """start_date/end_date checked and clipped to what Search Console has.

    Without end_date the range ends on the usual last day of final data (today-3),
    or yesterday with fresh data; without start_date it spans the tool's default.
    Without both dates a series of weeks or months (`whole`) of final data ends with
    the last whole period, like the other connectors: a cut last period would read as
    a drop in calculate_trend.
    """
    latest = today - timedelta(days=1)
    earliest = _earliest(today)
    given = dict(payload)
    aligned: str | None = None
    if not given.get("end_date"):
        end = today - timedelta(days=1 if fresh else FINAL_DATA_LAG)
        if whole in _WHOLE_PERIODS and not fresh and not given.get("start_date"):
            whole_end = _last_whole_end(end, whole)
            if whole_end < end:
                plural, singular = _WHOLE_PERIODS[whole]
                aligned = (
                    f"Domyślnie pokazano pełne {plural} do {whole_end.isoformat()}; bieżący, niepełny {singular} "
                    "pominięto (podaj end_date albo include_fresh=true, aby go zobaczyć)."
                )
                end = whole_end
        given["end_date"] = end.isoformat()
    end = min(parse_date(given["end_date"], "end_date"), latest)
    if end < earliest:
        raise ToolError(
            f"end_date {end.isoformat()} jest starsza niż dane Search Console (ostatnie {HISTORY_MONTHS} miesięcy, "
            f"od {earliest.isoformat()}). Podaj nowszy zakres."
        )
    default_days = (end - default_start(end)).days + 1
    rng = date_range(given, latest=latest, default_days=default_days, earliest=earliest, max_days=max_days)
    return DateRange(rng.start, rng.end, [*rng.notes, aligned]) if aligned else rng


def _baseline(current: DateRange, compare: str) -> DateRange | None:
    if compare == "previous_period":
        return current.previous()
    if compare == "previous_year":
        return current.year_before()
    return None


def _check_baseline(baseline: DateRange | None, compare: str, earliest: date) -> None:
    if baseline is None or baseline.start >= earliest:
        return
    other = " compare=previous_period albo" if compare == "previous_year" else ""
    raise ToolError(
        f"Porównanie {compare} wymaga danych od {baseline.start.isoformat()}, a Search Console ma tylko ostatnie "
        f"{HISTORY_MONTHS} miesięcy (od {earliest.isoformat()}). Skróć lub przesuń zakres albo użyj{other} "
        "compare=none."
    )


def _settled(
    rng: DateRange, days: Mapping[date, _Stats], today: date, fresh: bool, *, filtered: bool = False
) -> tuple[DateRange, str | None]:
    """The range without a recent tail whose data is not published yet.

    A day without rows means no impressions (zero), except at the end of the range
    when it is too recent to be published: that tail is cut instead of read as a drop.
    With filters a missing row may also be a real zero, and the note says so.
    """
    newest = max((d for d in days if rng.start <= d <= rng.end), default=None)
    if newest is None or newest >= rng.end:
        return rng, None
    published = today - timedelta(days=(FRESH_UNSURE_DAYS if fresh else FINAL_UNSURE_DAYS) + 1)
    end = max(newest, min(published, rng.end))
    if end >= rng.end:
        return rng, None
    kind = "wstępnych" if fresh else "ostatecznych"
    hint = "" if fresh else " Nowsze dane wstępne: include_fresh=true w search_console_series."
    if filtered:
        note = (
            f"Zakres skrócono do {end.isoformat()}: za kolejne dni brak wierszy dla filtrów, a tak świeże dni mogą "
            f"nie mieć jeszcze opublikowanych danych {kind}, więc nie policzono ich jako zer.{hint}"
        )
    else:
        note = (
            f"Zakres skrócono do {end.isoformat()}: danych {kind} za kolejne dni jeszcze nie ma (Search Console "
            f"publikuje je z opóźnieniem).{hint}"
        )
    return DateRange(rng.start, end), note


# -- rows ------------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


@dataclass
class _Stats:
    """Additive sums of Search Analytics rows; CTR and average position derive from them."""

    clicks: float = 0.0
    impressions: float = 0.0
    position_sum: float = 0.0  # position x impressions: averages are weighted by impressions

    @classmethod
    def of_row(cls, row: Mapping[str, Any]) -> _Stats | None:
        clicks, impressions, position = row.get("clicks"), row.get("impressions"), row.get("position")
        if not (_is_number(clicks) and _is_number(impressions)):
            return None
        weighted = float(position) * float(impressions) if _is_number(position) else 0.0
        return cls(float(clicks), float(impressions), weighted)

    def add(self, other: _Stats) -> None:
        self.clicks += other.clicks
        self.impressions += other.impressions
        self.position_sum += other.position_sum

    @property
    def ctr(self) -> float | None:
        """Percent, unrounded; None without impressions."""
        return self.clicks / self.impressions * 100 if self.impressions else None

    @property
    def position(self) -> float | None:
        """Unrounded; None without impressions."""
        return self.position_sum / self.impressions if self.impressions else None

    def value(self, metric: str) -> int | float | None:
        if metric == "clicks":
            return round(self.clicks)
        if metric == "impressions":
            return round(self.impressions)
        return _round(self.ctr if metric == "ctr" else self.position)

    def as_dict(self, with_position: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "clicks": round(self.clicks),
            "impressions": round(self.impressions),
            "ctr": _round(self.ctr),
        }
        if with_position:
            out["position"] = _round(self.position)
        return out


def _rows(data: Mapping[str, Any]) -> Iterator[tuple[str, _Stats]]:
    """(first key, stats) of every well-formed response row."""
    rows = data.get("rows")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        keys = row.get("keys")
        stats = _Stats.of_row(row)
        if isinstance(keys, list) and keys and isinstance(keys[0], str) and stats is not None:
            yield keys[0], stats


def _by_day(data: Mapping[str, Any]) -> dict[date, _Stats]:
    days: dict[date, _Stats] = {}
    for key, stats in _rows(data):
        try:
            day = date.fromisoformat(key)
        except ValueError:
            continue
        days.setdefault(day, _Stats()).add(stats)
    return days


def _by_key(data: Mapping[str, Any], dimension: str) -> dict[str, _Stats]:
    out: dict[str, _Stats] = {}
    for key, stats in _rows(data):
        out.setdefault(key.upper() if dimension == "country" else key, _Stats()).add(stats)
    return out


def _total(days: Mapping[date, _Stats], within: DateRange) -> _Stats:
    total = _Stats()
    for day, stats in days.items():
        if within.start <= day <= within.end:
            total.add(stats)
    return total


def _ranked(rows: Mapping[str, _Stats]) -> list[tuple[str, _Stats]]:
    """By clicks, then impressions (the API breaks ties arbitrarily)."""
    return sorted(rows.items(), key=lambda item: (-item[1].clicks, -item[1].impressions, item[0]))


def _has_rows(days: Mapping[date, _Stats], within: DateRange) -> bool:
    return any(within.start <= day <= within.end for day in days)


def _first_incomplete(data: Mapping[str, Any]) -> date | None:
    """metadata.firstIncompleteDate: the JSON name in the discovery document. The reference
    prose spells it first_incomplete_date, so that is read too: a miss would leave
    preliminary days unmarked."""
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("firstIncompleteDate") or metadata.get("first_incomplete_date")
    try:
        return date.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _by_page(data: Mapping[str, Any]) -> bool:
    return str(data.get("responseAggregationType", "")).replace("_", "").lower() == "bypage"


def _pct(value: float, base: float) -> float | None:
    return round((value - base) / base * 100, 2) if base else None


def _share(part: float, whole: float) -> float | None:
    return round(part / whole * 100, 2) if whole else None


def _diff(value: float | None, base: float | None) -> float | None:
    return None if value is None or base is None else round(value - base, 2)


def _change(now: _Stats, before: _Stats, with_position: bool) -> dict[str, Any]:
    change: dict[str, Any] = {
        "clicks": round(now.clicks - before.clicks),
        "clicks_pct": _pct(now.clicks, before.clicks),
        "impressions": round(now.impressions - before.impressions),
        "impressions_pct": _pct(now.impressions, before.impressions),
        "ctr_pp": _diff(now.ctr, before.ctr),
    }
    if with_position:
        change["position"] = _diff(now.position, before.position)
    return change


# -- results ---------------------------------------------------------------------------


def _points(
    days: Mapping[date, _Stats], metric: str, granularity: str, within: DateRange, incomplete: date | None
) -> tuple[list[dict[str, Any]], int]:
    """Series points of every period touching the range (days without rows are zeros), and how many were
    skipped because CTR or position is undefined without impressions."""
    groups = {start: _Stats() for start in all_periods(within, granularity)}
    for day, stats in days.items():
        if within.start <= day <= within.end:
            groups[period_start(day, granularity)].add(stats)
    points: list[dict[str, Any]] = []
    skipped = 0
    for start, stats in groups.items():
        value = stats.value(metric)
        if value is None:
            skipped += 1
            continue
        point: dict[str, Any] = {"period": period_label(start, granularity), "value": value}
        last_day = min(period_end(start, granularity), within.end)
        if is_partial(start, granularity, within) or (incomplete is not None and last_day >= incomplete):
            point["partial"] = True
        points.append(point)
    return points, skipped


def _series_notes(
    metric: str, points: list[dict[str, Any]], skipped: int, incomplete: date | None, within: DateRange
) -> list[str]:
    notes: list[str] = []
    if metric == "ctr":
        notes.append(_CTR_NOTE)
    elif metric == "position":
        notes.append(_POSITION_NOTE)
    if skipped:
        notes.append(f"Pominięto okresy bez wyświetleń ({skipped}): {metric} jest w nich nieokreślone.")
    if incomplete is not None and incomplete <= within.end:
        notes.append(f"Dane od {incomplete.isoformat()} są wstępne (include_fresh) i mogą się jeszcze zmienić.")
    notes.append(_PARTIAL_NOTE if any(point.get("partial") for point in points) else _TREND_NOTE)
    return notes


def _top_notes(dimension: str, filters: Mapping[str, str], compared: bool) -> list[str]:
    notes: list[str] = []
    if dimension == "query":
        notes.append(_QUERY_ROWS_NOTE)
    elif "query" in filters:
        notes.append(_QUERY_FILTER_NOTE)
    if dimension == "page" or "page" in filters:
        notes.append(_BY_PAGE_NOTE)
    if dimension == "country":
        notes.append(_COUNTRY_NOTE)
    if compared:
        notes.append(_COMPARE_NOTE)
    notes.append(_TOP_UNITS_NOTE)
    return notes


def _no_data_note(site: str, rng: DateRange, search_type: str, filters: Mapping[str, str]) -> str:
    span = f"{rng.start.isoformat()} – {rng.end.isoformat()}"
    if filters:
        return (
            f"Brak danych dla filtrów w zakresie {span}: strona lub fraza nie miała wyświetleń w Google albo "
            "(dla fraz) zapytania są anonimizowane. To nie jest błąd połączenia."
        )
    if search_type != "web":
        return f"Usługa {site} nie ma danych typu {search_type} w zakresie {span} (brak wyświetleń w tych wynikach)."
    return (
        f"Usługa {site} nie ma żadnych danych w zakresie {span}. Zwykle to inna wersja usługi niż faktyczny adres "
        "strony (http/https, z www albo bez); usługa domeny sc-domain: obejmuje wszystkie. Poproś użytkownika "
        "o sprawdzenie usługi w zakładce Źródła."
    )


def _gone_note(rng: DateRange, filters: Mapping[str, str]) -> str:
    """The current range is empty, the compared one is not: a drop to zero, not a wrong property."""
    span = f"{rng.start.isoformat()} – {rng.end.isoformat()}"
    what = " dla filtrów" if filters else ""
    return (
        f"W zakresie {span} brak danych{what}, choć w okresie porównawczym były: comparison i dropped_out "
        "pokazują spadek do zera."
    )


def _dropped(
    now: Mapping[str, _Stats], before: Mapping[str, _Stats], top_keys: set[str], limit: int, with_position: bool
) -> list[dict[str, Any]]:
    """Keys of the previous top N missing from the current top N, the biggest click losses first."""
    dropped: list[tuple[float, dict[str, Any]]] = []
    for key, previous in _ranked(before)[:limit]:
        if key in top_keys:
            continue
        current = now.get(key)
        item: dict[str, Any] = {
            "key": key,
            "previous": previous.as_dict(with_position),
            "now": current.as_dict(with_position) if current else None,
        }
        if current is not None:
            item["change"] = _change(current, previous, with_position)
        dropped.append(((current.clicks if current else 0.0) - previous.clicks, item))
    dropped.sort(key=lambda pair: pair[0])
    return [item for _, item in dropped[:DROPPED_MAX]]


# -- the request body ------------------------------------------------------------------


def _body(
    rng: DateRange,
    dimensions: list[str],
    search_type: str,
    filters: Mapping[str, str],
    row_limit: int,
    *,
    fresh: bool = False,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "startDate": rng.start.isoformat(),
        "endDate": rng.end.isoformat(),
        "dimensions": dimensions,
        "type": search_type,
        "rowLimit": row_limit,
        "dataState": "all" if fresh else "final",
    }
    if filters:
        body["dimensionFilterGroups"] = [
            {
                "groupType": "and",
                "filters": [
                    {"dimension": dimension, "operator": "contains", "expression": text}
                    for dimension, text in filters.items()
                ],
            }
        ]
    return body


# -- input schemas -----------------------------------------------------------------------

_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
_COMMON_PROPERTIES: dict[str, Any] = {
    "start_date": {
        "type": "string",
        "pattern": _DATE_PATTERN,
        "description": "Początek zakresu (RRRR-MM-DD, włącznie). Dane sięgają 16 miesięcy wstecz.",
    },
    "end_date": {
        "type": "string",
        "pattern": _DATE_PATTERN,
        "description": (
            "Koniec zakresu (RRRR-MM-DD, włącznie). Domyślnie ostatni dzień z danymi ostatecznymi (zwykle 3 dni "
            "temu), a w szeregu tygodni lub miesięcy bez podanych dat koniec ostatniego pełnego okresu; dni bez "
            "opublikowanych danych na końcu zakresu są obcinane."
        ),
    },
    "search_type": {
        "type": "string",
        "enum": list(SEARCH_TYPES),
        "description": (
            "Rodzaj wyników: web (domyślnie, karta Wszystko), image (Grafika), video (Filmy), news (karta "
            "Wiadomości), discover (Discover), googleNews (news.google.com i aplikacja Google News). discover "
            "i googleNews nie mają zapytań ani średniej pozycji."
        ),
    },
    "query_contains": {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_FILTER_CHARS,
        "description": (
            "Tylko zapytania zawierające ten tekst (wielkość liter bez znaczenia), np. nazwa marki lub kategorii. "
            "Pomija zapytania anonimizowane."
        ),
    },
    "page_contains": {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_FILTER_CHARS,
        "description": "Tylko adresy stron zawierające ten tekst, np. '/blog/' albo '/kategoria/buty'.",
    },
}

SERIES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "metric": {
            "type": "string",
            "enum": list(METRICS),
            "description": (
                "clicks = kliknięcia, impressions = wyświetlenia, ctr = współczynnik klikalności w %, "
                "position = średnia pozycja (1 = najwyżej)."
            ),
        },
        "granularity": {
            "type": "string",
            "enum": list(GRANULARITIES),
            "description": "day (maks. 400 dni), week (domyślnie; okres = poniedziałek) albo month (RRRR-MM).",
        },
        **_COMMON_PROPERTIES,
        "include_fresh": {
            "type": "boolean",
            "description": (
                "true: dołącz najnowsze dane wstępne (do wczoraj), które mogą jeszcze wzrosnąć; punkty z nimi "
                "mają partial=true. Domyślnie false (tylko dane ostateczne)."
            ),
        },
    },
    "required": ["metric"],
    "additionalProperties": False,
}

TOP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "dimension": {
            "type": "string",
            "enum": list(DIMENSIONS),
            "description": (
                "query = zapytania (frazy), page = adresy stron, country = kraje (ISO alfa-3), device = urządzenia "
                "(DESKTOP, MOBILE, TABLET)."
            ),
        },
        **_COMMON_PROPERTIES,
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": TOP_MAX_LIMIT,
            "description": f"Ile pozycji zwrócić (1-{TOP_MAX_LIMIT}, domyślnie {TOP_DEFAULT_LIMIT}).",
        },
        "compare": {
            "type": "string",
            "enum": list(COMPARISONS),
            "description": (
                "previous_period (domyślnie): tyle samo dni tuż przed zakresem; previous_year: te same dni "
                "rok wcześniej; none: bez porównania."
            ),
        },
    },
    "required": ["dimension"],
    "additionalProperties": False,
}


# -- the source --------------------------------------------------------------------------


class SearchConsoleSource(AccountSource):
    id: ClassVar[str] = "search_console"
    name: ClassVar[str] = NAME
    description: ClassVar[str] = (
        "Własne dane wyszukiwania organicznego z Google Search Console: kliknięcia, wyświetlenia, CTR i średnia "
        "pozycja witryny w wynikach Google w czasie (dzień, tydzień, miesiąc) oraz najważniejsze zapytania (frazy), "
        "strony, kraje i urządzenia ze zmianą do poprzedniego okresu lub roku. "
        "Używaj, by sprawdzić, które frazy marki i kategorii rosną lub tracą w wyszukiwarce i czy trend rynkowy "
        "widać w ruchu organicznym. "
        "Ograniczenia: dane z ostatnich 16 miesięcy, ostateczne z opóźnieniem 2-3 dni; rzadkie zapytania Google "
        "ukrywa (anonimizacja), więc suma fraz jest mniejsza od sumy całej usługi; bez podłączonego konta poproś "
        "o eksport (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Kliknięcia, wyświetlenia, CTR i średnia pozycja w wynikach Google w czasie (dzień, tydzień, miesiąc)",
        "Najważniejsze zapytania, strony, kraje i urządzenia ze zmianą do poprzedniego okresu lub roku",
        "Zawężenie do frazy lub adresu strony oraz do rodzaju wyników (web, grafika, wideo, wiadomości, Discover, "
        "Google News)",
        "Dane do 16 miesięcy wstecz, na życzenie z najnowszymi danymi wstępnymi",
    ]
    homepage: ClassVar[str] = "https://search.google.com/search-console"
    docs_url: ClassVar[str] = "https://developers.google.com/webmaster-tools/v1/searchanalytics/query"
    oauth: ClassVar[OAuthBinding | None] = oauth_binding(
        "google", [WEBMASTERS_SCOPE], oauth_refresh_token="refresh_token"
    )
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="site_url",
            label="Usługa w Search Console",
            secret=False,
            help=(
                "Dokładnie tak, jak na liście usług w Search Console: usługa domeny w formacie "
                "sc-domain:twojadomena.pl (obejmuje http, https i subdomeny) albo usługa z prefiksem URL, "
                "np. https://www.twojadomena.pl/ (z ukośnikiem na końcu)."
            ),
        ),
        CredentialField(
            key="oauth_refresh_token",
            label="Logowanie kontem Google (token OAuth)",
            secret=True,
            help=(
                "Zapisywany automatycznie po zalogowaniu kontem Google, które ma dostęp do tej usługi "
                "w Search Console (zakres webmasters.readonly, tylko odczyt)."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = []
    implemented: ClassVar[bool] = True

    def connector_tools(self) -> list[Tool]:
        return [
            Tool(
                name="search_console_series",
                description=SERIES_DESCRIPTION,
                input_schema=SERIES_SCHEMA,
                handler=self._series,
                tags=["source", "search_console"],
            ),
            Tool(
                name="search_console_top",
                description=TOP_DESCRIPTION,
                input_schema=TOP_SCHEMA,
                handler=self._top,
                tags=["source", "search_console"],
            ),
        ]

    # -- API calls ------------------------------------------------------------------

    def _connect(self, ctx: ToolContext) -> tuple[str, AccessToken]:
        """The run's user's property (validated) and a fresh access token."""
        values = self.credential_values(ctx)
        site = normalize_site_url(values.get("site_url"))
        return site, self.access(ctx)

    def _query(self, site: str, token: AccessToken, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{API_ROOT}/sites/{quote(site, safe='')}/searchAnalytics/query"
        data = self.api.request("POST", url, label=self.name, token=token, json=body, explain=_explainer(site))
        if not isinstance(data, dict):
            raise ToolError(f"{self.name}: nieoczekiwana odpowiedź API (brak obiektu JSON).")
        return data

    # -- search_console_series ------------------------------------------------------

    def _series(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        _check_args(payload, SERIES_ARGS)
        metric = _choice(payload, "metric", METRICS)
        granularity = _choice(payload, "granularity", GRANULARITIES, default="week", aliases=GRANULARITY_ALIASES)
        search_type = _choice(payload, "search_type", SEARCH_TYPES, default="web")
        filters = _filters(payload)
        fresh = _bool(payload, "include_fresh")
        _check_search_type(search_type, metric=metric, query_filter="query" in filters)
        today = ctx.today or date.today()
        requested = _range(
            payload,
            today,
            fresh=fresh,
            default_start=lambda end: _series_start(end, granularity),
            max_days=MAX_DAILY_DAYS if granularity == "day" else None,
            whole=granularity,
        )

        site, token = self._connect(ctx)
        body = _body(requested, ["date"], search_type, filters, DAILY_ROW_LIMIT, fresh=fresh)
        data = self._query(site, token, body)
        days = _by_day(data)
        within, cut = _settled(requested, days, today, fresh, filtered=bool(filters))
        has_data = _has_rows(days, within)
        incomplete = _first_incomplete(data) if fresh else None
        points, skipped = _points(days, metric, granularity, within, incomplete) if has_data else ([], 0)
        total = _total(days, within)

        out: dict[str, Any] = {
            "property": site,
            "metric": metric,
            "unit": UNITS[metric],
            "granularity": granularity,
            "start_date": within.start.isoformat(),
            "end_date": within.end.isoformat(),
            "search_type": search_type,
            "data_state": "all" if fresh else "final",
        }
        if filters:
            out["filters"] = _filters_out(filters)
        out["series"] = points
        if metric in ADDITIVE_METRICS:
            out["total"] = total.value(metric)
        out["summary"] = total.as_dict(with_position=search_type not in FEEDS)

        notes = [*requested.notes, *([cut] if cut else [])]
        if has_data:
            notes.extend(_series_notes(metric, points, skipped, incomplete, within))
        else:
            notes.append(_no_data_note(site, within, search_type, filters))
        if "query" in filters:
            notes.append(_QUERY_FILTER_NOTE)
        if "page" in filters or _by_page(data):
            notes.append(_BY_PAGE_NOTE)
        notes.append(_PT_NOTE)
        return source_result(self, url=_report_url(site), data=out, notes=notes)

    # -- search_console_top ---------------------------------------------------------

    def _top(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        _check_args(payload, TOP_ARGS)
        dimension = _choice(payload, "dimension", DIMENSIONS)
        limit = _int(payload, "limit", TOP_DEFAULT_LIMIT, 1, TOP_MAX_LIMIT)
        compare = _choice(payload, "compare", COMPARISONS, default="previous_period")
        search_type = _choice(payload, "search_type", SEARCH_TYPES, default="web")
        filters = _filters(payload)
        _check_search_type(search_type, dimension=dimension, query_filter="query" in filters)
        today = ctx.today or date.today()
        requested = _range(
            payload, today, fresh=False, default_start=lambda end: end - timedelta(days=TOP_DEFAULT_DAYS - 1)
        )
        reach = _baseline(requested, compare)
        _check_baseline(reach, compare, _earliest(today))

        site, token = self._connect(ctx)
        # One daily request spans both periods: overall totals and the newest day with data
        span = DateRange(reach.start if reach else requested.start, requested.end)
        days = _by_day(self._query(site, token, _body(span, ["date"], search_type, filters, DAILY_ROW_LIMIT)))
        current, cut = _settled(requested, days, today, fresh=False, filtered=bool(filters))
        baseline = _baseline(current, compare)  # inside the span: settling only moves the end earlier
        with_position = search_type not in FEEDS
        overall = _total(days, current)
        # A range without daily rows has no keyed rows either: skip its request
        has_now = _has_rows(days, current)
        has_before = baseline is not None and _has_rows(days, baseline)

        out: dict[str, Any] = {
            "property": site,
            "dimension": dimension,
            "start_date": current.start.isoformat(),
            "end_date": current.end.isoformat(),
            "search_type": search_type,
            "sorted_by": "clicks",
        }
        if filters:
            out["filters"] = _filters_out(filters)
        out["overall"] = overall.as_dict(with_position)
        notes = [*requested.notes, *([cut] if cut else [])]
        if not has_now and not has_before:
            out["rows"] = []
            notes += [_no_data_note(site, current, search_type, filters), _PT_NOTE]
            return source_result(self, url=_report_url(site), data=out, notes=notes)
        if not has_now:  # all gone since the compared period: keep the comparison, it is the finding
            notes.append(_gone_note(current, filters))

        row_limit = MATCH_ROW_LIMIT if baseline else limit  # comparing needs keys beyond the top N
        now = self._keyed(site, token, current, dimension, search_type, filters, row_limit) if has_now else {}
        top = _ranked(now)[:limit]
        rows = [
            {
                "rank": rank,
                "key": key,
                **stats.as_dict(with_position),
                "clicks_share_pct": _share(stats.clicks, overall.clicks),
            }
            for rank, (key, stats) in enumerate(top, 1)
        ]
        out["rows_clicks_share_pct"] = _share(sum(stats.clicks for _, stats in top), overall.clicks)
        out["rows"] = rows
        if baseline is not None:
            before: dict[str, _Stats] = {}
            if has_before:
                before = self._keyed(site, token, baseline, dimension, search_type, filters, MATCH_ROW_LIMIT)
            for row, (key, stats) in zip(rows, top):
                previous = before.get(key)
                row["previous"] = previous.as_dict(with_position) if previous else None
                row["change"] = _change(stats, previous, with_position) if previous else None
            previous_overall = _total(days, baseline)
            out["comparison"] = {
                "type": compare,
                "start_date": baseline.start.isoformat(),
                "end_date": baseline.end.isoformat(),
                "overall": previous_overall.as_dict(with_position),
                "overall_change": _change(overall, previous_overall, with_position),
            }
            out["dropped_out"] = _dropped(now, before, {key for key, _ in top}, limit, with_position)

        notes += [*_top_notes(dimension, filters, compared=baseline is not None), _PT_NOTE]
        return source_result(self, url=_report_url(site), data=out, notes=notes)

    def _keyed(
        self,
        site: str,
        token: AccessToken,
        rng: DateRange,
        dimension: str,
        search_type: str,
        filters: Mapping[str, str],
        row_limit: int,
    ) -> dict[str, _Stats]:
        """Rows of one dimension in a range, by key (the API returns them by clicks, top row_limit)."""
        data = self._query(site, token, _body(rng, [dimension], search_type, filters, row_limit))
        return _by_key(data, dimension)
