"""GA4 connector (Google Analytics Data API v1beta) against a recording fake of Google.

Offline: httpx.MockTransport answers runReport and the Google token endpoint and
records every request, so the tests check what is sent (URL, headers, JSON body,
the service account's JWT) as well as how answers, caveats and errors reach the model.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from datetime import date
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from agentcore.builtin_tools import calculate_trend
from agentcore.memory import InMemoryStore
from agentcore.sources import InMemoryCredentialStore, SourceStatus
from agentcore.sources.api import ApiClient
from agentcore.sources.credentials import AccessToken
from agentcore.sources.google_analytics import GA4_SCOPE, TOKEN_URL, GA4Source
from agentcore.tools import ToolContext, ToolError

TODAY = date(2026, 12, 3)  # the run's reference date: the last day with data is 2026-12-02
PROPERTY = "123456789"
REPORT_URL = f"https://analyticsdata.googleapis.com/v1beta/properties/{PROPERTY}:runReport"
UI_URL = f"https://analytics.google.com/analytics/web/#/p{PROPERTY}/reports/intelligenthome"
TOKEN = "ya29.OAUTH-SECRET-TOKEN-1234567890"
MINTED = "ya29.MINTED-SA-TOKEN-0987654321"
SA_EMAIL = "ga4-reader@demo-project.iam.gserviceaccount.com"
NOW = 1_800_000_000.0
OAUTH_VALUES = {"property_id": PROPERTY, "oauth_refresh_token": "refresh-from-connection"}
MINTED_ANSWER = {"access_token": MINTED, "expires_in": 3599, "token_type": "Bearer"}
ONE_DAY = {"start_date": "2026-12-01", "end_date": "2026-12-01"}
LAST_WEEK = {"start_date": "2026-11-26", "end_date": "2026-12-02"}
TOO_MANY_METRICS = [
    "sessions", "keyEvents", "totalUsers", "newUsers", "ecommercePurchases", "activeUsers", "screenPageViews",
]  # fmt: skip

Answer = dict[str, Any] | httpx.Response | Callable[[httpx.Request], httpx.Response]


class FakeGoogle:
    """The Data API and Google's token endpoint: queued answers, every request recorded."""

    def __init__(self, *reports: Answer, tokens: list[Answer] | None = None) -> None:
        self.reports = list(reports)
        self.tokens = list(tokens or [])
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            answer = self.tokens.pop(0) if self.tokens else MINTED_ANSWER
        elif request.url.host == "analyticsdata.googleapis.com":
            assert self.reports, f"unexpected report request {request.url}"
            answer = self.reports.pop(0)
        else:
            raise AssertionError(f"request to an unexpected host: {request.url.host}")
        if callable(answer):
            return answer(request)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    @property
    def report_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "analyticsdata.googleapis.com"]

    @property
    def token_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "oauth2.googleapis.com"]

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.report_requests]


def report(
    dimensions: list[str],
    metrics: list[tuple[str, str]],
    rows: list[tuple[list[str], list[str]]],
    *,
    totals: list[str] | None = None,
    row_count: int | None = None,
    **metadata: Any,
) -> dict[str, Any]:
    """A runReport answer shaped like GA4's (values as strings, rows left out when empty)."""
    body: dict[str, Any] = {
        "dimensionHeaders": [{"name": d} for d in dimensions],
        "metricHeaders": [{"name": name, "type": kind} for name, kind in metrics],
        "rowCount": len(rows) if row_count is None else row_count,
        "metadata": {"currencyCode": "PLN", "timeZone": "Europe/Warsaw", **metadata},
        "kind": "analyticsData#runReport",
    }
    if rows:
        body["rows"] = [
            {"dimensionValues": [{"value": v} for v in dims], "metricValues": [{"value": v} for v in values]}
            for dims, values in rows
        ]
    if totals is not None:
        body["totals"] = [
            {
                "dimensionValues": [{"value": "RESERVED_TOTAL"} for _ in dimensions],
                "metricValues": [{"value": v} for v in totals],
            }
        ]
    return body


def connect(
    fake: FakeGoogle,
    values: dict[str, str] | None = None,
    *,
    token: str | None = TOKEN,
    clock: Callable[[], float] | None = None,
) -> tuple[GA4Source, ToolContext]:
    store = InMemoryCredentialStore()
    store.set("u1", "ga4", OAUTH_VALUES if values is None else values)
    if token is not None:
        store.set_access_token("u1", "ga4", AccessToken(token, provider="google"))
    source = GA4Source(ApiClient(transport=httpx.MockTransport(fake), retry_delay=0), clock=clock or (lambda: NOW))
    ctx = ToolContext(
        agent_id="a",
        run_id="r",
        user_id="u1",
        memory=InMemoryStore(),
        credentials=lambda sid: store.get("u1", sid),
        access_token=lambda sid: store.access_token("u1", sid),
        today=TODAY,
    )
    return source, ctx


