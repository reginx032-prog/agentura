"""Google Ads (API + Keyword Planner): the user's search ads and search demand. Inherited by every agent.

Read-only tools on the Google Ads REST API:
  * google_ads_performance_series - one metric of the account or a campaign over time,
  * google_ads_breakdown - top campaigns, ad groups, keywords or search terms of a period,
    optionally compared with the previous period or the same days a year earlier,
  * google_ads_keyword_volume - Keyword Planner monthly searches of given phrases,
  * google_ads_keyword_ideas - Keyword Planner ideas for seed phrases, with volume and change.

What the code relies on (developers.google.com/google-ads/api, read 2026-12-03):
  * reports: POST {host}/{version}/customers/{id}/googleAds:search with {"query": GAQL}
    (+ "pageToken" for the next page, same query); pages hold up to 10,000 rows
    and pageSize is rejected. REST JSON is camelCase; int64 values (costMicros,
    clicks, impressions, ids, totalResultsCount) come as strings.
  * segments.week is the Monday of the week, segments.month the first day of the
    month; a segmented report leaves out rows whose metrics are all zero, an
    unsegmented one keeps every entity (so it also proves that a campaign exists).
  * daily and weekly data reach 37 months back; monthly and unsegmented 11 years,
    but a range older than 37 months must cover whole months.
  * search_term_view has no Performance Max data.
  * Keyword Planner (KeywordPlanIdeaService): POST .../customers/{id}:generateKeywordHistoricalMetrics
    and :generateKeywordIdeas. Volumes are approximate, close variants merged (the
    merged requested phrases are listed in closeVariants), year-month ranges inclusive,
    up to 4 years back; avgMonthlySearches averages the requested range (12 months
    without one); MonthOfYear is an enum name
    (JANUARY...). The Explorer access level blocks the service, so the Google Cloud
    project of the platform's OAuth client needs Basic or Standard access. Bids
    are micros of the account's currency.
  * headers: Authorization (ApiClient) and login-customer-id only when access goes
    through a manager account. No developer-token: developer tokens were sunset on
    2026-09-09, the header is ignored now and future versions may reject it.
  * errors: error.details[] of type GoogleAdsFailure carry errors[] with
    errorCode {<category>: <CODE>} and message; google.rpc.ErrorInfo details carry
    a reason (SERVICE_DISABLED, ACCESS_TOKEN_SCOPE_INSUFFICIENT). Not every
    authenticationError is an expired token: TWO_STEP_VERIFICATION_NOT_ENROLLED and
    ADVANCED_PROTECTION_NOT_ENROLLED need the user's sign-in settings, ORGANIZATION_NOT_*
    the platform's Cloud project; quotaError ACCESS_PROHIBITED is no rate limit; metrics
    of a manager account fail with queryError REQUESTED_METRICS_FOR_MANAGER.

GAQL is built only from the enumerated fields below, validated numeric IDs and ISO
dates: nothing the model or the user typed reaches a query. Free text (phrases,
a page address) goes only into Keyword Planner JSON bodies, which treat it as data.
"""

from __future__ import annotations

import calendar
import math
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, ClassVar

from ..tools import Tool, ToolContext, ToolError
from .accounts import AccountSource, CredentialField, OAuthBinding, oauth_binding
from .api import MAX_PROVIDER_MESSAGE, ErrorExplainer, clip, provider_message, scrub
from .base import source_result
from .credentials import AccessToken
from .periods import (
    DateRange,
    all_periods,
    check_granularity,
    date_range,
    is_partial,
    parse_date,
    period_label,
    period_start,
)

ADWORDS_SCOPE = "https://www.googleapis.com/auth/adwords"
# REST API version (env GOOGLE_ADS_API_VERSION, read at call time). Major versions live about a
# year; v26 was released on 2026-10-14 (minor releases v26.x keep the same path).
DEFAULT_API_VERSION = "v26"
VERSION_ENV = "GOOGLE_ADS_API_VERSION"
API_HOST = "https://googleads.googleapis.com"
REPORTS_UI = "https://ads.google.com/aw/overview"
PLANNER_UI = "https://ads.google.com/aw/keywordplanner/home"
LABEL = "Google Ads"
PLANNER_LABEL = "Google Ads (Planer słów kluczowych)"

MICROS = 1_000_000
DAILY_MONTHS = 37  # daily and weekly report data reach this many calendar months back
MONTHLY_MONTHS = 132  # monthly report data: 11 years
MAX_DAILY_DAYS = 400  # calculate_trend takes up to 400 points
DEFAULT_DAYS = 30  # default daily series
COMPLETE_PERIODS = 13  # default weekly or monthly series: 13 whole weeks or months
BREAKDOWN_DAYS = 30
MAX_PAGES = 3  # report pages hold up to 10,000 rows
COMPARISON_ROWS = 10_000  # one page of the comparison period's rows
DEFAULT_TOP, MAX_TOP = 20, 50
MAX_KEYWORDS, MAX_SEEDS = 20, 10
MAX_KEYWORD_CHARS, MAX_KEYWORD_WORDS = 80, 10
DEFAULT_MONTHS, MAX_MONTHS = 24, 48
IDEA_MONTHS = 24  # enough for year-over-year changes of the last 3 months
IDEAS_PAGE_SIZE = 1000  # ideas considered before sorting by volume
DEFAULT_IDEAS, MAX_IDEAS = 25, 50
MAX_URL_CHARS = 2048
MAX_TEXT = 200  # names, phrases and search terms in the output
MAX_VARIANTS = 10

# Country -> (geo target constant ID, main language). Country IDs are 2000 + ISO 3166 numeric code.
COUNTRIES: dict[str, tuple[str, str]] = {
    "PL": ("2616", "pl"),
    "DE": ("2276", "de"),
    "AT": ("2040", "de"),
    "CZ": ("2203", "cs"),
    "SK": ("2703", "sk"),
    "LT": ("2440", "lt"),
    "UA": ("2804", "uk"),
    "GB": ("2826", "en"),
    "US": ("2840", "en"),
    "FR": ("2250", "fr"),
    "IT": ("2380", "it"),
    "ES": ("2724", "es"),
    "NL": ("2528", "nl"),
}
# Language criterion IDs (developers.google.com/google-ads/api/data/codes-formats#languages)
LANGUAGES: dict[str, str] = {
    "pl": "1030",
    "en": "1000",
    "de": "1001",
    "fr": "1002",
    "es": "1003",
    "it": "1004",
    "nl": "1010",
    "cs": "1021",
    "sk": "1033",
    "uk": "1036",
    "ru": "1031",
    "lt": "1029",
    "hu": "1024",
    "ro": "1032",
    "pt": "1014",
    "sv": "1015",
}
NETWORK = "GOOGLE_SEARCH"  # Google search only, as Keyword Planner shows by default
MONTHS_OF_YEAR = (  # the MonthOfYear enum (not calendar.month_name: that one follows the locale)
    "JANUARY",
    "FEBRUARY",
    "MARCH",
    "APRIL",
    "MAY",
    "JUNE",
    "JULY",
    "AUGUST",
    "SEPTEMBER",
    "OCTOBER",
    "NOVEMBER",
    "DECEMBER",
)

METRICS = (
    "cost",
    "clicks",
    "impressions",
    "conversions",
    "conversions_value",
    "ctr",
    "average_cpc",
    "cost_per_conversion",
    "roas",
)
ADDITIVE = frozenset({"cost", "clicks", "impressions", "conversions", "conversions_value"})
CONVERSION_METRICS = frozenset({"conversions", "conversions_value", "cost_per_conversion", "roas"})
DENOMINATORS = {  # what a ratio divides by, for the note on periods where it is undefined
    "ctr": "wyświetleń",
    "average_cpc": "kliknięć",
    "cost_per_conversion": "konwersji",
    "roas": "kosztu",
}
COMPARED = ("cost", "clicks", "conversions", "conversions_value")
COMPARISONS = ("none", "previous_period", "previous_year")
METRIC_FIELDS = (
    "metrics.cost_micros",
    "metrics.clicks",
    "metrics.impressions",
    "metrics.conversions",
    "metrics.conversions_value",
)
# granularity -> (GAQL segment, key of a REST row's "segments" object)
SEGMENTS = {"day": ("segments.date", "date"), "week": ("segments.week", "week"), "month": ("segments.month", "month")}


@dataclass(frozen=True)
class _Level:
    resource: str  # GAQL FROM
    fields: tuple[str, ...]  # attributes selected next to METRIC_FIELDS
    key_fields: tuple[str, ...]  # numeric GAQL fields narrowing the comparison query, in key order


LEVELS: dict[str, _Level] = {
    "campaign": _Level(
        "campaign",
        ("campaign.id", "campaign.name", "campaign.status", "campaign.advertising_channel_type"),
        ("campaign.id",),
    ),
    "ad_group": _Level(
        "ad_group",
        ("campaign.id", "campaign.name", "ad_group.id", "ad_group.name", "ad_group.status"),
        ("ad_group.id",),
    ),
    "keyword": _Level(
        "keyword_view",
        (
            "campaign.id",
            "campaign.name",
            "ad_group.id",
            "ad_group.name",
            "ad_group_criterion.criterion_id",
            "ad_group_criterion.keyword.text",
            "ad_group_criterion.keyword.match_type",
            "ad_group_criterion.status",
        ),
        ("ad_group.id", "ad_group_criterion.criterion_id"),
    ),
    "search_term": _Level(
        "search_term_view",
        (
            "campaign.id",
            "campaign.name",
            "ad_group.id",
            "ad_group.name",
            "search_term_view.search_term",
            "search_term_view.status",
        ),
        ("ad_group.id",),  # the search term is free text: matched locally, never put into GAQL
    ),
}

