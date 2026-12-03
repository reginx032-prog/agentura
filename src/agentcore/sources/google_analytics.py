"""Google Analytics 4 (Data API): the user's own site or shop analytics. Inherited by every agent.

Three read-only tools, each one or two POST {DATA_API}/properties/{id}:runReport calls:
  * ga4_metric_series - one metric over time. GA4 itself groups the days into
    periods (dimensions date / isoYearIsoWeek / yearMonth), so rates and unique
    users of a week or month are right instead of sums of days;
  * ga4_breakdown - top values of one dimension for 1-4 metrics; the change
    comes from a second report over the comparison range filtered to exactly
    those values (one report with two date ranges would cut the previous
    period's rows at the row limit);
  * ga4_compare_periods - totals of the whole property in two date ranges: one
    report with two named dateRanges, GA4 adds the dateRange dimension.

API facts this module relies on (developers.google.com/analytics/devguides/reporting/data/v1, Dec 2026):
  * rows hold dimensionValues/metricValues as strings in request order;
    date = YYYYMMDD, isoYearIsoWeek = YYYYWW (ISO weeks from Monday), yearMonth = YYYYMM;
    engagementRate and sessionKeyEventRate are fractions (0.7239 = 72.39%);
  * rows whose metrics are all 0 are dropped unless keepEmptyRows; periods
    without any events never come back, so gaps are filled here;
  * a rate or an average whose base is 0 comes back as 0 (e.g. averagePurchaseRevenue
    of a day without transactions, kept by keepEmptyRows): each one is requested with
    its base (Metric.base: sessions, transactions) and reported as null there;
  * metricAggregations TOTAL adds a totals row (users de-duplicated, rates
    computed over the whole range, not summed);
  * metadata: currencyCode, timeZone, subjectToThresholding, dataLossFromOtherRow
    (an "(other)" row), samplingMetadatas (samplesReadCount / samplingSpaceSize
    per date range), emptyReason, dataTruncationReasons (since 2026-09:
    dataTruncationType, dataTruncationDate, dataTruncationDateRanges);
  * up to 4 dateRanges; with more than one GA4 adds a dateRange dimension valued
    with each range's name (date_range_N when unnamed);
  * conversions and sessionConversionRate were renamed (May 2024): keyEvents and
    sessionKeyEventRate;
  * errors are {"error": {"code", "message", "status", "details"}}: 400
    INVALID_ARGUMENT, 401 UNAUTHENTICATED, 403 PERMISSION_DENIED (no access to
    the property, or the API disabled in the Cloud project: reason
    SERVICE_DISABLED), 429 RESOURCE_EXHAUSTED (hourly/daily token quotas).

Auth: the Google connection's token (scope analytics.readonly) when the values
carry oauth_refresh_token; otherwise a token minted from the pasted service
account key with the JWT bearer grant (RS256 assertion posted as a form to the
fixed Google token endpoint, never to the token_uri written in the file),
cached per key until 5 minutes before it expires.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from threading import Lock
from typing import Any, ClassVar

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from ..tools import Tool, ToolContext, ToolError
from .accounts import AccountSource, CredentialField, OAuthBinding, oauth_binding
from .api import ApiClient, ErrorExplainer, clip, provider_message, scrub
from .base import source_result
from .credentials import AccessToken
from .periods import (
    DateRange,
    all_periods,
    check_granularity,
    date_range,
    is_partial,
    parse_date,
    period_end,
    period_label,
    period_start,
)

GA4_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
DATA_API = "https://analyticsdata.googleapis.com/v1beta"
# Fixed on purpose: the token_uri inside a pasted key file is never used, so a crafted
# file cannot make us send a signed assertion to another host.
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
REPORTS_UI = "https://analytics.google.com/analytics/web/#/p{property_id}/reports/intelligenthome"

MAX_POINTS = 400  # series points per call (calculate_trend takes at most 400)
DEFAULT_PERIODS = {"day": 90, "week": 26, "month": 13}
DEFAULT_RANGE_DAYS = 28  # breakdown and comparison: GA4's default report range
MAX_RANGE_DAYS = 731
DEFAULT_BREAKDOWN_ROWS = 10
MAX_BREAKDOWN_ROWS = 50
MAX_BREAKDOWN_METRICS = 4
MAX_COMPARE_METRICS = 6
MAX_FILTER_CHARS = 200
SERIES_ROW_LIMIT = 1000  # one row per period, at most MAX_POINTS
PROCESSING_DAYS = 2  # GA4 may need up to 48 h to finish processing a day
TOKEN_LIFETIME = 3600  # seconds; the longest a JWT bearer assertion may ask for
TOKEN_REFRESH_MARGIN = 300  # mint a new token this long before the cached one expires
MAX_CACHED_TOKENS = 256
MAX_KEY_JSON_CHARS = 20_000  # a Google key file has about 2.4 KB


@dataclass(frozen=True)
class Metric:
    label: str  # Polish, for the model
    unit: str  # "count" | "percent" | "seconds" | "currency"
    additive: bool  # sums over periods and rows mean something (users and rates do not add up)
    # The base (denominator) of a rate or an average, requested along with it. GA4 answers 0 when the
    # base is 0 (the average purchase revenue of a day without transactions): undefined, never a real 0.
    # None: a count or a sum, which is 0 where GA4 has no row.
    base: str | None = None


METRICS: dict[str, Metric] = {
    "sessions": Metric("Sesje", "count", True),
    "totalUsers": Metric("Użytkownicy", "count", False),
    "newUsers": Metric("Nowi użytkownicy", "count", True),
    "activeUsers": Metric("Aktywni użytkownicy", "count", False),
    "screenPageViews": Metric("Wyświetlenia stron i ekranów", "count", True),
    "engagedSessions": Metric("Sesje z zaangażowaniem", "count", True),
    "engagementRate": Metric("Współczynnik zaangażowania", "percent", False, base="sessions"),
    "averageSessionDuration": Metric("Średni czas sesji", "seconds", False, base="sessions"),
    "keyEvents": Metric("Zdarzenia kluczowe (konwersje)", "count", True),
    "sessionKeyEventRate": Metric("Odsetek sesji ze zdarzeniem kluczowym", "percent", False, base="sessions"),
    "ecommercePurchases": Metric("Zakupy", "count", True),
    "purchaseRevenue": Metric("Przychód z zakupów", "currency", True),
    "totalRevenue": Metric("Przychód łącznie", "currency", True),
    "averagePurchaseRevenue": Metric("Średnia wartość zakupu", "currency", False, base="transactions"),
}
# Bases requested only to tell an undefined rate from a real 0; never shown to the model
BASE_METRICS: dict[str, Metric] = {"transactions": Metric("Transakcje", "count", True)}
_KNOWN_METRICS: dict[str, Metric] = {**METRICS, **BASE_METRICS}
# Names GA4 renamed in May 2024; the model may still know only these
DEPRECATED_METRICS = {"conversions": "keyEvents", "sessionconversionrate": "sessionKeyEventRate"}

DIMENSIONS: dict[str, str] = {
    "sessionDefaultChannelGroup": "Kanał (domyślna grupa kanałów sesji)",
    "sessionSourceMedium": "Źródło / medium sesji",
    "sessionCampaignName": "Kampania sesji",
    "landingPage": "Strona docelowa",
    "deviceCategory": "Kategoria urządzenia",
    "country": "Kraj",
    "city": "Miasto",
}
TIME_DIMENSIONS = {"day": "date", "week": "isoYearIsoWeek", "month": "yearMonth"}
DEFAULT_BREAKDOWN_METRICS = ("sessions", "engagementRate", "keyEvents")
DEFAULT_COMPARE_METRICS = ("sessions", "totalUsers", "keyEvents", "sessionKeyEventRate", "purchaseRevenue")
BREAKDOWN_COMPARE = ("previous_period", "previous_year", "none")
PERIOD_COMPARE = ("previous_period", "previous_year", "custom")
NOT_SET = ("(not set)", "")
OTHER_ROW = "(other)"

_PROPERTY_ID = re.compile(r"^(?:properties/|p)?([1-9][0-9]{0,19})$")
_SA_EMAIL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._%+-]{0,99}@[A-Za-z0-9.-]{1,200}\.gserviceaccount\.com$")
_KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_TIME_ZONE = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}$")
_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"

THRESHOLD_NOTE = (
    "GA4 zastosował progi danych (np. przy Google Signals lub małej liczbie użytkowników): część wartości może "
    "być ukryta, a sumy zaniżone."
)
OTHER_ROW_NOTE = (
    "GA4 zgrupował część wartości w wierszu „(other)” (za dużo unikalnych wartości): szczegółowe wiersze są "
    "niepełne; krótszy zakres dat zmniejsza ten efekt."
)
RECENT_NOTE = "GA4 przetwarza dane do 48 godzin: wartości za ostatnie 1-2 dni mogą jeszcze wzrosnąć."
PARTIAL_NOTE = (
    "Punkty z partial=true obejmują tylko część okresu (brzeg zakresu dat) albo ostatnie dni, które GA4 jeszcze "
    "przetwarza (do 48 godzin): nie czytaj ich niższej wartości jako spadku; calculate_trend je pomija."
)
TREND_NOTE = "Do calculate_trend przekaż punkty series jako {period, value}."
WEEK_NOTE = "Tygodnie są tygodniami ISO (od poniedziałku); period to data poniedziałku."
USERS_NOTE = (
    "Użytkownicy z kolejnych okresów nie sumują się (ten sam użytkownik wraca); range_value to liczba unikalnych "
    "użytkowników całego zakresu."
)
ROW_USERS_NOTE = "Użytkownicy z wierszy nie sumują się do totals (ten sam użytkownik bywa w kilku wierszach)."
POINTS_NOTE = "Dla wskaźników w % change to różnica w punktach procentowych, a change_pct to zmiana względna."
NEW_NOTE = (
    "new=true: wartości nie było w okresie porównawczym (albo GA4 ukrył ją progami); liczniki i sumy przyjęto "
    "jako 0, a wskaźniki i średnie są puste (null)."
)
KEY_EVENTS_NOTE = (
    "keyEvents liczy wszystkie zdarzenia kluczowe (sesja może mieć ich kilka, purchase też bywa kluczowe): nie "
    "dodawaj go do ecommercePurchases; odsetek sesji z konwersją to sessionKeyEventRate. Oznaczenie zdarzenia jako "
    "kluczowego działa od chwili zmiany, bez przeliczania historii: skok w trendzie może wynikać z ustawień GA4."
)
UNDEFINED_NOTE = (
    "null przy wskaźniku lub średniej oznacza, że nie było jego podstawy (sesji albo transakcji): wartość jest "
    "nieokreślona, a nie równa 0."
)
RATE_RANKING_NOTE = (
    "Ranking wg wskaźnika lub średniej ({metric}): na górze mogą być wartości z bardzo małym ruchem; by "
    "uszeregować wg ruchu, podaj najpierw sessions."
)
# ResponseMetaData.dataTruncationReasons (Data API, since 2026-09): types that can hit this connector's metrics
TRUNCATION_KINDS: dict[str, str] = {
    "DATA_TRUNCATION_TYPE_PROPERTY": "zapytanie sięga danych starszych niż okres ich przechowywania w usłudze",
    "DATA_TRUNCATION_TYPE_DATE_RANGE": "GA4 nie obsłużył w pełni zakresu dat",
    "DATA_TRUNCATION_TYPE_EVENT_SCOPED_ECOMMERCE_METRICS": "metryki e-commerce mają dane dopiero od pewnej daty",
    "DATA_TRUNCATION_TYPE_ITEM_SCOPED_ECOMMERCE_METRICS": "metryki e-commerce mają dane dopiero od pewnej daty",
    "DATA_TRUNCATION_TYPE_GOOGLE_ADS": "dane Google Ads są przechowywane 36 miesięcy",
}
MAX_TRUNCATION_NOTES = 3
NOT_SET_NOTE = "„(not set)” to sesje bez tej informacji (np. bez parametrów UTM albo nieprzypisane)."
OTHER_COMPARE_NOTE = "Wiersza „(other)” nie porównano z okresem porównawczym (to zbiorczy wiersz GA4)."
YOY_NOTE = (
    "Porównanie rok do roku dotyczy tych samych dat kalendarzowych: dni tygodnia i terminy świąt mogą się różnić."
)
FILTER_HINT = (
    "value z rows możesz podać jako filter_value (filter_dimension = dimension) w ga4_metric_series, by zobaczyć "
    "trend tej wartości."
)


@dataclass(frozen=True)
class _ServiceAccount:
    client_email: str
    key_id: str | None
    private_key: rsa.RSAPrivateKey = field(repr=False)


@dataclass(frozen=True)
class _Auth:
    token: AccessToken
    via: str  # "oauth" | "service_account"
    cache_key: str | None = None  # the service account's entry in the token cache


@dataclass(frozen=True)
class _Report:
    """One runReport answer: rows as (dimension values, {metric: number})."""

    rows: list[tuple[list[str], dict[str, float | int | None]]]
    totals: dict[str, float | int | None]
    row_count: int | None
    metadata: Mapping[str, Any]
    dimensions: list[str]


Value = float | int | None


class GA4Source(AccountSource):
    id: ClassVar[str] = "ga4"
    name: ClassVar[str] = "Google Analytics 4"
    description: ClassVar[str] = (
        "Własne dane analityczne strony lub sklepu z Google Analytics 4: sesje, użytkownicy, odsłony, "
        "zaangażowanie, zdarzenia kluczowe (konwersje) i przychód w czasie, ranking kanałów, kampanii, stron "
        "docelowych, urządzeń i lokalizacji ze zmianą do poprzedniego okresu lub roku oraz porównanie dwóch "
        "zakresów dat. Używaj, gdy trzeba sprawdzić, czy trend rynkowy lub kampania przekłada się na ruch "
        "i sprzedaż marki. "
        "Ograniczenia: dane tylko od wdrożenia GA4 (bez Universal Analytics), ostatnie 1-2 dni są niepełne, przy "
        "małych liczbach GA4 ukrywa część danych (progi), duże raporty bywają próbkowane; bez podłączonego konta "
        "poproś o eksport (CSV)."
    )
    capabilities: ClassVar[list[str]] = [
        "Sesje, użytkownicy, odsłony, zaangażowanie, zdarzenia kluczowe (konwersje) i przychód w czasie: "
        "dzień, tydzień, miesiąc",
        "Ranking kanałów, źródeł/mediów, kampanii UTM, stron docelowych, urządzeń, krajów i miast ze zmianą "
        "do poprzedniego okresu lub roku",
        "Porównanie wyników całej usługi w dwóch zakresach dat (np. rok do roku)",
        "Szeregi gotowe do calculate_trend z oznaczeniem niepełnych okresów, progów danych i próbkowania",
    ]
    homepage: ClassVar[str] = "https://analytics.google.com/"
    docs_url: ClassVar[str] = "https://developers.google.com/analytics/devguides/reporting/data/v1"
    oauth: ClassVar[OAuthBinding | None] = oauth_binding("google", [GA4_SCOPE], oauth_refresh_token="refresh_token")
    # Data API needs the numeric property ID plus an OAuth token (scope
    # analytics.readonly) from either a user login or a service account.
    credential_fields: ClassVar[list[CredentialField]] = [
        CredentialField(
            key="property_id",
            label="Identyfikator usługi GA4 (Property ID)",
            secret=False,
            help=(
                "Liczba z Administracja → Ustawienia usługi → Szczegóły usługi, np. 123456789 (można też wkleić "
                "properties/123456789). To nie jest identyfikator pomiaru G-XXXXXXXXXX."
            ),
        ),
        CredentialField(
            key="oauth_refresh_token",
            label="Logowanie kontem Google (token OAuth)",
            secret=True,
            required=False,
            group="google_auth",
            help=(
                "Zapisywany automatycznie po zalogowaniu kontem Google, które ma dostęp do tej usługi GA4 "
                "(zakres analytics.readonly, tylko odczyt). Wystarczy to albo klucz konta usługi."
            ),
        ),
        CredentialField(
            key="service_account_json",
            label="Klucz JSON konta usługi Google Cloud",
            secret=True,
            required=False,
            group="google_auth",
            help=(
                "Alternatywa dla logowania: cała zawartość pliku JSON klucza konta usługi (type service_account) "
                "z projektu Google Cloud z włączonym Google Analytics Data API. Adres e-mail konta usługi "
                "(client_email) dodaj w GA4 (Administracja → Zarządzanie dostępem do usługi) z rolą do odczytu "
                "(Viewer) lub wyższą."
            ),
        ),
    ]
    planned_tools: ClassVar[list[str]] = []
    implemented: ClassVar[bool] = True

    def __init__(self, api: ApiClient | None = None, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(api)
        self._clock = clock  # wall clock: JWT iat/exp and token expiry (tests pass a fake)
        self._token_cache: dict[str, tuple[AccessToken, float]] = {}  # sha256 of the key file -> (token, expires at)
        self._token_lock = Lock()

    def connector_tools(self) -> list[Tool]:
        return [
            Tool(
                name="ga4_metric_series",
                description=(
                    "Zwraca jedną metrykę Google Analytics 4 w czasie jako szereg dzienny, tygodniowy lub miesięczny "
                    "gotowy do calculate_trend. Wejście: metric (sessions, totalUsers, newUsers, activeUsers, "
                    "screenPageViews, engagedSessions, engagementRate, averageSessionDuration, keyEvents = "
                    "konwersje, sessionKeyEventRate, ecommercePurchases, purchaseRevenue, totalRevenue, "
                    "averagePurchaseRevenue), granularity (day domyślnie, week = tydzień ISO od poniedziałku, "
                    "month), start_date i end_date RRRR-MM-DD (domyślnie 90 dni do wczoraj, 26 pełnych tygodni albo 13 "
                    "pełnych miesięcy z danymi już przetworzonymi), opcjonalnie filter_dimension i filter_value, by "
                    "liczyć tylko jeden kanał, "
                    "źródło/medium, kampanię, stronę docelową, urządzenie, kraj lub miasto (dokładna wartość, np. z "
                    "ga4_breakdown). Wyjście: series [{period, value, partial?}], total dla metryk sumowalnych albo "
                    "range_value (wskaźnik lub unikalni użytkownicy całego zakresu), unit (% lub s) albo currency. "
                    "Tygodnie i miesiące liczy GA4, więc wskaźniki i użytkownicy są poprawni; punkt partial obejmuje "
                    "tylko część okresu albo dni jeszcze przetwarzane (calculate_trend go pomija). "
                    f"Maks. {MAX_POINTS} punktów."
                ),
                input_schema=SERIES_SCHEMA,
                handler=self._metric_series,
                tags=["source", "ga4"],
            ),
            Tool(
                name="ga4_breakdown",
                description=(
                    "Zwraca ranking wartości jednego wymiaru Google Analytics 4 (kanały, źródła/media, kampanie, "
                    "strony docelowe, urządzenia, kraje, miasta) dla 1-4 metryk ze zmianą do okresu porównawczego. "
                    "Wejście: dimension, metrics (1-4 z listy jak w ga4_metric_series; domyślnie sessions, "
                    "engagementRate, keyEvents; sortowanie malejąco wg pierwszej), start_date i end_date (domyślnie "
                    "ostatnie 28 dni z danymi już przetworzonymi, do 3 dni temu), compare (previous_period domyślnie, "
                    "previous_year, none), limit "
                    f"1-{MAX_BREAKDOWN_ROWS} (domyślnie {DEFAULT_BREAKDOWN_ROWS}). Wyjście: rows [{{value, metrics, "
                    "share_pct, previous, change, change_pct, new?}}], totals całej usługi w okresie i row_count "
                    "(liczba wszystkich wartości). Wskaźniki są w %, a ich change w punktach procentowych. value "
                    "możesz podać jako filter_value w ga4_metric_series."
                ),
                input_schema=BREAKDOWN_SCHEMA,
                handler=self._breakdown,
                tags=["source", "ga4"],
            ),
            Tool(
                name="ga4_compare_periods",
                description=(
                    "Porównuje sumy i wskaźniki całej usługi Google Analytics 4 w dwóch zakresach dat, na przykład "
                    f"rok do roku. Wejście: metrics (1-{MAX_COMPARE_METRICS} z listy jak w ga4_metric_series; "
                    "domyślnie sessions, totalUsers, keyEvents, sessionKeyEventRate, purchaseRevenue), start_date i "
                    "end_date (domyślnie ostatnie 28 dni z danymi już przetworzonymi, do 3 dni temu), compare: "
                    "previous_period (domyślnie, tyle samo "
                    "dni tuż przed), previous_year (te same daty rok wcześniej) albo custom z compare_start_date i "
                    "compare_end_date. Wyjście: results [{metric, value, previous, change, change_pct}] i oba "
                    "zakresy dat; wskaźniki są w %, a ich change w punktach procentowych."
                ),
                input_schema=COMPARE_SCHEMA,
                handler=self._compare_periods,
                tags=["source", "ga4"],
            ),
        ]

    # -- ga4_metric_series ------------------------------------------------------

    def _metric_series(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        metric = _metric_name(payload.get("metric"), "metric")
        raw_granularity = payload.get("granularity")
        granularity = check_granularity(
            (raw_granularity.strip().lower() if isinstance(raw_granularity, str) else raw_granularity) or "day"
        )
        selection = _series_filter(payload)
        latest = _today(ctx) - timedelta(days=1)
        settled = _settled(ctx)
        rng = _series_range(payload, granularity, latest, settled)
        property_id, auth = self._connect(ctx)

        time_dimension = TIME_DIMENSIONS[granularity]
        requested = _with_bases([metric])
        body: dict[str, Any] = {
            "dateRanges": [_range_json(rng)],
            "dimensions": [{"name": time_dimension}],
            "metrics": [{"name": m} for m in requested],
            "orderBys": [{"dimension": {"dimensionName": time_dimension}}],
            # A day whose count is 0 is a real 0, not a gap; a rate whose base is 0 becomes None in _parse_report
            "keepEmptyRows": True,
            "metricAggregations": ["TOTAL"],
            "limit": SERIES_ROW_LIMIT,
        }
        if selection is not None:
            body["dimensionFilter"] = _filter_expression(*selection)
        report = self._run_report(property_id, body, requested, auth)

        values: dict[date, float | int] = {}
        for dims, metric_values in report.rows:
            start = _period_from_dimension(dims[0] if dims else None, granularity)
            value = metric_values.get(metric)
            if start is not None and value is not None:
                values[start] = value
        series, series_notes = _build_series(
            values, metric, granularity, rng, settled=settled, filtered=selection is not None
        )

        data: dict[str, Any] = {
            "metric": metric,
            "label": METRICS[metric].label,
            "granularity": granularity,
            "start_date": rng.start.isoformat(),
            "end_date": rng.end.isoformat(),
        }
        if selection is not None:
            data["filter"] = {"dimension": selection[0], "value": selection[1]}
        unit, currency, zone = _unit(metric), _currency([metric], report.metadata), _time_zone(report.metadata)
        if unit:
            data["unit"] = unit
        if currency:
            data["currency"] = currency
        if zone:
            data["time_zone"] = zone
        data["series"] = series
        if series and METRICS[metric].additive:
            data["total"] = _rounded(sum(p["value"] for p in series), metric)
        elif series and report.totals.get(metric) is not None:
            data["range_value"] = report.totals[metric]

        notes = [*rng.notes, *series_notes, *_metadata_notes(report.metadata)]
        if not series and report.metadata.get("emptyReason"):
            notes.append(f"Powód pustego raportu wg GA4: {clip(str(report.metadata['emptyReason']), 120)}")
        if any(p.get("partial") for p in series):
            notes.append(PARTIAL_NOTE)
        if granularity == "week":
            notes.append(WEEK_NOTE)
        if METRICS[metric].unit == "count" and not METRICS[metric].additive:
            notes.append(USERS_NOTE)
        notes += _metric_notes([metric])
        notes += _common_notes(rng, latest, currency)
        if series:
            notes.append(TREND_NOTE)
        return source_result(self, url=_ui_url(property_id), data=data, notes=_unique(notes))

    # -- ga4_breakdown ----------------------------------------------------------

    def _breakdown(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        dimension = _choice(payload.get("dimension"), DIMENSIONS, "dimension")
        metrics = _metric_names(payload.get("metrics"), DEFAULT_BREAKDOWN_METRICS, MAX_BREAKDOWN_METRICS)
        limit = _limit(payload.get("limit"))
        compare = _choice(payload.get("compare") or "previous_period", BREAKDOWN_COMPARE, "compare")
        latest = _today(ctx) - timedelta(days=1)
        rng = _report_range(payload, latest, _settled(ctx))
        other = None if compare == "none" else _comparison_range(payload, rng, compare, latest)
        property_id, auth = self._connect(ctx)
        requested = _with_bases(metrics)

        current = self._run_report(
            property_id,
            {
                "dateRanges": [_range_json(rng)],
                "dimensions": [{"name": dimension}],
                "metrics": [{"name": m} for m in requested],
                "orderBys": [{"metric": {"metricName": metrics[0]}, "desc": True}],
                "metricAggregations": ["TOTAL"],
                "limit": limit,
            },
            requested,
            auth,
        )
        rows = [(dims[0] if dims else "", values) for dims, values in current.rows][:limit]
        notes = [*rng.notes, *_metadata_notes(current.metadata)]

        previous: dict[str, dict[str, Value]] | None = None
        if other is not None:
            previous = {}
            compared = [value for value, _ in rows if value != OTHER_ROW]
            expression = _values_filter(dimension, compared)
            if expression is not None:
                before = self._run_report(
                    property_id,
                    {
                        "dateRanges": [_range_json(other)],
                        "dimensions": [{"name": dimension}],
                        "metrics": [{"name": m} for m in requested],
                        "dimensionFilter": expression,
                        "keepEmptyRows": True,
                        "limit": len(compared) + 5,
                    },
                    requested,
                    auth,
                )
                previous = {dims[0]: values for dims, values in before.rows if dims}
                notes += _metadata_notes(before.metadata)

        out_rows = [_breakdown_row(value, values, metrics, current.totals, previous) for value, values in rows]
        data: dict[str, Any] = {
            "dimension": dimension,
            "dimension_label": DIMENSIONS[dimension],
            "metrics": metrics,
            "start_date": rng.start.isoformat(),
            "end_date": rng.end.isoformat(),
            "compare": compare,
        }
        if other is not None:
            data["comparison_start_date"] = other.start.isoformat()
            data["comparison_end_date"] = other.end.isoformat()
        units = {m: _unit(m) for m in metrics if _unit(m)}
        if units:
            data["units"] = units
        currency = _currency(metrics, current.metadata)
        if currency:
            data["currency"] = currency
        data["rows"] = out_rows
        if current.totals:
            data["totals"] = {m: current.totals.get(m) for m in metrics}
        row_count = current.row_count if current.row_count is not None else len(rows)
        data["row_count"] = row_count

        if not rows:
            reason = current.metadata.get("emptyReason")
            notes.append(
                "GA4 nie zwrócił żadnych wierszy w tym zakresie"
                + (f" (powód wg GA4: {clip(str(reason), 120)})" if reason else "")
                + ": sprawdź zakres dat i czy usługa zbiera dane."
            )
        if row_count > len(rows):
            notes.append(
                f"Pokazano {len(rows)} z {row_count} wartości wymiaru {dimension} (malejąco wg {metrics[0]}); "
                f"więcej wierszy: limit do {MAX_BREAKDOWN_ROWS}."
            )
        if any("share_pct" in r for r in out_rows):
            notes.append(f"share_pct: udział wiersza w {metrics[0]} całej usługi (totals).")
        if METRICS[metrics[0]].base is not None and len(rows) > 1:
            notes.append(RATE_RANKING_NOTE.format(metric=metrics[0]))
        if any(r["value"] in NOT_SET for r in out_rows):
            notes.append(NOT_SET_NOTE)
        if other is not None and any(r["value"] == OTHER_ROW for r in out_rows):
            notes.append(OTHER_COMPARE_NOTE)
        if any(r.get("new") for r in out_rows):
            notes.append(NEW_NOTE)
        if any(_undefined_in_row(r) for r in out_rows):
            notes.append(UNDEFINED_NOTE)
        if other is not None and any(METRICS[m].unit == "percent" for m in metrics):
            notes.append(POINTS_NOTE)
        if any(METRICS[m].unit == "count" and not METRICS[m].additive for m in metrics):
            notes.append(ROW_USERS_NOTE)
        if compare == "previous_year":
            notes.append(YOY_NOTE)
        notes += _metric_notes(metrics)
        notes += _common_notes(rng, latest, currency)
        if rows:
            notes.append(FILTER_HINT)
        return source_result(self, url=_ui_url(property_id), data=data, notes=_unique(notes))

    # -- ga4_compare_periods ----------------------------------------------------

    def _compare_periods(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        metrics = _metric_names(payload.get("metrics"), DEFAULT_COMPARE_METRICS, MAX_COMPARE_METRICS)
        explicit = bool(payload.get("compare_start_date") or payload.get("compare_end_date"))
        default = "custom" if explicit else "previous_period"
        compare = _choice(payload.get("compare") or default, PERIOD_COMPARE, "compare")
        if explicit and compare != "custom":
            raise ToolError("compare_start_date i compare_end_date podaj tylko razem z compare='custom'.")
        latest = _today(ctx) - timedelta(days=1)
        rng = _report_range(payload, latest, _settled(ctx))
        other = _comparison_range(payload, rng, compare, latest)
        property_id, auth = self._connect(ctx)
        requested = _with_bases(metrics)

        report = self._run_report(
            property_id,
            {
                # Named ranges: GA4 labels each row's dateRange dimension with these names
                "dateRanges": [_range_json(rng, "current"), _range_json(other, "previous")],
                "metrics": [{"name": m} for m in requested],
                "keepEmptyRows": True,
            },
            requested,
            auth,
        )
        by_range = _rows_by_date_range(report)
        current, before = by_range.get("current"), by_range.get("previous")
        results = []
        for m in metrics:
            value, prev = _range_value(current, m), _range_value(before, m)
            results.append(
                {
                    "metric": m,
                    "label": METRICS[m].label,
                    "value": value,
                    "previous": prev,
                    "change": _difference(value, prev),
                    "change_pct": _percent_change(value, prev),
                }
            )

        data: dict[str, Any] = {
            "metrics": metrics,
            "start_date": rng.start.isoformat(),
            "end_date": rng.end.isoformat(),
            "compare": compare,
            "comparison_start_date": other.start.isoformat(),
            "comparison_end_date": other.end.isoformat(),
        }
        units = {m: _unit(m) for m in metrics if _unit(m)}
        if units:
            data["units"] = units
        currency = _currency(metrics, report.metadata)
        if currency:
            data["currency"] = currency
        data["results"] = results

        notes = [*rng.notes, *_metadata_notes(report.metadata)]
        for name, values in (("bieżącego", current), ("porównawczego", before)):
            if values is None:
                notes.append(
                    f"GA4 nie zwrócił danych dla zakresu {name}: liczniki i sumy przyjęto jako 0, a wskaźniki "
                    "i średnie są puste (null)."
                )
        if any(
            METRICS[r["metric"]].base is not None
            and ((r["value"] is None and current is not None) or (r["previous"] is None and before is not None))
            for r in results
        ):
            notes.append(UNDEFINED_NOTE)
        if any(METRICS[m].unit == "percent" for m in metrics):
            notes.append(POINTS_NOTE)
        if compare == "previous_year":
            notes.append(YOY_NOTE)
        notes += _metric_notes(metrics)
        if other.days != rng.days:
            notes.append(
                f"Zakresy mają różną długość ({rng.days} i {other.days} dni): porównuj raczej wskaźniki niż sumy."
            )
        notes += _common_notes(rng, latest, currency)
        return source_result(self, url=_ui_url(property_id), data=data, notes=_unique(notes))

    # -- Credentials, tokens and the API ----------------------------------------

    def _connect(self, ctx: ToolContext) -> tuple[str, _Auth]:
        """This run's user's property and a token for it; ToolError (Polish) when either is missing."""
        values = self.credential_values(ctx)
        property_id = _property_id(values.get("property_id"), self.name)
        return property_id, self._auth(ctx, values)

    def _auth(self, ctx: ToolContext, values: Mapping[str, str]) -> _Auth:
        key_file = values.get("service_account_json") or ""
        if _filled(values.get("oauth_refresh_token")):
            try:
                return _Auth(self.access(ctx), "oauth")
            except ToolError:
                if not key_file.strip():
                    raise
                # The Google connection does not work right now, but the user also pasted a key: use it
        return self._service_account_auth(key_file)

    def _service_account_auth(self, key_file: str) -> _Auth:
        cache_key = hashlib.sha256(key_file.encode("utf-8", "surrogatepass")).hexdigest()
        token = self._cached_token(cache_key)
        if token is None:
            account = _service_account(key_file, self.name)
            token, lifetime = self._mint_token(account)
            self._remember_token(cache_key, token, lifetime)
        return _Auth(token, "service_account", cache_key)

    def _mint_token(self, account: _ServiceAccount) -> tuple[AccessToken, float]:
        """Exchange a signed JWT for an access token (OAuth 2.0 JWT bearer grant, form-encoded)."""
        assertion = _jwt_assertion(account, int(self._clock()))
        try:
            # ApiClient.request sends JSON only; its client still brings the timeouts, the injected
            # transport and no redirects (a redirect would carry the assertion elsewhere).
            response = self.api.client.post(TOKEN_URL, data={"grant_type": JWT_BEARER_GRANT, "assertion": assertion})
        except httpx.TimeoutException:
            raise ToolError(
                f"{self.name}: logowanie kontem usługi Google nie odpowiada (przekroczony czas). Spróbuj później."
            ) from None
        except httpx.HTTPError as e:
            raise ToolError(f"{self.name}: błąd połączenia z logowaniem Google ({type(e).__name__}).") from None
        status = response.status_code
        if 300 <= status < 400:
            raise ToolError(f"{self.name}: nieoczekiwane przekierowanie przy logowaniu kontem usługi (HTTP {status}).")
        body = _json_or_none(response)
        if status >= 400:
            raise ToolError(clip(_token_error(self.name, status, body, [assertion])))
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise ToolError(f"{self.name}: logowanie Google zwróciło odpowiedź bez tokenu dostępu. Spróbuj później.")
        return AccessToken(token=token.strip()), float(_lifetime(body.get("expires_in")))

    def _cached_token(self, cache_key: str) -> AccessToken | None:
        with self._token_lock:
            entry = self._token_cache.get(cache_key)
            if entry is not None and self._clock() < entry[1] - TOKEN_REFRESH_MARGIN:
                return entry[0]
        return None

    def _remember_token(self, cache_key: str, token: AccessToken, lifetime: float) -> None:
        if lifetime <= TOKEN_REFRESH_MARGIN:
            return  # would be stale at once: use it for this call only
        now = self._clock()
        with self._token_lock:
            self._token_cache = {
                k: v for k, v in self._token_cache.items() if now < v[1] - TOKEN_REFRESH_MARGIN
            }
            self._token_cache[cache_key] = (token, now + lifetime)
            while len(self._token_cache) > MAX_CACHED_TOKENS:
                del self._token_cache[min(self._token_cache, key=lambda k: self._token_cache[k][1])]

    def _forget_token(self, cache_key: str) -> None:
        with self._token_lock:
            self._token_cache.pop(cache_key, None)

    def _run_report(self, property_id: str, body: dict[str, Any], metrics: list[str], auth: _Auth) -> _Report:
        data = self.api.request(
            "POST",
            f"{DATA_API}/properties/{property_id}:runReport",
            label=self.name,
            token=auth.token,
            json=body,
            explain=self._explainer(property_id, auth),
        )
        return _parse_report(data, metrics, self.name)

    def _explainer(self, property_id: str, auth: _Auth) -> ErrorExplainer:
        """Clearer Polish messages for the Data API's errors (None: ApiClient's generic one)."""
        service_account = auth.via == "service_account"
        name = self.name

        def explain(status: int, body: Any) -> str | None:
            detail = provider_message(body) or ""
            reasons = _error_reasons(body)
            said = f" Komunikat GA4: {clip(detail, 120)}" if detail else ""
            if status == 401:
                if auth.cache_key:
                    self._forget_token(auth.cache_key)  # the next call mints a fresh one
                    return (
                        f"{name}: Google odrzucił token konta usługi (HTTP 401). Spróbuj ponownie; jeśli błąd się "
                        "powtórzy, konto usługi lub jego klucz wyłączono: poproś o nowy klucz JSON w zakładce Źródła."
                    )
                return (
                    f"{name}: Google odrzucił token połączonego konta (HTTP 401). Poproś użytkownika o ponowne "
                    "połączenie konta Google w zakładce Źródła."
                )
            if status == 403:
                if reasons & {"SERVICE_DISABLED", "accessNotConfigured"} or "has not been used in project" in detail:
                    if service_account:
                        return (
                            f"{name}: w projekcie Google Cloud konta usługi nie włączono Google Analytics Data API "
                            "(HTTP 403). Włącz je w konsoli Google Cloud (Interfejsy API i usługi) i spróbuj ponownie."
                        )
                    return (
                        f"{name}: w projekcie Google Cloud platformy nie włączono Google Analytics Data API "
                        "(HTTP 403). Przekaż to administratorowi platformy."
                    )
                scope_missing = "insufficient authentication scopes" in detail.lower()
                if "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons or scope_missing:
                    return (
                        f"{name}: połączone konto Google nie zezwoliło na odczyt Google Analytics (zakres "
                        "analytics.readonly). Poproś o ponowne połączenie konta Google i zaakceptowanie dostępu."
                    )
                who = "konto usługi" if service_account else "połączone konto Google"
                fix = (
                    "Dodaj adres client_email z klucza w GA4 (Administracja → Zarządzanie dostępem do usługi) "
                    "z rolą co najmniej Viewer."
                    if service_account
                    else "Nadaj temu kontu w GA4 rolę co najmniej Viewer albo popraw identyfikator w zakładce Źródła."
                )
                return (
                    f"{name}: {who} nie ma dostępu do usługi GA4 {property_id} albo taka usługa nie istnieje "
                    f"(HTTP 403). {fix}"
                )
            if status == 404:
                return (
                    f"{name}: nie znaleziono usługi GA4 {property_id} (HTTP 404). Sprawdź identyfikator usługi "
                    "(Property ID) w zakładce Źródła."
                )
            if status == 400:
                return (
                    f"{name}: GA4 odrzucił zapytanie (HTTP 400).{said} Sprawdź Property ID {property_id} "
                    "i wybrane metryki."
                )
            if status == 429:
                return (
                    f"{name}: wyczerpany limit zapytań GA4 Data API dla tej usługi (HTTP 429, limity tokenów na "
                    "godzinę i dobę). Spróbuj później, skróć zakres dat albo ogranicz liczbę wywołań."
                )
            return None

        return explain


# -- Input --------------------------------------------------------------------


def _today(ctx: ToolContext) -> date:
    return ctx.today or date.today()


def _settled(ctx: ToolContext) -> date:
    """The last day GA4 has surely finished processing (it may need up to 48 hours after a day ends)."""
    return _today(ctx) - timedelta(days=PROCESSING_DAYS + 1)


def _filled(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _shown(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:59] + "…"


def _choice(value: Any, allowed: Iterable[str], field_name: str) -> str:
    """One of the allowed names, matched without regard to case; ToolError listing them otherwise."""
    options = list(allowed)
    if isinstance(value, str):
        wanted = value.strip().lower()
        for option in options:
            if option.lower() == wanted:
                return option
    raise ToolError(f"{field_name}: nieobsługiwana wartość {_shown(value)}. Wybierz jedną z: {', '.join(options)}.")


def _metric_name(value: Any, field_name: str) -> str:
    if isinstance(value, str) and value.strip().lower() in DEPRECATED_METRICS:
        replacement = DEPRECATED_METRICS[value.strip().lower()]
        raise ToolError(
            f"{field_name}: metryka {value.strip()} została w GA4 wycofana (konwersje to teraz zdarzenia kluczowe); "
            f"użyj {replacement}."
        )
    return _choice(value, METRICS, field_name)


def _metric_names(value: Any, default: Iterable[str], maximum: int) -> list[str]:
    if value is None:
        return list(default)
    if isinstance(value, str):
        value = [part for part in value.split(",") if part.strip()]
    if not isinstance(value, list) or not value:
        raise ToolError(f"metrics: podaj listę 1-{maximum} metryk, np. ['sessions', 'keyEvents'].")
    names: list[str] = []
    for item in value:
        name = _metric_name(item, "metrics")
        if name not in names:
            names.append(name)
    if len(names) > maximum:
        raise ToolError(f"metrics: maks. {maximum} metryk w jednym wywołaniu (podano {len(names)}).")
    return names


def _with_bases(metrics: list[str]) -> list[str]:
    """The metrics to request: the chosen ones, then the bases of their rates and averages (GA4 allows 10)."""
    names = list(metrics)
    for name in metrics:
        base = METRICS[name].base
        if base is not None and base not in names:
            names.append(base)
    return names


def _limit(value: Any) -> int:
    if value is None:
        return DEFAULT_BREAKDOWN_ROWS
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_BREAKDOWN_ROWS:
        raise ToolError(
            f"limit: podaj liczbę całkowitą od 1 do {MAX_BREAKDOWN_ROWS} (domyślnie {DEFAULT_BREAKDOWN_ROWS})."
        )
    return value


def _series_filter(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """(dimension, exact value) of an optional series filter. The value only ever goes into the JSON body."""
    dimension, value = payload.get("filter_dimension"), payload.get("filter_value")
    if not dimension and (value is None or value == ""):
        return None
    if not dimension or not _filled(value):
        raise ToolError(
            "Filtr wymaga obu pól: filter_dimension (np. sessionDefaultChannelGroup) i filter_value (dokładna "
            "wartość, np. 'Organic Search'). Pomiń oba, by liczyć całą usługę."
        )
    name = _choice(dimension, DIMENSIONS, "filter_dimension")
    text = value.strip()
    if len(text) > MAX_FILTER_CHARS:
        raise ToolError(f"filter_value jest za długie (maks. {MAX_FILTER_CHARS} znaków).")
    return name, text


def _property_id(raw: Any, label: str) -> str:
    """The numeric property ID ("123", "properties/123" and "p123" accepted). Only digits ever reach a URL."""
    text = raw.strip() if isinstance(raw, str) else ""
    match = _PROPERTY_ID.fullmatch(text)
    if match:
        return match.group(1)
    if text.upper().startswith("G-"):
        raise ToolError(
            f"{label}: zapisano identyfikator pomiaru (G-…), a potrzebny jest numeryczny identyfikator usługi GA4 "
            "(Administracja → Ustawienia usługi). Poproś użytkownika o poprawienie go w zakładce Źródła."
        )
    raise ToolError(
        f"{label}: identyfikator usługi GA4 (Property ID) musi być liczbą, np. 123456789. Poproś użytkownika "
        "o poprawienie go w zakładce Źródła."
    )


# -- Date ranges --------------------------------------------------------------


def _series_range(payload: Mapping[str, Any], granularity: str, latest: date, settled: date) -> DateRange:
    """The series range. Without dates: the last DEFAULT_PERIODS days up to `latest` (the newest ones are
    flagged partial), or the last full weeks/months whose days GA4 has finished processing (up to `settled`)."""
    given = dict(payload)
    if not given.get("start_date") and not given.get("end_date"):
        end = latest if granularity == "day" else _last_full_period_end(settled, granularity)
        given["end_date"] = end.isoformat()
    rng = date_range(given, latest=latest, default_days=1)
    if not given.get("start_date"):
        rng = DateRange(_default_start(rng.end, granularity), rng.end, rng.notes)
    count = len(all_periods(rng, granularity))
    if count > MAX_POINTS:
        raise ToolError(
            f"Zakres {rng.start.isoformat()}..{rng.end.isoformat()} to {count} okresów ({granularity}), a limit "
            f"to {MAX_POINTS}. Skróć zakres albo wybierz szerszą granulację (week lub month)."
        )
    return rng


def _last_full_period_end(latest: date, granularity: str) -> date:
    if granularity == "week":
        return latest if latest.weekday() == 6 else latest - timedelta(days=latest.weekday() + 1)
    if granularity == "month":
        return latest if (latest + timedelta(days=1)).day == 1 else latest.replace(day=1) - timedelta(days=1)
    return latest


def _default_start(end: date, granularity: str) -> date:
    periods = DEFAULT_PERIODS[granularity]
    if granularity == "week":
        return period_start(end, "week") - timedelta(weeks=periods - 1)
    if granularity == "month":
        index = end.year * 12 + end.month - 1 - (periods - 1)
        return date(index // 12, index % 12 + 1, 1)
    return end - timedelta(days=periods - 1)


def _report_range(payload: Mapping[str, Any], latest: date, settled: date) -> DateRange:
    """start_date/end_date of a breakdown or comparison. Default: the last 28 days GA4 has finished processing
    (up to `settled`), so a comparison is not skewed by days still filling in."""
    given = dict(payload)
    if not given.get("end_date"):
        given["end_date"] = settled.isoformat()
    rng = date_range(given, latest=latest, default_days=DEFAULT_RANGE_DAYS)
    if rng.days > MAX_RANGE_DAYS:
        raise ToolError(
            f"Zakres dat jest za długi ({rng.days} dni, maks. {MAX_RANGE_DAYS}). Skróć go; dłuższy trend pokaże "
            "ga4_metric_series z granularity month."
        )
    return rng


def _comparison_range(payload: Mapping[str, Any], rng: DateRange, compare: str, latest: date) -> DateRange:
    """The range to compare with: the same number of days just before, the same dates a year earlier, or custom."""
    if compare == "custom":
        return _custom_range(payload, latest)
    return rng.year_before() if compare == "previous_year" else rng.previous()


def _custom_range(payload: Mapping[str, Any], latest: date) -> DateRange:
    if not payload.get("compare_start_date") or not payload.get("compare_end_date"):
        raise ToolError("compare='custom' wymaga compare_start_date i compare_end_date (RRRR-MM-DD).")
    start = parse_date(payload["compare_start_date"], "compare_start_date")
    end = parse_date(payload["compare_end_date"], "compare_end_date")
    if start > end:
        raise ToolError(
            f"compare_start_date ({start.isoformat()}) jest późniejsza niż compare_end_date ({end.isoformat()})."
        )
    if end > latest:
        raise ToolError(f"compare_end_date może być najpóźniej {latest.isoformat()} (ostatni dzień z danymi).")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise ToolError(f"Zakres porównawczy jest za długi (maks. {MAX_RANGE_DAYS} dni).")
    return DateRange(start, end)


def _range_json(rng: DateRange, name: str | None = None) -> dict[str, str]:
    out = {"startDate": rng.start.isoformat(), "endDate": rng.end.isoformat()}
    if name:
        out["name"] = name
    return out


# -- Filters (free text goes only into these JSON bodies, never into a URL) -----


def _filter_expression(dimension: str, value: str) -> dict[str, Any]:
    if value.lower() == "(not set)":
        return {"filter": {"fieldName": dimension, "emptyFilter": {}}}
    return {
        "filter": {
            "fieldName": dimension,
            "stringFilter": {"matchType": "EXACT", "value": value, "caseSensitive": False},
        }
    }


def _values_filter(dimension: str, values: list[str]) -> dict[str, Any] | None:
    """Exactly these dimension values; "(not set)" and "" only match GA4's empty filter."""
    listed = [v for v in dict.fromkeys(values) if v not in NOT_SET]
    parts: list[dict[str, Any]] = []
    if listed:
        parts.append({"filter": {"fieldName": dimension, "inListFilter": {"values": listed, "caseSensitive": True}}})
    if any(v in NOT_SET for v in values):
        parts.append({"filter": {"fieldName": dimension, "emptyFilter": {}}})
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else {"orGroup": {"expressions": parts}}