def call(source: GA4Source, ctx: ToolContext, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    tool = next(t for t in source.tools() if t.name == name)
    return json.loads(tool.run(payload, ctx))


def fails(source: GA4Source, ctx: ToolContext, name: str, payload: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as error:
        call(source, ctx, name, payload)
    return str(error.value)


def sessions_by_day(*days: tuple[str, str]) -> dict[str, Any]:
    return report(["date"], [("sessions", "TYPE_INTEGER")], [([d], [v]) for d, v in days])


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pem_of(key: Any) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def key_file(key: rsa.RSAPrivateKey, **overrides: Any) -> str:
    """A service-account key file as Google Cloud generates it (token_uri pointing elsewhere on purpose)."""
    data = {
        "type": "service_account",
        "project_id": "demo-project",
        "private_key_id": "abc123def456",
        "private_key": pem_of(key),
        "client_email": SA_EMAIL,
        "client_id": "100000000000000000001",
        "token_uri": "https://evil.example/token",
        **overrides,
    }
    return json.dumps(data)


def sa_values(key: rsa.RSAPrivateKey, **overrides: Any) -> dict[str, str]:
    return {"property_id": PROPERTY, "service_account_json": key_file(key, **overrides)}


def decode_jwt(assertion: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    def part(text: str) -> bytes:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    header, claims, signature = assertion.split(".")
    return json.loads(part(header)), json.loads(part(claims)), part(signature), f"{header}.{claims}".encode()


# ---------------------------------------------------------------------------
# The connector as the platform sees it
# ---------------------------------------------------------------------------


def test_implemented_with_three_read_only_tools_and_ready_when_connected(rsa_key):
    assert GA4Source.implemented is True and GA4Source.planned_tools == []
    source = GA4Source()
    assert [t.name for t in source.tools()] == ["ga4_metric_series", "ga4_breakdown", "ga4_compare_periods"]
    for tool in source.tools():
        schema = tool.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
    series_schema = source.tools()[0].input_schema["properties"]
    assert "keyEvents" in series_schema["metric"]["enum"] and "conversions" not in series_schema["metric"]["enum"]
    assert series_schema["granularity"]["enum"] == ["day", "week", "month"]

    store = InMemoryCredentialStore()
    assert source.status("u1", store) == SourceStatus.needs_connection
    store.set("u1", "ga4", OAUTH_VALUES)
    assert source.status("u1", store) == SourceStatus.ready
    store.set("u1", "ga4", sa_values(rsa_key))
    assert source.status("u1", store) == SourceStatus.ready
    info = source.info("u1", store)
    assert [line.partition(":")[0] for line in info.tools] == [t.name for t in source.tools()]
    assert info.tools[0] == (
        "ga4_metric_series: Zwraca jedną metrykę Google Analytics 4 w czasie jako szereg dzienny, tygodniowy "
        "lub miesięczny gotowy do calculate_trend."
    )
    assert "BEGIN" not in info.model_dump_json() and SA_EMAIL not in info.model_dump_json()


# ---------------------------------------------------------------------------
# ga4_metric_series
# ---------------------------------------------------------------------------


def test_daily_series_request_and_mapping():
    fake = FakeGoogle(
        report(
            ["date"],
            [("sessions", "TYPE_INTEGER")],
            [
                (["20261126"], ["120"]),
                (["20261127"], ["130"]),
                (["20261129"], ["90"]),  # 28 November: no events at all, so GA4 returns no row
                (["20261130"], ["110"]),
                (["20261201"], ["140"]),
                (["20261202"], ["60"]),
            ],
            totals=["650"],
        )
    )
    source, ctx = connect(fake)
    result = call(source, ctx, "ga4_metric_series", {"metric": "sessions", **LAST_WEEK})

    (request,) = fake.requests
    assert request.method == "POST" and str(request.url) == REPORT_URL and request.url.query == b""
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "dateRanges": [{"startDate": "2026-11-26", "endDate": "2026-12-02"}],
        "dimensions": [{"name": "date"}],
        "metrics": [{"name": "sessions"}],
        "orderBys": [{"dimension": {"dimensionName": "date"}}],
        "keepEmptyRows": True,
        "metricAggregations": ["TOTAL"],
        "limit": 1000,
    }

    assert result["source"]["id"] == "ga4" and result["source"]["url"] == UI_URL
    data = result["data"]
    assert (data["metric"], data["label"], data["granularity"]) == ("sessions", "Sesje", "day")
    assert (data["start_date"], data["end_date"], data["time_zone"]) == ("2026-11-26", "2026-12-02", "Europe/Warsaw")
    assert data["series"] == [
        {"period": "2026-11-26", "value": 120},
        {"period": "2026-11-27", "value": 130},
        {"period": "2026-11-28", "value": 0},
        {"period": "2026-11-29", "value": 90},
        {"period": "2026-11-30", "value": 110},
        # GA4 may still be processing the last two days (up to 48 h): calculate_trend skips them
        {"period": "2026-12-01", "value": 140, "partial": True},
        {"period": "2026-12-02", "value": 60, "partial": True},
    ]
    assert data["total"] == 650 and "range_value" not in data and "currency" not in data and "unit" not in data
    notes = " ".join(result["notes"])
    assert "uzupełniono zerami" in notes and "48 godzin" in notes and "calculate_trend" in notes
    assert "ostatnie 1-2 dni" in notes and "calculate_trend je pomija" in notes


def test_default_ranges_end_with_the_last_full_period():
    weeks = report(["isoYearIsoWeek"], [("sessions", "TYPE_INTEGER")], [])
    fake = FakeGoogle(sessions_by_day(("20261202", "5")), weeks)
    source, ctx = connect(fake)
    call(source, ctx, "ga4_metric_series", {"metric": "sessions"})
    call(source, ctx, "ga4_metric_series", {"metric": "sessions", "granularity": "WEEK"})
    day, week = fake.bodies()
    assert day["dateRanges"] == [{"startDate": "2026-09-04", "endDate": "2026-12-02"}]  # 90 days up to yesterday
    # 26 full ISO weeks: the running week (from Monday 2026-11-30) is left out
    assert week["dateRanges"] == [{"startDate": "2026-06-01", "endDate": "2026-11-29"}]
    assert week["dimensions"] == [{"name": "isoYearIsoWeek"}]


def test_defaults_on_a_monday_end_with_a_week_ga4_has_finished_processing():
    # Monday 2026-11-30: Sunday 2026-11-29 may still be processing, so the last full processed week ends 11-22
    weeks = report(["isoYearIsoWeek"], [("sessions", "TYPE_INTEGER")], [(["202647"], ["700"])])
    fake = FakeGoogle(weeks, report(["sessionDefaultChannelGroup"], [("sessions", "TYPE_INTEGER")], []))
    source, ctx = connect(fake)
    ctx.today = date(2026, 11, 30)
    result = call(source, ctx, "ga4_metric_series", {"metric": "sessions", "granularity": "week"})
    call(source, ctx, "ga4_breakdown", {"dimension": "sessionDefaultChannelGroup", "compare": "none"})
    week, breakdown = fake.bodies()
    assert week["dateRanges"] == [{"startDate": "2026-05-25", "endDate": "2026-11-22"}]
    assert result["data"]["series"] == [{"period": "2026-11-16", "value": 700}]  # nothing flagged: all processed
    assert breakdown["dateRanges"] == [{"startDate": "2026-10-31", "endDate": "2026-11-27"}]


def test_weekly_rate_comes_from_ga4_per_week_and_partial_weeks_are_marked():
    fake = FakeGoogle(
        report(
            ["isoYearIsoWeek"],
            [("engagementRate", "TYPE_FLOAT"), ("sessions", "TYPE_INTEGER")],
            [
                (["202645"], ["0.61234", "300"]),
                (["202646"], ["0.5", "700"]),
                (["202647"], ["0.655", "650"]),
                (["202648"], ["0.7", "400"]),
            ],
            totals=["0.6123", "2050"],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_metric_series",
        {"metric": "engagementRate", "granularity": "week", "start_date": "2026-11-04", "end_date": "2026-11-25"},
    )
    data = result["data"]
    assert fake.bodies()[0]["dimensions"] == [{"name": "isoYearIsoWeek"}]
    # The rate comes with its base, so a week without sessions can be told from a real 0%
    assert fake.bodies()[0]["metrics"] == [{"name": "engagementRate"}, {"name": "sessions"}]
    # Labels are the Mondays; the range starts and ends on a Wednesday
    assert data["series"] == [
        {"period": "2026-11-02", "value": 61.23, "partial": True},
        {"period": "2026-11-09", "value": 50.0},
        {"period": "2026-11-16", "value": 65.5},
        {"period": "2026-11-23", "value": 70.0, "partial": True},
    ]
    assert data["unit"] == "%" and data["range_value"] == 61.23 and "total" not in data  # rates do not add up
    assert "sessions" not in json.dumps(data)  # the base is only used, never shown
    notes = " ".join(result["notes"])
    assert "partial=true" in notes and "tygodniami ISO" in notes
    assert "ostatnie 1-2 dni" not in notes  # the range ends a week before the days still processed


def test_iso_weeks_across_new_year_and_users_are_not_summed():
    fake = FakeGoogle(
        report(
            ["isoYearIsoWeek"],
            [("totalUsers", "TYPE_INTEGER")],
            [(["202552"], ["700"]), (["202601"], ["650"]), (["202602"], ["800"])],
            totals=["1900"],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_metric_series",
        {"metric": "totalUsers", "granularity": "week", "start_date": "2025-12-22", "end_date": "2026-01-11"},
    )
    data = result["data"]
    assert [p["period"] for p in data["series"]] == ["2025-12-22", "2025-12-29", "2026-01-05"]
    assert not any(p.get("partial") for p in data["series"])
    assert data["range_value"] == 1900 and "total" not in data  # unique users of the range, not 2150
    assert any("nie sumują się" in n for n in result["notes"])


def test_monthly_revenue_defaults_to_13_full_months_with_currency_and_feeds_calculate_trend():
    months = [f"{2025 + (10 + i) // 12}{(10 + i) % 12 + 1:02d}" for i in range(13)]
    fake = FakeGoogle(
        report(
            ["yearMonth"],
            [("purchaseRevenue", "TYPE_CURRENCY")],
            [([m], [f"{1000 + 100 * i}.5"]) for i, m in enumerate(months)],
            totals=["20806.5"],
        )
    )
    source, ctx = connect(fake)
    result = call(source, ctx, "ga4_metric_series", {"metric": "purchaseRevenue", "granularity": "month"})
    body = fake.bodies()[0]
    assert body["dateRanges"] == [{"startDate": "2025-11-01", "endDate": "2026-11-30"}]  # December has only begun
    assert body["dimensions"] == [{"name": "yearMonth"}]
    data = result["data"]
    assert [p["period"] for p in data["series"]] == [f"{m[:4]}-{m[4:]}" for m in months]
    assert data["series"][0] == {"period": "2025-11", "value": 1000.5}
    assert data["total"] == 20806.5 and data["currency"] == "PLN"
    assert "Kwoty są w walucie usługi GA4: PLN." in result["notes"]
    assert not any(p.get("partial") for p in data["series"])

    trend = json.loads(calculate_trend.run({"label": "Przychód", "series": data["series"]}, ctx))
    assert trend["period_unit"] == "miesiąc" and trend["points"] == 13
    assert trend["year_over_year"]["vs"] == "2025-11"


def test_a_running_month_is_partial_and_a_future_end_is_clipped():
    fake = FakeGoogle(
        report(
            ["yearMonth"],
            [("sessions", "TYPE_INTEGER")],
            [(["202610"], ["5000"]), (["202611"], ["5200"]), (["202612"], ["300"])],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_metric_series",
        {"metric": "sessions", "granularity": "month", "start_date": "2026-10-01", "end_date": "2026-12-31"},
    )
    assert fake.bodies()[0]["dateRanges"] == [{"startDate": "2026-10-01", "endDate": "2026-12-02"}]
    assert result["data"]["series"][-1] == {"period": "2026-12", "value": 300, "partial": True}
    assert result["data"]["total"] == 10500
    assert result["notes"][0].startswith("Koniec zakresu przesunięto na 2026-12-02")
    assert any("partial=true" in n for n in result["notes"])


def test_gaps_before_the_first_data_are_cut_and_rate_gaps_are_left_out():
    fake = FakeGoogle(
        sessions_by_day(("20261122", "10"), ("20261123", "12"), ("20261125", "9"), ("20261126", "11")),
        report(
            ["date"],
            [("sessionKeyEventRate", "TYPE_FLOAT"), ("sessions", "TYPE_INTEGER")],
            [(["20261120"], ["0.0123", "81"]), (["20261121"], ["0.02", "50"]), (["20261123"], ["0.0", "12"])],
        ),
    )
    source, ctx = connect(fake)
    days = {"start_date": "2026-11-20", "end_date": "2026-11-26"}

    sums = call(source, ctx, "ga4_metric_series", {"metric": "sessions", **days})
    assert [(p["period"], p["value"]) for p in sums["data"]["series"]] == [
        ("2026-11-22", 10),
        ("2026-11-23", 12),
        ("2026-11-24", 0),  # inside the data: no events that day
        ("2026-11-25", 9),
        ("2026-11-26", 11),
    ]
    assert any(n.startswith("Brak danych przed 2026-11-22") for n in sums["notes"])

    rates = call(source, ctx, "ga4_metric_series", {"metric": "sessionKeyEventRate", **days})
    assert rates["data"]["series"] == [
        {"period": "2026-11-20", "value": 1.23},
        {"period": "2026-11-21", "value": 2.0},
        {"period": "2026-11-23", "value": 0.0},  # a real 0: 12 sessions, none with a key event
    ]
    notes = " ".join(rates["notes"])
    assert "Pominięto okresy bez wartości sessionKeyEventRate (1)" in notes and "to nie jest 0" in notes
    assert "Brak danych po 2026-11-23" in notes


def test_an_average_whose_base_is_zero_is_left_out_not_reported_as_zero():
    # keepEmptyRows keeps days with visits but no transactions, and GA4 answers their average purchase
    # revenue as "0": with the base requested along, those days are undefined, not a 0 PLN basket
    fake = FakeGoogle(
        report(
            ["date"],
            [("averagePurchaseRevenue", "TYPE_CURRENCY"), ("transactions", "TYPE_INTEGER")],
            [
                (["20261124"], ["0", "0"]),
                (["20261125"], ["250.5", "2"]),
                (["20261126"], ["0", "0"]),
                (["20261127"], ["300", "1"]),
                (["20261128"], ["280", "3"]),
                (["20261129"], ["120", "0"]),  # a non-zero average stays GA4's number even without its base
            ],
            totals=["276.83", "6"],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_metric_series",
        {"metric": "averagePurchaseRevenue", "start_date": "2026-11-24", "end_date": "2026-11-29"},
    )
    assert fake.bodies()[0]["metrics"] == [{"name": "averagePurchaseRevenue"}, {"name": "transactions"}]
    data = result["data"]
    assert data["series"] == [
        {"period": "2026-11-25", "value": 250.5},
        {"period": "2026-11-27", "value": 300.0},
        {"period": "2026-11-28", "value": 280.0},
        {"period": "2026-11-29", "value": 120.0},
    ]
    assert data["range_value"] == 276.83 and "total" not in data and data["currency"] == "PLN"
    assert "transactions" not in json.dumps(data)  # the base is only used, never shown
    notes = " ".join(result["notes"])
    assert "Brak danych przed 2026-11-25" in notes and "transactions wynosiło 0" in notes
    assert "Pominięto okresy bez wartości averagePurchaseRevenue (1)" in notes


def test_users_of_a_period_without_data_are_zero_not_undefined():
    fake = FakeGoogle(
        report(
            ["date"],
            [("totalUsers", "TYPE_INTEGER")],
            [(["20261126"], ["100"]), (["20261128"], ["80"])],  # nothing at all on the 27th
            totals=["170"],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source, ctx, "ga4_metric_series", {"metric": "totalUsers", "start_date": "2026-11-26", "end_date": "2026-11-28"}
    )
    assert fake.bodies()[0]["metrics"] == [{"name": "totalUsers"}]  # a count has no base
    assert result["data"]["series"] == [
        {"period": "2026-11-26", "value": 100},
        {"period": "2026-11-27", "value": 0},
        {"period": "2026-11-28", "value": 80},
    ]
    assert result["data"]["range_value"] == 170 and "total" not in result["data"]  # still not summed
    notes = " ".join(result["notes"])
    assert "uzupełniono zerami" in notes and "nieokreślony" not in notes


def test_empty_series_says_why_and_has_no_total():
    fake = FakeGoogle(report(["date"], [("keyEvents", "TYPE_INTEGER")], [], emptyReason="No data in date range"))
    source, ctx = connect(fake)
    week = {"start_date": "2026-11-01", "end_date": "2026-11-07"}
    result = call(source, ctx, "ga4_metric_series", {"metric": "keyEvents", **week})
    assert result["data"]["series"] == [] and "total" not in result["data"]
    notes = " ".join(result["notes"])
    assert "nie zwrócił danych dla keyEvents" in notes and "No data in date range" in notes


def test_thresholding_sampling_and_other_row_become_notes():
    fake = FakeGoogle(
        report(
            ["date"],
            [("newUsers", "TYPE_INTEGER")],
            [(["20261101"], ["3"])],
            subjectToThresholding=True,
            dataLossFromOtherRow=True,
            samplingMetadatas=[{"samplesReadCount": "250000", "samplingSpaceSize": "1000000"}],
        )
    )
    source, ctx = connect(fake)
    result = call(source, ctx, "ga4_metric_series", {"metric": "newUsers", **ONE_DAY})
    notes = " ".join(result["notes"])
    assert "progi danych" in notes and "„(other)”" in notes and "próbkowany (przeanalizowano ok. 25% zdarzeń)" in notes


def test_truncated_data_is_flagged_for_the_model():
    truncation = [
        {
            "dataTruncationType": "DATA_TRUNCATION_TYPE_EVENT_SCOPED_ECOMMERCE_METRICS",
            "dataTruncationMessage": "Event-scoped ecommerce metrics only have data after 2025-11-15.",
            "dataTruncationDate": "2025-11-15",
            "dataTruncationDateRanges": [{"startDate": "2025-11-01", "endDate": "2025-11-30"}],
        },
        {  # a type added later: GA4's own text, clipped; a malformed date is left out
            "dataTruncationType": "DATA_TRUNCATION_TYPE_FUTURE",
            "dataTruncationMessage": "x" * 500,
            "dataTruncationDate": "2025-13-45",
            "dataTruncationDateRanges": [{"startDate": "2025-11-01", "endDate": "soon"}],
        },
        *[{"dataTruncationType": "DATA_TRUNCATION_TYPE_DATE_RANGE"}] * 3,
    ]
    fake = FakeGoogle(
        report(
            ["dateRange"],
            [("purchaseRevenue", "TYPE_CURRENCY")],
            [(["current"], ["12500"]), (["previous"], ["4000"])],
            dataTruncationReasons=truncation,
        )
    )
    source, ctx = connect(fake)
    november = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
    result = call(
        source, ctx, "ga4_compare_periods", {"metrics": ["purchaseRevenue"], "compare": "previous_year", **november}
    )
    known, unknown, cut_range = [n for n in result["notes"] if n.startswith("GA4 obciął dane raportu")]
    assert "metryki e-commerce mają dane dopiero od pewnej daty" in known
    assert "dane sprzed 2025-11-15 są niepełne" in known and "dotyczy dat 2025-11-01..2025-11-30" in known
    assert "nie oznaczają spadku" in known and "porównania z nim są niewiarygodne" in known
    assert "x" * 119 + "…" in unknown and "x" * 120 not in unknown
    assert "2025-13-45" not in unknown and "sprzed" not in unknown and "dotyczy" not in unknown
    assert "nie obsłużył w pełni zakresu dat" in cut_range
    # The year-over-year change is still computed, but the model is told why it cannot be trusted
    assert result["data"]["results"][0]["change_pct"] == 212.5


def test_series_filter_goes_only_into_the_json_body():
    fake = FakeGoogle(sessions_by_day(("20261201", "7")), sessions_by_day(("20261201", "2")))
    source, ctx = connect(fake)
    value = "  Black Friday / 2026?&utm=1 ' OR 1=1  "
    result = call(
        source,
        ctx,
        "ga4_metric_series",
        {"metric": "sessions", **ONE_DAY, "filter_dimension": "sessionCampaignName", "filter_value": value},
    )
    first = fake.report_requests[0]
    assert str(first.url) == REPORT_URL and first.url.query == b""  # free text never reaches the URL
    assert json.loads(first.content)["dimensionFilter"] == {
        "filter": {
            "fieldName": "sessionCampaignName",
            "stringFilter": {"matchType": "EXACT", "value": value.strip(), "caseSensitive": False},
        }
    }
    assert result["data"]["filter"] == {"dimension": "sessionCampaignName", "value": value.strip()}

    call(
        source,
        ctx,
        "ga4_metric_series",
        {"metric": "sessions", **ONE_DAY, "filter_dimension": "sessionSourceMedium", "filter_value": "(not set)"},
    )
    assert fake.bodies()[1]["dimensionFilter"] == {"filter": {"fieldName": "sessionSourceMedium", "emptyFilter": {}}}


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"metric": "conversions"}, "użyj keyEvents"),
        ({"metric": "sessionConversionRate"}, "użyj sessionKeyEventRate"),
        ({"metric": "revenue"}, "Wybierz jedną z: sessions"),
        ({}, "metric: nieobsługiwana wartość None"),
        ({"metric": "sessions", "granularity": "year"}, "granularity: wybierz day, week albo month"),
        ({"metric": "sessions", "start_date": "2026/11/01"}, "start_date: podaj datę w formacie RRRR-MM-DD"),
        ({"metric": "sessions", "end_date": "2026-02-30"}, "end_date: podaj datę"),
        ({"metric": "sessions", "start_date": "2026-11-20", "end_date": "2026-11-10"}, "jest późniejsza niż"),
        ({"metric": "sessions", "start_date": "2025-01-01", "end_date": "2026-11-30"}, "limit to 400"),
        ({"metric": "sessions", "filter_value": "Direct"}, "Filtr wymaga obu pól"),
        ({"metric": "sessions", "filter_dimension": "country"}, "Filtr wymaga obu pól"),
        ({"metric": "sessions", "filter_dimension": "pageTitle", "filter_value": "x"}, "filter_dimension: nieobsł"),
        ({"metric": "sessions", "filter_dimension": "city", "filter_value": "x" * 201}, "filter_value jest za długie"),
    ],
)
def test_series_input_is_checked_before_any_request(payload, fragment):
    fake = FakeGoogle()
    source, ctx = connect(fake)
    assert fragment in fails(source, ctx, "ga4_metric_series", payload)
    assert fake.requests == []


def test_long_ranges_fit_with_a_wider_granularity():
    fake = FakeGoogle(report(["isoYearIsoWeek"], [("sessions", "TYPE_INTEGER")], []))
    source, ctx = connect(fake)
    call(source, ctx, "ga4_metric_series", {"metric": "Sessions", "granularity": "week", "start_date": "2025-01-01"})
    assert fake.bodies()[0]["dateRanges"] == [{"startDate": "2025-01-01", "endDate": "2026-12-02"}]


# ---------------------------------------------------------------------------
# ga4_breakdown
# ---------------------------------------------------------------------------

CHANNELS = ["sessionDefaultChannelGroup"]
SESSIONS_AND_RATE = [("sessions", "TYPE_INTEGER"), ("engagementRate", "TYPE_FLOAT")]


def test_breakdown_ranks_rows_and_compares_exactly_those_values_with_the_previous_period():
    current = report(
        CHANNELS,
        SESSIONS_AND_RATE,
        [
            (["Organic Search"], ["500", "0.6"]),
            (["Direct"], ["300", "0.5"]),
            (["(not set)"], ["50", "0.1"]),
            (["(other)"], ["20", "0.3"]),
        ],
        totals=["1000", "0.55"],
        row_count=12,
        dataLossFromOtherRow=True,
    )
    previous = report(
        CHANNELS,
        SESSIONS_AND_RATE,
        [(["Organic Search"], ["400", "0.55"]), (["(not set)"], ["40", "0.2"])],  # Direct had no sessions then
    )
    fake = FakeGoogle(current, previous)
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_breakdown",
        {"dimension": "sessionDefaultChannelGroup", "metrics": ["sessions", "engagementRate"], "limit": 5},
    )

    first, second = fake.bodies()
    assert first == {
        "dateRanges": [{"startDate": "2026-11-03", "endDate": "2026-11-30"}],  # the last 28 processed days
        "dimensions": [{"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}, {"name": "engagementRate"}],
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "metricAggregations": ["TOTAL"],
        "limit": 5,
    }
    assert second == {
        "dateRanges": [{"startDate": "2026-10-06", "endDate": "2026-11-02"}],  # the 28 days before
        "dimensions": [{"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}, {"name": "engagementRate"}],
        "dimensionFilter": {
            "orGroup": {
                "expressions": [
                    {
                        "filter": {
                            "fieldName": "sessionDefaultChannelGroup",
                            "inListFilter": {"values": ["Organic Search", "Direct"], "caseSensitive": True},
                        }
                    },
                    {"filter": {"fieldName": "sessionDefaultChannelGroup", "emptyFilter": {}}},
                ]
            }
        },
        "keepEmptyRows": True,
        "limit": 8,
    }
    assert all(str(r.url) == REPORT_URL for r in fake.requests)

    data = result["data"]
    assert (data["dimension"], data["compare"]) == ("sessionDefaultChannelGroup", "previous_period")
    assert (data["comparison_start_date"], data["comparison_end_date"]) == ("2026-10-06", "2026-11-02")
    assert data["units"] == {"engagementRate": "%"} and "currency" not in data
    assert data["totals"] == {"sessions": 1000, "engagementRate": 55.0} and data["row_count"] == 12
    organic, direct, not_set, other = data["rows"]
    assert organic == {
        "value": "Organic Search",
        "metrics": {"sessions": 500, "engagementRate": 60.0},
        "share_pct": 50.0,
        "previous": {"sessions": 400, "engagementRate": 55.0},
        "change": {"sessions": 100, "engagementRate": 5.0},  # the rate's change in percentage points
        "change_pct": {"sessions": 25.0, "engagementRate": 9.1},
    }
    assert direct["new"] is True and direct["share_pct"] == 30.0
    assert direct["previous"] == {"sessions": 0, "engagementRate": None}  # no row: a sum is 0, a rate unknown
    assert direct["change"] == {"sessions": 300, "engagementRate": None}
    assert direct["change_pct"] == {"sessions": None, "engagementRate": None}
    assert not_set["change_pct"] == {"sessions": 25.0, "engagementRate": -50.0}
    assert other == {"value": "(other)", "metrics": {"sessions": 20, "engagementRate": 30.0}, "share_pct": 2.0}
    notes = " ".join(result["notes"])
    for fragment in (
        "Pokazano 4 z 12 wartości",
        "share_pct",
        "„(not set)”",
        "Wiersza „(other)” nie porównano",
        "new=true",
        "punktach procentowych",
        "filter_value",
    ):
        assert fragment in notes, fragment
    assert "ostatnie 1-2 dni" not in notes  # the default range holds only days GA4 has finished processing


def test_breakdown_year_over_year_and_without_comparison():
    rows = [(["mobile"], ["700"]), (["desktop"], ["300"])]
    fake = FakeGoogle(
        report(["deviceCategory"], [("sessions", "TYPE_INTEGER")], rows, totals=["1000"]),
        report(["deviceCategory"], [("sessions", "TYPE_INTEGER")], [(["desktop"], ["350"]), (["mobile"], ["500"])]),
        report(["deviceCategory"], [("sessions", "TYPE_INTEGER")], rows, totals=["1000"]),
    )
    source, ctx = connect(fake)
    dates = {"start_date": "2026-11-01", "end_date": "2026-11-30"}

    devices = {"dimension": "deviceCategory", **dates}
    yoy = call(source, ctx, "ga4_breakdown", {**devices, "metrics": "sessions", "compare": "previous_year"})
    assert fake.bodies()[1]["dateRanges"] == [{"startDate": "2025-11-01", "endDate": "2025-11-30"}]
    assert fake.bodies()[1]["dimensionFilter"] == {
        "filter": {
            "fieldName": "deviceCategory",
            "inListFilter": {"values": ["mobile", "desktop"], "caseSensitive": True},
        }
    }
    mobile, desktop = yoy["data"]["rows"]
    assert (mobile["change"], mobile["change_pct"]) == ({"sessions": 200}, {"sessions": 40.0})
    assert desktop["change_pct"] == {"sessions": -14.3}
    assert any("rok do roku" in n for n in yoy["notes"])

    plain = call(source, ctx, "ga4_breakdown", {**devices, "metrics": ["sessions"], "compare": "none"})
    assert len(fake.report_requests) == 3  # no comparison report this time
    assert "comparison_start_date" not in plain["data"]
    assert all("previous" not in row for row in plain["data"]["rows"])


def test_breakdown_without_rows_skips_the_comparison():
    fake = FakeGoogle(report(["landingPage"], SESSIONS_AND_RATE, [], emptyReason="No data"))
    source, ctx = connect(fake)
    result = call(source, ctx, "ga4_breakdown", {"dimension": "landingPage", "metrics": ["sessions", "engagementRate"]})
    assert result["data"]["rows"] == [] and result["data"]["row_count"] == 0
    assert len(fake.requests) == 1
    assert any("nie zwrócił żadnych wierszy" in n and "No data" in n for n in result["notes"])


def test_breakdown_averages_without_a_base_are_null_in_both_periods():
    metrics = [
        ("sessions", "TYPE_INTEGER"),
        ("averagePurchaseRevenue", "TYPE_CURRENCY"),
        ("transactions", "TYPE_INTEGER"),
    ]
    current = report(
        CHANNELS,
        metrics,
        [(["Organic Search"], ["500", "210", "10"]), (["Direct"], ["300", "0", "0"])],
        totals=["800", "210", "10"],
    )
    previous = report(CHANNELS, metrics, [(["Organic Search"], ["400", "0", "0"]), (["Direct"], ["200", "150", "2"])])
    fake = FakeGoogle(current, previous)
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_breakdown",
        {"dimension": "sessionDefaultChannelGroup", "metrics": ["sessions", "averagePurchaseRevenue"]},
    )
    first, second = fake.bodies()
    requested = [{"name": "sessions"}, {"name": "averagePurchaseRevenue"}, {"name": "transactions"}]
    assert first["metrics"] == requested and second["metrics"] == requested
    organic, direct = result["data"]["rows"]
    assert organic["previous"] == {"sessions": 400, "averagePurchaseRevenue": None}  # no transactions then
    assert organic["change"] == {"sessions": 100, "averagePurchaseRevenue": None}  # not +210 PLN
    assert direct["metrics"] == {"sessions": 300, "averagePurchaseRevenue": None}  # no transactions now
    assert direct["change"] == {"sessions": 100, "averagePurchaseRevenue": None}  # not -150 PLN
    assert result["data"]["totals"] == {"sessions": 800, "averagePurchaseRevenue": 210.0}
    assert "transactions" not in json.dumps(result["data"])
    assert any(n.startswith("null przy wskaźniku lub średniej") for n in result["notes"])


def test_breakdown_users_of_a_new_value_were_zero_before():
    fake = FakeGoogle(
        report(["country"], [("totalUsers", "TYPE_INTEGER")], [(["Poland"], ["900"]), (["Germany"], ["50"])]),
        report(["country"], [("totalUsers", "TYPE_INTEGER")], [(["Poland"], ["800"])]),
    )
    source, ctx = connect(fake)
    result = call(source, ctx, "ga4_breakdown", {"dimension": "country", "metrics": ["totalUsers"]})
    poland, germany = result["data"]["rows"]
    assert poland["change"] == {"totalUsers": 100}
    assert germany["new"] is True and germany["previous"] == {"totalUsers": 0}
    assert (germany["change"], germany["change_pct"]) == ({"totalUsers": 50}, {"totalUsers": None})
    assert any("liczniki i sumy przyjęto jako 0" in n for n in result["notes"])


def test_a_ranking_by_a_rate_warns_that_small_values_may_lead():
    fake = FakeGoogle(
        report(
            CHANNELS,
            [("engagementRate", "TYPE_FLOAT"), ("sessions", "TYPE_INTEGER")],
            [(["Email"], ["0.9", "12"]), (["Organic Search"], ["0.6", "500"])],
            totals=["0.61", "512"],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_breakdown",
        {"dimension": "sessionDefaultChannelGroup", "metrics": ["engagementRate", "sessions"], "compare": "none"},
    )
    body = fake.bodies()[0]
    assert body["metrics"] == [{"name": "engagementRate"}, {"name": "sessions"}]  # the base was chosen already
    assert body["orderBys"] == [{"metric": {"metricName": "engagementRate"}, "desc": True}]
    assert any(n.startswith("Ranking wg wskaźnika lub średniej (engagementRate)") for n in result["notes"])
    assert all("share_pct" not in row for row in result["data"]["rows"])  # no share of a rate


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"dimension": "pageTitle"}, "dimension: nieobsługiwana"),
        ({}, "dimension: nieobsługiwana wartość None"),
        ({"dimension": "country", "metrics": TOO_MANY_METRICS[:5]}, "maks. 4 metryk"),
        ({"dimension": "country", "metrics": []}, "podaj listę 1-4 metryk"),
        ({"dimension": "country", "metrics": ["conversions"]}, "użyj keyEvents"),
        ({"dimension": "country", "limit": 0}, "limit: podaj liczbę całkowitą od 1 do 50"),
        ({"dimension": "country", "limit": 51}, "limit"),
        ({"dimension": "country", "limit": "dużo"}, "limit"),
        ({"dimension": "country", "limit": True}, "limit"),
        ({"dimension": "country", "compare": "yesterday"}, "compare: nieobsługiwana"),
        ({"dimension": "country", "start_date": "2023-01-01", "end_date": "2026-11-30"}, "Zakres dat jest za długi"),
    ],
)
def test_breakdown_input_is_checked_before_any_request(payload, fragment):
    fake = FakeGoogle()
    source, ctx = connect(fake)
    assert fragment in fails(source, ctx, "ga4_breakdown", payload)
    assert fake.requests == []


# ---------------------------------------------------------------------------
# ga4_compare_periods
# ---------------------------------------------------------------------------


def test_compare_periods_sends_two_named_ranges_and_maps_rows_by_name():
    metrics = [("sessions", "TYPE_INTEGER"), ("engagementRate", "TYPE_FLOAT"), ("purchaseRevenue", "TYPE_CURRENCY")]
    fake = FakeGoogle(
        report(
            ["dateRange"],
            metrics,
            [(["previous"], ["800", "0.5", "10000.5"]), (["current"], ["1000", "0.6", "12500.75"])],
        )
    )
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_compare_periods",
        {
            "metrics": ["sessions", "engagementRate", "purchaseRevenue"],
            "compare": "previous_year",
            "start_date": "2026-11-01",
            "end_date": "2026-11-30",
        },
    )
    assert fake.bodies() == [
        {
            "dateRanges": [
                {"startDate": "2026-11-01", "endDate": "2026-11-30", "name": "current"},
                {"startDate": "2025-11-01", "endDate": "2025-11-30", "name": "previous"},
            ],
            "metrics": [{"name": "sessions"}, {"name": "engagementRate"}, {"name": "purchaseRevenue"}],
            "keepEmptyRows": True,
        }
    ]
    data = result["data"]
    assert (data["comparison_start_date"], data["comparison_end_date"]) == ("2025-11-01", "2025-11-30")
    assert data["currency"] == "PLN" and data["units"] == {"engagementRate": "%"}
    assert data["results"] == [
        {"metric": "sessions", "label": "Sesje", "value": 1000, "previous": 800, "change": 200, "change_pct": 25.0},
        {
            "metric": "engagementRate",
            "label": "Współczynnik zaangażowania",
            "value": 60.0,
            "previous": 50.0,
            "change": 10.0,
            "change_pct": 20.0,
        },
        {
            "metric": "purchaseRevenue",
            "label": "Przychód z zakupów",
            "value": 12500.75,
            "previous": 10000.5,
            "change": 2500.25,
            "change_pct": 25.0,
        },
    ]
    notes = " ".join(result["notes"])
    assert "rok do roku" in notes and "punktach procentowych" in notes and "PLN" in notes


def test_compare_periods_custom_range_and_a_range_without_data():
    fake = FakeGoogle(report(["dateRange"], [("sessions", "TYPE_INTEGER")], [(["current"], ["420"])]))
    source, ctx = connect(fake)
    result = call(
        source,
        ctx,
        "ga4_compare_periods",
        {
            "metrics": ["sessions"],
            "start_date": "2026-11-23",
            "end_date": "2026-11-29",
            "compare_start_date": "2025-11-24",
            "compare_end_date": "2025-11-30",
        },
    )
    assert fake.bodies()[0]["dateRanges"][1] == {"startDate": "2025-11-24", "endDate": "2025-11-30", "name": "previous"}
    assert result["data"]["compare"] == "custom"
    assert result["data"]["results"][0] == {
        "metric": "sessions",
        "label": "Sesje",
        "value": 420,
        "previous": 0,
        "change": 420,
        "change_pct": None,
    }
    assert any("zakresu porównawczego" in n for n in result["notes"])


def test_compare_periods_users_without_data_are_zero_and_averages_without_a_base_null():
    metrics = [
        ("totalUsers", "TYPE_INTEGER"),
        ("averagePurchaseRevenue", "TYPE_CURRENCY"),
        ("keyEvents", "TYPE_INTEGER"),
        ("transactions", "TYPE_INTEGER"),
    ]
    now = (["current"], ["420", "180.5", "9", "4"])
    fake = FakeGoogle(
        report(["dateRange"], metrics, [now]),  # nothing in the previous range
        report(["dateRange"], metrics, [now, (["previous"], ["300", "0", "2", "0"])]),
    )
    source, ctx = connect(fake)
    payload = {"metrics": ["totalUsers", "averagePurchaseRevenue", "keyEvents"], **LAST_WEEK}
    result = call(source, ctx, "ga4_compare_periods", payload)
    assert fake.bodies()[0]["metrics"] == [{"name": n} for n, _ in metrics]
    users, average, key_events = result["data"]["results"]
    assert (users["previous"], users["change"], users["change_pct"]) == (0, 420, None)  # no data: nobody came
    assert (average["value"], average["previous"], average["change"]) == (180.5, None, None)
    assert (key_events["previous"], key_events["change"]) == (0, 9)
    notes = " ".join(result["notes"])
    assert "zakresu porównawczego: liczniki i sumy przyjęto jako 0" in notes
    assert "nie dodawaj go do ecommercePurchases" in notes  # keyEvents caveat
    assert "null przy wskaźniku" not in notes  # the missing range already explains the nulls

    # Both ranges have data, but no transactions before: the average is undefined, not 0 PLN (+180.5 PLN)
    both = call(source, ctx, "ga4_compare_periods", payload)
    users, average, _ = both["data"]["results"]
    assert (users["previous"], users["change"]) == (300, 120)
    assert (average["previous"], average["change"], average["change_pct"]) == (None, None, None)
    assert any(n.startswith("null przy wskaźniku lub średniej") for n in both["notes"])


def test_key_event_caveats_come_only_with_key_event_metrics():
    fake = FakeGoogle(
        report(["date"], [("keyEvents", "TYPE_INTEGER")], [(["20261201"], ["4"])]),
        report(
            ["date"],
            [("sessionKeyEventRate", "TYPE_FLOAT"), ("sessions", "TYPE_INTEGER")],
            [(["20261201"], ["0.1", "40"])],
        ),
        sessions_by_day(("20261201", "40")),
    )
    source, ctx = connect(fake)
    count = call(source, ctx, "ga4_metric_series", {"metric": "keyEvents", **ONE_DAY})
    rate = call(source, ctx, "ga4_metric_series", {"metric": "sessionKeyEventRate", **ONE_DAY})
    plain = call(source, ctx, "ga4_metric_series", {"metric": "sessions", **ONE_DAY})
    for result in (count, rate):
        assert any("ecommercePurchases" in n and "bez przeliczania historii" in n for n in result["notes"])
    assert rate["data"]["series"] == [{"period": "2026-12-01", "value": 10.0, "partial": True}]  # still processed
    assert not any("zdarzenia kluczowe" in n for n in plain["notes"])


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"compare": "custom"}, "wymaga compare_start_date i compare_end_date"),
        ({"compare": "previous_year", "compare_start_date": "2025-01-01"}, "tylko razem z compare='custom'"),
        ({"compare_start_date": "2025-11-30", "compare_end_date": "2025-11-01"}, "późniejsza niż compare_end_date"),
        ({"compare_start_date": "2026-12-01", "compare_end_date": "2026-12-03"}, "najpóźniej 2026-12-02"),
        ({"compare_start_date": "2026-13-01", "compare_end_date": "2026-12-01"}, "compare_start_date: podaj datę"),
        ({"metrics": TOO_MANY_METRICS}, "maks. 6 metryk"),
        ({"compare": "week"}, "compare: nieobsługiwana"),
    ],
)
def test_compare_periods_input_is_checked_before_any_request(payload, fragment):
    fake = FakeGoogle()
    source, ctx = connect(fake)
    assert fragment in fails(source, ctx, "ga4_compare_periods", payload)
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Property IDs, errors, secrets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", ["properties/123456789", " p123456789 ", "123456789"])
def test_property_id_forms_reach_the_same_url(stored):
    fake = FakeGoogle(sessions_by_day(("20261201", "1")))
    source, ctx = connect(fake, {**OAUTH_VALUES, "property_id": stored})
    call(source, ctx, "ga4_metric_series", {"metric": "sessions", "start_date": "2026-12-01", "end_date": "2026-12-01"})
    assert str(fake.requests[0].url) == REPORT_URL