PLANNER_NOTES = (
    "Wolumeny to przybliżone, zaokrąglone liczby wyszukiwań w Google (bez sieci partnerskich); bliskie "
    "warianty (liczba mnoga, odmiana, literówki) Google łączy w jedną frazę.",
    "competition i competition_index (0-100) mierzą konkurencję reklam, nie trudność SEO; stawki "
    "top_of_page_bid_low/high to 20. i 80. percentyl stawek za wyświetlenie u góry strony.",
)
LEVEL_NOTES: dict[str, str] = {
    "keyword": (
        "Słowa kluczowe mają tylko kampanie, które ich używają (głównie w sieci wyszukiwania); Performance Max "
        "i kampanie produktowe ich nie mają."
    ),
    "search_term": (
        "Raport haseł nie obejmuje Performance Max, a Google ukrywa część rzadkich haseł (prywatność), więc "
        "suma wierszy bywa mniejsza niż koszt konta."
    ),
}

# Digits are spelled [0-9]: \d also matches other scripts' digits (e.g. Arabic-Indic), which int()
# accepts too, so they would reach GAQL, the URL path and the login-customer-id header (which httpx
# cannot encode: an unhandled UnicodeEncodeError instead of a ToolError).
_VERSION = re.compile(r"^v[0-9]{2,3}$")
_CUSTOMER_ID = re.compile(r"^[0-9]{10}$")
_ID_SEPARATORS = re.compile(r"[\s-]+")
_NUMERIC_ID = re.compile(r"^[1-9][0-9]{0,18}$")  # int64 IDs of campaigns, ad groups, criteria
_GEO_ID = re.compile(r"^[1-9][0-9]{3,9}$")
_ENUM_VALUE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_ERROR_CATEGORY = re.compile(r"^[a-zA-Z]{1,60}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_INTEGER = re.compile(r"^-?[0-9]{1,20}$")
_RETRY_DELAY = re.compile(r"^([0-9]{1,7})(?:\.[0-9]+)?s$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_PUNCTUATION = re.compile(r"[^\w\s]")
_PAGE_URL = re.compile(r"^https?://[^\s/?#:@]+\.[^\s/?#:@.]{2,}(?::\d{1,5})?(?:[/?#]\S*)?$", re.IGNORECASE)
_MAX_INT64 = 2**63 - 1

_PROJECT_CODES = frozenset({"PROJECT_DISABLED", "MISSING_TOS", "CLOUD_PROJECT_NOT_UNDER_ORGANIZATION"})
# authenticationError codes about the platform's Cloud organization: reconnecting the user's account cannot fix them
_ORGANIZATION_CODES = frozenset(
    {"ORGANIZATION_NOT_APPROVED", "ORGANIZATION_NOT_RECOGNIZED", "ORGANIZATION_NOT_ASSOCIATED_WITH_DEVELOPER_TOKEN"}
)
# authenticationError codes: the Ads account's admin requires stronger sign-in of the user's Google account
_SIGN_IN_POLICY: dict[str, str] = {
    "TWO_STEP_VERIFICATION_NOT_ENROLLED": "weryfikację dwuetapową",
    "ADVANCED_PROTECTION_NOT_ENROLLED": "Ochronę zaawansowaną",
}
_TEST_ONLY_CODES = frozenset({"CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION", "DEVELOPER_TOKEN_NOT_APPROVED"})
_INACTIVE_CODES = frozenset({"CUSTOMER_NOT_ENABLED", "INCOMPLETE_SIGNUP", "ACTION_NOT_PERMITTED_FOR_SUSPENDED_ACCOUNT"})
# What Keyword Planner may answer when the platform's project has only Explorer access (the exact
# code is not documented): service and action denials, plus the deprecated developer-token ones.
_PLANNER_ACCESS_CODES = frozenset(
    {
        "SERVICE_ACCESS_DENIED",
        "ACTION_NOT_PERMITTED",
        "METRIC_ACCESS_DENIED",
        "DEVELOPER_TOKEN_NOT_ON_ALLOWLIST",
        "DEVELOPER_TOKEN_PROHIBITED",
        *_TEST_ONLY_CODES,
    }
)
_HEAVY_QUERY_CODES = frozenset(
    {"EXCESSIVE_SHORT_TERM_QUERY_RESOURCE_CONSUMPTION", "EXCESSIVE_LONG_TERM_QUERY_RESOURCE_CONSUMPTION"}
)

# -- input schemas ------------------------------------------------------------------------

_DATE_SCHEMA = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}
_CAMPAIGN_SCHEMA = {
    "type": "string",
    "pattern": r"^[1-9][0-9]{0,18}$",
    "description": "Opcjonalny identyfikator kampanii (same cyfry), np. z google_ads_breakdown (level=campaign).",
}
_LOCATION_PROPERTIES: dict[str, Any] = {
    "country": {"type": "string", "enum": list(COUNTRIES), "description": "Kraj wyszukiwań (kod ISO). Domyślnie PL."},
    "geo_target_id": {
        "type": "string",
        "pattern": r"^[1-9][0-9]{3,9}$",
        "description": (
            "Zamiast country: identyfikator lokalizacji Google Ads (np. województwa lub miasta) z listy "
            "geotargets Google, same cyfry."
        ),
    },
    "language": {
        "type": "string",
        "enum": list(LANGUAGES),
        "description": "Język wyszukiwań. Domyślnie główny język kraju (dla geo_target_id: pl).",
    },
}


def _keywords_schema(max_items: int, description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": MAX_KEYWORD_CHARS},
        "minItems": 1,
        "maxItems": max_items,
        "description": description,
    }


SERIES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "metric": {
            "type": "string",
            "enum": list(METRICS),
            "description": (
                "cost (koszt), clicks, impressions, conversions, conversions_value (wartość konwersji), ctr (%), "
                "average_cpc, cost_per_conversion, roas (wartość konwersji / koszt)."
            ),
        },
        "granularity": {"type": "string", "enum": ["day", "week", "month"], "description": "Domyślnie week."},
        "start_date": {**_DATE_SCHEMA, "description": "Początek zakresu RRRR-MM-DD."},
        "end_date": {**_DATE_SCHEMA, "description": "Koniec zakresu RRRR-MM-DD (domyślnie wczoraj)."},
        "campaign_id": _CAMPAIGN_SCHEMA,
    },
    "required": ["metric"],
    "additionalProperties": False,
}

BREAKDOWN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "level": {
            "type": "string",
            "enum": list(LEVELS),
            "description": (
                "campaign (kampanie), ad_group (grupy reklam), keyword (słowa kluczowe), search_term "
                "(wyszukiwane hasła)."
            ),
        },
        "start_date": {**_DATE_SCHEMA, "description": "Początek okresu RRRR-MM-DD."},
        "end_date": {**_DATE_SCHEMA, "description": "Koniec okresu RRRR-MM-DD (domyślnie wczoraj)."},
        "campaign_id": {**_CAMPAIGN_SCHEMA, "description": "Opcjonalnie: tylko ta kampania (same cyfry)."},
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_TOP,
            "description": f"Liczba wierszy 1-{MAX_TOP}. Domyślnie {DEFAULT_TOP}.",
        },
        "compare": {
            "type": "string",
            "enum": list(COMPARISONS),
            "description": "none (domyślnie), previous_period (poprzedni okres tej samej długości), previous_year.",
        },
    },
    "required": ["level"],
    "additionalProperties": False,
}

VOLUME_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "keywords": _keywords_schema(
            MAX_KEYWORDS,
            f"1-{MAX_KEYWORDS} fraz (każda do {MAX_KEYWORD_CHARS} znaków i {MAX_KEYWORD_WORDS} słów), "
            "np. ['buty do biegania', 'kurtka przeciwdeszczowa'].",
        ),
        **_LOCATION_PROPERTIES,
        "months": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_MONTHS,
            "description": f"Ile pełnych miesięcy wstecz, 1-{MAX_MONTHS}. Domyślnie {DEFAULT_MONTHS}.",
        },
    },
    "required": ["keywords"],
    "additionalProperties": False,
}

IDEAS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "keywords": _keywords_schema(MAX_SEEDS, f"1-{MAX_SEEDS} fraz startowych, np. ['buty do biegania']."),
        "page_url": {
            "type": "string",
            "maxLength": MAX_URL_CHARS,
            "description": "Opcjonalny adres strony (http/https), z której Google weźmie dodatkowe tematy.",
        },
        **_LOCATION_PROPERTIES,
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_IDEAS,
            "description": f"Liczba pomysłów 1-{MAX_IDEAS}. Domyślnie {DEFAULT_IDEAS}.",
        },
    },
    "required": ["keywords"],
    "additionalProperties": False,
}


# -- values from the API -------------------------------------------------------------------