# -- Reports ------------------------------------------------------------------


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _cell(item: Mapping[str, Any]) -> str:
    value = item.get("value")
    return value if isinstance(value, str) else ""


def _parse_report(data: Any, metrics: list[str], label: str) -> _Report:
    if not isinstance(data, dict):
        raise ToolError(f"{label}: nieoczekiwana odpowiedź API.")
    names = [h.get("name") for h in _dicts(data.get("metricHeaders"))]
    if len(names) != len(metrics) or set(names) != set(metrics):
        names = list(metrics)  # headers missing or odd: GA4 keeps the request's order

    def metric_values(cells: list[str]) -> dict[str, Value]:
        return _without_undefined(
            {name: _convert(raw, name) for name, raw in zip(names, cells) if name in _KNOWN_METRICS}
        )

    rows = [
        (
            [_cell(v) for v in _dicts(row.get("dimensionValues"))],
            metric_values([_cell(v) for v in _dicts(row.get("metricValues"))]),
        )
        for row in _dicts(data.get("rows"))
    ]
    totals_rows = _dicts(data.get("totals"))
    totals = metric_values([_cell(v) for v in _dicts(totals_rows[0].get("metricValues"))]) if totals_rows else {}
    row_count = data.get("rowCount")
    metadata = data.get("metadata")
    return _Report(
        rows=rows,
        totals=totals,
        row_count=row_count if isinstance(row_count, int) and not isinstance(row_count, bool) else None,
        metadata=metadata if isinstance(metadata, dict) else {},
        dimensions=[str(h.get("name")) for h in _dicts(data.get("dimensionHeaders"))],
    )