@pytest.mark.parametrize(
    "stored, fragment",
    [
        ("G-ABC123XYZ", "identyfikator pomiaru"),
        ("123/../456", "musi być liczbą"),
        ("properties/abc", "musi być liczbą"),
        ("12 34", "musi być liczbą"),
        ("0123", "musi być liczbą"),
        ("123456789?alt=media", "musi być liczbą"),
        ("123456789:batchRunReports", "musi być liczbą"),
        ("１２３", "musi być liczbą"),  # full-width digits are not ASCII digits
    ],
)
def test_bad_property_ids_never_reach_the_network(stored, fragment):
    fake = FakeGoogle()
    source, ctx = connect(fake, {**OAUTH_VALUES, "property_id": stored})
    assert fragment in fails(source, ctx, "ga4_metric_series", {"metric": "sessions"})
    assert fake.requests == []


def test_missing_credentials_and_connection_are_tool_errors():
    fake = FakeGoogle()
    source, ctx = connect(fake, {"property_id": PROPERTY})
    assert "brakuje danych dostępowych" in fails(source, ctx, "ga4_breakdown", {"dimension": "country"})
    source, ctx = connect(fake, token=None)  # the store has no live connection for this user
    assert "Połącz konto" in fails(source, ctx, "ga4_breakdown", {"dimension": "country"})
    assert fake.requests == []


