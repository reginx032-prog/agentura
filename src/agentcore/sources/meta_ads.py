"""Meta Ads (Marketing API insights): the user's Facebook and Instagram ads. Inherited by every agent.

Three read-only tools over GET https://graph.facebook.com/<version>/act_<id>/insights:
  * meta_ads_performance_series - one metric of the account or of one campaign per day, week or month,
  * meta_ads_breakdown - campaigns, ad sets, ads or audience segments ranked by spend, with a comparison,
  * meta_ads_creative_fatigue - weekly frequency and CTR of the top ads, flagging creative fatigue.

How the Insights API behaves (Marketing API reference, best-practices, "Manage your ad object's status"
and out-of-cycle-changes pages, checked 2026-12):
  * time_range {"since", "until"} is inclusive; an integer time_increment (1-90) cuts it into chunks of
    that many days counted from `since` (so weeks need a Monday `since`), "monthly" into calendar months;
    periods and rows without delivery are left out of the response;
  * rows at level=campaign/adset/ad list live objects only: archived and deleted ones are left out of
    the list, yet still counted in their parent's own row (account, campaign). Breakdown totals and
    shares therefore come from that parent row, not from the sum of the listed rows;
  * numbers come as strings; ctr, cpc and cpm follow Meta's formulas (clicks (all) / impressions * 100,
    spend / clicks, spend / impressions * 1000) and are computed here from summed counts, so they stay
    right when rows are combined; reach and frequency count unique people: never summed;
  * actions/action_values list overlapping action types (omni_purchase includes pixel purchases), so
    purchases come from one type: the first of PURCHASE_TYPES present in the response;
  * since 2025-06-10 results follow each ad set's attribution setting, as in Ads Manager
    (use_unified_attribution_setting is ignored); statistics settle after 28 days;
  * history: 37 months (error 3018 beyond); with breakdowns, reach and frequency are left out for
    start dates older than 13 months;
  * paging.next is a ready URL that carries the access token: never followed, the `after` cursor is
    sent again to the fixed endpoint instead;
  * errors: {"error": {"message", "type", "code", "error_subcode", "fbtrace_id"}}, mostly with HTTP 400.
"""

from __future__ import annotations

import calendar
import json
import math
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, ClassVar

from ..tools import Tool, ToolContext, ToolError
from .accounts import AccountSource, CredentialField, OAuthBinding, oauth_binding
from .api import ErrorExplainer, provider_message
from .base import source_result
from .credentials import AccessToken
from .periods import (
    DateRange,
    all_periods,
    check_granularity,
    date_range,
    group_by_period,
    is_partial,
    parse_date,
    period_end,
    period_label,
    period_start,
)

ADS_READ = "ads_read"
# Graph/Marketing API version of the data calls and of the Facebook Login dialog (env
# META_GRAPH_VERSION). Marketing API versions live about a year: v23.0 stopped serving ads
# data on 2026-06-09, v27.0 was released on 2026-11-04.
DEFAULT_GRAPH_VERSION = "v27.0"
GRAPH_VERSION_ENV = "META_GRAPH_VERSION"
GRAPH_HOST = "https://graph.facebook.com"
ADS_MANAGER_REPORTS = "https://adsmanager.facebook.com/adsmanager/reporting/view"
LABEL = "Meta Ads"

RETENTION_MONTHS = 37  # Insights history (error 3018 beyond it)
BREAKDOWN_REACH_MONTHS = 13  # older starts: reach and frequency left out of breakdowns
SETTLE_DAYS = 28  # statistics no longer change after this many days
PAGE_SIZE = 500
MAX_PAGES = 10  # pages per query; each page is one API call against the account's rate limit
MAX_DAILY_DAYS = 366
DEFAULT_PERIODS = {"day": 30, "week": 12, "month": 13}  # 13 months: the last one has a year-ago pair
TIME_INCREMENT = {"day": "1", "week": "7", "month": "monthly"}

METRICS = (
    "spend", "impressions", "reach", "frequency", "clicks", "ctr", "cpc", "cpm",
    "purchases", "purchase_value", "roas",
)  # fmt: skip
ADDITIVE = frozenset({"spend", "impressions", "clicks", "purchases", "purchase_value"})
RATIOS = frozenset({"ctr", "cpc", "cpm", "roas"})
UNIQUE = frozenset({"reach", "frequency"})
MONEY = frozenset({"spend", "cpc", "cpm", "purchase_value"})
CONVERSIONS = frozenset({"purchases", "purchase_value", "roas"})
COUNTS = frozenset({"impressions", "clicks", "reach"})
# Insights fields each metric needs (account_currency is always asked for)
METRIC_FIELDS: dict[str, tuple[str, ...]] = {
    "spend": ("spend",),
    "impressions": ("impressions",),
    "reach": ("reach",),
    "frequency": ("reach", "frequency", "impressions"),
    "clicks": ("clicks",),
    "ctr": ("impressions", "clicks"),
    "cpc": ("spend", "clicks"),
    "cpm": ("spend", "impressions"),
    "purchases": ("actions",),
    # actions too: purchases without any value mean an untracked value, not zero revenue
    "purchase_value": ("actions", "action_values"),
    "roas": ("spend", "actions", "action_values"),
}
ROW_FIELDS = ("spend", "impressions", "reach", "frequency", "clicks", "actions", "action_values")
COMPARED = ("spend", "impressions", "clicks", "ctr", "cpc", "cpm", "purchases", "purchase_value", "roas")
# The parent's own row (account or campaign): what `total` and the comparison need, no unique counts
TOTAL_FIELDS = ("spend", "impressions", "clicks", "actions", "action_values")
UNLISTED_TOLERANCE = 0.005  # spend missing from the listed rows below this share is rounding, not hidden objects
OBJECTS_GENITIVE = {"campaign": "kampanii", "adset": "zestawów reklam", "ad": "reklam"}
# One action type, in this order: summing them would count a purchase two or three times
PURCHASE_TYPES = ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase")

# Breakdown dimensions: an ad object level (fields naming its rows) or an audience breakdown
ENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "campaign": ("campaign_id", "campaign_name"),
    "adset": ("adset_id", "adset_name", "campaign_name"),
    "ad": ("ad_id", "ad_name", "adset_name", "campaign_name"),
}
AUDIENCE_DIMENSIONS = ("publisher_platform", "age", "gender", "country", "device_platform")
DIMENSIONS = (*ENTITY_FIELDS, *AUDIENCE_DIMENSIONS)
COMPARISONS = ("none", "previous_period", "previous_year")
DEFAULT_TOP = 10
MAX_TOP = 50
DEFAULT_BREAKDOWN_DAYS = 30

# Creative fatigue: frequency rises (to >= 3 or by >= 50%) while CTR falls by >= 20%
DEFAULT_FATIGUE_WEEKS = 6
MAX_FATIGUE_DAYS = 182
DEFAULT_FATIGUE_ADS = 10
MAX_FATIGUE_ADS = 20
WEEK_COLUMNS = ("period", "impressions", "frequency", "ctr")
NAME_CHARS = 80  # campaign, ad set and ad names: enough to recognise them, short enough for 50 rows
FATIGUE_FREQUENCY = 3.0
FATIGUE_FREQUENCY_RISE = 0.5
FATIGUE_CTR_DROP = 0.2
MIN_WEEK_IMPRESSIONS = 1000

RATE_LIMIT_CODES = frozenset({4, 17, 32, 613, *range(80000, 80015)})
TOO_MUCH_DATA_SUBCODE = 1487534
MISSING_OBJECT_SUBCODE = 33
SORT_BY_SPEND = json.dumps(["spend_descending"])
TAGS = ["source", "meta_ads"]