def _convert(raw: str, metric: str) -> Value:
    """GA4's string value as a number in the unit the model gets (rates as percent)."""
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    unit = _KNOWN_METRICS[metric].unit
    if unit == "percent":
        return round(number * 100, 2)
    if unit == "seconds":
        return round(number, 1)
    if unit == "currency":
        return round(number, 2)
    return int(number) if number.is_integer() else round(number, 2)


def _without_undefined(values: dict[str, Value]) -> dict[str, Value]:
    """GA4's 0 for a rate or an average whose base is 0 (no sessions, no transactions) as None.

    Only that 0: a non-zero value next to a zero base (e.g. a base GA4 truncated) stays GA4's own number.
    """
    out = dict(values)
    for name, value in values.items():
        base = _KNOWN_METRICS[name].base
        if base is not None and value == 0 and values.get(base) == 0:
            out[name] = None
    return out


def _rounded(value: float | int, metric: str) -> float | int:
    return round(value, 2) if isinstance(value, float) or METRICS[metric].unit == "currency" else value


def _period_from_dimension(raw: str | None, granularity: str) -> date | None:
    """Start of the period a GA4 time dimension value names (date YYYYMMDD, isoYearIsoWeek YYYYWW, yearMonth YYYYMM)."""
    if not raw or not raw.isdigit():
        return None
    try:
        if granularity == "day" and len(raw) == 8:
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
        if granularity == "week" and len(raw) == 6:
            return date.fromisocalendar(int(raw[:4]), int(raw[4:]), 1)
        if granularity == "month" and len(raw) == 6:
            return date(int(raw[:4]), int(raw[4:]), 1)
    except ValueError:
        return None
    return None