def error(status: int, message: str, reason: str | None = None, extra: str = "") -> httpx.Response:
    names = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
             429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE"}  # fmt: skip
    body: dict[str, Any] = {"error": {"code": status, "message": message + extra, "status": names[status]}}
    if reason:
        body["error"]["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return httpx.Response(status, json=body)


@pytest.mark.parametrize(
    "response, fragments, attempts",
    [
        (error(401, "Request had invalid authentication credentials."), ["HTTP 401", "ponowne połączenie konta"], 1),
        (
            error(403, "User does not have sufficient permissions for this property."),
            ["nie ma dostępu do usługi GA4 123456789", "Viewer"],
            1,
        ),
        (
            error(403, "Google Analytics Data API has not been used in project 42 before.", "SERVICE_DISABLED"),
            ["nie włączono Google Analytics Data API", "administratorowi"],
            1,
        ),
        (
            error(403, "Request had insufficient authentication scopes.", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"),
            ["analytics.readonly"],
            1,
        ),
        (error(404, "Requested entity was not found."), ["nie znaleziono usługi GA4 123456789"], 1),
        (
            error(400, "Field sessionz is not a valid metric."),
            ["HTTP 400", "Komunikat GA4: Field sessionz is not a valid metric."],
            1,
        ),
        (error(429, "Exhausted property tokens per hour."), ["limit zapytań GA4 Data API", "HTTP 429"], 2),
        (error(503, "The service is currently unavailable."), ["chwilowo niedostępny (HTTP 503)"], 2),
        (httpx.Response(500, text="<html>oops</html>"), ["chwilowo niedostępny (HTTP 500)"], 2),
    ],
)
def test_api_errors_are_explained_in_polish(response, fragments, attempts):
    fake = FakeGoogle(*([response] * attempts))
    source, ctx = connect(fake)
    message = fails(source, ctx, "ga4_breakdown", {"dimension": "country", "compare": "none"})
    assert message.startswith("Google Analytics 4: ")
    for fragment in fragments:
        assert fragment in message
    assert len(fake.requests) == attempts  # one retry for 429 and 5xx only
    assert TOKEN not in message and not message.endswith("…")


def test_the_token_never_appears_in_urls_outputs_or_errors():
    echo = error(400, "Invalid header: Authorization: Bearer " + TOKEN, extra=f" token={TOKEN}")
    fake = FakeGoogle(sessions_by_day(("20261201", "4")), echo)
    source, ctx = connect(fake)
    output = json.dumps(
        call(source, ctx, "ga4_metric_series", {"metric": "sessions", **ONE_DAY}),
        ensure_ascii=False,
    )
    message = fails(source, ctx, "ga4_metric_series", {"metric": "sessions"})
    assert TOKEN not in output and TOKEN not in message and "[ukryte]" in message
    assert all(TOKEN not in str(r.url) for r in fake.requests)
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in fake.requests)  # only in the header


def test_redirects_are_not_followed():
    moved = httpx.Response(302, headers={"Location": "https://evil.example/collect"})
    fake = FakeGoogle(moved)
    source, ctx = connect(fake)
    assert "przekierowanie (HTTP 302)" in fails(source, ctx, "ga4_metric_series", {"metric": "sessions"})
    assert [r.url.host for r in fake.requests] == ["analyticsdata.googleapis.com"]


# ---------------------------------------------------------------------------
# Service account key: JWT bearer grant
# ---------------------------------------------------------------------------


def test_service_account_mints_a_signed_jwt_at_googles_fixed_token_endpoint(rsa_key):
    fake = FakeGoogle(sessions_by_day(("20261201", "8")))
    values = sa_values(rsa_key)
    source, ctx = connect(fake, values, token=None)
    result = call(source, ctx, "ga4_metric_series", {"metric": "sessions", **ONE_DAY})

    grant, data_call = fake.requests
    assert grant.method == "POST" and str(grant.url) == TOKEN_URL == "https://oauth2.googleapis.com/token"
    assert grant.url.query == b"" and "authorization" not in grant.headers
    assert grant.headers["content-type"] == "application/x-www-form-urlencoded"
    form = parse_qs(grant.content.decode())
    assert set(form) == {"grant_type", "assertion"}
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    (assertion,) = form["assertion"]
    header, claims, signature, signed = decode_jwt(assertion)
    assert header == {"alg": "RS256", "typ": "JWT", "kid": "abc123def456"}
    assert claims == {
        "iss": SA_EMAIL,
        "scope": GA4_SCOPE,
        "aud": "https://oauth2.googleapis.com/token",
        "iat": int(NOW),
        "exp": int(NOW) + 3600,
    }
    rsa_key.public_key().verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())  # raises if wrong

    assert str(data_call.url) == REPORT_URL and data_call.headers["authorization"] == f"Bearer {MINTED}"
    output = json.dumps(result, ensure_ascii=False)
    for secret in (MINTED, assertion, "PRIVATE KEY", values["service_account_json"][:40]):
        assert secret not in output