_VERSION = re.compile(r"v[0-9]{1,3}\.[0-9]{1,2}")
_ACCOUNT_ID = re.compile(r"[0-9]{1,20}")
_OBJECT_ID = re.compile(r"[0-9]{1,25}")
_TYPED_TOKEN = re.compile(r"[\x21-\x7e]{8,4096}")  # printable ASCII: a pasted token never has spaces
_CURSOR = re.compile(r"[A-Za-z0-9_\-=+/.%]{1,2048}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_SMALL_INT = re.compile(r"[0-9]{1,4}")

_DATE_SCHEMA: dict[str, Any] = {"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"}
_START_DATE = {**_DATE_SCHEMA, "description": "Początek zakresu, RRRR-MM-DD (włącznie)."}
_END_DATE = {**_DATE_SCHEMA, "description": "Koniec zakresu, RRRR-MM-DD (włącznie); najpóźniej wczoraj."}
_CAMPAIGN_ID = {
    "type": "string",
    "pattern": "^[0-9]{1,25}$",
    "description": "Opcjonalnie: identyfikator jednej kampanii (same cyfry), np. z meta_ads_breakdown.",
}

SERIES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "metric": {
            "type": "string",
            "enum": list(METRICS),
            "description": (
                "spend (wydatki), impressions, reach (unikalny zasięg), frequency, clicks (wszystkie "
                "kliknięcia), ctr (%), cpc, cpm, purchases (zakupy), purchase_value (wartość zakupów), roas."
            ),
        },
        "granularity": {
            "type": "string",
            "enum": ["day", "week", "month"],
            "description": "Okres punktu szeregu; domyślnie week (tydzień od poniedziałku).",
        },
        "start_date": _START_DATE,
        "end_date": _END_DATE,
        "campaign_id": _CAMPAIGN_ID,
    },
    "required": ["metric"],
    "additionalProperties": False,
}

BREAKDOWN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "dimension": {
            "type": "string",
            "enum": list(DIMENSIONS),
            "description": (
                "campaign, adset, ad (obiekty reklamowe) albo segment odbiorców: publisher_platform "
                "(Facebook, Instagram...), age, gender, country, device_platform."
            ),
        },
        "start_date": _START_DATE,
        "end_date": _END_DATE,
        "top_n": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_TOP,
            "description": f"Ile wierszy o największych wydatkach zwrócić (1-{MAX_TOP}), domyślnie {DEFAULT_TOP}.",
        },
        "compare": {
            "type": "string",
            "enum": list(COMPARISONS),
            "description": "Porównanie z poprzednim okresem tej samej długości albo z tym samym okresem rok wcześniej.",
        },
        "campaign_id": _CAMPAIGN_ID,
    },
    "required": ["dimension"],
    "additionalProperties": False,
}

FATIGUE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "start_date": _START_DATE,
        "end_date": _END_DATE,
        "top_n": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_FATIGUE_ADS,
            "description": (
                f"Ile reklam o największych wydatkach sprawdzić (1-{MAX_FATIGUE_ADS}), "
                f"domyślnie {DEFAULT_FATIGUE_ADS}."
            ),
        },
        "campaign_id": _CAMPAIGN_ID,
    },
    "additionalProperties": False,
}

SERIES_DESCRIPTION = (
    "Zwraca jedną metrykę konta reklamowego Meta (albo jednej kampanii) w czasie jako szereg [{period, value}]. "
    "Wejście: metric (spend, impressions, reach, frequency, clicks, ctr, cpc, cpm, purchases, purchase_value, "
    "roas), granularity (day, week albo month; domyślnie week), opcjonalnie campaign_id oraz start_date/end_date "
    "(RRRR-MM-DD; domyślnie ostatnie pełne okresy: 30 dni, 12 tygodni albo 13 miesięcy). Wyjście: series z "
    "etykietami okresów (dzień RRRR-MM-DD, tydzień = jego poniedziałek, miesiąc RRRR-MM), partial: true przy "
    "niepełnym okresie, total dla metryk sumowalnych, overall dla wskaźników i currency dla kwot. Zasięgu i "
    f"częstotliwości nie sumuje się między okresami. Limity: dane do {RETENTION_MONTHS} miesięcy wstecz, dla day "
    f"maks. {MAX_DAILY_DAYS} dni. Szereg bez punktów partial przekaż do calculate_trend."
)
BREAKDOWN_DESCRIPTION = (
    "Zwraca ranking kampanii, zestawów reklam, reklam albo segmentów odbiorców Meta wg wydatków za okres. "
    "Wejście: dimension (campaign, adset, ad albo publisher_platform, age, gender, country, device_platform), "
    f"start_date/end_date (RRRR-MM-DD; domyślnie ostatnie {DEFAULT_BREAKDOWN_DAYS} dni), top_n (1-{MAX_TOP}, "
    f"domyślnie {DEFAULT_TOP}), compare (none, previous_period albo previous_year), opcjonalnie campaign_id. "
    "Wyjście: rows z wydatkami, wyświetleniami, zasięgiem, częstotliwością, kliknięciami, CTR, CPC, CPM, "
    "zakupami, wartością zakupów, ROAS i udziałem w wydatkach, total całego konta (albo kampanii z "
    "campaign_id), a przy compare wartości z okresu porównawczego i zmiany (abs, pct). Ranking kampanii, "
    "zestawów i reklam pomija zarchiwizowane i usunięte (Meta ich nie zwraca), total je obejmuje. Używaj, by "
    "wskazać, co napędza wyniki i gdzie przesunąć budżet; id kampanii można potem podać jako campaign_id."
)
FATIGUE_DESCRIPTION = (
    "Sprawdza zmęczenie kreacji: tygodniową częstotliwość i CTR reklam z największymi wydatkami. "
    f"Wejście: start_date/end_date (RRRR-MM-DD; domyślnie ostatnie {DEFAULT_FATIGUE_WEEKS} pełnych tygodni, "
    "maks. 26 tygodni; początek przesuwany na poniedziałek), top_n (1-"
    f"{MAX_FATIGUE_ADS} reklam, domyślnie {DEFAULT_FATIGUE_ADS}), opcjonalnie campaign_id. Wyjście dla każdej "
    "reklamy: weeks jako wiersze [period, impressions, frequency, ctr] (kolumny w week_columns, niepełne "
    "tygodnie w partial_weeks), porównanie pierwszego i ostatniego pełnego "
    f"tygodnia z co najmniej {MIN_WEEK_IMPRESSIONS} wyświetleń oraz fatigue: true, gdy częstotliwość rośnie "
    "(do 3 lub więcej albo o 50%), a CTR spada o co najmniej 20%. Oznaczone reklamy to kandydaci do "
    "odświeżenia kreacji lub poszerzenia grupy odbiorców; potwierdź to spadkiem zakupów "
    "(meta_ads_performance_series)."
)