def _obj(container: Any, key: str) -> Mapping[str, Any]:
    value = container.get(key) if isinstance(container, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _list(container: Any, key: str) -> list[Any]:
    value = container.get(key) if isinstance(container, Mapping) else None
    return value if isinstance(value, list) else []


def _int_or_none(value: Any) -> int | None:
    """An int64 the REST API sends as a string (or a number)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and _INTEGER.fullmatch(value.strip()):
        return int(value.strip())
    return None


def _int(value: Any) -> int:
    parsed = _int_or_none(value)
    return parsed if parsed is not None else 0


def _float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        number = float(value)
    except ValueError:
        return 0.0
    return number if math.isfinite(number) else 0.0


def _money(micros: Any) -> float | None:
    value = _int_or_none(micros)
    return None if value is None else round(value / MICROS, 2)


def _text(value: Any, limit: int = MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(_CONTROL.sub(" ", value).split())
    return clip(text, limit) if text else None


def _enum(value: Any) -> str | None:
    return value if isinstance(value, str) and _ENUM_VALUE.fullmatch(value) else None


def _api_id(value: Any) -> str | None:
    """A numeric int64 ID (from an API row or the model), safe to put into GAQL."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and _NUMERIC_ID.fullmatch(value) and int(value) <= _MAX_INT64:
        return value
    return None


def _iso_date(value: Any) -> date | None:
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _currency_code(row: Mapping[str, Any]) -> str | None:
    code = _obj(row, "customer").get("currencyCode")
    return code if isinstance(code, str) and _CURRENCY.fullmatch(code) else None


def _pct(value: float | int | None, base: float | int | None) -> float | None:
    if value is None or not base:
        return None
    return round((value - base) / abs(base) * 100, 2)


def _dashed(customer_id: str) -> str:
    return f"{customer_id[:3]}-{customer_id[3:6]}-{customer_id[6:]}"


def _customer_id(value: Any) -> str | None:
    """10 ASCII digits of a customer ID typed as 123-456-7890, 123 456 7890 or 1234567890.

    NFKC turns full-width digits and dashes (Asian keyboards) into ASCII; any other
    character, digits of other scripts included, makes the ID invalid.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    digits = _ID_SEPARATORS.sub("", unicodedata.normalize("NFKC", value).strip())
    return digits if _CUSTOMER_ID.fullmatch(digits) else None


def _phrase_key(text: str) -> str:
    """How a requested phrase is matched to the text Keyword Planner returns (case and punctuation aside)."""
    return " ".join(_PUNCTUATION.sub(" ", text.casefold()).split())


# -- dates ----------------------------------------------------------------------------------


def _today(ctx: ToolContext) -> date:
    return ctx.today or date.today()


def _shift_months(first_day: date, months: int) -> date:
    """The first day of the month `months` away from the month of first_day."""
    index = first_day.year * 12 + first_day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _months_back(today: date, months: int) -> date:
    """First day of the window of `months` calendar months ending with the current one."""
    return _shift_months(today.replace(day=1), -(months - 1))


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _month_index(label: str) -> int:
    return int(label[:4]) * 12 + int(label[5:7]) - 1


def _month_label(index: int) -> str:
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _periods_before(end: date, granularity: str) -> date:
    """Start of the COMPLETE_PERIODS weeks or months that end with the one containing `end`."""
    if granularity == "week":
        return period_start(end, "week") - timedelta(weeks=COMPLETE_PERIODS - 1)
    return _shift_months(end.replace(day=1), -(COMPLETE_PERIODS - 1))


def _complete_periods(granularity: str, latest: date) -> tuple[date, date]:
    """The last COMPLETE_PERIODS whole weeks (Monday-Sunday) or months ending by latest."""
    if granularity == "week":
        end = latest - timedelta(days=(latest.weekday() + 1) % 7)  # the last Sunday
    else:
        end = (latest + timedelta(days=1)).replace(day=1) - timedelta(days=1)  # end of the last whole month
    return _periods_before(end, granularity), end


def _checked_range(
    payload: Mapping[str, Any], *, latest: date, earliest: date, default_days: int, max_days: int | None, hint: str
) -> DateRange:
    if payload.get("end_date"):
        end = parse_date(payload["end_date"], "end_date")
        if end < earliest:
            raise ToolError(
                f"{LABEL} udostępnia te dane od {earliest.isoformat()}{hint}. Podaj późniejszy end_date."
            )
    return date_range(payload, latest=latest, default_days=default_days, earliest=earliest, max_days=max_days)


def _series_window(payload: Mapping[str, Any], granularity: str, today: date) -> tuple[DateRange, bool]:
    """The report range of a series and whether it is the default one (complete periods only)."""
    latest = today - timedelta(days=1)
    daily_from = _months_back(today, DAILY_MONTHS)
    request = dict(payload)
    defaulted = False
    if granularity != "day" and not payload.get("start_date"):  # whole weeks or months, not N days
        if payload.get("end_date"):
            end = parse_date(payload["end_date"], "end_date")
            request["start_date"] = _periods_before(end, granularity).isoformat()
        else:
            defaulted = True
            start, end = _complete_periods(granularity, latest)
            request.update(start_date=start.isoformat(), end_date=end.isoformat())
    if granularity == "month":
        window = _checked_range(
            request,
            latest=latest,
            earliest=_months_back(today, MONTHLY_MONTHS),
            default_days=DEFAULT_DAYS,
            max_days=None,
            hint=" (dane miesięczne: 11 lat)",
        )
        return (_whole_months(window, daily_from) if window.start < daily_from else window), defaulted
    window = _checked_range(
        request,
        latest=latest,
        earliest=daily_from,
        default_days=DEFAULT_DAYS,
        max_days=MAX_DAILY_DAYS if granularity == "day" else None,
        hint=" (dane dzienne i tygodniowe: 37 miesięcy; starsze daje granularity=month)",
    )
    return window, defaulted


def _whole_months(window: DateRange, daily_from: date) -> DateRange:
    """Older than 37 months the API answers only for whole months: align the range to them."""
    start = window.start.replace(day=1)
    end = window.end if window.end == _month_end(window.end) else window.end.replace(day=1) - timedelta(days=1)
    if end < start:
        raise ToolError(
            f"Dane sprzed {daily_from.isoformat()} Google Ads zwraca tylko za pełne miesiące, a ten zakres nie "
            "obejmuje żadnego. Rozszerz zakres dat."
        )
    note = (
        f"Dane sprzed {daily_from.isoformat()} Google Ads zwraca tylko za pełne miesiące, więc zakres wyrównano "
        f"do {start.isoformat()} – {end.isoformat()}."
    )
    return DateRange(start, end, [*window.notes, note])


def _planner_months(today: date, months: int) -> tuple[date, date]:
    """First days of the first and the last month: `months` complete months ending last month."""
    last = _shift_months(today.replace(day=1), -1)
    return _shift_months(last, -(months - 1)), last


def _year_month(first_day: date) -> dict[str, Any]:
    return {"year": first_day.year, "month": MONTHS_OF_YEAR[first_day.month - 1]}


# -- tool input -------------------------------------------------------------------------------


def _shown(value: Any) -> str:
    return clip(repr(value), 60)


def _choice(payload: Mapping[str, Any], key: str, options: Sequence[str], *, default: str | None = None) -> str:
    value = payload.get(key)
    if value is None or value == "":
        if default is None:
            raise ToolError(f"Podaj {key}: jedną z wartości {', '.join(options)}.")
        return default
    if isinstance(value, str) and value.strip().lower() in options:
        return value.strip().lower()
    raise ToolError(f"{key}={_shown(value)} jest nieobsługiwane. Wybierz jedną z wartości: {', '.join(options)}.")


def _int_in(payload: Mapping[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = payload.get(key)
    if value is None:
        return default
    number = _int_or_none(value)
    if number is None or not low <= number <= high:
        raise ToolError(f"{key} musi być liczbą całkowitą od {low} do {high} (podano {_shown(value)}).")
    return number


def _campaign_filter(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("campaign_id")
    if value is None or value == "":
        return None
    campaign_id = _api_id(value.strip() if isinstance(value, str) else value)
    if campaign_id is None:
        raise ToolError(
            "campaign_id to identyfikator kampanii złożony z samych cyfr (np. '12345678901'). "
            "Identyfikatory kampanii zwraca google_ads_breakdown z level=campaign."
        )
    return campaign_id


def _keywords(value: Any, max_count: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ToolError(f"Podaj keywords: listę 1-{max_count} fraz, np. ['buty do biegania'].")
    if len(value) > max_count:
        raise ToolError(
            f"Za dużo fraz ({len(value)}); maks. {max_count} w jednym wywołaniu. Podziel je na kilka wywołań."
        )
    phrases: list[str] = []
    seen: set[str] = set()
    for raw in value:
        phrase = " ".join(raw.split()) if isinstance(raw, str) else ""
        if not phrase or _CONTROL.search(phrase):
            raise ToolError(
                f"Nieprawidłowa fraza {_shown(raw)}: każda fraza to niepusty tekst bez znaków sterujących."
            )
        if len(phrase) > MAX_KEYWORD_CHARS or len(phrase.split()) > MAX_KEYWORD_WORDS:
            raise ToolError(
                f"Fraza {_shown(phrase)} jest za długa: Planer słów kluczowych przyjmuje do {MAX_KEYWORD_CHARS} "
                f"znaków i {MAX_KEYWORD_WORDS} słów. Skróć ją."
            )
        if phrase.casefold() not in seen:
            seen.add(phrase.casefold())
            phrases.append(phrase)
    return phrases


def _page_url(value: Any) -> str | None:
    if value is None or value == "":
        return None
    url = value.strip() if isinstance(value, str) else ""
    if len(url) > MAX_URL_CHARS or _CONTROL.search(url) or not _PAGE_URL.fullmatch(url):
        raise ToolError(
            "page_url musi być pełnym, publicznym adresem strony http(s), np. 'https://sklep.pl/buty'. "
            "Albo go pomiń."
        )
    return url


@dataclass(frozen=True)
class _Location:
    geo_id: str
    shown: dict[str, str]  # what the output says about the location
    language: str  # default language of the location


def _location(payload: Mapping[str, Any]) -> _Location:
    raw = payload.get("geo_target_id")
    if raw is not None and raw != "":
        geo_id = str(raw).strip() if isinstance(raw, (str, int)) and not isinstance(raw, bool) else ""
        if not _GEO_ID.fullmatch(geo_id):
            raise ToolError(
                "geo_target_id to identyfikator lokalizacji Google Ads (4-10 cyfr, np. kraju, województwa lub "
                "miasta z listy geotargets). Albo podaj country, np. 'PL'."
            )
        return _Location(geo_id, {"geo_target_id": geo_id}, "pl")
    country = payload.get("country") or "PL"
    code = country.strip().upper() if isinstance(country, str) else ""
    if code not in COUNTRIES:
        raise ToolError(
            f"country={_shown(country)} jest nieobsługiwane. Wybierz jeden z kodów: {', '.join(COUNTRIES)} "
            "albo podaj geo_target_id."
        )
    geo_id, language = COUNTRIES[code]
    return _Location(geo_id, {"country": code}, language)


def _language(payload: Mapping[str, Any], location: _Location) -> str:
    return _choice(payload, "language", tuple(LANGUAGES), default=location.language)


def _targeting(location: _Location, language: str) -> dict[str, Any]:
    return {
        "geoTargetConstants": [f"geoTargetConstants/{location.geo_id}"],
        "language": f"languageConstants/{LANGUAGES[language]}",
        "keywordPlanNetwork": NETWORK,
        "includeAdultKeywords": False,
    }


# -- GAQL -----------------------------------------------------------------------------------


def _gaql(
    fields: Iterable[str],
    resource: str,
    conditions: Iterable[str],
    *,
    order: str | None = None,
    limit: int | None = None,
) -> str:
    query = f"SELECT {', '.join(fields)} FROM {resource}"
    where = list(conditions)
    if where:
        query += f" WHERE {' AND '.join(where)}"
    if order:
        query += f" ORDER BY {order}"
    if limit is not None:
        query += f" LIMIT {int(limit)}"
    return query


def _during(window: DateRange) -> str:
    return f"segments.date BETWEEN '{window.start.isoformat()}' AND '{window.end.isoformat()}'"


def _equals_id(gaql_field: str, value: str) -> str:
    if _api_id(value) is None:  # only validated numeric IDs ever reach a query
        raise ValueError("not a numeric ID")
    return f"{gaql_field} = {value}"


def _id_in(gaql_field: str, values: Iterable[str | None]) -> str:
    ids = sorted({v for v in values if v is not None and _api_id(v) is not None}, key=int)
    if not ids:
        raise ValueError("no numeric IDs")
    return f"{gaql_field} IN ({', '.join(ids)})"


def _breakdown_query(
    level: str, window: DateRange, campaign_id: str | None, *, limit: int, extra: Sequence[str] = ()
) -> str:
    spec = LEVELS[level]
    conditions = [_during(window), "metrics.impressions > 0"]
    if campaign_id:
        conditions.append(_equals_id("campaign.id", campaign_id))
    conditions.extend(extra)
    fields = [*spec.fields, *METRIC_FIELDS]
    return _gaql(fields, spec.resource, conditions, order="metrics.cost_micros DESC", limit=limit)


# -- metrics ---------------------------------------------------------------------------------


@dataclass
class _Totals:
    """Additive base metrics; ratios are computed from these sums, never averaged."""

    cost_micros: int = 0
    clicks: int = 0
    impressions: int = 0
    conversions: float = 0.0
    conversions_value: float = 0.0

    def add(self, metrics: Any) -> None:
        m = metrics if isinstance(metrics, Mapping) else {}
        self.cost_micros += _int(m.get("costMicros"))
        self.clicks += _int(m.get("clicks"))
        self.impressions += _int(m.get("impressions"))
        self.conversions += _float(m.get("conversions"))
        self.conversions_value += _float(m.get("conversionsValue"))

    def merge(self, other: _Totals) -> None:
        self.cost_micros += other.cost_micros
        self.clicks += other.clicks
        self.impressions += other.impressions
        self.conversions += other.conversions
        self.conversions_value += other.conversions_value

    def value(self, metric: str) -> float | int | None:
        """The metric in report units (money in the account currency, CTR in %); None when undefined."""
        cost = self.cost_micros / MICROS
        if metric == "cost":
            return round(cost, 2)
        if metric == "clicks":
            return self.clicks
        if metric == "impressions":
            return self.impressions
        if metric == "conversions":
            return round(self.conversions, 2)
        if metric == "conversions_value":
            return round(self.conversions_value, 2)
        if metric == "ctr":
            return round(self.clicks / self.impressions * 100, 2) if self.impressions > 0 else None
        if metric == "average_cpc":
            return round(cost / self.clicks, 2) if self.clicks > 0 else None
        if metric == "cost_per_conversion":
            return round(cost / self.conversions, 2) if self.conversions > 0 else None
        if metric == "roas":
            return round(self.conversions_value / cost, 2) if self.cost_micros > 0 else None
        raise ValueError(metric)

    def summary(self) -> dict[str, Any]:
        return {metric: self.value(metric) for metric in METRICS}


def _changes(now: _Totals, before: _Totals | None) -> dict[str, Any]:
    """Absolute and % change of the compared metrics (None where the previous value is unknown)."""
    out: dict[str, Any] = {}
    for metric in COMPARED:
        value = now.value(metric)
        previous = before.value(metric) if before is not None else None
        out[metric] = {
            "previous": previous,
            "change": None if previous is None or value is None else round(value - previous, 2),
            "change_pct": _pct(value, previous),
        }
    return out


@dataclass
class _Entity:
    """One breakdown row: its comparison key, what the output shows and its metrics."""

    key: tuple[str | None, ...]
    labels: dict[str, Any]
    totals: _Totals = field(default_factory=_Totals)


def _entity(level: str, row: Mapping[str, Any]) -> _Entity:
    campaign, group = _obj(row, "campaign"), _obj(row, "adGroup")
    names = {"campaign": _text(campaign.get("name")), "campaign_id": _api_id(campaign.get("id"))}
    group_id = _api_id(group.get("id"))
    key: tuple[str | None, ...]
    if level == "campaign":
        labels = {
            **names,
            "status": _enum(campaign.get("status")),
            "channel": _enum(campaign.get("advertisingChannelType")),
        }
        key = (names["campaign_id"],)
    elif level == "ad_group":
        labels = {"ad_group": _text(group.get("name")), "status": _enum(group.get("status")), **names}
        key = (group_id,)
    elif level == "keyword":
        criterion = _obj(row, "adGroupCriterion")
        keyword = _obj(criterion, "keyword")
        labels = {
            "keyword": _text(keyword.get("text")),
            "match_type": _enum(keyword.get("matchType")),
            "status": _enum(criterion.get("status")),
            "ad_group": _text(group.get("name")),
            **names,
        }
        key = (group_id, _api_id(criterion.get("criterionId")))
    else:
        view = _obj(row, "searchTermView")
        term = _text(view.get("searchTerm"))
        labels = {
            "search_term": term,
            "status": _enum(view.get("status")),
            "ad_group": _text(group.get("name")),
            **names,
        }
        key = (group_id, term)
    entity = _Entity(key, labels)
    entity.totals.add(row.get("metrics"))
    return entity


def _row_output(entity: _Entity, whole: _Totals) -> dict[str, Any]:
    row = {key: value for key, value in entity.labels.items() if value is not None}
    row.update(entity.totals.summary())
    share = entity.totals.cost_micros / whole.cost_micros * 100 if whole.cost_micros > 0 else None
    row["share_of_cost"] = round(share, 2) if share is not None else None
    return row


def _report_notes(currency: str | None, conversions: bool, window: DateRange, today: date) -> list[str]:
    notes = [f"Kwoty w walucie konta ({currency or 'nieznana'}), przeliczone z mikrojednostek API."]
    if conversions and window.end >= today - timedelta(days=30):
        notes.append(
            "Konwersje są przypisywane do dnia kliknięcia, więc za ostatnie dni (zwykle do 1-2 tygodni, zależnie "
            "od okna konwersji) jeszcze dopływają: nie odczytuj ich niższego poziomu jako spadku."
        )
    return notes


# -- Keyword Planner metrics ----------------------------------------------------------------------


def _monthly_series(metrics: Mapping[str, Any], first: date, last: date) -> list[dict[str, Any]]:
    """monthlySearchVolumes as [{period: 'YYYY-MM', value}] inside [first, last], in time order."""
    low, high = first.year * 12 + first.month - 1, last.year * 12 + last.month - 1
    values: dict[int, int] = {}
    for item in _list(metrics, "monthlySearchVolumes"):
        if not isinstance(item, Mapping):
            continue
        year, month = _int_or_none(item.get("year")), item.get("month")
        searches = _int_or_none(item.get("monthlySearches"))
        if year is None or month not in MONTHS_OF_YEAR or searches is None:
            continue
        index = year * 12 + MONTHS_OF_YEAR.index(month)
        if low <= index <= high:
            values[index] = searches
    return [{"period": _month_label(i), "value": values[i]} for i in sorted(values)]


def _sum_back(values: Mapping[str, int], last: int, months: int, back: int) -> int | None:
    """Sum of `months` months ending `back` months before month index `last`; None if one is missing."""
    labels = [_month_label(last - back - k) for k in range(months)]
    return sum(values[label] for label in labels) if all(label in values for label in labels) else None


def _year_over_year(series: list[dict[str, Any]]) -> dict[str, Any]:
    """The last month and the last 3 months vs the same months a year earlier."""
    values = {p["period"]: p["value"] for p in series}
    last = _month_index(series[-1]["period"])
    out: dict[str, Any] = {}
    for key, months in (("last_month", 1), ("last_3_months", 3)):
        value, year_ago = _sum_back(values, last, months, 0), _sum_back(values, last, months, 12)
        if value is not None and year_ago is not None:
            first = _month_label(last - months + 1)
            out[key] = {
                "period": first if months == 1 else f"{first}..{series[-1]['period']}",
                "value": value,
                "year_ago": year_ago,
                "change_pct": _pct(value, year_ago),
            }
    return out


def _competition(metrics: Mapping[str, Any]) -> dict[str, Any]:
    level = _enum(metrics.get("competition"))
    return {
        "competition": level if level in ("LOW", "MEDIUM", "HIGH") else None,
        "competition_index": _int_or_none(metrics.get("competitionIndex")),
        "top_of_page_bid_low": _money(metrics.get("lowTopOfPageBidMicros")),
        "top_of_page_bid_high": _money(metrics.get("highTopOfPageBidMicros")),
    }


def _keyword_entry(text: str, metrics: Mapping[str, Any], first: date, last: date) -> dict[str, Any]:
    series = _monthly_series(metrics, first, last)
    entry: dict[str, Any] = {"keyword": text, "avg_monthly_searches": _int_or_none(metrics.get("avgMonthlySearches"))}
    if series:
        if len(series) >= 12:
            entry["avg_last_12_months"] = round(sum(p["value"] for p in series[-12:]) / 12)
        entry["last_month"] = dict(series[-1])
        peak = max(series, key=lambda p: (p["value"], p["period"]))
        entry["peak"] = {"period": peak["period"], "value": peak["value"]}
        yoy = _year_over_year(series)
        if yoy:
            entry["yoy"] = yoy
    entry.update(_competition(metrics))
    entry["average_cpc"] = _money(metrics.get("averageCpcMicros"))
    entry["series"] = series
    return entry


def _idea_entry(text: str, metrics: Mapping[str, Any], first: date, last: date) -> dict[str, Any]:
    series = _monthly_series(metrics, first, last)
    idea: dict[str, Any] = {
        "keyword": text,
        "avg_monthly_searches": _int_or_none(metrics.get("avgMonthlySearches")),
        "last_month_searches": series[-1]["value"] if series else None,
        "yoy_pct": None,
        "change_3m_pct": None,
    }
    if series:
        values = {p["period"]: p["value"] for p in series}
        end = _month_index(series[-1]["period"])
        recent = _sum_back(values, end, 3, 0)
        idea["yoy_pct"] = _pct(recent, _sum_back(values, end, 3, 12))
        idea["change_3m_pct"] = _pct(recent, _sum_back(values, end, 3, 3))
    idea.update(_competition(metrics))
    return idea


# -- errors -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Session:
    """One tool call's access: the account, the API version and the user's token."""

    customer_id: str
    login_customer_id: str | None
    version: str
    token: AccessToken = field(repr=False)

    @property
    def account(self) -> str:
        return _dashed(self.customer_id)

    @property
    def headers(self) -> dict[str, str]:
        return {"login-customer-id": self.login_customer_id} if self.login_customer_id else {}

    def url(self, suffix: str) -> str:
        return f"{API_HOST}/{self.version}/customers/{self.customer_id}{suffix}"


def _failures(body: Any) -> list[Mapping[str, Any]]:
    """errors[] of the GoogleAdsFailure details of an error body."""
    found: list[Mapping[str, Any]] = []
    for detail in _list(_obj(body, "error"), "details"):
        found.extend(e for e in _list(detail, "errors") if isinstance(e, Mapping))
    return found


def _error_codes(body: Any) -> dict[str, str]:
    """{category: CODE} of the failures, e.g. {"authorizationError": "USER_PERMISSION_DENIED"}; the first wins."""
    codes: dict[str, str] = {}
    for failure in _failures(body):
        for category, code in _obj(failure, "errorCode").items():
            if isinstance(category, str) and _ERROR_CATEGORY.fullmatch(category) and _enum(code):
                codes.setdefault(category, code)
    return codes


def _error_reasons(body: Any) -> set[str]:
    """Reasons of google.rpc.ErrorInfo details (SERVICE_DISABLED, ACCESS_TOKEN_SCOPE_INSUFFICIENT...)."""
    details = _list(_obj(body, "error"), "details")
    return {d["reason"] for d in details if isinstance(d, Mapping) and _enum(d.get("reason"))}


def _failure_message(body: Any, token: AccessToken) -> str | None:
    """The provider's own words, the token hidden BEFORE any clipping: a token cut in half escapes scrub()."""
    messages = (f.get("message") for f in _failures(body))
    message = next((m for m in messages if isinstance(m, str) and m.strip()), None) or provider_message(body)
    return scrub(message, [token.token, *token.params.values()]) if message else None


def _project_code(codes: Mapping[str, str], reasons: set[str]) -> str | None:
    """The code of an error that only the platform's Google Cloud project (its admin) can fix."""
    authz, authn, quota = codes.get("authorizationError"), codes.get("authenticationError"), codes.get("quotaError")
    if authz in _PROJECT_CODES:
        return authz
    if authn in _ORGANIZATION_CODES:
        return authn
    if quota == "ACCESS_PROHIBITED":  # not a rate limit that passes: retrying later does not help
        return quota
    return "SERVICE_DISABLED" if "SERVICE_DISABLED" in reasons else None


def _retry_delay(body: Any) -> str | None:
    for failure in _failures(body):
        delay = _obj(_obj(failure, "details"), "quotaErrorDetails").get("retryDelay")
        match = _RETRY_DELAY.fullmatch(delay.strip()) if isinstance(delay, str) else None
        if match:
            seconds = int(match.group(1))
            return f"ok. {math.ceil(seconds / 60)} min" if seconds >= 120 else f"ok. {seconds} s"
    return None


def _explain(status: int, body: Any, session: _Session, *, planner: bool) -> str | None:
    """A Polish message for the common Google Ads errors (None: the generic one). Kept under 300 characters."""
    label = PLANNER_LABEL if planner else LABEL
    codes, reasons = _error_codes(body), _error_reasons(body)
    authz, authn = codes.get("authorizationError"), codes.get("authenticationError")
    account = session.account
    manager = _dashed(session.login_customer_id) if session.login_customer_id else None
    if "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons:
        return (
            f"{label}: połączenie z Google nie obejmuje dostępu do Google Ads (zakres adwords). Poproś "
            "użytkownika o ponowne połączenie konta Google w zakładce Źródła i zgodę na dostęp do Google Ads."
        )
    project_code = _project_code(codes, reasons)
    if project_code:
        return (
            f"{label}: projekt Google Cloud platformy nie ma aktywnego dostępu do Google Ads API "
            f"({project_code}). To ustawienie serwera, nie konta użytkownika: poinformuj "
            "administratora platformy, a analizę oprzyj na innych źródłach."
        )
    if authn in _SIGN_IN_POLICY:  # reconnecting alone does not help
        return (
            f"{label}: administrator konta Google Ads wymaga, by konto Google użytkownika miało włączoną "
            f"{_SIGN_IN_POLICY[authn]} ({authn}). Poproś użytkownika o jej włączenie w ustawieniach konta "
            "Google, a potem o ponowne połączenie konta w zakładce Źródła."
        )
    if authz == "USER_PERMISSION_DENIED":
        if manager:
            return (
                f"{label}: brak dostępu do konta {account} przez konto menedżera {manager}. Poproś użytkownika "
                f"o sprawdzenie w zakładce Źródła, czy to konto menedżera zarządza kontem {account} i czy "
                "zalogowane konto Google ma do niego dostęp."
            )
        return (
            f"{label}: zalogowane konto Google nie ma dostępu do konta {account}. Jeśli dostęp jest przez konto "
            "menedżera (MCC), poproś użytkownika o wpisanie jego identyfikatora w polu „Identyfikator konta "
            "menedżera (MCC)” w zakładce Źródła."
        )
    login_rejected = authz == "INVALID_LOGIN_CUSTOMER_ID_SERVING_CUSTOMER_ID_COMBINATION"
    if login_rejected or codes.get("headerError") == "INVALID_LOGIN_CUSTOMER_ID":
        who = f"Konto menedżera {manager}" if manager else "Podane konto menedżera"
        return (
            f"{label}: {who} nie zarządza kontem {account} albo jego identyfikator jest błędny. Poproś "
            "użytkownika o poprawienie albo usunięcie identyfikatora konta menedżera (MCC) w zakładce Źródła."
        )
    if authz in _INACTIVE_CODES:
        return (
            f"{label}: konto {account} nie jest aktywne ({authz}), np. przez niedokończoną rejestrację, anulowanie "
            "lub zawieszenie, więc API nie udostępnia jego danych. Poproś użytkownika o sprawdzenie konta."
        )
    not_found = authn == "CUSTOMER_NOT_FOUND" or codes.get("requestError") == "INVALID_CUSTOMER_ID"
    if not_found or authz == "ACCESS_DENIED_FOR_ACCOUNT_TYPE":
        return (
            f"{label}: nie znaleziono konta Google Ads {account}. Poproś użytkownika o sprawdzenie identyfikatora "
            "klienta w zakładce Źródła (10 cyfr widocznych w Google Ads obok nazwy konta)."
        )
    if authn == "NOT_ADS_USER":
        return (
            f"{label}: połączone konto Google nie ma dostępu do żadnego konta Google Ads. Poproś użytkownika o "
            f"połączenie w zakładce Źródła konta Google, które ma dostęp do konta {account}."
        )
    if codes.get("queryError") == "REQUESTED_METRICS_FOR_MANAGER":  # the MCC's ID typed as the customer ID
        return (
            f"{label}: konto {account} jest kontem menedżera (MCC), a Google Ads nie podaje metryk kont "
            "menedżera. Poproś użytkownika o wpisanie w zakładce Źródła identyfikatora konta reklamowego "
            "(klienta), a numeru MCC w polu „Identyfikator konta menedżera (MCC)”."
        )
    if status == 401 or authn:
        return (
            f"{label}: dostęp do konta Google wygasł lub został cofnięty (HTTP {status}). Poproś użytkownika o "
            "ponowne połączenie konta Google w zakładce Źródła."
        )
    if planner and (authz in _PLANNER_ACCESS_CODES or (status == 403 and not codes)):
        return (
            f"{label}: wymaga dostępu Basic lub Standard do Google Ads API dla projektu Google Cloud platformy "
            f"(Explorer go blokuje; {authz or 'HTTP 403'}). To ustawienie serwera: poinformuj administratora, "
            "a popyt oceń z innych źródeł (np. Wikipedia)."
        )
    if authz in _TEST_ONLY_CODES:
        return (
            f"{label}: projekt Google Cloud platformy ma tylko testowy dostęp do Google Ads API ({authz}) i nie "
            "widzi prawdziwych kont. Administrator musi uzyskać poziom Explorer, Basic lub Standard; do tego "
            "czasu oprzyj analizę na innych źródłach."
        )
    quota = codes.get("quotaError")
    if quota in _HEAVY_QUERY_CODES:
        return (
            f"{label}: zbyt kosztowne zapytania do Google Ads API ({quota}). Zawęź zakres dat albo liczbę "
            "wierszy i spróbuj później."
        )
    if quota or status == 429:
        delay = _retry_delay(body)
        advice = "łącz frazy w jednym wywołaniu" if planner else "zawęź zapytanie"
        return (
            f"{label}: przekroczony limit zapytań Google Ads API ({quota or 'HTTP 429'})"
            f"{f', ponowienie możliwe za {delay}' if delay else ''}. Nie ponawiaj od razu: spróbuj później i "
            f"{advice}."
        )
    if codes.get("keywordPlanIdeaError") == "URL_CRAWL_ERROR":
        return (
            f"{label}: Google nie pobrał strony z page_url (URL_CRAWL_ERROR). Sprawdź, czy adres jest publiczny "
            "i poprawny, albo pomiń page_url."
        )
    if status == 404 and not codes:
        return (
            f"{label}: adres Google Ads API nie istnieje (HTTP 404). Wersja API ustawiona na serwerze "
            f"({session.version}) mogła zostać wyłączona: poinformuj administratora (zmienna {VERSION_ENV})."
        )
    if codes and status < 500:
        category, code = next(iter(codes.items()))
        message = f"{label}: Google Ads odrzuciło zapytanie ({category}: {code})."
        detail = _failure_message(body, session.token)
        room = min(160, MAX_PROVIDER_MESSAGE - len(message) - 1)  # the provider's words go last, clipped to fit
        return f"{message} {clip(detail, room)}" if detail and room >= 20 else message
    return None


def api_version() -> str:
    """The REST API version to call (env GOOGLE_ADS_API_VERSION, read at call time)."""
    version = (os.getenv(VERSION_ENV) or "").strip() or DEFAULT_API_VERSION
    if not _VERSION.fullmatch(version):
        raise ToolError(
            f"{LABEL}: nieprawidłowa wersja API w konfiguracji serwera ({VERSION_ENV}, oczekiwano np. "
            f"{DEFAULT_API_VERSION}). Poinformuj administratora platformy, a analizę oprzyj na innych źródłach."
        )
    return version


@dataclass
class _Report:
    rows: list[Mapping[str, Any]]
    total: int | None = None  # rows matching the query regardless of LIMIT (when asked for)
    truncated: bool = False  # more pages than read


@dataclass
class _Scope:
    """Totals of the whole account (or one campaign) for a period, with its currency and names."""

    totals: _Totals
    currency: str | None
    account_name: str | None = None
    campaign_name: str | None = None


# -- the source -------------------------------------------------------------------------------------


class GoogleAdsSource(AccountSource):
    id: ClassVar[str] = "google_ads"
    name: ClassVar[str] = LABEL
    description: ClassVar[str] = (
        "Własne dane z konta Google Ads: koszt, kliknięcia, CTR, CPC, konwersje i ROAS konta lub kampanii "
        "w czasie, top kampanii, grup reklam, słów kluczowych i wyszukiwanych haseł z porównaniem okresów "
        "oraz Planer słów kluczowych: miesięczna liczba wyszukiwań fraz do 4 lat wstecz, pomysły na frazy, "
        "konkurencja reklam i stawki. Używaj do oceny reklam w wyszukiwarce i popytu na frazy w kraju i "
        "języku (sezonowość, wzrosty). Ograniczenia: wolumeny są przybliżone i łączą bliskie warianty, "
        "konkurencja dotyczy reklam (nie SEO), dane dzienne sięgają 37 miesięcy, a konwersje z ostatnich "
        "dni są niepełne; bez podłączonego konta poproś o eksport (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Koszt, kliknięcia, wyświetlenia, CTR, CPC, konwersje, koszt konwersji i ROAS konta lub kampanii "
        "w czasie (dzień, tydzień, miesiąc)",
        "Top kampanii, grup reklam, słów kluczowych i wyszukiwanych haseł za okres, z porównaniem do "
        "poprzedniego okresu lub roku",
        "Planer słów kluczowych: miesięczna liczba wyszukiwań fraz do 4 lat wstecz dla kraju i języka",
        "Planer słów kluczowych: pomysły na frazy z wolumenem, zmianą rok do roku, konkurencją i stawkami",
    ]
    homepage: ClassVar[str] = "https://ads.google.com/"
    docs_url: ClassVar[str] = "https://developers.google.com/google-ads/api/docs/get-started/introduction"
    oauth: ClassVar[OAuthBinding | None] = oauth_binding("google", [ADWORDS_SCOPE], oauth_refresh_token="refresh_token")
    # Every API call needs an OAuth token (scope adwords) and the target customer
    # ID; login-customer-id only when access goes through a manager account.
    # Developer tokens were sunset on 2026-09-09 (the header is now optional and
    # ignored), so they are not asked for: the API access level belongs to the
    # Google Cloud project that owns the platform's OAuth client. Keyword Planner
    # (KeywordPlanIdeaService) is blocked at the Explorer level, so that project
    # needs Basic or Standard access.
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="customer_id",
            label="Identyfikator klienta Google Ads",
            secret=False,
            help=(
                "10 cyfr widocznych w Google Ads obok nazwy konta, np. 123-456-7890 "
                "(myślniki nie są potrzebne)."
            ),
        ),
        CredentialField(
            key="login_customer_id",
            label="Identyfikator konta menedżera (MCC)",
            secret=False,
            required=False,
            help=(
                "Tylko gdy dostęp do konta reklamowego masz przez konto menedżera (MCC): jego 10-cyfrowy "
                "identyfikator, np. 111-222-3333. Bez niego Google odmówi dostępu do konta klienta."
            ),
        ),
        CredentialField(
            key="oauth_refresh_token",
            label="Logowanie kontem Google (token OAuth)",
            secret=True,
            help=(
                "Zapisywany automatycznie po zalogowaniu kontem Google, które ma dostęp do tego konta "
                "Google Ads (zakres adwords). Token programisty nie jest już potrzebny."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = []  # every planned tool is built
    implemented: ClassVar[bool] = True

    def connector_tools(self) -> list[Tool]:
        tags = ["source", "google_ads"]
        return [
            Tool(
                name="google_ads_performance_series",
                description=(
                    "Zwraca wybraną metrykę konta Google Ads albo jednej kampanii w czasie jako szereg "
                    "[{period, value}]. Wejście: metric (cost, clicks, impressions, conversions, "
                    "conversions_value, ctr w %, average_cpc, cost_per_conversion, roas = wartość konwersji / "
                    "koszt), granularity (day, week, month; domyślnie week), start_date i end_date RRRR-MM-DD "
                    "(domyślnie 13 pełnych tygodni albo miesięcy, dla day 30 dni), opcjonalnie campaign_id "
                    "(z google_ads_breakdown). Limity: dane dzienne i tygodniowe do 37 miesięcy wstecz (day "
                    f"maks. {MAX_DAILY_DAYS} dni), miesięczne do 11 lat (starsze w pełnych miesiącach). "
                    "Wyjście: series (dzień RRRR-MM-DD, tydzień = jego poniedziałek, miesiąc RRRR-MM; "
                    "partial: true przy niepełnym okresie), total (metryki sumowalne) albo overall (wskaźniki), "
                    "summary wszystkich metryk i currency (kwoty w walucie konta). Szereg bez punktów partial "
                    "przekaż do calculate_trend."
                ),
                input_schema=SERIES_SCHEMA,
                handler=self._performance_series,
                tags=tags,
            ),
            Tool(
                name="google_ads_breakdown",
                description=(
                    "Zwraca najdroższe kampanie, grupy reklam, słowa kluczowe albo wyszukiwane hasła konta "
                    "Google Ads za okres. Wejście: level (campaign, ad_group, keyword, search_term), start_date "
                    "i end_date RRRR-MM-DD (domyślnie ostatnie 30 dni; do 37 miesięcy wstecz), opcjonalnie "
                    f"campaign_id (tylko ta kampania), limit (1-{MAX_TOP}, domyślnie {DEFAULT_TOP}), compare "
                    "(none, previous_period, previous_year). Wyjście: rows posortowane wg kosztu z cost, "
                    "clicks, impressions, ctr (%), average_cpc, conversions, conversions_value, "
                    "cost_per_conversion, roas i share_of_cost (% kosztu konta lub kampanii), total całego konta "
                    "lub kampanii, rows_total (liczba pozycji z wyświetleniami), a przy compare zmiany kosztu, "
                    "kliknięć, konwersji i wartości (bezwzględne i %). Używaj do znajdowania pozycji, które "
                    "zjadają budżet bez konwersji, oraz źródeł wzrostów i spadków."
                ),
                input_schema=BREAKDOWN_SCHEMA,
                handler=self._breakdown,
                tags=tags,
            ),
            Tool(
                name="google_ads_keyword_volume",
                description=(
                    "Zwraca miesięczną liczbę wyszukiwań podanych fraz w Google z Planera słów kluczowych "
                    f"(do 4 lat wstecz). Wejście: keywords (1-{MAX_KEYWORDS} fraz, każda do "
                    f"{MAX_KEYWORD_CHARS} znaków i {MAX_KEYWORD_WORDS} słów), country (domyślnie PL) albo "
                    "geo_target_id (lokalizacja Google Ads, np. województwo), language (domyślnie język "
                    f"kraju), months (1-{MAX_MONTHS} pełnych miesięcy wstecz, domyślnie {DEFAULT_MONTHS}). "
                    "Wyjście dla każdej frazy: series [{period: RRRR-MM, value}] gotowe do calculate_trend, "
                    "avg_monthly_searches (średnia z całego zakresu months), avg_last_12_months, last_month, "
                    "peak, yoy (ostatni miesiąc i ostatnie "
                    "3 miesiące rok do roku), competition (LOW/MEDIUM/HIGH), competition_index 0-100 "
                    "(konkurencja reklam, nie SEO), stawki za górę strony i średni CPC w walucie konta. Bliskie "
                    "warianty Google łączy w jedną frazę (requested, close_variants); frazy bez danych są w "
                    "missing."
                ),
                input_schema=VOLUME_SCHEMA,
                handler=self._keyword_volume,
                tags=tags,
            ),
            Tool(
                name="google_ads_keyword_ideas",
                description=(
                    "Zwraca pomysły na frazy powiązane z podanymi (Planer słów kluczowych), z wolumenem i "
                    f"dynamiką. Wejście: keywords (1-{MAX_SEEDS} fraz startowych), opcjonalnie page_url "
                    "(strona, z której Google weźmie dodatkowe tematy), country albo geo_target_id, language, "
                    f"limit (1-{MAX_IDEAS}, domyślnie {DEFAULT_IDEAS}). Wyjście: ideas posortowane wg średniej "
                    f"miesięcznej liczby wyszukiwań z ostatnich {IDEA_MONTHS} pełnych miesięcy, z "
                    "last_month_searches, yoy_pct (ostatnie 3 miesiące rok do roku), change_3m_pct (wobec 3 "
                    "poprzednich miesięcy, z sezonowością), competition, competition_index i stawkami za górę "
                    "strony; seed: true przy frazach startowych. Szereg miesięczny wybranych fraz pobierz przez "
                    "google_ads_keyword_volume."
                ),
                input_schema=IDEAS_SCHEMA,
                handler=self._keyword_ideas,
                tags=tags,
            ),
        ]

    # -- access and HTTP ----------------------------------------------------------------------

    def _session(self, ctx: ToolContext) -> _Session:
        values = self.credential_values(ctx)
        customer_id = _customer_id(values.get("customer_id"))
        if customer_id is None:
            raise ToolError(
                f"{self.name}: identyfikator klienta musi mieć 10 cyfr (np. 123-456-7890). Poproś użytkownika o "
                "poprawienie go w zakładce Źródła."
            )
        manager = values.get("login_customer_id")
        login_customer_id = None
        if manager is not None and str(manager).strip():
            login_customer_id = _customer_id(manager)
            if login_customer_id is None:
                raise ToolError(
                    f"{self.name}: identyfikator konta menedżera (MCC) musi mieć 10 cyfr (np. 111-222-3333). "
                    "Poproś użytkownika o poprawienie albo usunięcie go w zakładce Źródła."
                )
        version = api_version()
        return _Session(customer_id, login_customer_id, version, self.access(ctx))

    def _explainer(self, session: _Session, *, planner: bool) -> ErrorExplainer:
        return lambda status, body: _explain(status, body, session, planner=planner)

    def _search(self, session: _Session, query: str, *, count: bool = False, max_pages: int = MAX_PAGES) -> _Report:
        """Rows of a GAQL report, following nextPageToken up to max_pages."""
        body: dict[str, Any] = {"query": query}
        if count:
            body["searchSettings"] = {"returnTotalResultsCount": True}
        report = _Report(rows=[])
        for page in range(max_pages):
            data = self.api.request(
                "POST",
                session.url("/googleAds:search"),
                label=self.name,
                token=session.token,
                json=body,
                headers=session.headers,
                explain=self._explainer(session, planner=False),
            )
            if not isinstance(data, Mapping):
                raise ToolError(f"{self.name}: nieoczekiwana odpowiedź API.")
            report.rows.extend(r for r in _list(data, "results") if isinstance(r, Mapping))
            if page == 0:
                report.total = _int_or_none(data.get("totalResultsCount"))
            next_page = data.get("nextPageToken")
            if not isinstance(next_page, str) or not next_page:
                return report
            body = {**body, "pageToken": next_page}
        report.truncated = True
        return report

    def _plan(self, session: _Session, method: str, body: dict[str, Any]) -> Mapping[str, Any]:
        """One Keyword Planner (KeywordPlanIdeaService) call."""
        data = self.api.request(
            "POST",
            session.url(f":{method}"),
            label=PLANNER_LABEL,
            token=session.token,
            json=body,
            headers=session.headers,
            explain=self._explainer(session, planner=True),
        )
        if not isinstance(data, Mapping):
            raise ToolError(f"{PLANNER_LABEL}: nieoczekiwana odpowiedź API.")
        return data

    def _scope(
        self, session: _Session, window: DateRange, campaign_id: str | None, *, check_campaign: bool = True
    ) -> _Scope:
        """Unsegmented totals of the account or the campaign (whose row proves that it exists).

        check_campaign=False for a comparison period: the current period has already proved that the
        campaign exists, and whether Google returns a row for days before it was created is not
        documented, so no row there means no activity, not a wrong ID.
        """
        if campaign_id:
            fields = ["customer.currency_code", "campaign.id", "campaign.name", *METRIC_FIELDS]
            query = _gaql(fields, "campaign", [_equals_id("campaign.id", campaign_id), _during(window)])
        else:
            fields = ["customer.currency_code", "customer.descriptive_name", *METRIC_FIELDS]
            query = _gaql(fields, "customer", [_during(window)])
        rows = self._search(session, query, max_pages=1).rows
        if campaign_id and check_campaign and not rows:
            raise ToolError(
                f"{self.name}: na koncie {session.account} nie ma kampanii o identyfikatorze {campaign_id}. "
                "Identyfikatory kampanii zwraca google_ads_breakdown z level=campaign."
            )
        totals = _Totals()
        for row in rows:
            totals.add(row.get("metrics"))
        first = rows[0] if rows else {}
        return _Scope(
            totals=totals,
            currency=_currency_code(first),
            account_name=_text(_obj(first, "customer").get("descriptiveName")),
            campaign_name=_text(_obj(first, "campaign").get("name")),
        )

    def _currency(self, session: _Session) -> str | None:
        rows = self._search(session, _gaql(["customer.currency_code"], "customer", []), max_pages=1).rows
        return _currency_code(rows[0]) if rows else None

    # -- google_ads_performance_series ----------------------------------------------------------

    def _performance_series(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        metric = _choice(payload, "metric", METRICS)
        granularity = check_granularity(payload.get("granularity") or "week")
        campaign_id = _campaign_filter(payload)
        today = _today(ctx)
        window, defaulted = _series_window(payload, granularity, today)
        session = self._session(ctx)

        segment, segment_key = SEGMENTS[granularity]
        if campaign_id:
            fields = ["customer.currency_code", "campaign.id", "campaign.name", segment, *METRIC_FIELDS]
            query = _gaql(fields, "campaign", [_equals_id("campaign.id", campaign_id), _during(window)])
        else:
            query = _gaql(["customer.currency_code", segment, *METRIC_FIELDS], "customer", [_during(window)])
        report = self._search(session, query)

        periods: dict[date, _Totals] = {}
        overall = _Totals()
        currency, campaign_name = None, None
        for row in report.rows:
            day = _iso_date(_obj(row, "segments").get(segment_key))
            if day is None:
                continue
            periods.setdefault(period_start(day, granularity), _Totals()).add(row.get("metrics"))
            overall.add(row.get("metrics"))
            currency = currency or _currency_code(row)
            campaign_name = _text(_obj(row, "campaign").get("name")) or campaign_name

        notes = list(window.notes)
        if defaulted:
            notes.append("Domyślny zakres obejmuje tylko pełne okresy; bieżący, niepełny okres pominięto.")
        if not report.rows:
            scope = self._scope(session, window, campaign_id)  # the currency, and: does the campaign exist?
            currency, campaign_name = scope.currency, scope.campaign_name
            notes.append("Brak aktywności reklam (wyświetleń) w tym okresie: wartości są zerowe.")
        if report.truncated:
            notes.append("Odpowiedź API obcięto do pierwszych stron wyników: sumy mogą być niepełne.")

        series: list[dict[str, Any]] = []
        undefined = 0
        for start in all_periods(window, granularity):
            value = periods.get(start, _Totals()).value(metric)
            if value is None:
                undefined += 1
                continue
            point: dict[str, Any] = {"period": period_label(start, granularity), "value": value}
            if is_partial(start, granularity, window):
                point["partial"] = True
            series.append(point)

        data: dict[str, Any] = {"customer_id": session.account}
        if campaign_id:
            data["campaign"] = {"id": campaign_id, "name": campaign_name}
        data.update(
            metric=metric,
            granularity=granularity,
            start_date=window.start.isoformat(),
            end_date=window.end.isoformat(),
            currency=currency,
        )
        if metric == "ctr":
            data["unit"] = "%"
        elif metric == "roas":
            data["unit"] = "wartość konwersji / koszt"
        data["series"] = series
        data["total" if metric in ADDITIVE else "overall"] = overall.value(metric)
        data["summary"] = overall.summary()

        if any(p.get("partial") for p in series):
            notes.append(
                "Punkty partial: true obejmują tylko część dni okresu (ucięte zakresem dat): nie porównuj ich "
                "wprost z pełnymi i pomiń je w calculate_trend."
            )
        if undefined:
            notes.append(
                f"Pominięto okresy bez {DENOMINATORS[metric]} ({undefined}): wskaźnik jest wtedy nieokreślony."
            )
        notes.extend(_report_notes(currency, metric in CONVERSION_METRICS, window, today))
        return source_result(self, url=REPORTS_UI, data=data, notes=notes)

    # -- google_ads_breakdown -----------------------------------------------------------------

    def _breakdown(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        level = _choice(payload, "level", tuple(LEVELS))
        compare = _choice(payload, "compare", COMPARISONS, default="none")
        limit = _int_in(payload, "limit", DEFAULT_TOP, 1, MAX_TOP)
        campaign_id = _campaign_filter(payload)
        today = _today(ctx)
        earliest = _months_back(today, DAILY_MONTHS)
        window = _checked_range(
            payload,
            latest=today - timedelta(days=1),
            earliest=earliest,
            default_days=BREAKDOWN_DAYS,
            max_days=None,
            hint=" (raporty za okres: 37 miesięcy)",
        )
        session = self._session(ctx)

        scope = self._scope(session, window, campaign_id)
        query = _breakdown_query(level, window, campaign_id, limit=limit)
        report = self._search(session, query, count=True, max_pages=1)
        entities = sorted(
            (_entity(level, row) for row in report.rows),
            key=lambda e: (-e.totals.cost_micros, -e.totals.clicks, -e.totals.impressions),
        )[:limit]
        rows = [_row_output(e, scope.totals) for e in entities]

        notes = list(window.notes)
        data: dict[str, Any] = {"customer_id": session.account}
        if scope.account_name:
            data["account_name"] = scope.account_name
        if campaign_id:
            data["campaign"] = {"id": campaign_id, "name": scope.campaign_name}
        data.update(
            level=level,
            start_date=window.start.isoformat(),
            end_date=window.end.isoformat(),
            currency=scope.currency,
            rows_total=report.total if report.total is not None else len(rows),
            total=scope.totals.summary(),
            rows=rows,
        )

        if compare != "none":
            other = window.previous() if compare == "previous_period" else window.year_before()
            if other.start < earliest:
                notes.append(
                    f"Porównanie pominięto: okres {other.start.isoformat()} – {other.end.isoformat()} wykracza "
                    "poza 37 miesięcy danych Google Ads."
                )
            else:
                before = self._scope(session, other, campaign_id, check_campaign=False)
                previous, complete = self._previous_rows(session, level, other, entities, campaign_id)
                for entity, row in zip(entities, rows):
                    found = previous.get(entity.key)
                    row["comparison"] = _changes(entity.totals, found or (_Totals() if complete else None))
                data["comparison"] = {
                    "type": compare,
                    "start_date": other.start.isoformat(),
                    "end_date": other.end.isoformat(),
                    "total": before.totals.summary(),
                    "change": _changes(scope.totals, before.totals),
                }
                if not complete:
                    notes.append(
                        "Części pozycji nie dało się porównać (za dużo wierszy w okresie porównawczym): mają "
                        "previous = null."
                    )

        whole = f"całej kampanii {campaign_id}" if campaign_id else "całego konta (wszystkich typów kampanii)"
        notes.append(
            f"rows: top {len(rows)} wg kosztu spośród {data['rows_total']} pozycji z wyświetleniami; total i "
            f"share_of_cost dotyczą {whole}. ctr w %, roas = wartość konwersji / koszt."
        )
        if level in LEVEL_NOTES:
            notes.append(LEVEL_NOTES[level])
        notes.extend(_report_notes(scope.currency, True, window, today))
        return source_result(self, url=REPORTS_UI, data=data, notes=notes)

    def _previous_rows(
        self,
        session: _Session,
        level: str,
        other: DateRange,
        entities: list[_Entity],
        campaign_id: str | None,
    ) -> tuple[dict[tuple[str | None, ...], _Totals], bool]:
        """The current rows' entities in the comparison period, and whether every match was read."""
        if not entities:
            return {}, True
        spec = LEVELS[level]
        id_sets = [{e.key[i] for e in entities if e.key[i]} for i in range(len(spec.key_fields))]
        if not all(id_sets):
            return {}, False
        conditions = [_id_in(gaql_field, ids) for gaql_field, ids in zip(spec.key_fields, id_sets)]
        query = _breakdown_query(level, other, campaign_id, limit=COMPARISON_ROWS, extra=conditions)
        report = self._search(session, query, max_pages=1)
        found: dict[tuple[str | None, ...], _Totals] = {}
        for row in report.rows:
            entity = _entity(level, row)
            found.setdefault(entity.key, _Totals()).merge(entity.totals)
        return found, len(report.rows) < COMPARISON_ROWS

    # -- google_ads_keyword_volume ---------------------------------------------------------------

    def _keyword_volume(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        keywords = _keywords(payload.get("keywords"), MAX_KEYWORDS)
        location = _location(payload)
        language = _language(payload, location)
        months = _int_in(payload, "months", DEFAULT_MONTHS, 1, MAX_MONTHS)
        first, last = _planner_months(_today(ctx), months)
        session = self._session(ctx)

        currency = self._currency(session)
        body = {
            "keywords": keywords,
            **_targeting(location, language),
            "historicalMetricsOptions": {
                "yearMonthRange": {"start": _year_month(first), "end": _year_month(last)},
                "includeAverageCpc": True,
            },
        }
        data = self._plan(session, "generateKeywordHistoricalMetrics", body)

        entries: list[tuple[int, dict[str, Any]]] = []
        matched: set[str] = set()
        for result in _list(data, "results"):
            text = _text(result.get("text")) if isinstance(result, Mapping) else None
            metrics = _obj(result, "keywordMetrics")
            if not text or not metrics:
                continue
            variants = [v for v in (_text(c) for c in _list(result, "closeVariants")) if v]
            names = {_phrase_key(text), *(_phrase_key(v) for v in variants)}
            requested = [k for k in keywords if _phrase_key(k) in names]
            entry = _keyword_entry(text, metrics, first, last)
            if requested != [text]:
                entry["requested"] = requested
            if variants:
                entry["close_variants"] = variants[:MAX_VARIANTS]
            matched.update(requested)
            entries.append((min((keywords.index(k) for k in requested), default=len(keywords)), entry))
        entries.sort(key=lambda item: item[0])
        missing = [k for k in keywords if k not in matched]

        out: dict[str, Any] = {
            "customer_id": session.account,
            "metric": "monthly_searches",
            "granularity": "month",
            "start_date": first.isoformat(),
            "end_date": _month_end(last).isoformat(),
            "location": location.shown,
            "language": language,
            "network": NETWORK,
            "currency": currency,
            "keywords": [entry for _, entry in entries],
        }
        if missing:
            out["missing"] = missing
        notes = list(PLANNER_NOTES)
        newest = max((e["series"][-1]["period"] for _, e in entries if e["series"]), default=None)
        if newest and newest < f"{last.year:04d}-{last.month:02d}":
            notes.append(f"Google nie udostępnił jeszcze danych za miesiące po {newest}.")
        if missing:
            notes.append(
                "missing: frazy bez danych o wyszukiwaniach (zbyt mały ruch albo brak w tym kraju i języku); "
                "spróbuj krótszej lub popularniejszej formy."
            )
        notes.append(f"Stawki i CPC w walucie konta ({currency or 'nieznana'}), przeliczone z mikrojednostek.")
        notes.append("series można przekazać do calculate_trend; porównuj frazy o podobnej skali wyszukiwań.")
        return source_result(self, url=PLANNER_UI, data=out, notes=notes)

    # -- google_ads_keyword_ideas -----------------------------------------------------------------

    def _keyword_ideas(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        seeds = _keywords(payload.get("keywords"), MAX_SEEDS)
        page_url = _page_url(payload.get("page_url"))
        location = _location(payload)
        language = _language(payload, location)
        limit = _int_in(payload, "limit", DEFAULT_IDEAS, 1, MAX_IDEAS)
        first, last = _planner_months(_today(ctx), IDEA_MONTHS)
        session = self._session(ctx)

        currency = self._currency(session)
        if page_url:
            seed: dict[str, Any] = {"keywordAndUrlSeed": {"url": page_url, "keywords": seeds}}
        else:
            seed = {"keywordSeed": {"keywords": seeds}}
        body = {
            **seed,
            **_targeting(location, language),
            "pageSize": IDEAS_PAGE_SIZE,
            "historicalMetricsOptions": {"yearMonthRange": {"start": _year_month(first), "end": _year_month(last)}},
        }
        data = self._plan(session, "generateKeywordIdeas", body)

        results = [r for r in _list(data, "results") if isinstance(r, Mapping)]
        seed_keys = {_phrase_key(s) for s in seeds}
        ideas: dict[str, dict[str, Any]] = {}
        for result in results:
            text = _text(result.get("text"))
            if not text or _phrase_key(text) in ideas:
                continue
            idea = _idea_entry(text, _obj(result, "keywordIdeaMetrics"), first, last)
            # A seed Google merged into this idea (closeVariants) has no idea of its own
            variants = {_phrase_key(v) for v in (_text(c) for c in _list(result, "closeVariants")) if v}
            if seed_keys & {_phrase_key(text), *variants}:
                idea["seed"] = True
            ideas[_phrase_key(text)] = idea
        ranked = sorted(
            ideas.values(),
            key=lambda i: (i["avg_monthly_searches"] is None, -(i["avg_monthly_searches"] or 0), i["keyword"]),
        )

        out: dict[str, Any] = {"customer_id": session.account, "seed_keywords": seeds}
        if page_url:
            out["page_url"] = page_url
        out.update(
            location=location.shown,
            language=language,
            network=NETWORK,
            start_date=first.isoformat(),
            end_date=_month_end(last).isoformat(),
            currency=currency,
            ideas_total=_int_or_none(data.get("totalSize")),
            ideas_considered=len(results),
            ideas=ranked[:limit],
        )
        notes = [
            f"ideas: top {min(limit, len(ranked))} wg średniej miesięcznej liczby wyszukiwań spośród "
            f"{len(results)} pierwszych propozycji Planera.",
            "yoy_pct: ostatnie 3 miesiące wobec tych samych miesięcy rok wcześniej (bez wpływu sezonu); "
            "change_3m_pct: wobec 3 poprzednich miesięcy (zawiera sezonowość); null: za mało danych.",
            *PLANNER_NOTES,
            f"Stawki w walucie konta ({currency or 'nieznana'}), przeliczone z mikrojednostek.",
        ]
        if not ranked:
            notes.append("Brak pomysłów: spróbuj ogólniejszych fraz startowych albo innego kraju lub języka.")
        return source_result(self, url=PLANNER_UI, data=out, notes=notes)