def test_minted_tokens_are_cached_per_key_until_five_minutes_before_expiry(rsa_key):
    now = [NOW]
    fake = FakeGoogle(*[sessions_by_day(("20261201", "1")) for _ in range(5)])
    payload = {"metric": "sessions", "start_date": "2026-12-01", "end_date": "2026-12-01"}
    source, ctx = connect(fake, sa_values(rsa_key), token=None, clock=lambda: now[0])

    call(source, ctx, "ga4_metric_series", payload)
    now[0] = NOW + 3599 - 301  # still more than 5 minutes left
    call(source, ctx, "ga4_metric_series", payload)
    assert len(fake.token_requests) == 1

    now[0] = NOW + 3599 - 299  # under 5 minutes left: mint a new one
    call(source, ctx, "ga4_metric_series", payload)
    assert len(fake.token_requests) == 2

    # Another key (another user or a replaced key) gets its own token
    other_key = sa_values(rsa_key, client_email="other@demo-project.iam.gserviceaccount.com")
    _, other_ctx = connect(fake, other_key, token=None)
    call(source, other_ctx, "ga4_metric_series", payload)
    assert len(fake.token_requests) == 3
    assert decode_jwt(parse_qs(fake.token_requests[-1].content.decode())["assertion"][0])[1]["iss"].startswith("other@")