NOTE_UNIQUE = "Zasięg i częstotliwość liczą unikalne osoby: nie sumuj ich między okresami ani wierszami."
NOTE_NO_DELIVERY = "Brak wyświetleń w tym okresie: konto nie emitowało reklam."
NOTE_NO_CAMPAIGN_DELIVERY = (
    "Brak wyświetleń w tym okresie: kampania nie emitowała reklam, nie należy do tego konta albo jest "
    "zarchiwizowana lub usunięta (takich kampanii Meta nie zwraca w zapytaniach z poziomu konta)."
)
NOTE_CLICKS = (
    "Kliknięcia, CTR i CPC obejmują wszystkie kliknięcia (clicks), jak kolumny „(wszystkie)” w Menedżerze "
    "reklam; CTR jest w procentach."
)
NOTE_PARTIAL = (
    "Punkty z partial: true obejmują tylko część okresu: pomiń je w calculate_trend albo porównuj ostrożnie."
)
NOTE_SETTLING = (
    f"Statystyki z ostatnich {SETTLE_DAYS} dni mogą się jeszcze zmienić, a zakupy z ostatnich dni zwykle "
    "rosną (okno atrybucji)."
)
NOTE_NO_PURCHASES = (
    "Brak zdarzeń zakupu (omni_purchase, purchase ani offsite_conversion.fb_pixel_purchase): konto może nie "
    "mieć Pixela ani Conversions API albo w tym okresie nie było zakupów."
)
NOTE_NO_PURCHASE_VALUE = (
    "Meta podaje zakupy, ale bez ich wartości: Pixel lub Conversions API prawdopodobnie nie przekazuje parametru "
    "value, więc zerowe purchase_value i ROAS nie oznaczają braku przychodu."
)
NOTE_BREAKDOWN_REACH = (
    f"Dla zakresów zaczynających się ponad {BREAKDOWN_REACH_MONTHS} miesięcy temu Meta nie podaje w podziałach "
    "zasięgu ani częstotliwości (puste pola)."
)
NOTE_AUDIENCE = "Segmenty według danych Meta; wartość unknown oznacza brak danych o tej osobie."
NOTE_FATIGUE = (
    "Częstotliwość tygodniowa = wyświetlenia / zasięg w danym tygodniu (liczona od nowa co tydzień). To "
    "heurystyka: potwierdź zmęczenie spadkiem zakupów lub wzrostem CPM, zanim zalecisz wymianę kreacji."
)
_BAD_ACCOUNT = (
    f"{LABEL}: identyfikator konta reklamowego ma nieprawidłowy format (oczekiwano cyfr, np. "
    "123456789012345 lub act_123456789012345). Poproś użytkownika o poprawienie go w zakładce Źródła."
)
_BAD_TYPED_TOKEN = (
    f"{LABEL}: zapisany token użytkownika systemowego ma nieprawidłowy format (spacje lub znaki spoza ASCII). "
    "Poproś użytkownika o wklejenie go ponownie w zakładce Źródła."
)


# -- small parsers ----------------------------------------------------------------