def _build_series(
    values: Mapping[date, float | int],
    metric: str,
    granularity: str,
    rng: DateRange,
    *,
    settled: date,
    filtered: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Points from the first to the last period with a value; gaps inside are 0 (counts, sums) or left out
    (rates and averages, also where their base was 0). A period cut by the range or holding days after
    `settled` (still processed by GA4) is partial."""
    periods = all_periods(rng, granularity)
    present = [p for p in periods if p in values]
    base = METRICS[metric].base
    zero_base = f" albo {base} wynosiło 0 (wskaźnik nieokreślony)" if base else ""
    if not present:
        return [], [
            f"GA4 nie zwrócił danych dla {metric} w tym zakresie"
            + (" z tym filtrem (sprawdź dokładną wartość, np. w ga4_breakdown)" if filtered else "")
            + zero_base
            + "."
        ]
    first, last = present[0], present[-1]
    series: list[dict[str, Any]] = []
    filled = skipped = 0
    for start in periods:
        if not first <= start <= last:
            continue
        if start in values:
            value = values[start]
        elif base is None:  # a count or a sum: no row means none (users too)
            value, filled = 0, filled + 1
        else:  # a rate or an average without data or with a zero base: undefined, not 0
            skipped += 1
            continue
        point: dict[str, Any] = {"period": period_label(start, granularity), "value": value}
        if is_partial(start, granularity, rng) or period_end(start, granularity) > settled:
            point["partial"] = True
        series.append(point)

    notes: list[str] = []
    if first > periods[0]:
        notes.append(
            f"Brak danych przed {period_label(first, granularity)}: usługa GA4 mogła wtedy jeszcze nie zbierać danych"
            + (" albo filtr nie obejmował żadnych sesji" if filtered else "")
            + zero_base
            + "; szereg zaczyna się od pierwszego okresu z danymi."
        )
    if last < periods[-1]:
        notes.append(
            f"Brak danych po {period_label(last, granularity)}: najnowsze dane mogą nie być jeszcze przetworzone"
            + (" albo filtr nie obejmował już sesji" if filtered else "")
            + zero_base
            + "; szereg kończy się na ostatnim okresie z danymi."
        )
    if filled:
        notes.append(
            f"Okresy bez danych wewnątrz zakresu ({filled}) uzupełniono zerami: GA4 nie zwraca okresów bez zdarzeń."
        )
    if skipped:
        notes.append(
            f"Pominięto okresy bez wartości {metric} ({skipped}): GA4 nie miał w nich danych albo {base} wynosiło 0, "
            "więc wskaźnik jest nieokreślony (to nie jest 0)."
        )
    return series, notes


def _breakdown_row(
    value: str,
    current: Mapping[str, Value],
    metrics: list[str],
    totals: Mapping[str, Value],
    previous: Mapping[str, Mapping[str, Value]] | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"value": value, "metrics": {m: current.get(m) for m in metrics}}
    first, total = metrics[0], totals.get(metrics[0])
    if METRICS[first].additive and current.get(first) is not None and total:
        row["share_pct"] = round(current[first] / total * 100, 1)  # type: ignore[operator]
    if previous is None or value == OTHER_ROW:
        return row
    before = previous.get(value)
    if before is None:
        row["new"] = True
    prev = {m: _range_value(before, m) for m in metrics}
    row["previous"] = prev
    row["change"] = {m: _difference(current.get(m), prev[m]) for m in metrics}
    row["change_pct"] = {m: _percent_change(current.get(m), prev[m]) for m in metrics}
    return row


def _undefined_in_row(row: Mapping[str, Any]) -> bool:
    """A null rate or average in a breakdown row not already explained by new=true."""
    periods = [row["metrics"]] if row.get("new") else [row["metrics"], row.get("previous", {})]
    return any(value is None and METRICS[m].base is not None for values in periods for m, value in values.items())


def _rows_by_date_range(report: _Report) -> dict[str, Mapping[str, Value]]:
    """Rows of a two-range report keyed "current" / "previous" (by the dateRange dimension GA4 adds)."""
    index = report.dimensions.index("dateRange") if "dateRange" in report.dimensions else 0
    names = {"current": "current", "previous": "previous", "date_range_0": "current", "date_range_1": "previous"}
    out: dict[str, Mapping[str, Value]] = {}
    for position, (dims, values) in enumerate(report.rows):
        if len(dims) > index:
            key = names.get(dims[index])
        else:  # no dateRange column: GA4 keeps the request's range order
            key = ("current", "previous")[position] if position < 2 else None
        if key is not None and key not in out:
            out[key] = values
    return out


def _range_value(values: Mapping[str, Value] | None, metric: str) -> Value:
    """A metric of a row that may be missing: GA4 leaves out rows without data, so a count or a sum
    (users too) is 0, while a rate or an average is undefined."""
    if values is None:
        return None if METRICS[metric].base else 0
    return values.get(metric)


def _difference(value: Value, previous: Value) -> Value:
    if value is None or previous is None:
        return None
    return round(value - previous, 2)


def _percent_change(value: Value, previous: Value) -> float | None:
    if value is None or previous is None or previous == 0:
        return None
    return round((value - previous) / abs(previous) * 100, 1)


# -- Notes --------------------------------------------------------------------


def _metadata_notes(metadata: Mapping[str, Any]) -> list[str]:
    notes: list[str] = []
    if metadata.get("subjectToThresholding") is True:
        notes.append(THRESHOLD_NOTE)
    if metadata.get("dataLossFromOtherRow") is True:
        notes.append(OTHER_ROW_NOTE)
    sampling = _dicts(metadata.get("samplingMetadatas"))
    if sampling:
        shares = []
        for item in sampling:
            read, space = _number(item.get("samplesReadCount")), _number(item.get("samplingSpaceSize"))
            if read is not None and space:
                shares.append(read / space * 100)
        share = f" (przeanalizowano ok. {round(min(shares), 1):g}% zdarzeń)" if shares else ""
        notes.append(
            f"Raport GA4 jest próbkowany{share}: wartości są szacunkami; krótszy zakres dat zmniejsza próbkowanie."
        )
    return notes + _truncation_notes(metadata)


def _truncation_notes(metadata: Mapping[str, Any]) -> list[str]:
    """GA4's dataTruncationReasons: data cut before a date (retention, new e-commerce metrics, ranges not served)."""
    notes: list[str] = []
    for reason in _dicts(metadata.get("dataTruncationReasons"))[:MAX_TRUNCATION_NOTES]:
        kind = TRUNCATION_KINDS.get(str(reason.get("dataTruncationType")))
        if kind is None:  # attribution, DV360/CM360 or a type added later: GA4's own short text
            message = reason.get("dataTruncationMessage")
            kind = clip(message, 120) if isinstance(message, str) and message.strip() else "bez podanego powodu"
        cut = _iso_date(reason.get("dataTruncationDate"))
        ranges = []
        for item in _dicts(reason.get("dataTruncationDateRanges"))[:2]:
            start, end = _iso_date(item.get("startDate")), _iso_date(item.get("endDate"))
            if start and end:
                ranges.append(f"{start}..{end}")
        notes.append(
            f"GA4 obciął dane raportu ({kind})"
            + (f": dane sprzed {cut} są niepełne" if cut else "")
            + (f"; dotyczy dat {', '.join(ranges)}" if ranges else "")
            + ". Niższe wartości w tym okresie nie oznaczają spadku, a porównania z nim są niewiarygodne."
        )
    return notes


def _metric_notes(metrics: Iterable[str]) -> list[str]:
    """Caveats of particular metrics the model would otherwise misread."""
    return [KEY_EVENTS_NOTE] if {"keyEvents", "sessionKeyEventRate"} & set(metrics) else []


def _common_notes(rng: DateRange, latest: date, currency: str | None) -> list[str]:
    notes: list[str] = []
    if rng.end > latest - timedelta(days=PROCESSING_DAYS):
        notes.append(RECENT_NOTE)
    if currency:
        notes.append(f"Kwoty są w walucie usługi GA4: {currency}.")
    return notes


def _unit(metric: str) -> str | None:
    return {"percent": "%", "seconds": "s"}.get(METRICS[metric].unit)


def _currency(metrics: Iterable[str], metadata: Mapping[str, Any]) -> str | None:
    if not any(METRICS[m].unit == "currency" for m in metrics):
        return None
    code = metadata.get("currencyCode")
    return code if isinstance(code, str) and _CURRENCY.fullmatch(code) else None


def _time_zone(metadata: Mapping[str, Any]) -> str | None:
    zone = metadata.get("timeZone")
    return zone if isinstance(zone, str) and _TIME_ZONE.fullmatch(zone) else None


def _unique(notes: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(notes))


def _iso_date(value: Any) -> str | None:
    """A valid YYYY-MM-DD date from GA4's metadata, else None (nothing else reaches the notes)."""
    if not isinstance(value, str) or not re.fullmatch(_DATE_PATTERN, value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _ui_url(property_id: str) -> str:
    return REPORTS_UI.format(property_id=property_id)


# -- Errors -------------------------------------------------------------------


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_reasons(body: Any) -> set[str]:
    """Google's machine-readable error codes: error.status, details[].reason, errors[].reason."""
    if isinstance(body, list) and body:
        return _error_reasons(body[0])
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return set()
    reasons = {error["status"]} if isinstance(error.get("status"), str) else set()
    for item in _dicts(error.get("details")) + _dicts(error.get("errors")):
        if isinstance(item.get("reason"), str):
            reasons.add(item["reason"])
    return reasons


def _token_error(label: str, status: int, body: Any, secrets: list[str]) -> str:
    """Polish message for a refused JWT bearer grant; never echoes the assertion or the key."""
    code = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else ""
    description = body.get("error_description") if isinstance(body, dict) else None
    description = description if isinstance(description, str) else ""
    said = f" (Google: {clip(scrub(description, secrets), 100)})" if description else ""
    if status == 429:
        return f"{label}: przekroczony limit logowań konta usługi Google (HTTP 429). Spróbuj później."
    if status >= 500:
        return f"{label}: logowanie Google jest chwilowo niedostępne (HTTP {status}). Spróbuj później."
    if code == "invalid_grant":
        lowered = description.lower()
        if "timeframe" in lowered or "short-lived" in lowered:
            return (
                f"{label}: Google odrzucił logowanie kontem usługi z powodu czasu (invalid_grant){said}. Zegar "
                "serwera platformy jest prawdopodobnie przestawiony: przekaż to administratorowi."
            )
        return (
            f"{label}: Google odrzucił klucz konta usługi (invalid_grant){said}. Klucz lub konto usługi mogło "
            "zostać usunięte albo wyłączone: poproś o nowy klucz JSON w zakładce Źródła."
        )
    if code in ("invalid_client", "unauthorized_client", "disabled_client"):
        return (
            f"{label}: Google odrzucił konto usługi ({code}){said}. Sprawdź, czy konto usługi jest aktywne, "
            "i w razie potrzeby poproś o nowy klucz JSON w zakładce Źródła."
        )
    if code == "invalid_scope":
        return f"{label}: Google odrzucił zakres analytics.readonly dla konta usługi (invalid_scope){said}."
    return (
        f"{label}: logowanie kluczem konta usługi nie powiodło się (HTTP {status}){said}. Sprawdź klucz JSON "
        "w zakładce Źródła."
    )


# -- Service account key and JWT ---------------------------------------------


def _service_account(key_file: str, label: str) -> _ServiceAccount:
    """The pasted key file, checked; ToolError messages never quote any part of it."""
    fix = "Poproś użytkownika o wklejenie w zakładce Źródła całej zawartości pliku JSON klucza konta usługi."
    if len(key_file) > MAX_KEY_JSON_CHARS:
        raise ToolError(f"{label}: zapisany klucz konta usługi jest za duży jak na plik klucza Google. {fix}")
    try:
        data = json.loads(key_file)
    except (ValueError, RecursionError):  # RecursionError: absurdly nested arrays
        raise ToolError(f"{label}: zapisany klucz konta usługi nie jest poprawnym JSON. {fix}") from None
    if not isinstance(data, dict) or data.get("type") != "service_account":
        raise ToolError(
            f"{label}: zapisany plik nie jest kluczem konta usługi (pole type musi mieć wartość service_account). {fix}"
        )
    email = data.get("client_email")
    if not isinstance(email, str) or not _SA_EMAIL.fullmatch(email.strip()):
        raise ToolError(f"{label}: w kluczu konta usługi brakuje poprawnego client_email (…gserviceaccount.com). {fix}")
    pem = data.get("private_key")
    if not isinstance(pem, str) or "PRIVATE KEY-----" not in pem:
        raise ToolError(f"{label}: w kluczu konta usługi brakuje private_key w formacie PEM. {fix}")
    if "\\n" in pem and "\n" not in pem:  # pasted with its line breaks escaped twice
        pem = pem.replace("\\n", "\n")
    try:
        key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    except Exception:  # any parser failure: report it without the library's text
        raise ToolError(
            f"{label}: private_key w kluczu konta usługi jest uszkodzony (wymagany klucz RSA w formacie PEM). {fix}"
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ToolError(f"{label}: private_key w kluczu konta usługi nie jest kluczem RSA. {fix}")
    key_id = data.get("private_key_id")
    return _ServiceAccount(
        client_email=email.strip(),
        key_id=key_id if isinstance(key_id, str) and _KEY_ID.fullmatch(key_id) else None,
        private_key=key,
    )


def _jwt_assertion(account: _ServiceAccount, issued_at: int) -> str:
    """RS256-signed JWT asking Google for an analytics.readonly token valid for an hour."""
    header = {"alg": "RS256", "typ": "JWT"}
    if account.key_id:
        header["kid"] = account.key_id
    claims = {
        "iss": account.client_email,
        "scope": GA4_SCOPE,
        "aud": TOKEN_URL,
        "iat": issued_at,
        "exp": issued_at + TOKEN_LIFETIME,
    }
    signing_input = f"{_b64url_json(header)}.{_b64url_json(claims)}"
    signature = account.private_key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_json(value: Mapping[str, Any]) -> str:
    return _b64url(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def _lifetime(value: Any) -> int:
    """expires_in of a token answer, in seconds, at most an hour."""
    if isinstance(value, bool):
        return TOKEN_LIFETIME
    if isinstance(value, (int, float)) and math.isfinite(value):
        return max(0, min(int(value), TOKEN_LIFETIME))
    if isinstance(value, str) and value.strip().isdigit():
        return min(int(value.strip()), TOKEN_LIFETIME)
    return TOKEN_LIFETIME


# -- Input schemas ------------------------------------------------------------


def _date_field(description: str) -> dict[str, Any]:
    return {"type": "string", "pattern": _DATE_PATTERN, "description": description}


def _metrics_field(maximum: int, default: Iterable[str]) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "enum": list(METRICS)},
        "minItems": 1,
        "maxItems": maximum,
        "description": f"1-{maximum} metryk GA4. Domyślnie: {', '.join(default)}.",
    }


_RANGE_FIELDS: dict[str, Any] = {
    "start_date": _date_field("Początek zakresu RRRR-MM-DD. Domyślnie 28 dni kończących się w end_date."),
    "end_date": _date_field("Koniec zakresu RRRR-MM-DD (włącznie). Domyślnie wczoraj; późniejszy jest przycinany."),
}

SERIES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "metric": {
            "type": "string",
            "enum": list(METRICS),
            "description": "Metryka GA4; keyEvents to dawne konwersje, wskaźniki (Rate) wracają w %.",
        },
        "granularity": {
            "type": "string",
            "enum": ["day", "week", "month"],
            "description": "day (domyślnie), week (tydzień ISO od poniedziałku) albo month.",
        },
        "start_date": _date_field(
            "Początek zakresu RRRR-MM-DD. Domyślnie 90 dni, 26 tygodni albo 13 miesięcy przed końcem."
        ),
        "end_date": _date_field(
            "Koniec zakresu RRRR-MM-DD (włącznie, najpóźniej wczoraj). Domyślnie wczoraj, a bez start_date koniec "
            "ostatniego pełnego tygodnia lub miesiąca."
        ),
        "filter_dimension": {
            "type": "string",
            "enum": list(DIMENSIONS),
            "description": "Opcjonalnie: wymiar, którego jedną wartość liczyć (razem z filter_value).",
        },
        "filter_value": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_FILTER_CHARS,
            "description": "Dokładna wartość wymiaru (bez rozróżniania wielkości liter), np. 'Organic Search'.",
        },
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
                "sessionDefaultChannelGroup (kanał), sessionSourceMedium, sessionCampaignName, landingPage, "
                "deviceCategory, country albo city."
            ),
        },
        "metrics": _metrics_field(MAX_BREAKDOWN_METRICS, DEFAULT_BREAKDOWN_METRICS),
        **_RANGE_FIELDS,
        "compare": {
            "type": "string",
            "enum": list(BREAKDOWN_COMPARE),
            "description": "previous_period (domyślnie), previous_year albo none.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_BREAKDOWN_ROWS,
            "description": f"Liczba wierszy 1-{MAX_BREAKDOWN_ROWS}. Domyślnie {DEFAULT_BREAKDOWN_ROWS}.",
        },
    },
    "required": ["dimension"],
    "additionalProperties": False,
}

COMPARE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "metrics": _metrics_field(MAX_COMPARE_METRICS, DEFAULT_COMPARE_METRICS),
        **_RANGE_FIELDS,
        "compare": {
            "type": "string",
            "enum": list(PERIOD_COMPARE),
            "description": (
                "previous_period (domyślnie), previous_year albo custom (z compare_start_date i compare_end_date)."
            ),
        },
        "compare_start_date": _date_field("Tylko dla compare='custom': początek zakresu porównawczego."),
        "compare_end_date": _date_field("Tylko dla compare='custom': koniec zakresu porównawczego (włącznie)."),
    },
    "required": [],
    "additionalProperties": False,
}