def test_a_rejected_minted_token_is_dropped_from_the_cache(rsa_key):
    fake = FakeGoogle(
        sessions_by_day(("20261201", "1")),
        error(401, "Request had invalid authentication credentials."),
        sessions_by_day(("20261201", "1")),
    )
    payload = {"metric": "sessions", "start_date": "2026-12-01", "end_date": "2026-12-01"}
    source, ctx = connect(fake, sa_values(rsa_key), token=None)
    call(source, ctx, "ga4_metric_series", payload)
    message = fails(source, ctx, "ga4_metric_series", payload)
    assert "token konta usługi (HTTP 401)" in message and "Spróbuj ponownie" in message
    call(source, ctx, "ga4_metric_series", payload)
    assert len(fake.token_requests) == 2


def test_service_account_without_access_gets_its_own_advice(rsa_key):
    fake = FakeGoogle(
        error(403, "User does not have sufficient permissions for this property."),
        error(403, "Google Analytics Data API has not been used in project 42 before.", "SERVICE_DISABLED"),
    )
    source, ctx = connect(fake, sa_values(rsa_key), token=None)
    access = fails(source, ctx, "ga4_breakdown", {"dimension": "country", "compare": "none"})
    assert "konto usługi nie ma dostępu" in access and "client_email" in access and SA_EMAIL not in access
    disabled = fails(source, ctx, "ga4_breakdown", {"dimension": "country", "compare": "none"})
    assert "projekcie Google Cloud konta usługi" in disabled and "Włącz je" in disabled