def _num(value: Any) -> float | None:
    """A finite number from an insights value (Meta sends numbers as strings)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _row_date(row: dict[str, Any]) -> date | None:
    value = row.get("date_start")
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _currency(rows: Iterable[dict[str, Any]]) -> str | None:
    for row in rows:
        value = row.get("account_currency")
        if isinstance(value, str) and _CURRENCY.fullmatch(value):
            return value
    return None


# -- tool input ---------------------------------------------------------------------


def _choice(payload: dict[str, Any], key: str, allowed: Iterable[str], default: str | None = None) -> str:
    options = tuple(allowed)
    value = payload.get(key)
    if (value is None or value == "") and default is not None:
        return default
    if value not in options:
        raise ToolError(f"{key}: wybierz jedną z wartości: {', '.join(options)}.")
    return value


def _integer(payload: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = payload.get(key)
    if value is None:
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and _SMALL_INT.fullmatch(value.strip()):
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ToolError(f"{key}: podaj liczbę całkowitą od {low} do {high}.")
    return value


def _object_id(payload: dict[str, Any], key: str) -> str | None:
    """An optional numeric Meta object ID (campaign) from the tool input; never free text."""
    value = payload.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and _OBJECT_ID.fullmatch(value.strip()):
        return value.strip()
    raise ToolError(f"{key}: podaj sam numeryczny identyfikator (cyfry), np. z wyników meta_ads_breakdown.")


# -- dates --------------------------------------------------------------------------


def _today(ctx: ToolContext) -> date:
    return ctx.today or date.today()


def _months_before(d: date, months: int) -> date:
    index = d.year * 12 + d.month - 1 - months
    year, month = index // 12, index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _earliest(today: date) -> date:
    """The first day Meta still serves (one day of margin for the account's time zone)."""
    return _months_before(today, RETENTION_MONTHS) + timedelta(days=1)


def _last_full_end(d: date, granularity: str) -> date:
    """The last day of the newest period that is over on day d."""
    start = period_start(d, granularity)
    return d if period_end(start, granularity) == d else start - timedelta(days=1)


def _default_start(end: date, granularity: str, periods: int) -> date:
    start = period_start(end, granularity)
    if granularity == "day":
        return end - timedelta(days=periods - 1)
    if granularity == "week":
        return start - timedelta(weeks=periods - 1)
    return _months_before(start, periods - 1)


def _requested_range(
    payload: dict[str, Any], today: date, *, granularity: str, periods: int, max_days: int | None = None
) -> tuple[DateRange, list[str]]:
    """start_date/end_date of the tool input; without both: the last `periods` full periods."""
    yesterday = today - timedelta(days=1)
    earliest = _earliest(today)
    given_start, given_end = payload.get("start_date"), payload.get("end_date")
    notes: list[str] = []
    if given_end:
        end = min(parse_date(given_end, "end_date"), yesterday)
    elif given_start:
        end = yesterday
    else:
        end = _last_full_end(yesterday, granularity)
        if end < yesterday:
            notes.append(
                f"Domyślnie pokazano pełne okresy do {end.isoformat()}; bieżący, niepełny okres pominięto "
                "(podaj end_date, aby go zobaczyć)."
            )
    if end < earliest:
        raise ToolError(
            f"{LABEL}: Meta udostępnia statystyki z ostatnich {RETENTION_MONTHS} miesięcy (od "
            f"{earliest.isoformat()}). Podaj późniejszy end_date."
        )
    values = {
        "start_date": given_start or _default_start(end, granularity, periods).isoformat(),
        "end_date": given_end or end.isoformat(),
    }
    requested = date_range(values, latest=yesterday, default_days=1, earliest=earliest, max_days=max_days)
    return requested, [*requested.notes, *notes]


def _week_aligned(requested: DateRange, earliest: date) -> tuple[DateRange, list[str]]:
    """The range starting on a Monday, so time_increment=7 chunks are calendar weeks."""
    since = period_start(requested.start, "week")
    if since == requested.start:
        return requested, []
    if since < earliest:
        since += timedelta(weeks=1)
        note = (
            f"Początek zakresu przesunięto na poniedziałek {since.isoformat()}: wcześniejsze dni nie tworzą "
            f"pełnego tygodnia w danych, które Meta przechowuje ({RETENTION_MONTHS} miesięcy)."
        )
    else:
        note = f"Początek zakresu przesunięto na poniedziałek {since.isoformat()}, aby pierwszy tydzień był pełny."
    if since > requested.end:
        # Shared by the weekly series and the fatigue check (which has no granularity to switch)
        raise ToolError(
            f"{LABEL}: zakres nie obejmuje tygodnia od poniedziałku w danych, które Meta przechowuje "
            f"({RETENTION_MONTHS} miesięcy). Podaj dłuższy lub późniejszy zakres dat."
        )
    return DateRange(since, requested.end), [note]


def _comparison_range(current: DateRange, compare: str, today: date) -> tuple[DateRange | None, list[str]]:
    if compare == "none":
        return None, []
    other = current.previous() if compare == "previous_period" else current.year_before()
    earliest = _earliest(today)
    if other.end < earliest:
        return None, [
            f"Porównania nie wykonano: okres {other.start.isoformat()}..{other.end.isoformat()} jest starszy niż "
            f"{RETENTION_MONTHS} miesięcy, które udostępnia Meta."
        ]
    if other.start < earliest:
        return DateRange(earliest, other.end), [
            f"Okres porównawczy skrócono do {earliest.isoformat()}..{other.end.isoformat()} (granica "
            f"{RETENTION_MONTHS} miesięcy), więc sumy nie są w pełni porównywalne."
        ]
    return other, []


def _time_range(span: DateRange) -> str:
    return json.dumps({"since": span.start.isoformat(), "until": span.end.isoformat()}, separators=(",", ":"))


def _filtering(field_name: str, ids: Iterable[str]) -> str:
    """A filtering parameter on validated numeric IDs only (never free text)."""
    values = [i for i in ids if _OBJECT_ID.fullmatch(i)]
    return json.dumps([{"field": field_name, "operator": "IN", "value": values}], separators=(",", ":"))


# -- numbers from rows ----------------------------------------------------------------


@dataclass(frozen=True)
class _PurchaseTypes:
    count: str | None  # action type counted in `actions`
    value: str | None  # action type summed in `action_values`


NO_PURCHASES = _PurchaseTypes(None, None)


def _first_type(rows: Iterable[dict[str, Any]], key: str) -> str | None:
    present = {item.get("action_type") for row in rows for item in _items(row.get(key))}
    return next((t for t in PURCHASE_TYPES if t in present), None)


def _purchase_types(rows: list[dict[str, Any]]) -> _PurchaseTypes:
    """One action type for the whole answer, so periods and rows stay comparable."""
    return _PurchaseTypes(_first_type(rows, "actions"), _first_type(rows, "action_values"))


def _action(items: Any, action_type: str | None) -> float:
    if action_type is None:
        return 0.0
    for item in _items(items):
        if item.get("action_type") == action_type:
            return _num(item.get("value")) or 0.0
    return 0.0


@dataclass
class _Totals:
    """Summed counts of insights rows; reach and frequency only from a single row (unique counts)."""

    spend: float = 0.0
    impressions: float = 0.0
    clicks: float = 0.0
    purchases: float = 0.0
    purchase_value: float = 0.0
    reach: float | None = None
    frequency: float | None = None


def _totals(rows: list[dict[str, Any]], types: _PurchaseTypes) -> _Totals:
    t = _Totals()
    for row in rows:
        t.spend += _num(row.get("spend")) or 0.0
        t.impressions += _num(row.get("impressions")) or 0.0
        t.clicks += _num(row.get("clicks")) or 0.0
        t.purchases += _action(row.get("actions"), types.count)
        t.purchase_value += _action(row.get("action_values"), types.value)
    if not rows:
        t.reach = 0.0  # no delivery: nobody reached, frequency undefined
    elif len(rows) == 1:
        t.reach = _num(rows[0].get("reach"))
        t.frequency = _num(rows[0].get("frequency"))
        if t.frequency is None and t.reach and _num(rows[0].get("impressions")) is not None:
            t.frequency = t.impressions / t.reach
    return t


def _ratio(numerator: float, denominator: float, scale: float = 1.0) -> float | None:
    return numerator / denominator * scale if denominator else None


def _value(metric: str, t: _Totals) -> float | None:
    if metric in ADDITIVE:
        return getattr(t, metric)
    if metric == "reach":
        return t.reach
    if metric == "frequency":
        return t.frequency
    if metric == "ctr":
        return _ratio(t.clicks, t.impressions, 100)
    if metric == "cpc":
        return _ratio(t.spend, t.clicks)
    if metric == "cpm":
        return _ratio(t.spend, t.impressions, 1000)
    if metric == "roas":
        return _ratio(t.purchase_value, t.spend)
    raise ValueError(metric)


def _rounded(metric: str, value: float | None) -> float | int | None:
    if value is None:
        return None
    if metric in COUNTS:
        return int(round(value))
    if metric == "purchases" and float(value).is_integer():
        return int(value)
    return round(value, 2)


def _metrics(t: _Totals, names: Iterable[str] = METRICS) -> dict[str, Any]:
    return {m: _rounded(m, _value(m, t)) for m in names}


def _change(metric: str, current: float | None, previous: float | None) -> dict[str, Any] | None:
    if current is None or previous is None:
        return None
    pct = round((current - previous) / previous * 100, 1) if previous else None
    return {"abs": _rounded(metric, current - previous), "pct": pct}


def _changes(current: _Totals, previous: _Totals) -> dict[str, Any]:
    return {m: _change(m, _value(m, current), _value(m, previous)) for m in COMPARED}


# -- errors ---------------------------------------------------------------------------


def _explainer(account_id: str, version: str, *, typed: bool) -> ErrorExplainer:
    """Meta's error codes as Polish messages (ApiClient scrubs the token and clips the result)."""

    def explain(status: int, body: Any) -> str | None:
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(error, dict):
            return None
        code, subcode = _int(error.get("code")), _int(error.get("error_subcode"))
        said = provider_message(body) or ""
        if "appsecret_proof" in said.lower():
            return _appsecret_message(typed)
        if code == 190:
            return _expired_message(typed)
        if code == 2635:
            return (
                f"{LABEL}: wersja Graph API {version} jest wycofana (kod 2635). Administrator platformy musi "
                f"ustawić nowszą wersję w zmiennej {GRAPH_VERSION_ENV} i zrestartować serwer."
            )
        if code == 10 or (code is not None and 200 <= code <= 299):
            return (
                f"{LABEL}: brak dostępu do konta reklamowego act_{account_id} (kod {code}): potrzebne "
                "uprawnienie ads_read i dostęp połączonego użytkownika do tego konta; sprawdź też jego "
                f"identyfikator w zakładce Źródła. Komunikat Meta: {said or 'brak'}"
            )
        if code in RATE_LIMIT_CODES:
            return (
                f"{LABEL}: Meta chwilowo ogranicza liczbę zapytań (kod {code}). Odczekaj kilka minut i spróbuj "
                "ponownie albo zawęź zapytanie (krótszy zakres dat, mniej wierszy lub reklam)."
            )
        if code == 3018:
            return (
                f"{LABEL}: Meta udostępnia statystyki tylko z ostatnich {RETENTION_MONTHS} miesięcy (kod 3018). "
                "Podaj późniejszy start_date."
            )
        if code == 100 and subcode == MISSING_OBJECT_SUBCODE:
            return (
                f"{LABEL}: konto reklamowe act_{account_id} nie istnieje albo token nie ma do niego dostępu "
                "(kod 100). Sprawdź identyfikator konta w zakładce Źródła i uprawnienie ads_read."
            )
        if code == 100 and subcode == TOO_MUCH_DATA_SUBCODE:
            return (
                f"{LABEL}: zapytanie obejmuje za dużo danych (kod 100). Skróć zakres dat, zmniejsz top_n albo "
                "wybierz szerszą granulację."
            )
        if code == 100:
            return f"{LABEL}: Meta odrzuciła parametr zapytania (kod 100). Komunikat Meta: {said or 'brak'}"
        if code == 1:
            return (
                f"{LABEL}: Meta nie przygotowała raportu (kod 1, zwykle przy zbyt dużym zapytaniu). Skróć zakres "
                "dat albo wybierz szerszą granulację i spróbuj ponownie."
            )
        if code == 2:
            return f"{LABEL}: chwilowy błąd usługi Meta (kod 2). Spróbuj ponownie za kilka minut."
        return None

    return explain


def _appsecret_message(typed: bool) -> str:
    # The quotes keep api.scrub (which hides whatever follows "appsecret_proof ") off the next word
    if typed:
        return (
            f"{LABEL}: aplikacja, z której pochodzi wpisany token, wymaga podpisu „appsecret_proof” (ustawienie "
            "„Require App Secret”), więc sam token nie wystarczy. Poproś użytkownika o połączenie konta przyciskiem "
            "„Połącz z Facebook” albo o token aplikacji bez tego wymogu."
        )
    return (
        f"{LABEL}: Meta odrzuciła podpis „appsecret_proof” połączenia z Facebook. Administrator platformy powinien "
        "sprawdzić META_APP_SECRET, a użytkownik połączyć konto ponownie."
    )


def _expired_message(typed: bool) -> str:
    if typed:
        return (
            f"{LABEL}: token użytkownika systemowego jest nieważny lub wygasł (kod 190). Poproś użytkownika "
            "o nowy token w zakładce Źródła albo o połączenie konta przyciskiem „Połącz z Facebook”."
        )
    return (
        f"{LABEL}: połączenie z Facebook wygasło lub zostało cofnięte (kod 190). Poproś użytkownika o ponowne "
        "połączenie konta przyciskiem „Połącz z Facebook” w zakładce Źródła."
    )


# -- the account of one run -------------------------------------------------------------


@dataclass(frozen=True)
class _Account:
    """Where and how this run's user's insights are read."""

    id: str  # digits of act_<id>
    insights_url: str
    token: AccessToken = field(repr=False)
    explain: ErrorExplainer = field(repr=False)

    @property
    def report_url(self) -> str:
        """A human-checkable place of the same numbers (no secrets)."""
        return f"{ADS_MANAGER_REPORTS}?act={self.id}"


def _ad_account_id(raw: Any) -> str:
    value = str(raw or "").strip()
    if value[:4].lower() == "act_":
        value = value[4:]
    if not _ACCOUNT_ID.fullmatch(value):
        raise ToolError(_BAD_ACCOUNT)  # the value is not echoed: it could be a mistyped secret
    return value


def _graph_version() -> str:
    """META_GRAPH_VERSION read at call time, so an administrator can move off a retired version."""
    version = (os.getenv(GRAPH_VERSION_ENV) or "").strip() or DEFAULT_GRAPH_VERSION
    if not _VERSION.fullmatch(version):
        raise ToolError(
            f"{LABEL}: zmienna {GRAPH_VERSION_ENV} ma nieprawidłowy format (oczekiwano np. {DEFAULT_GRAPH_VERSION}). "
            "Administrator platformy musi ją poprawić."
        )
    return version


def _next_cursor(body: dict[str, Any]) -> tuple[bool, str | None]:
    """(more pages?, the `after` cursor). paging.next itself is never used: it carries the token."""
    paging = body.get("paging")
    if not isinstance(paging, dict) or not paging.get("next"):
        return False, None
    cursors = paging.get("cursors")
    after = cursors.get("after") if isinstance(cursors, dict) else None
    return True, after if isinstance(after, str) and _CURSOR.fullmatch(after) else None


def _rows_by_key(rows: list[dict[str, Any]], dimension: str) -> dict[str, list[dict[str, Any]]]:
    key_field = f"{dimension}_id" if dimension in ENTITY_FIELDS else dimension
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = _text(str(row.get(key_field) or "").strip() or "unknown", 64) or "unknown"
        groups.setdefault(key, []).append(row)
    return groups


def _identity(dimension: str, key: str, row: dict[str, Any]) -> dict[str, Any]:
    if dimension not in ENTITY_FIELDS:
        return {"segment": key}
    out: dict[str, Any] = {"id": key, "name": _text(row.get(f"{dimension}_name"), NAME_CHARS)}
    for name_field in ENTITY_FIELDS[dimension][2:]:
        out[name_field] = _text(row.get(name_field), NAME_CHARS)
    return out


def _money_notes(currency: str | None) -> list[str]:
    return [f"Kwoty w walucie konta reklamowego ({currency})."] if currency else []


def _conversion_notes(types: _PurchaseTypes) -> list[str]:
    if types.count is None and types.value is None:
        return [NOTE_NO_PURCHASES]
    if types.count and types.value and types.count != types.value:
        used = f"liczba: {types.count}, wartość: {types.value}"
    else:
        used = types.count or types.value
    return [
        f"Zakupy i ich wartość liczone z jednego typu zdarzenia ({used}), bez sumowania typów, wg ustawień "
        "atrybucji zestawów reklam (jak w Menedżerze reklam); część konwersji Meta modeluje."
    ]


def _value_notes(t: _Totals) -> list[str]:
    return [NOTE_NO_PURCHASE_VALUE] if t.purchases > 0 and t.purchase_value <= 0 else []


def _settling_notes(end: date, today: date) -> list[str]:
    return [NOTE_SETTLING] if end >= today - timedelta(days=SETTLE_DAYS) else []


def _truncated_notes(truncated: bool, *, totals_complete: bool = False) -> list[str]:
    if not truncated:
        return []
    totals = "pola total obejmują jednak wszystkie dane" if totals_complete else "sumy obejmują tylko je"
    return [
        f"Pobrano tylko pierwsze {PAGE_SIZE * MAX_PAGES} wierszy (limit stron API, wg wydatków); {totals}. "
        "Zawęź zakres dat albo wybierz campaign_id."
    ]


def _no_delivery_note(campaign_id: str | None) -> str:
    return NOTE_NO_CAMPAIGN_DELIVERY if campaign_id else NOTE_NO_DELIVERY


# -- breakdown totals -------------------------------------------------------------------


@dataclass(frozen=True)
class _Fetched:
    """One period of a breakdown: the listed rows and the rows its totals come from."""

    rows: list[dict[str, Any]]
    # The account's (or the campaign's) own row, which still counts archived and deleted objects;
    # the rows themselves when nothing is left out of them (audience segments, one campaign)
    parent: list[dict[str, Any]]
    truncated: bool


def _lists_live_objects_only(dimension: str, campaign_id: str | None) -> bool:
    """Rows of an object level leave out archived and deleted objects; their parent's row keeps them."""
    return dimension in ENTITY_FIELDS and not (dimension == "campaign" and campaign_id)


def _parent_params(campaign_id: str | None) -> dict[str, Any]:
    """The account's own row, or the one campaign's: totals including archived and deleted objects."""
    params: dict[str, Any] = {
        "level": "campaign" if campaign_id else "account",
        "fields": ",".join(("account_currency", *TOTAL_FIELDS)),
    }
    if campaign_id:
        params["filtering"] = _filtering("campaign.id", [campaign_id])
    return params


def _spend(rows: Iterable[dict[str, Any]]) -> float:
    return sum(_num(row.get("spend")) or 0.0 for row in rows)


def _unlisted_pct(fetched: _Fetched) -> float | None:
    """Percent of the parent's spend missing from the listed rows; None when there is nothing to say."""
    if fetched.parent is fetched.rows or fetched.truncated:
        return None  # nothing left out, or the page limit cut the rows (said by its own note)
    total = _spend(fetched.parent)
    missing = total - _spend(fetched.rows)
    if total <= 0 or missing <= total * UNLISTED_TOLERANCE:
        return None
    return round(missing / total * 100, 1)


def _unlisted_notes(dimension: str, now: _Fetched, before: _Fetched | None) -> list[str]:
    shares = [(_unlisted_pct(now), "okresu")]
    if before is not None:
        shares.append((_unlisted_pct(before), "okresu porównawczego"))
    parts = [f"{pct}% wydatków {which}" for pct, which in shares if pct is not None]
    if not parts:
        return []
    return [
        f"Meta nie zwraca w podziale zarchiwizowanych ani usuniętych {OBJECTS_GENITIVE[dimension]}: przypada na "
        f"nie {' i '.join(parts)}. Pola total i udziały w wydatkach je obejmują, więc wiersze sumują się do mniej "
        "niż total."
    ]


class MetaAdsSource(AccountSource):
    id: ClassVar[str] = "meta_ads"
    name: ClassVar[str] = "Meta Ads (Facebook i Instagram)"
    description: ClassVar[str] = (
        "Własne dane z konta reklamowego Meta (Facebook, Instagram): wydatki, wyświetlenia, zasięg, "
        "częstotliwość, CTR, CPC, CPM, zakupy, wartość zakupów i ROAS w czasie, ranking kampanii, "
        "zestawów reklam i reklam oraz podział na platformy, wiek, płeć, kraje i urządzenia. "
        "Używaj do oceny kampanii w social media, wykrywania zmęczenia kreacji (rosnąca częstotliwość, "
        "spadający CTR) i porównania kosztów z Google. "
        "Ograniczenia: zakupy zależą od Pixela lub Conversions API i atrybucji (część jest "
        "modelowana), dane sięgają 37 miesięcy wstecz (zasięg w podziałach 13 miesięcy), a ostatnie dni "
        "mogą się zmienić; bez podłączonego konta poproś o eksport (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Wydatki, wyświetlenia, zasięg, częstotliwość, kliknięcia, CTR, CPC i CPM w czasie (dzień, tydzień, miesiąc)",
        "Zakupy, wartość zakupów i ROAS (Pixel lub Conversions API)",
        "Ranking kampanii, zestawów reklam i reklam ze zmianą do poprzedniego okresu lub roku",
        "Podział na platformy (Facebook, Instagram), wiek, płeć, kraje i urządzenia",
        "Wykrywanie zmęczenia kreacji: tygodniowa częstotliwość i CTR reklam",
    ]
    homepage: ClassVar[str] = "https://www.facebook.com/business/ads"
    docs_url: ClassVar[str] = "https://developers.facebook.com/docs/marketing-api/insights"
    # Meta has no refresh tokens: the connection holds a long-lived (~60 days) user token
    oauth: ClassVar[OAuthBinding | None] = oauth_binding("meta", [ADS_READ], access_token="access_token")
    # Insights API: GET /act_<id>/insights with a token holding ads_read
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="ad_account_id",
            label="Identyfikator konta reklamowego Meta",
            secret=False,
            help=(
                "Numer konta z Menedżera reklam (w adresie strony po act=), np. 123456789012345 "
                "(można też w formacie act_123456789012345)."
            ),
        ),
        CredentialField(
            key="access_token",
            label="Token dostępu Marketing API (token OAuth)",
            secret=True,
            required=False,
            group="meta_auth",
            help=(
                "Wypełnia się automatycznie po kliknięciu „Połącz z Facebook” (uprawnienie ads_read). "
                "Token zwykłego użytkownika wygasa po około 60 dniach; wtedy połącz konto ponownie."
            ),
        ),
        CredentialField(
            key="system_user_token",
            label="Token użytkownika systemowego (alternatywa)",
            secret=True,
            required=False,
            group="meta_auth",
            help=(
                "Zamiast logowania: token użytkownika systemowego z Ustawień firmy w Meta Business Suite, "
                "z uprawnieniem ads_read i przypisanym tym kontem reklamowym. Może nie wygasać. Jeśli aplikacja "
                "tokenu wymaga appsecret_proof („Require App Secret”), wybierz „Połącz z Facebook”."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = []
    implemented: ClassVar[bool] = True

    def connector_tools(self) -> list[Tool]:
        return [
            Tool(
                name="meta_ads_performance_series",
                description=SERIES_DESCRIPTION,
                input_schema=SERIES_SCHEMA,
                handler=self._performance_series,
                tags=list(TAGS),
            ),
            Tool(
                name="meta_ads_breakdown",
                description=BREAKDOWN_DESCRIPTION,
                input_schema=BREAKDOWN_SCHEMA,
                handler=self._breakdown,
                tags=list(TAGS),
            ),
            Tool(
                name="meta_ads_creative_fatigue",
                description=FATIGUE_DESCRIPTION,
                input_schema=FATIGUE_SCHEMA,
                handler=self._creative_fatigue,
                tags=list(TAGS),
            ),
        ]

    # -- access ---------------------------------------------------------------------

    def _account(self, ctx: ToolContext) -> _Account:
        values = self.credential_values(ctx)
        account_id = _ad_account_id(values.get("ad_account_id"))
        version = _graph_version()
        token, typed = self._token(ctx, values)
        return _Account(
            id=account_id,
            insights_url=f"{GRAPH_HOST}/{version}/act_{account_id}/insights",
            token=token,
            explain=_explainer(account_id, version, typed=typed),
        )

    def _token(self, ctx: ToolContext, values: dict[str, str]) -> tuple[AccessToken, bool]:
        """(token, typed?): the Meta connection's token (with appsecret_proof) or the typed system-user one."""
        typed = str(values.get("system_user_token") or "").strip()
        if str(values.get("access_token") or "").strip():
            try:
                return self.access(ctx), False
            except ToolError:
                if not typed:
                    raise
        if not _TYPED_TOKEN.fullmatch(typed):
            raise ToolError(_BAD_TYPED_TOKEN)
        return AccessToken(typed), True  # no appsecret_proof: the platform does not hold that app's secret

    def _rows(
        self, account: _Account, params: dict[str, Any], *, max_pages: int = MAX_PAGES
    ) -> tuple[list[dict[str, Any]], bool]:
        """Every row of one insights query, page by page: (rows, truncated at max_pages?)."""
        rows: list[dict[str, Any]] = []
        query = {**params, "limit": str(PAGE_SIZE)}
        for _ in range(max_pages):
            body = self.api.request(
                "GET", account.insights_url, label=LABEL, token=account.token, params=query, explain=account.explain
            )
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, list):
                raise ToolError(f"{LABEL}: nieoczekiwana odpowiedź API (brak listy wyników).")
            rows.extend(_items(data))
            more, after = _next_cursor(body)
            if not more:
                return rows, False
            if after is None:
                return rows, True  # more pages announced without a usable cursor
            query = {**query, "after": after}
        return rows, True

    # -- meta_ads_performance_series ----------------------------------------------------

    def _performance_series(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        metric = _choice(payload, "metric", METRICS)
        granularity = check_granularity(payload.get("granularity") or "week")
        campaign_id = _object_id(payload, "campaign_id")
        today = _today(ctx)
        requested, notes = _requested_range(
            payload,
            today,
            granularity=granularity,
            periods=DEFAULT_PERIODS[granularity],
            max_days=MAX_DAILY_DAYS if granularity == "day" else None,
        )
        span = requested
        if granularity == "week":
            span, aligned = _week_aligned(requested, _earliest(today))
            notes += aligned
        account = self._account(ctx)

        fields = ["account_currency", *METRIC_FIELDS[metric]]
        params: dict[str, Any] = {
            "level": "campaign" if campaign_id else "account",
            "time_range": _time_range(span),
            "time_increment": TIME_INCREMENT[granularity],
        }
        if campaign_id:
            fields += ["campaign_id", "campaign_name"]
            params["filtering"] = _filtering("campaign.id", [campaign_id])
        params["fields"] = ",".join(fields)
        rows, truncated = self._rows(account, params)

        types = _purchase_types(rows)
        series, skipped = self._series_points(metric, granularity, span, rows, types)
        data: dict[str, Any] = {
            "metric": metric,
            "granularity": granularity,
            "start_date": span.start.isoformat(),
            "end_date": span.end.isoformat(),
        }
        if campaign_id:
            data["campaign_id"] = campaign_id
            data["campaign_name"] = next((n for r in rows if (n := _text(r.get("campaign_name")))), None)
        currency = _currency(rows)
        if metric in MONEY:
            data["currency"] = currency
        if metric in CONVERSIONS:
            data["purchase_action_type"] = types.count if metric == "purchases" else types.value
        data["series"] = series
        whole = _totals(rows, types)
        if metric in ADDITIVE:
            data["total"] = _rounded(metric, _value(metric, whole))
        elif metric in RATIOS:
            data["overall"] = _rounded(metric, _value(metric, whole))
        notes += self._series_notes(metric, rows, series, skipped, types, campaign_id)
        notes += _value_notes(whole) if metric in ("purchase_value", "roas") else []
        notes += _money_notes(currency) if metric in MONEY else []
        notes += _settling_notes(span.end, today) + _truncated_notes(truncated)
        return source_result(self, url=account.report_url, data=data, notes=notes)

    @staticmethod
    def _series_points(
        metric: str, granularity: str, span: DateRange, rows: list[dict[str, Any]], types: _PurchaseTypes
    ) -> tuple[list[dict[str, Any]], int]:
        """One point per period of the range; periods without delivery are zeros, undefined ratios left out."""
        dated = [(d, row) for row in rows if (d := _row_date(row)) is not None]
        grouped = group_by_period(dated, granularity)
        points: list[dict[str, Any]] = []
        skipped = 0
        for start in all_periods(span, granularity):
            value = _value(metric, _totals(grouped.get(start, []), types))
            if value is None:
                skipped += 1
                continue
            point: dict[str, Any] = {"period": period_label(start, granularity), "value": _rounded(metric, value)}
            if is_partial(start, granularity, span):
                point["partial"] = True
            points.append(point)
        return points, skipped

    @staticmethod
    def _series_notes(
        metric: str,
        rows: list[dict[str, Any]],
        series: list[dict[str, Any]],
        skipped: int,
        types: _PurchaseTypes,
        campaign_id: str | None,
    ) -> list[str]:
        notes = [] if rows else [_no_delivery_note(campaign_id)]
        if any(p.get("partial") for p in series):
            notes.append(NOTE_PARTIAL)
        if skipped:
            notes.append(
                f"Pominięto okresy bez wyświetleń, kliknięć lub wydatków ({skipped}): wskaźnik jest w nich "
                "nieokreślony."
            )
        if metric in UNIQUE:
            notes.append(NOTE_UNIQUE)
        if metric in ("clicks", "ctr", "cpc"):
            notes.append(NOTE_CLICKS)
        if metric in CONVERSIONS:
            notes += _conversion_notes(types)
        return notes

    # -- meta_ads_breakdown ----------------------------------------------------------------

    def _breakdown(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        dimension = _choice(payload, "dimension", DIMENSIONS)
        top_n = _integer(payload, "top_n", DEFAULT_TOP, 1, MAX_TOP)
        compare = _choice(payload, "compare", COMPARISONS, default="none")
        campaign_id = _object_id(payload, "campaign_id")
        today = _today(ctx)
        current, notes = _requested_range(payload, today, granularity="day", periods=DEFAULT_BREAKDOWN_DAYS)
        previous, compare_notes = _comparison_range(current, compare, today)
        notes += compare_notes
        account = self._account(ctx)

        now = self._breakdown_period(account, dimension, campaign_id, current)
        before = None if previous is None else self._breakdown_period(account, dimension, campaign_id, previous)
        fetched = [now] if before is None else [now, before]
        everything = [row for f in fetched for row in (*f.rows, *f.parent)]
        types = _purchase_types(everything)
        whole = _totals(now.parent, types)  # archived and deleted objects included
        out_rows, rows_count, unknown = self._ranked_rows(dimension, now, before, types, whole, top_n)

        currency = _currency(everything)
        data: dict[str, Any] = {
            "dimension": dimension,
            "start_date": current.start.isoformat(),
            "end_date": current.end.isoformat(),
            "currency": currency,
            "purchase_action_type": types.count,
            "rows_count": rows_count,
            "top_n": top_n,
            "rows": out_rows,
            "total": _metrics(whole, COMPARED),
        }
        if campaign_id:
            data["campaign_id"] = campaign_id
        if previous is not None and before is not None:
            before_all = _totals(before.parent, types)
            data["comparison"] = {
                "type": compare,
                "start_date": previous.start.isoformat(),
                "end_date": previous.end.isoformat(),
                "total": _metrics(before_all, COMPARED),
                "change": _changes(whole, before_all),
            }
        truncated = any(f.truncated for f in fetched)
        notes += self._breakdown_notes(dimension, bool(now.parent), current, today, campaign_id)
        notes += _unlisted_notes(dimension, now, before)
        if unknown:
            notes.append(
                f"Okres porównawczy ma więcej niż {PAGE_SIZE * MAX_PAGES} wierszy, a pobrano tylko te z największymi "
                f"wydatkami: dla {unknown} pozycji spoza tej części previous i change są puste (null). Mogły mieć "
                "wtedy wydatki, więc nie traktuj ich jako nowych."
            )
        notes += _conversion_notes(types) + _value_notes(whole)
        notes += _money_notes(currency) + _settling_notes(current.end, today)
        notes += _truncated_notes(truncated, totals_complete=_lists_live_objects_only(dimension, campaign_id))
        return source_result(self, url=account.report_url, data=data, notes=notes)

    def _breakdown_period(
        self, account: _Account, dimension: str, campaign_id: str | None, span: DateRange
    ) -> _Fetched:
        """The listed rows of one period and, for object levels, their parent's row (one call, one row)."""
        time_range = _time_range(span)
        params = {**self._breakdown_params(dimension, campaign_id), "time_range": time_range}
        rows, truncated = self._rows(account, params)
        if not _lists_live_objects_only(dimension, campaign_id):
            return _Fetched(rows, rows, truncated)
        parent, _ = self._rows(account, {**_parent_params(campaign_id), "time_range": time_range}, max_pages=1)
        return _Fetched(rows, parent, truncated)

    @staticmethod
    def _ranked_rows(
        dimension: str,
        now: _Fetched,
        before: _Fetched | None,
        types: _PurchaseTypes,
        whole: _Totals,
        top_n: int,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """The top_n rows by spend with their share of the whole spend and the comparison:
        (rows, how many rows there are, how many listed rows have an unknown comparison)."""
        groups = _rows_by_key(now.rows, dimension)
        previous_groups = _rows_by_key(before.rows, dimension) if before is not None else {}
        totals = {key: _totals(group, types) for key, group in groups.items()}
        ranked = sorted(groups, key=lambda key: (-totals[key].spend, -totals[key].impressions, key))
        out_rows = []
        unknown = 0
        for key in ranked[:top_n]:
            t = totals[key]
            row = {**_identity(dimension, key, groups[key][0]), **_metrics(t)}
            row["share_of_spend_pct"] = round(t.spend / whole.spend * 100, 1) if whole.spend else None
            if before is not None:
                if key in previous_groups or not before.truncated:
                    prior = _totals(previous_groups.get(key, []), types)
                    row["previous"] = _metrics(prior, COMPARED)
                    row["change"] = _changes(t, prior)
                    if key not in previous_groups:
                        row["new"] = True  # no delivery in the comparison period
                else:  # beyond the fetched pages of the comparison period: unknown, not zero
                    row["previous"] = row["change"] = None
                    unknown += 1
            out_rows.append(row)
        return out_rows, len(groups), unknown

    @staticmethod
    def _breakdown_params(dimension: str, campaign_id: str | None) -> dict[str, Any]:
        fields = ["account_currency", *ROW_FIELDS]
        params: dict[str, Any] = {"sort": SORT_BY_SPEND}
        if dimension in ENTITY_FIELDS:
            params["level"] = dimension
            fields = [*ENTITY_FIELDS[dimension], *fields]
        else:
            # One campaign's segments come from the campaign level filtered to it
            params["level"] = "campaign" if campaign_id else "account"
            params["breakdowns"] = dimension
        if campaign_id:
            params["filtering"] = _filtering("campaign.id", [campaign_id])
        params["fields"] = ",".join(fields)
        return params

    @staticmethod
    def _breakdown_notes(
        dimension: str, delivered: bool, current: DateRange, today: date, campaign_id: str | None
    ) -> list[str]:
        notes = [] if delivered else [_no_delivery_note(campaign_id)]
        notes += [NOTE_UNIQUE + " Pole total ich nie zawiera.", NOTE_CLICKS]
        if dimension in AUDIENCE_DIMENSIONS:
            notes.append(NOTE_AUDIENCE)
            # Only the current rows show reach: the comparison carries no unique counts
            if current.start < _months_before(today, BREAKDOWN_REACH_MONTHS):
                notes.append(NOTE_BREAKDOWN_REACH)
        return notes

    # -- meta_ads_creative_fatigue ---------------------------------------------------------

    def _creative_fatigue(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        top_n = _integer(payload, "top_n", DEFAULT_FATIGUE_ADS, 1, MAX_FATIGUE_ADS)
        campaign_id = _object_id(payload, "campaign_id")
        today = _today(ctx)
        requested, notes = _requested_range(
            payload, today, granularity="week", periods=DEFAULT_FATIGUE_WEEKS, max_days=MAX_FATIGUE_DAYS
        )
        span, aligned = _week_aligned(requested, _earliest(today))
        notes += aligned
        weeks = all_periods(span, "week")
        full_weeks = [w for w in weeks if not is_partial(w, "week", span)]
        if len(full_weeks) < 2:
            raise ToolError(
                f"{LABEL}: do oceny zmęczenia kreacji potrzeba co najmniej 2 pełnych tygodni (od poniedziałku do "
                "niedzieli). Wydłuż zakres dat."
            )
        account = self._account(ctx)

        top_params: dict[str, Any] = {
            "level": "ad",
            "fields": "ad_id,ad_name,adset_name,campaign_name,spend,impressions,account_currency",
            "time_range": _time_range(span),
            "sort": SORT_BY_SPEND,
        }
        if campaign_id:
            top_params["filtering"] = _filtering("campaign.id", [campaign_id])
        ad_rows, truncated = self._rows(account, top_params)
        top = self._top_ads(ad_rows, top_n)
        weekly: dict[str, dict[date, list[dict[str, Any]]]] = {}
        if top:
            weekly_rows, weekly_truncated = self._rows(
                account,
                {
                    "level": "ad",
                    "fields": "ad_id,spend,impressions,reach,frequency,clicks",
                    "time_range": _time_range(span),
                    "time_increment": TIME_INCREMENT["week"],
                    "filtering": _filtering("ad.id", [ad["ad_id"] for ad in top]),
                },
            )
            truncated = truncated or weekly_truncated
            for row in weekly_rows:
                d = _row_date(row)
                if d is not None:
                    weekly.setdefault(str(row.get("ad_id")), {}).setdefault(period_start(d, "week"), []).append(row)

        ads = [self._fatigue_of(ad, weekly.get(ad["ad_id"], {}), weeks, full_weeks, span) for ad in top]
        currency = _currency(ad_rows)
        data = {
            "start_date": span.start.isoformat(),
            "end_date": span.end.isoformat(),
            "currency": currency,
            "thresholds": {
                "frequency": FATIGUE_FREQUENCY,
                "frequency_rise_pct": round(FATIGUE_FREQUENCY_RISE * 100),
                "ctr_drop_pct": round(FATIGUE_CTR_DROP * 100),
                "min_week_impressions": MIN_WEEK_IMPRESSIONS,
            },
            "flagged": [ad["ad_id"] for ad in ads if ad["fatigue"]],
            # Compact weekly rows: 20 ads x 26 weeks stay far below the platform's result size limit
            "week_columns": list(WEEK_COLUMNS),
            "partial_weeks": [period_label(w, "week") for w in weeks if is_partial(w, "week", span)],
            "ads": ads,
        }
        if not top:
            notes.append(
                "Brak reklam z wydatkami w tym okresie (Meta pomija w podziale na reklamy zarchiwizowane i usunięte)."
            )
        notes += [NOTE_FATIGUE, NOTE_CLICKS, *_money_notes(currency), *_truncated_notes(truncated)]
        return source_result(self, url=account.report_url, data=data, notes=notes)

    @staticmethod
    def _top_ads(rows: list[dict[str, Any]], top_n: int) -> list[dict[str, Any]]:
        """The ads with the highest spend in the range (valid numeric IDs only)."""
        by_ad: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            ad_id = str(row.get("ad_id") or "")
            if _OBJECT_ID.fullmatch(ad_id):
                by_ad.setdefault(ad_id, []).append(row)
        ads = []
        for ad_id, group in by_ad.items():
            t = _totals(group, NO_PURCHASES)
            if t.spend > 0:
                first = group[0]
                ads.append(
                    {
                        "ad_id": ad_id,
                        "ad_name": _text(first.get("ad_name"), NAME_CHARS),
                        "adset_name": _text(first.get("adset_name"), NAME_CHARS),
                        "campaign_name": _text(first.get("campaign_name"), NAME_CHARS),
                        "spend": round(t.spend, 2),
                        "impressions": int(t.impressions),
                    }
                )
        ads.sort(key=lambda a: (-a["spend"], -a["impressions"], a["ad_id"]))
        return ads[:top_n]

    @staticmethod
    def _fatigue_of(
        ad: dict[str, Any],
        weekly: dict[date, list[dict[str, Any]]],
        weeks: list[date],
        full_weeks: list[date],
        span: DateRange,
    ) -> dict[str, Any]:
        points: list[list[Any]] = []  # rows in WEEK_COLUMNS order
        usable: list[tuple[date, float, float]] = []  # full weeks with enough impressions: (week, frequency, ctr)
        for week in weeks:
            t = _totals(weekly.get(week, []), NO_PURCHASES)
            frequency, ctr = _value("frequency", t), _value("ctr", t)
            points.append(
                [period_label(week, "week"), int(t.impressions), _rounded("frequency", frequency), _rounded("ctr", ctr)]
            )
            enough = week in full_weeks and t.impressions >= MIN_WEEK_IMPRESSIONS
            if enough and frequency is not None and ctr is not None:
                usable.append((week, frequency, ctr))

        result: dict[str, Any] = {**ad, "weeks": points}
        if len(usable) < 2:
            result.update(
                fatigue=False,
                assessment=(
                    "Za mało danych: potrzeba co najmniej 2 pełnych tygodni z min. "
                    f"{MIN_WEEK_IMPRESSIONS} wyświetleń."
                ),
            )
            return result
        (first, f1, c1), (last, f2, c2) = usable[0], usable[-1]
        frequency_rises = f2 > f1 and (f2 >= FATIGUE_FREQUENCY or f2 >= f1 * (1 + FATIGUE_FREQUENCY_RISE))
        ctr_falls = c1 > 0 and c2 <= c1 * (1 - FATIGUE_CTR_DROP)
        fatigue = frequency_rises and ctr_falls
        verdict = "Objawy zmęczenia kreacji" if fatigue else "Brak wyraźnych objawów zmęczenia"
        result.update(
            first_week={"period": first.isoformat(), "frequency": round(f1, 2), "ctr": round(c1, 2)},
            last_week={"period": last.isoformat(), "frequency": round(f2, 2), "ctr": round(c2, 2)},
            frequency_change_pct=round((f2 - f1) / f1 * 100, 1) if f1 else None,
            ctr_change_pct=round((c2 - c1) / c1 * 100, 1) if c1 else None,
            fatigue=fatigue,
            assessment=(
                f"{verdict}: częstotliwość {f1:.2f} → {f2:.2f}, CTR {c1:.2f}% → {c2:.2f}% "
                f"(tygodnie {first.isoformat()} i {last.isoformat()})."
            ),
        )
        return result