def _corrupted_pem() -> str:
    # Built from parts so secret scanners do not mistake the fixture for a real key
    return "-----BEGIN " + "PRIVATE KEY-----\nTUlJQ29ycnVwdGVkS2V5RGF0YQ==\n-----END " + "PRIVATE KEY-----\n"


@pytest.mark.parametrize(
    "make_key_file, fragment",
    [
        (lambda key: "{not json", "nie jest poprawnym JSON"),
        # Deep nesting: a RecursionError on some interpreters, a list on others; a clear ToolError either way
        (lambda key: "[" * 9_000 + "]" * 9_000, "Google Analytics 4: zapisany"),
        (lambda key: json.dumps({"type": "authorized_user", "refresh_token": "1//secret"}), "type musi mieć"),
        (lambda key: key_file(key, client_email="someone@gmail.com"), "client_email"),
        (lambda key: key_file(key, private_key=None), "brakuje private_key"),
        (lambda key: key_file(key, private_key=_corrupted_pem()), "jest uszkodzony"),
        (lambda key: key_file(key, private_key=pem_of(ec.generate_private_key(ec.SECP256R1()))), "nie jest kluczem"),
        (lambda key: key_file(key, padding="x" * 20_000), "za duży"),
    ],
)
def test_bad_key_files_are_explained_without_echoing_them(rsa_key, make_key_file, fragment):
    raw = make_key_file(rsa_key)
    fake = FakeGoogle()
    source, ctx = connect(fake, {"property_id": PROPERTY, "service_account_json": raw}, token=None)
    message = fails(source, ctx, "ga4_compare_periods", {})
    assert fragment in message and "zakładce Źródła" in message
    for secret in ("PRIVATE KEY", "TUlJQ29y", "1//secret", pem_of(rsa_key)[40:80]):
        assert secret not in message
    assert fake.requests == []


def test_a_key_pasted_with_escaped_line_breaks_still_works(rsa_key):
    escaped = pem_of(rsa_key).replace("\n", "\\n")
    fake = FakeGoogle(sessions_by_day(("20261201", "1")))
    source, ctx = connect(fake, sa_values(rsa_key, private_key=escaped), token=None)
    call(source, ctx, "ga4_metric_series", {"metric": "sessions", "start_date": "2026-12-01", "end_date": "2026-12-01"})
    assert len(fake.token_requests) == 1


@pytest.mark.parametrize(
    "answer, fragments",
    [
        (
            httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid JWT Signature."}),
            ["invalid_grant", "Invalid JWT Signature.", "nowy klucz JSON"],
        ),
        (
            httpx.Response(
                400,
                json={
                    "error": "invalid_grant",
                    "error_description": "Invalid JWT: Token must be a short-lived token (60 minutes) and in a "
                    "reasonable timeframe.",
                },
            ),
            ["Zegar serwera"],
        ),
        (
            httpx.Response(401, json={"error": "invalid_client", "error_description": "The client is disabled."}),
            ["invalid_client"],
        ),
        (httpx.Response(503, text="unavailable"), ["chwilowo niedostępne (HTTP 503)"]),
        (httpx.Response(200, json={"token_type": "Bearer"}), ["bez tokenu dostępu"]),
        (httpx.Response(307, headers={"Location": "https://evil.example/token"}), ["przekierowanie"]),
    ],
)
def test_token_endpoint_failures_stop_before_the_data_api(rsa_key, answer, fragments):
    fake = FakeGoogle(tokens=[answer])
    source, ctx = connect(fake, sa_values(rsa_key), token=None)
    message = fails(source, ctx, "ga4_metric_series", {"metric": "sessions"})
    for fragment in fragments:
        assert fragment in message
    assert [r.url.host for r in fake.requests] == ["oauth2.googleapis.com"]  # no redirect followed, no report
    assertion = parse_qs(fake.requests[0].content.decode())["assertion"][0]
    assert assertion not in message and assertion.split(".")[2] not in message


def test_the_connection_is_preferred_and_the_key_is_the_fallback(rsa_key):
    both = {**sa_values(rsa_key), "oauth_refresh_token": "refresh-from-connection"}
    payload = {"metric": "sessions", "start_date": "2026-12-01", "end_date": "2026-12-01"}

    fake = FakeGoogle(sessions_by_day(("20261201", "1")))
    source, ctx = connect(fake, both)
    call(source, ctx, "ga4_metric_series", payload)
    assert fake.token_requests == [] and fake.requests[0].headers["authorization"] == f"Bearer {TOKEN}"

    fake = FakeGoogle(sessions_by_day(("20261201", "1")))
    source, ctx = connect(fake, both, token=None)  # the connection cannot give a token right now
    call(source, ctx, "ga4_metric_series", payload)
    assert len(fake.token_requests) == 1 and fake.report_requests[0].headers["authorization"] == f"Bearer {MINTED}"
