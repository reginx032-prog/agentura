"""Google Ads connector against a fake of its REST API (httpx.MockTransport: no network, no real tokens).

Fixtures follow the documented REST shapes: camelCase fields, int64 values as
strings (costMicros, clicks, monthlySearches...), MonthOfYear enum names and
GoogleAdsFailure error details.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx
import pytest

from agentcore.builtin_tools import calculate_trend
from agentcore.memory import InMemoryStore
from agentcore.sources import InMemoryCredentialStore, SourceStatus
from agentcore.sources import google_ads
from agentcore.sources.api import MAX_PROVIDER_MESSAGE, ApiClient
from agentcore.sources.credentials import AccessToken
from agentcore.sources.google_ads import GoogleAdsSource
from agentcore.tools import ToolContext, ToolError

TODAY = date(2026, 12, 3)  # a Thursday: the last complete day is Wednesday 2026-12-02
TOKEN = "ya29.TEST-SECRET-TOKEN-42"
REFRESH = "1//stored-refresh-SECRET"
API = "https://googleads.googleapis.com/v26/customers/1234567890"
SEARCH = f"{API}/googleAds:search"
METRICS = "metrics.cost_micros, metrics.clicks, metrics.impressions, metrics.conversions, metrics.conversions_value"
TOOLS = [
    "google_ads_performance_series",
    "google_ads_breakdown",
    "google_ads_keyword_volume",
    "google_ads_keyword_ideas",
]
ACCOUNT_ROW = {
    "customer": {"resourceName": "customers/1234567890", "currencyCode": "PLN", "descriptiveName": "Sklep testowy"}
}

Reply = tuple[int, Any]
Responder = Callable[[dict[str, Any]], Reply]


class FakeAds:
    """The Google Ads REST API: records every request; reports answer by fragments of their GAQL."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._reports: list[tuple[tuple[str, ...], Reply | Responder]] = []
        self.planner: dict[str, Reply] = {}

    def on_report(self, *fragments: str, reply: Reply | Responder) -> None:
        """Answer a report whose query contains every fragment (the first registered match wins)."""
        self._reports.append((fragments, reply))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith("/googleAds:search"):
            query = body.get("query", "")
            matches = (r for fragments, r in self._reports if all(f in query for f in fragments))
            reply = next(matches, (200, {"results": [ACCOUNT_ROW]}))
        else:
            reply = self.planner.get(request.url.path.rpartition(":")[2], (404, None))
        status, payload = reply(body) if callable(reply) else reply
        return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)

    def queries(self) -> list[str]:
        return [json.loads(r.content)["query"] for r in self.requests if r.url.path.endswith("/googleAds:search")]

    def body(self, method: str) -> dict[str, Any]:
        (request,) = [r for r in self.requests if r.url.path.endswith(f":{method}")]
        return json.loads(request.content)


@pytest.fixture(autouse=True)
def _default_api_version(monkeypatch):
    monkeypatch.delenv(google_ads.VERSION_ENV, raising=False)


def connect(
    fake: FakeAds | None = None,
    values: dict[str, str] | None = None,
    token: str | None = TOKEN,
) -> tuple[GoogleAdsSource, ToolContext, FakeAds]:
    fake = fake or FakeAds()
    store = InMemoryCredentialStore()
    stored = {"customer_id": "123-456-7890", "oauth_refresh_token": REFRESH} if values is None else values
    store.set("u1", "google_ads", stored)
    if token:
        store.set_access_token("u1", "google_ads", AccessToken(token, provider="google"))
    ctx = ToolContext(
        agent_id="a",
        run_id="r",
        user_id="u1",
        memory=InMemoryStore(),
        credentials=lambda sid: store.get("u1", sid),
        access_token=lambda sid: store.access_token("u1", sid),
        today=TODAY,
    )
    return GoogleAdsSource(ApiClient(transport=httpx.MockTransport(fake), retry_delay=0)), ctx, fake


def run(source: GoogleAdsSource, ctx: ToolContext, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    tool = next(t for t in source.tools() if t.name == name)
    return json.loads(tool.run(payload, ctx))


def failure(source: GoogleAdsSource, ctx: ToolContext, name: str, payload: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as e:
        run(source, ctx, name, payload)
    return str(e.value)


def row(segments: dict[str, str] | None = None, *, cost=0.0, clicks=0, impressions=0, conv=0.0, value=0.0, **resources):
    """A REST report row: int64 metrics as strings, doubles as numbers."""
    out: dict[str, Any] = {"customer": {"resourceName": "customers/1234567890", "currencyCode": "PLN"}, **resources}
    if segments:
        out["segments"] = segments
    out["metrics"] = {
        "costMicros": str(round(cost * 1_000_000)),
        "clicks": str(clicks),
        "impressions": str(impressions),
        "conversions": conv,
        "conversionsValue": value,
    }
    return out


def campaign(cid: str, name: str, **extra: str) -> dict[str, str]:
    return {"resourceName": f"customers/1234567890/campaigns/{cid}", "id": cid, "name": name, **extra}


def ads_error(status: int, category: str, code: str, message: str = "Error.", **failure_details: Any) -> dict[str, Any]:
    error: dict[str, Any] = {"errorCode": {category: code}, "message": message}
    if failure_details:
        error["details"] = failure_details
    return {
        "error": {
            "code": status,
            "message": "Request contains an invalid argument.",
            "status": "INVALID_ARGUMENT",
            "details": [
                {
                    "@type": "type.googleapis.com/google.ads.googleads.v26.errors.GoogleAdsFailure",
                    "errors": [error],
                    "requestId": "req-123",
                }
            ],
        }
    }


def google_error(status: int, reason: str, message: str) -> dict[str, Any]:
    info = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason, "domain": "googleapis.com"}
    return {"error": {"code": status, "message": message, "status": "PERMISSION_DENIED", "details": [info]}}


def month_labels(first: str, count: int) -> list[str]:
    year, month = int(first[:4]), int(first[5:])
    labels = []
    for _ in range(count):
        labels.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return labels


def volumes(values: dict[str, int]) -> list[dict[str, str]]:
    names = google_ads.MONTHS_OF_YEAR
    return [{"year": p[:4], "month": names[int(p[5:]) - 1], "monthlySearches": str(v)} for p, v in values.items()]


LAST_24 = month_labels("2024-12", 24)  # the 24 complete months before 2026-12
LAST_24_RANGE = {"start": {"year": 2024, "month": "DECEMBER"}, "end": {"year": 2026, "month": "NOVEMBER"}}


# ---------------------------------------------------------------------------
# The class and its tools
# ---------------------------------------------------------------------------


def test_implemented_with_four_tools_and_ready_once_connected():
    source = GoogleAdsSource()
    assert GoogleAdsSource.implemented is True and GoogleAdsSource.planned_tools == []
    assert [t.name for t in source.tools()] == TOOLS
    store = InMemoryCredentialStore()
    assert source.status("u1", store) == SourceStatus.needs_connection
    store.set("u1", "google_ads", {"customer_id": "123-456-7890", "oauth_refresh_token": "x"})
    assert source.status("u1", store) == SourceStatus.ready
    info = source.info("u1", store)
    assert info.implemented is True and info.status == SourceStatus.ready and info.planned_tools == []
    assert [line.partition(":")[0] for line in info.tools] == TOOLS
    assert all(len(line) < 160 for line in info.tools)  # the GUI shows each tool's first sentence


def test_schemas_are_closed_and_enumerate_every_choice():
    schemas = {t.name: t.input_schema for t in GoogleAdsSource().tools()}
    for name, schema in schemas.items():
        assert schema["type"] == "object" and schema["additionalProperties"] is False, name
        assert set(schema["required"]) <= set(schema["properties"]), name
    series, breakdown = schemas["google_ads_performance_series"], schemas["google_ads_breakdown"]
    assert series["properties"]["metric"]["enum"] == list(google_ads.METRICS)
    assert series["properties"]["granularity"]["enum"] == ["day", "week", "month"]
    assert breakdown["properties"]["level"]["enum"] == ["campaign", "ad_group", "keyword", "search_term"]
    assert breakdown["properties"]["compare"]["enum"] == ["none", "previous_period", "previous_year"]
    for name in ("google_ads_keyword_volume", "google_ads_keyword_ideas"):
        props = schemas[name]["properties"]
        assert "PL" in props["country"]["enum"] and "pl" in props["language"]["enum"]
        assert props["keywords"]["items"]["maxLength"] == 80
    assert schemas["google_ads_keyword_volume"]["properties"]["keywords"]["maxItems"] == 20
    assert schemas["google_ads_keyword_ideas"]["properties"]["keywords"]["maxItems"] == 10
    # The API averages avgMonthlySearches over the requested range (up to 48 months), not always 12
    volume = next(t for t in GoogleAdsSource().tools() if t.name == "google_ads_keyword_volume")
    assert "avg_monthly_searches (średnia z całego zakresu months)" in volume.description


# ---------------------------------------------------------------------------
# google_ads_performance_series
# ---------------------------------------------------------------------------


def test_weekly_account_series_request_and_mapping():
    fake = FakeAds()
    rows = [
        row({"week": "2026-08-31"}, cost=12.5, clicks=40, impressions=1000, conv=2.0, value=300.0),
        row({"week": "2026-09-14"}, cost=30.0, clicks=90, impressions=3000, conv=3.5, value=420.5),
    ]
    fake.on_report("segments.week", reply=(200, {"results": rows, "fieldMask": "customer.currencyCode,segments.week"}))
    source, ctx, fake = connect(fake)
    out = run(
        source,
        ctx,
        "google_ads_performance_series",
        {"metric": "cost", "granularity": "week", "start_date": "2026-09-02", "end_date": "2026-09-20"},
    )

    (request,) = fake.requests
    assert request.method == "POST" and str(request.url) == SEARCH
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert "developer-token" not in request.headers  # sunset on 2026-09-09
    assert "login-customer-id" not in request.headers  # no manager account given
    assert json.loads(request.content) == {
        "query": f"SELECT customer.currency_code, segments.week, {METRICS} FROM customer "
        "WHERE segments.date BETWEEN '2026-09-02' AND '2026-09-20'"
    }

    data = out["data"]
    assert (data["customer_id"], data["metric"], data["granularity"]) == ("123-456-7890", "cost", "week")
    assert (data["start_date"], data["end_date"], data["currency"]) == ("2026-09-02", "2026-09-20", "PLN")
    assert data["series"] == [
        {"period": "2026-08-31", "value": 12.5, "partial": True},  # the week began before start_date
        {"period": "2026-09-07", "value": 0},  # no row: no activity that week
        {"period": "2026-09-14", "value": 30.0},
    ]
    assert data["total"] == 42.5
    assert data["summary"] == {
        "cost": 42.5,
        "clicks": 130,
        "impressions": 4000,
        "conversions": 5.5,
        "conversions_value": 720.5,
        "ctr": 3.25,
        "average_cpc": 0.33,
        "cost_per_conversion": 7.73,
        "roas": 16.95,
    }
    assert out["source"]["id"] == "google_ads" and out["source"]["url"] == google_ads.REPORTS_UI
    notes = " ".join(out["notes"])
    assert "partial: true" in notes and "PLN" in notes


@pytest.mark.parametrize(
    "granularity, segment, start, end",
    [
        ("week", "segments.week", "2026-08-31", "2026-11-29"),  # 13 complete weeks, Monday to Sunday
        ("month", "segments.month", "2025-11-01", "2026-11-30"),  # 13 complete months
        ("day", "segments.date", "2026-11-03", "2026-12-02"),  # 30 days up to yesterday
    ],
)
def test_default_series_range_and_no_activity(granularity, segment, start, end):
    fake = FakeAds()
    fake.on_report(f"customer.currency_code, {segment},", reply=(200, {}))  # no rows: nothing was spent
    source, ctx, fake = connect(fake)
    out = run(source, ctx, "google_ads_performance_series", {"metric": "clicks", "granularity": granularity})
    series_query, scope_query = fake.queries()
    assert series_query.endswith(f"FROM customer WHERE segments.date BETWEEN '{start}' AND '{end}'")
    # Without rows, an unsegmented query gives the currency (it always returns the account)
    assert scope_query == (
        f"SELECT customer.currency_code, customer.descriptive_name, {METRICS} FROM customer "
        f"WHERE segments.date BETWEEN '{start}' AND '{end}'"
    )
    data = out["data"]
    assert (data["start_date"], data["end_date"], data["currency"], data["total"]) == (start, end, "PLN", 0)
    assert data["series"] and all(p["value"] == 0 and "partial" not in p for p in data["series"])
    notes = " ".join(out["notes"])
    assert "Brak aktywności" in notes
    assert ("pełne okresy" in notes) == (granularity != "day")


@pytest.mark.parametrize(
    "granularity, end, start, last_period",
    [
        ("month", "2026-06-15", "2025-06-01", "2026-06"),  # 13 months ending with the end's month
        ("week", "2026-11-25", "2026-08-31", "2026-11-23"),  # 13 weeks ending with the end's week
    ],
)
def test_only_an_end_date_gives_13_whole_periods(granularity, end, start, last_period):
    fake = FakeAds()
    fake.on_report(f"customer.currency_code, segments.{granularity},", reply=(200, {}))
    source, ctx, fake = connect(fake)
    payload = {"metric": "cost", "granularity": granularity, "end_date": end}
    out = run(source, ctx, "google_ads_performance_series", payload)
    assert fake.queries()[0].endswith(f"BETWEEN '{start}' AND '{end}'")
    series = out["data"]["series"]
    assert len(series) == 13 and "partial" not in series[0]
    assert series[-1] == {"period": last_period, "value": 0.0, "partial": True}  # the end cuts the last period


def test_monthly_series_marks_partial_months_and_feeds_calculate_trend():
    fake = FakeAds()
    months = ["2026-06-01", "2026-07-01", "2026-08-01", "2026-09-01", "2026-10-01", "2026-11-01", "2026-12-01"]
    rows = [row({"month": m}, cost=100.0 + i, clicks=10 + i, impressions=500) for i, m in enumerate(months)]
    fake.on_report("segments.month", reply=(200, {"results": rows}))
    source, ctx, fake = connect(fake)
    out = run(
        source,
        ctx,
        "google_ads_performance_series",
        {"metric": "clicks", "granularity": "month", "start_date": "2026-06-15", "end_date": "2026-12-31"},
    )
    assert fake.queries()[0].endswith("BETWEEN '2026-06-15' AND '2026-12-02'")  # no data after yesterday
    series = out["data"]["series"]
    assert [p["period"] for p in series] == [m[:7] for m in months]
    assert [p.get("partial", False) for p in series] == [True, False, False, False, False, False, True]
    assert out["data"]["total"] == sum(range(10, 17))
    assert any("2026-12-02" in n for n in out["notes"])  # the end was moved, and the model is told

    whole = [{"period": p["period"], "value": p["value"]} for p in series if not p.get("partial")]
    trend = calculate_trend.run({"label": "Kliknięcia", "series": whole}, ctx)
    assert json.loads(trend)["direction"] == "rising"


def test_daily_series_by_campaign_uses_only_the_validated_id():
    fake = FakeAds()
    rows = [
        row({"date": "2026-11-30"}, cost=10.0, clicks=5, impressions=100, conv=1.0, value=80.0,
            campaign=campaign("111222333", "Brand")),
        row({"date": "2026-12-02"}, cost=0.0, clicks=0, impressions=50, campaign=campaign("111222333", "Brand PL")),
    ]  # fmt: skip
    fake.on_report("FROM campaign WHERE campaign.id = 111222333", reply=(200, {"results": rows}))
    source, ctx, fake = connect(fake)
    payload = {"metric": "roas", "granularity": "day", "start_date": "2026-11-30", "end_date": "2026-12-02"}
    out = run(source, ctx, "google_ads_performance_series", {**payload, "campaign_id": 111222333})
    assert fake.queries() == [
        f"SELECT customer.currency_code, campaign.id, campaign.name, segments.date, {METRICS} FROM campaign "
        "WHERE campaign.id = 111222333 AND segments.date BETWEEN '2026-11-30' AND '2026-12-02'"
    ]
    data = out["data"]
    assert data["campaign"] == {"id": "111222333", "name": "Brand PL"}  # the latest name
    assert data["unit"] == "wartość konwersji / koszt"
    assert data["series"] == [{"period": "2026-11-30", "value": 8.0}]  # no cost on 12-01 and 12-02: no ROAS
    assert data["overall"] == 8.0 and "total" not in data
    notes = " ".join(out["notes"])
    assert "bez kosztu (2)" in notes and "dnia kliknięcia" in notes  # conversions of recent days still arrive


@pytest.mark.parametrize(
    "bad",
    [
        "1 OR 1=1", "111; DROP", "abc", "-5", "0", "012", "1" * 20, 1.5, True, "1/../2",
        "1٢٣",  # Arabic-Indic digits: \d and int() accept them, GAQL must not get them
        "１２３",  # full-width digits
    ],
)  # fmt: skip
def test_campaign_id_must_be_a_numeric_id(bad):
    source, ctx, fake = connect()
    message = failure(source, ctx, "google_ads_performance_series", {"metric": "cost", "campaign_id": bad})
    assert "campaign_id" in message and fake.requests == []
    message = failure(source, ctx, "google_ads_breakdown", {"level": "ad_group", "campaign_id": bad})
    assert "campaign_id" in message and fake.requests == []


def test_series_of_a_missing_campaign_is_an_error():
    fake = FakeAds()
    fake.on_report("segments.week", reply=(200, {}))
    fake.on_report("FROM campaign WHERE campaign.id = 999", reply=(200, {}))  # unsegmented: no such campaign
    source, ctx, fake = connect(fake)
    message = failure(source, ctx, "google_ads_performance_series", {"metric": "cost", "campaign_id": "999"})
    assert "nie ma kampanii o identyfikatorze 999" in message and "google_ads_breakdown" in message


def test_long_monthly_ranges_cover_whole_months_and_11_years():
    fake = FakeAds()
    fake.on_report("segments.month", reply=(200, {}))
    source, ctx, fake = connect(fake)
    out = run(
        source,
        ctx,
        "google_ads_performance_series",
        {"metric": "cost", "granularity": "month", "start_date": "2020-03-15", "end_date": "2026-12-02"},
    )
    assert fake.queries()[0].endswith("BETWEEN '2020-03-01' AND '2026-11-30'")
    assert out["data"]["series"][0] == {"period": "2020-03", "value": 0.0}
    assert len(out["data"]["series"]) == 81 and not any(p.get("partial") for p in out["data"]["series"])
    assert any("pełne miesiące" in n for n in out["notes"])

    fake.requests.clear()
    payload = {"metric": "cost", "granularity": "month", "start_date": "2014-01-01"}
    out = run(source, ctx, "google_ads_performance_series", payload)
    assert fake.queries()[0].endswith("BETWEEN '2016-01-01' AND '2026-11-30'")  # 11 years of monthly data
    assert any("2016-01-01" in n for n in out["notes"])


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"granularity": "day", "start_date": "2025-01-01", "end_date": "2026-12-01"}, "maks. 400 dni"),
        ({"granularity": "week", "end_date": "2023-11-15"}, "37 miesięcy"),
        ({"granularity": "month", "end_date": "2015-06-30"}, "2016-01-01"),
        ({"start_date": "2026-11-20", "end_date": "2026-11-01"}, "późniejsza niż end_date"),
        ({"start_date": "01.11.2026"}, "RRRR-MM-DD"),
        ({"end_date": 20261101}, "RRRR-MM-DD"),
        ({"granularity": "quarter"}, "day, week albo month"),
    ],
)
def test_series_date_and_granularity_errors(payload, fragment):
    source, ctx, fake = connect()
    message = failure(source, ctx, "google_ads_performance_series", {"metric": "cost", **payload})
    assert fragment in message and fake.requests == []


def test_daily_data_starts_37_months_back():
    fake = FakeAds()
    fake.on_report("segments.date,", reply=(200, {"results": [row({"date": "2023-12-01"}, clicks=3, impressions=9)]}))
    source, ctx, fake = connect(fake)
    out = run(
        source,
        ctx,
        "google_ads_performance_series",
        {"metric": "clicks", "granularity": "day", "start_date": "2023-11-20", "end_date": "2023-12-10"},
    )
    assert fake.queries()[0].endswith("BETWEEN '2023-12-01' AND '2023-12-10'")
    assert out["data"]["series"][0] == {"period": "2023-12-01", "value": 3}
    assert any("2023-12-01" in n for n in out["notes"])


@pytest.mark.parametrize("metric", ["revenue", "", None, 3])
def test_unknown_metric_is_refused(metric):
    source, ctx, fake = connect()
    message = failure(source, ctx, "google_ads_performance_series", {"metric": metric})
    assert "metric" in message and "roas" in message and fake.requests == []


def test_pages_are_followed_with_the_same_query_up_to_a_cap():
    def pages(body: dict[str, Any]) -> Reply:
        token = body.get("pageToken")
        day = "2026-12-01" if token else "2026-11-30"
        reply: dict[str, Any] = {"results": [row({"date": day}, clicks=4, impressions=10)]}
        if token is None:
            reply["nextPageToken"] = "page-2"
        return 200, reply

    fake = FakeAds()
    fake.on_report("segments.date,", reply=pages)
    source, ctx, fake = connect(fake)
    payload = {"metric": "clicks", "granularity": "day", "start_date": "2026-11-30", "end_date": "2026-12-01"}
    out = run(source, ctx, "google_ads_performance_series", payload)
    first, second = (json.loads(r.content) for r in fake.requests)
    assert second == {**first, "pageToken": "page-2"}
    assert out["data"]["series"] == [{"period": "2026-11-30", "value": 4}, {"period": "2026-12-01", "value": 4}]

    endless = FakeAds()
    again = {"results": [row({"date": "2026-11-30"}, clicks=1)], "nextPageToken": "again"}
    endless.on_report("segments.date,", reply=(200, again))
    source, ctx, endless = connect(endless)
    out = run(source, ctx, "google_ads_performance_series", payload)
    assert len(endless.requests) == google_ads.MAX_PAGES
    assert any("obcięto" in n for n in out["notes"])


# ---------------------------------------------------------------------------
# google_ads_breakdown
# ---------------------------------------------------------------------------

ACCOUNT_TOTALS = {
    "results": [
        {
            **ACCOUNT_ROW,
            "metrics": {"costMicros": "200000000", "clicks": "500", "impressions": "20000", "conversions": 20.0,
                        "conversionsValue": 4000.0},
        }
    ]
}  # fmt: skip


def test_breakdown_of_campaigns_with_totals_shares_and_count():
    fake = FakeAds()
    fake.on_report("customer.descriptive_name", reply=(200, ACCOUNT_TOTALS))
    rows = [  # the API sorts by cost; the connector sorts again (ties by clicks)
        row(cost=50.0, clicks=100, impressions=4000, conv=1.0, value=100.0,
            campaign=campaign("222", "Generic", status="ENABLED", advertisingChannelType="SEARCH")),
        row(cost=120.0, clicks=300, impressions=10000, conv=12.0, value=3000.0,
            campaign=campaign("111", "Brand", status="ENABLED", advertisingChannelType="PERFORMANCE_MAX")),
    ]  # fmt: skip
    fake.on_report("FROM campaign WHERE", reply=(200, {"results": rows, "totalResultsCount": "7"}))
    source, ctx, fake = connect(fake)
    out = run(source, ctx, "google_ads_breakdown", {"level": "campaign"})

    scope, report = fake.requests
    assert json.loads(scope.content) == {
        "query": f"SELECT customer.currency_code, customer.descriptive_name, {METRICS} FROM customer "
        "WHERE segments.date BETWEEN '2026-11-03' AND '2026-12-02'"
    }
    assert json.loads(report.content) == {
        "query": f"SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, {METRICS} "
        "FROM campaign WHERE segments.date BETWEEN '2026-11-03' AND '2026-12-02' AND metrics.impressions > 0 "
        "ORDER BY metrics.cost_micros DESC LIMIT 20",
        "searchSettings": {"returnTotalResultsCount": True},
    }
    data = out["data"]
    assert (data["level"], data["start_date"], data["end_date"]) == ("campaign", "2026-11-03", "2026-12-02")
    assert (data["account_name"], data["currency"], data["rows_total"]) == ("Sklep testowy", "PLN", 7)
    assert data["total"]["cost"] == 200.0 and data["total"]["roas"] == 20.0
    brand, generic = data["rows"]
    assert brand == {
        "campaign": "Brand",
        "campaign_id": "111",
        "status": "ENABLED",
        "channel": "PERFORMANCE_MAX",
        "cost": 120.0,
        "clicks": 300,
        "impressions": 10000,
        "conversions": 12.0,
        "conversions_value": 3000.0,
        "ctr": 3.0,
        "average_cpc": 0.4,
        "cost_per_conversion": 10.0,
        "roas": 25.0,
        "share_of_cost": 60.0,
    }
    assert (generic["campaign"], generic["share_of_cost"], generic["roas"]) == ("Generic", 25.0, 2.0)
    assert "comparison" not in data and "comparison" not in brand
    assert any("top 2 wg kosztu spośród 7" in n for n in out["notes"])


def test_breakdown_compared_with_the_previous_year():
    fake = FakeAds()
    fake.on_report("customer.descriptive_name", "'2026-11-03'", reply=(200, ACCOUNT_TOTALS))
    previous_totals = {"results": [{**ACCOUNT_ROW, "metrics": {"costMicros": "100000000", "clicks": "400",
                                                               "impressions": "10000", "conversions": 10.0,
                                                               "conversionsValue": 1000.0}}]}  # fmt: skip
    fake.on_report("customer.descriptive_name", "'2025-11-03'", reply=(200, previous_totals))
    current = [
        row(cost=120.0, clicks=300, impressions=10000, conv=12.0, value=3000.0, campaign=campaign("111", "Brand")),
        row(cost=50.0, clicks=100, impressions=4000, campaign=campaign("222", "Nowa")),
    ]
    fake.on_report("FROM campaign WHERE segments.date BETWEEN '2026-11-03'", reply=(200, {"results": current}))
    before = [row(cost=50.0, clicks=200, impressions=8000, conv=10.0, value=1000.0, campaign=campaign("111", "Brand"))]
    fake.on_report("FROM campaign WHERE segments.date BETWEEN '2025-11-03'", reply=(200, {"results": before}))
    source, ctx, fake = connect(fake)
    out = run(source, ctx, "google_ads_breakdown", {"level": "campaign", "compare": "previous_year", "limit": 5})

    queries = fake.queries()
    assert len(queries) == 4 and queries[0].endswith("BETWEEN '2026-11-03' AND '2026-12-02'")
    assert queries[1].endswith("LIMIT 5")
    assert queries[2].endswith("FROM customer WHERE segments.date BETWEEN '2025-11-03' AND '2025-12-02'")
    assert queries[3] == (
        f"SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, {METRICS} "
        "FROM campaign WHERE segments.date BETWEEN '2025-11-03' AND '2025-12-02' AND metrics.impressions > 0 "
        "AND campaign.id IN (111, 222) ORDER BY metrics.cost_micros DESC LIMIT 10000"
    )
    data = out["data"]
    brand, new = data["rows"]
    assert brand["comparison"]["cost"] == {"previous": 50.0, "change": 70.0, "change_pct": 140.0}
    assert brand["comparison"]["conversions_value"] == {"previous": 1000.0, "change": 2000.0, "change_pct": 200.0}
    assert new["comparison"]["cost"] == {"previous": 0.0, "change": 50.0, "change_pct": None}  # no ads a year ago
    comparison = data["comparison"]
    assert (comparison["type"], comparison["start_date"], comparison["end_date"]) == (
        "previous_year",
        "2025-11-03",
        "2025-12-02",
    )
    assert comparison["total"]["cost"] == 100.0
    assert comparison["change"]["cost"] == {"previous": 100.0, "change": 100.0, "change_pct": 100.0}
    assert comparison["change"]["clicks"] == {"previous": 400, "change": 100, "change_pct": 25.0}


def test_breakdown_of_keywords_compared_with_the_previous_period():
    fake = FakeAds()
    keyword = {
        "criterionId": "999",
        "status": "ENABLED",
        "keyword": {"text": "buty do biegania", "matchType": "PHRASE"},
    }
    group = {"resourceName": "customers/1234567890/adGroups/555", "id": "555", "name": "Buty"}
    now = [row(cost=30.0, clicks=60, impressions=900, campaign=campaign("111", "Brand"), adGroup=group,
               adGroupCriterion=keyword)]  # fmt: skip
    fake.on_report("FROM keyword_view WHERE segments.date BETWEEN '2026-11-03'", reply=(200, {"results": now}))
    before = [row(cost=20.0, clicks=40, impressions=800, campaign=campaign("111", "Brand"), adGroup=group,
                  adGroupCriterion=keyword)]  # fmt: skip
    fake.on_report("FROM keyword_view WHERE segments.date BETWEEN '2026-10-04'", reply=(200, {"results": before}))
    source, ctx, fake = connect(fake)
    out = run(source, ctx, "google_ads_breakdown", {"level": "keyword", "compare": "previous_period"})

    queries = fake.queries()
    assert queries[1].startswith(
        "SELECT campaign.id, campaign.name, ad_group.id, ad_group.name, ad_group_criterion.criterion_id, "
        "ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, ad_group_criterion.status, "
    )
    assert queries[3].endswith(
        "BETWEEN '2026-10-04' AND '2026-11-02' AND metrics.impressions > 0 AND ad_group.id IN (555) "
        "AND ad_group_criterion.criterion_id IN (999) ORDER BY metrics.cost_micros DESC LIMIT 10000"
    )
    (only,) = out["data"]["rows"]
    assert (only["keyword"], only["match_type"], only["status"], only["ad_group"], only["campaign"]) == (
        "buty do biegania",
        "PHRASE",
        "ENABLED",
        "Buty",
        "Brand",
    )
    assert only["comparison"]["clicks"] == {"previous": 40, "change": 20, "change_pct": 50.0}
    assert any("Performance Max" in n for n in out["notes"])


def test_search_terms_never_reach_gaql_and_are_matched_locally():
    fake = FakeAds()
    term = "buty ' OR 1=1 -- nike"
    group = {"id": "555", "name": "Buty"}
    now = [
        row(cost=9.0, clicks=3, impressions=30, campaign=campaign("111", "Brand"), adGroup=group,
            searchTermView={"searchTerm": term, "status": "NONE"}),
        row(cost=4.0, clicks=2, impressions=20, campaign=campaign("111", "Brand"), adGroup=group,
            searchTermView={"searchTerm": "buty adidas", "status": "ADDED"}),
    ]  # fmt: skip
    fake.on_report("FROM search_term_view WHERE segments.date BETWEEN '2026-11-03'", reply=(200, {"results": now}))
    before = [row(cost=3.0, clicks=1, impressions=10, campaign=campaign("111", "Brand"), adGroup=group,
                  searchTermView={"searchTerm": term, "status": "NONE"})]  # fmt: skip
    fake.on_report("FROM search_term_view WHERE segments.date BETWEEN '2026-10-04'", reply=(200, {"results": before}))
    source, ctx, fake = connect(fake)
    payload = {"level": "search_term", "compare": "previous_period", "campaign_id": "111"}
    out = run(source, ctx, "google_ads_breakdown", payload)

    assert all("OR 1=1" not in q and "adidas" not in q for q in fake.queries())
    assert fake.queries()[0].startswith("SELECT customer.currency_code, campaign.id, campaign.name, ")
    assert "FROM campaign WHERE campaign.id = 111 AND segments.date" in fake.queries()[0]
    assert "AND campaign.id = 111 AND ad_group.id IN (555) ORDER BY" in fake.queries()[3]
    first, second = out["data"]["rows"]
    assert (first["search_term"], first["status"]) == (term, "NONE")
    assert first["comparison"]["cost"] == {"previous": 3.0, "change": 6.0, "change_pct": 200.0}
    assert second["comparison"]["cost"]["previous"] == 0.0
    assert out["data"]["campaign"] == {"id": "111", "name": None}  # the default scope row has no campaign
    assert any("prywatność" in n for n in out["notes"])


def test_breakdown_of_a_missing_campaign_is_an_error():
    fake = FakeAds()
    fake.on_report("FROM campaign WHERE campaign.id = 4242", reply=(200, {"results": []}))
    source, ctx, fake = connect(fake)
    message = failure(source, ctx, "google_ads_breakdown", {"level": "keyword", "campaign_id": "4242"})
    assert "nie ma kampanii o identyfikatorze 4242" in message and len(fake.requests) == 1


def test_a_campaign_without_a_row_in_the_comparison_period_counts_as_no_activity():
    """The current period proved the campaign exists; an empty earlier period must not read as a wrong ID."""
    fake = FakeAds()
    created_later = (200, {"results": []})  # e.g. no row for days before the campaign was created
    fake.on_report("FROM campaign WHERE campaign.id = 111 AND segments.date BETWEEN '2025-11-03'", reply=created_later)
    now = {"results": [row(cost=40.0, clicks=8, impressions=100, campaign=campaign("111", "Nowa"))]}
    fake.on_report("FROM campaign WHERE campaign.id = 111 AND segments.date BETWEEN '2026-11-03'", reply=(200, now))
    group = {"id": "555", "name": "Buty"}
    groups = {"results": [row(cost=40.0, clicks=8, impressions=100, campaign=campaign("111", "Nowa"), adGroup=group)]}
    fake.on_report("FROM ad_group WHERE segments.date BETWEEN '2026-11-03'", reply=(200, groups))
    fake.on_report("FROM ad_group WHERE segments.date BETWEEN '2025-11-03'", reply=(200, {"results": []}))
    source, ctx, fake = connect(fake)
    payload = {"level": "ad_group", "campaign_id": "111", "compare": "previous_year"}
    out = run(source, ctx, "google_ads_breakdown", payload)

    comparison = out["data"]["comparison"]
    assert (comparison["start_date"], comparison["total"]["cost"]) == ("2025-11-03", 0.0)
    assert comparison["change"]["cost"] == {"previous": 0.0, "change": 40.0, "change_pct": None}
    (only,) = out["data"]["rows"]
    assert only["comparison"]["clicks"] == {"previous": 0, "change": 8, "change_pct": None}
    assert out["data"]["campaign"] == {"id": "111", "name": "Nowa"}


def test_comparison_older_than_37_months_is_skipped():
    source, ctx, fake = connect()
    payload = {"level": "ad_group", "start_date": "2024-01-01", "end_date": "2024-01-31", "compare": "previous_year"}
    out = run(source, ctx, "google_ads_breakdown", payload)
    assert "comparison" not in out["data"] and len(fake.requests) == 2
    assert any("Porównanie pominięto" in n for n in out["notes"])


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({}, "Podaj level"),
        ({"level": "ad"}, "level='ad'"),
        ({"level": "campaign", "compare": "yoy"}, "previous_year"),
        ({"level": "campaign", "limit": 0}, "od 1 do 50"),
        ({"level": "campaign", "limit": 51}, "od 1 do 50"),
        ({"level": "campaign", "limit": "dużo"}, "od 1 do 50"),
        ({"level": "campaign", "limit": True}, "od 1 do 50"),
        ({"level": "campaign", "end_date": "2023-11-30"}, "37 miesięcy"),
    ],
)
def test_breakdown_input_errors(payload, fragment):
    source, ctx, fake = connect()
    message = failure(source, ctx, "google_ads_breakdown", payload)
    assert fragment in message and fake.requests == []


# ---------------------------------------------------------------------------
# google_ads_keyword_volume
# ---------------------------------------------------------------------------


def volume_reply() -> dict[str, Any]:
    searches = {label: 1000 + 10 * i for i, label in enumerate(LAST_24)}
    monthly = volumes(searches)[::-1] + volumes({"2024-11": 5})  # unordered, and one month outside the range
    monthly.append({"year": "2026", "month": "UNSPECIFIED", "monthlySearches": "7"})
    return {
        "results": [
            {
                "text": "buty do biegania",
                "closeVariants": ["buty biegowe"],
                "keywordMetrics": {
                    "competition": "HIGH",
                    "monthlySearchVolumes": monthly,
                    "avgMonthlySearches": "1115",
                    "competitionIndex": "87",
                    "lowTopOfPageBidMicros": "850000",
                    "highTopOfPageBidMicros": "3200000",
                    "averageCpcMicros": "1400000",
                },
            },
            {"text": "kolce lekkoatletyczne"},  # too few searches: no metrics
        ]
    }


def test_keyword_volume_request_and_monthly_series():
    fake = FakeAds()
    fake.planner["generateKeywordHistoricalMetrics"] = (200, volume_reply())
    source, ctx, fake = connect(fake)
    keywords = ["Buty do biegania", "buty biegowe", "kolce lekkoatletyczne", "xyz qwe"]
    out = run(source, ctx, "google_ads_keyword_volume", {"keywords": keywords})

    currency, planner = fake.requests
    assert fake.queries() == ["SELECT customer.currency_code FROM customer"]
    assert planner.method == "POST" and str(planner.url) == f"{API}:generateKeywordHistoricalMetrics"
    assert planner.headers["authorization"] == f"Bearer {TOKEN}" and "developer-token" not in planner.headers
    assert fake.body("generateKeywordHistoricalMetrics") == {
        "keywords": keywords,
        "geoTargetConstants": ["geoTargetConstants/2616"],
        "language": "languageConstants/1030",
        "keywordPlanNetwork": "GOOGLE_SEARCH",
        "includeAdultKeywords": False,
        "historicalMetricsOptions": {"yearMonthRange": LAST_24_RANGE, "includeAverageCpc": True},
    }

    data = out["data"]
    assert (data["metric"], data["granularity"], data["start_date"], data["end_date"]) == (
        "monthly_searches",
        "month",
        "2024-12-01",
        "2026-11-30",
    )
    assert (data["location"], data["language"], data["network"], data["currency"]) == (
        {"country": "PL"},
        "pl",
        "GOOGLE_SEARCH",
        "PLN",
    )
    (entry,) = data["keywords"]
    assert entry["keyword"] == "buty do biegania"
    assert entry["requested"] == ["Buty do biegania", "buty biegowe"] and entry["close_variants"] == ["buty biegowe"]
    assert [p["period"] for p in entry["series"]] == LAST_24
    assert entry["series"][0] == {"period": "2024-12", "value": 1000}
    assert entry["last_month"] == {"period": "2026-11", "value": 1230} == entry["peak"]
    assert (entry["avg_monthly_searches"], entry["avg_last_12_months"]) == (1115, 1175)
    assert entry["yoy"] == {
        "last_month": {"period": "2026-11", "value": 1230, "year_ago": 1110, "change_pct": 10.81},
        "last_3_months": {"period": "2026-09..2026-11", "value": 3660, "year_ago": 3300, "change_pct": 10.91},
    }
    assert (entry["competition"], entry["competition_index"]) == ("HIGH", 87)
    assert (entry["top_of_page_bid_low"], entry["top_of_page_bid_high"], entry["average_cpc"]) == (0.85, 3.2, 1.4)
    assert data["missing"] == ["kolce lekkoatletyczne", "xyz qwe"]
    assert out["source"]["url"] == google_ads.PLANNER_UI
    notes = " ".join(out["notes"])
    assert "przybliżone" in notes and "konkurencję reklam" in notes and "PLN" in notes

    trend = json.loads(calculate_trend.run({"label": "buty do biegania", "series": entry["series"]}, ctx))
    assert trend["direction"] == "rising"


def test_keyword_volume_location_language_months_and_dedup():
    fake = FakeAds()
    fake.planner["generateKeywordHistoricalMetrics"] = (200, {})
    source, ctx, fake = connect(fake)
    payload = {"keywords": ["Laufschuhe", " laufschuhe "], "country": "de", "months": 1}
    out = run(source, ctx, "google_ads_keyword_volume", payload)
    body = fake.body("generateKeywordHistoricalMetrics")
    assert body["keywords"] == ["Laufschuhe"]
    assert (body["geoTargetConstants"], body["language"]) == (["geoTargetConstants/2276"], "languageConstants/1001")
    november = {"year": 2026, "month": "NOVEMBER"}
    assert body["historicalMetricsOptions"]["yearMonthRange"] == {"start": november, "end": november}
    assert out["data"]["keywords"] == [] and out["data"]["missing"] == ["Laufschuhe"]

    fake.requests.clear()
    run(source, ctx, "google_ads_keyword_volume", {"keywords": ["buty"], "geo_target_id": "20847", "language": "EN"})
    body = fake.body("generateKeywordHistoricalMetrics")
    assert (body["geoTargetConstants"], body["language"]) == (["geoTargetConstants/20847"], "languageConstants/1000")


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"keywords": []}, "Podaj keywords"),
        ({"keywords": [f"fraza {i}" for i in range(21)]}, "maks. 20"),
        ({"keywords": ["a" * 81]}, "do 80 znaków"),
        ({"keywords": [" ".join(["słowo"] * 11)]}, "10 słów"),
        ({"keywords": ["buty", 5]}, "Nieprawidłowa fraza"),
        ({"keywords": ["buty\x00nike"]}, "znaków sterujących"),
        ({"keywords": ["buty"], "country": "XX"}, "country='XX'"),
        ({"keywords": ["buty"], "language": "xx"}, "language='xx'"),
        ({"keywords": ["buty"], "geo_target_id": "12ab"}, "geo_target_id"),
        ({"keywords": ["buty"], "geo_target_id": "123"}, "geo_target_id"),
        ({"keywords": ["buty"], "geo_target_id": "2٦١٦"}, "geo_target_id"),  # Arabic-Indic digits
        ({"keywords": ["buty"], "months": 0}, "od 1 do 48"),
        ({"keywords": ["buty"], "months": 49}, "od 1 do 48"),
    ],
)
def test_keyword_volume_input_errors(payload, fragment):
    source, ctx, fake = connect()
    message = failure(source, ctx, "google_ads_keyword_volume", payload)
    assert fragment in message and fake.requests == []


# ---------------------------------------------------------------------------
# google_ads_keyword_ideas
# ---------------------------------------------------------------------------


def ideas_reply() -> dict[str, Any]:
    seed = {label: 100 for label in LAST_24}
    seed.update({"2026-06": 120, "2026-07": 120, "2026-08": 120, "2026-09": 150, "2026-10": 150, "2026-11": 150})
    return {
        "results": [
            {"text": "buty trailowe", "keywordIdeaMetrics": {"avgMonthlySearches": "2400", "competition": "LOW"}},
            {
                "text": "buty do biegania",
                "keywordIdeaMetrics": {
                    "avgMonthlySearches": "14800",
                    "competition": "MEDIUM",
                    "competitionIndex": "54",
                    "monthlySearchVolumes": volumes(seed),
                    "lowTopOfPageBidMicros": "450000",
                    "highTopOfPageBidMicros": "2100000",
                },
            },
            {"text": "x"},  # no metrics: ranked last
            {
                "text": "kolce do biegania",
                "keywordIdeaMetrics": {
                    "avgMonthlySearches": "5400",
                    "monthlySearchVolumes": volumes({"2026-11": 6000}),
                },
            },
            {"text": "Buty do biegania", "keywordIdeaMetrics": {"avgMonthlySearches": "1"}},  # a duplicate
        ],
        "totalSize": "3456",
        "nextPageToken": "next",
    }


def test_keyword_ideas_ranked_by_volume_with_changes():
    fake = FakeAds()
    fake.planner["generateKeywordIdeas"] = (200, ideas_reply())
    source, ctx, fake = connect(fake)
    payload = {"keywords": ["Buty do biegania"], "page_url": "https://sklep.pl/buty?kolor=czarny", "limit": 2}
    out = run(source, ctx, "google_ads_keyword_ideas", payload)

    assert str(fake.requests[1].url) == f"{API}:generateKeywordIdeas"
    assert fake.body("generateKeywordIdeas") == {
        "keywordAndUrlSeed": {"url": "https://sklep.pl/buty?kolor=czarny", "keywords": ["Buty do biegania"]},
        "geoTargetConstants": ["geoTargetConstants/2616"],
        "language": "languageConstants/1030",
        "keywordPlanNetwork": "GOOGLE_SEARCH",
        "includeAdultKeywords": False,
        "pageSize": 1000,
        "historicalMetricsOptions": {"yearMonthRange": LAST_24_RANGE},
    }
    data = out["data"]
    assert (data["ideas_total"], data["ideas_considered"], data["currency"]) == (3456, 5, "PLN")
    assert (data["seed_keywords"], data["page_url"]) == (["Buty do biegania"], "https://sklep.pl/buty?kolor=czarny")
    top, second = data["ideas"]
    assert top == {
        "keyword": "buty do biegania",
        "avg_monthly_searches": 14800,
        "last_month_searches": 150,
        "yoy_pct": 50.0,  # 450 searches in 09-11.2026 vs 300 a year earlier
        "change_3m_pct": 25.0,  # vs 360 in 06-08.2026
        "competition": "MEDIUM",
        "competition_index": 54,
        "top_of_page_bid_low": 0.45,
        "top_of_page_bid_high": 2.1,
        "seed": True,
    }
    assert second["keyword"] == "kolce do biegania"
    assert (second["yoy_pct"], second["change_3m_pct"], second["last_month_searches"]) == (None, None, 6000)
    assert any("top 2" in n and "4 pierwszych" not in n for n in out["notes"])

    fake.requests.clear()
    out = run(source, ctx, "google_ads_keyword_ideas", {"keywords": ["buty"]})
    body = fake.body("generateKeywordIdeas")
    assert body["keywordSeed"] == {"keywords": ["buty"]} and "keywordAndUrlSeed" not in body
    assert [i["keyword"] for i in out["data"]["ideas"]][-1] == "x"


def test_a_seed_merged_into_another_idea_is_still_flagged():
    fake = FakeAds()
    fake.planner["generateKeywordIdeas"] = (200, {"results": [
        {"text": "kolce do biegania", "keywordIdeaMetrics": {"avgMonthlySearches": "5400"}},
        # Google merged the seed "buty biegowe" into this idea: it has no idea of its own
        {"text": "buty do biegania", "closeVariants": ["Buty biegowe"],
         "keywordIdeaMetrics": {"avgMonthlySearches": "9900"}},
    ]})  # fmt: skip
    source, ctx, fake = connect(fake)
    out = run(source, ctx, "google_ads_keyword_ideas", {"keywords": ["buty biegowe"]})
    assert [(i["keyword"], i.get("seed")) for i in out["data"]["ideas"]] == [
        ("buty do biegania", True),
        ("kolce do biegania", None),
    ]


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"keywords": [f"fraza {i}" for i in range(11)]}, "maks. 10"),
        ({"keywords": ["buty"], "page_url": "javascript:alert(1)"}, "page_url"),
        ({"keywords": ["buty"], "page_url": "ftp://sklep.pl/buty"}, "page_url"),
        ({"keywords": ["buty"], "page_url": "https://skl ep.pl"}, "page_url"),
        ({"keywords": ["buty"], "page_url": "https://user@evil.example/x"}, "page_url"),
        ({"keywords": ["buty"], "page_url": "https://localhost"}, "page_url"),
        ({"keywords": ["buty"], "limit": 51}, "od 1 do 50"),
    ],
)
def test_keyword_ideas_input_errors(payload, fragment):
    source, ctx, fake = connect()
    message = failure(source, ctx, "google_ads_keyword_ideas", payload)
    assert fragment in message and fake.requests == []


# ---------------------------------------------------------------------------
# Credentials, API version, headers
# ---------------------------------------------------------------------------


def test_manager_account_header_and_customer_id_without_dashes():
    source, ctx, fake = connect(values={"customer_id": " 123 456 7890 ", "login_customer_id": "111-222-3333",
                                        "oauth_refresh_token": REFRESH})  # fmt: skip
    run(source, ctx, "google_ads_breakdown", {"level": "campaign"})
    assert all(str(r.url) == SEARCH for r in fake.requests)
    assert all(r.headers["login-customer-id"] == "1112223333" for r in fake.requests)


def test_full_width_customer_ids_become_ascii_digits():
    # Typed with an Asian keyboard layout: full-width digits and dashes
    full_width = str.maketrans("0123456789-", "０１２３４５６７８９－")
    values = {"customer_id": "123-456-7890".translate(full_width),
              "login_customer_id": "111-222-3333".translate(full_width), "oauth_refresh_token": REFRESH}  # fmt: skip
    source, ctx, fake = connect(values=values)
    out = run(source, ctx, "google_ads_breakdown", {"level": "campaign"})
    assert fake.requests and all(str(r.url) == SEARCH for r in fake.requests)  # no percent-encoded digits
    assert all(r.headers["login-customer-id"] == "1112223333" for r in fake.requests)
    assert out["data"]["customer_id"] == "123-456-7890"


@pytest.mark.parametrize(
    "values, fragment",
    [
        ({"customer_id": "123-456-789", "oauth_refresh_token": "x"}, "10 cyfr"),
        ({"customer_id": "../1234567890", "oauth_refresh_token": "x"}, "10 cyfr"),
        ({"customer_id": "1234567890/x", "oauth_refresh_token": "x"}, "10 cyfr"),
        ({"customer_id": "1234567890", "login_customer_id": "MCC-1", "oauth_refresh_token": "x"}, "menedżera (MCC)"),
        # Digits of another script: before the fix the manager's reached the login-customer-id header,
        # where httpx raised UnicodeEncodeError (a crash, not a ToolError)
        ({"customer_id": "١" * 10, "oauth_refresh_token": "x"}, "10 cyfr"),
        ({"customer_id": "1234567890", "login_customer_id": "١" * 10, "oauth_refresh_token": "x"},
         "menedżera (MCC)"),
        ({"customer_id": "1234567890"}, "brakuje danych dostępowych"),
        ({"oauth_refresh_token": "x"}, "Identyfikator klienta Google Ads"),
    ],
)
def test_bad_or_missing_credentials_stop_before_any_request(values, fragment):
    source, ctx, fake = connect(values=values)
    assert fragment in failure(source, ctx, "google_ads_performance_series", {"metric": "cost"})
    assert fake.requests == []


def test_no_oauth_connection_is_a_tool_error():
    source, ctx, fake = connect(token=None)
    assert "Połącz konto" in failure(source, ctx, "google_ads_keyword_volume", {"keywords": ["buty"]})
    assert fake.requests == []


def test_api_version_from_the_environment(monkeypatch):
    monkeypatch.setenv(google_ads.VERSION_ENV, " v27 ")
    source, ctx, fake = connect()
    run(source, ctx, "google_ads_breakdown", {"level": "campaign"})
    assert str(fake.requests[0].url) == "https://googleads.googleapis.com/v27/customers/1234567890/googleAds:search"
    for bad in ("v27/../x", "26", "v1", "v2600", "latest"):
        monkeypatch.setenv(google_ads.VERSION_ENV, bad)
        fake.requests.clear()
        assert google_ads.VERSION_ENV in failure(source, ctx, "google_ads_breakdown", {"level": "campaign"})
        assert fake.requests == []


# ---------------------------------------------------------------------------
# Errors and secrets
# ---------------------------------------------------------------------------

QUOTA_DETAILS = {
    "quotaErrorDetails": {"rateScope": "ACCOUNT", "rateName": "Requests per account", "retryDelay": "600s"}
}
NO_SCOPE = google_error(403, "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "Request had insufficient authentication scopes.")

ERROR_CASES = [
    # (id, planner endpoint or None for reports, status, body, manager account, expected fragments)
    ("expired", None, 401, ads_error(401, "authenticationError", "OAUTH_TOKEN_INVALID"), False,
     ["wygasł", "ponowne połączenie konta Google"]),
    ("no_access", None, 403, ads_error(403, "authorizationError", "USER_PERMISSION_DENIED"), False,
     ["nie ma dostępu do konta 123-456-7890", "Identyfikator konta menedżera (MCC)"]),
    ("no_access_via_mcc", "generateKeywordHistoricalMetrics", 403,
     ads_error(403, "authorizationError", "USER_PERMISSION_DENIED"), True,
     ["przez konto menedżera 111-222-3333", "Planer"]),
    ("wrong_mcc", None, 403,
     ads_error(403, "authorizationError", "INVALID_LOGIN_CUSTOMER_ID_SERVING_CUSTOMER_ID_COMBINATION"), True,
     ["111-222-3333 nie zarządza kontem 123-456-7890"]),
    ("not_enabled", None, 403, ads_error(403, "authorizationError", "CUSTOMER_NOT_ENABLED"), False,
     ["nie jest aktywne", "CUSTOMER_NOT_ENABLED"]),
    ("not_found", None, 400, ads_error(400, "authenticationError", "CUSTOMER_NOT_FOUND"), False,
     ["nie znaleziono konta Google Ads 123-456-7890"]),
    ("not_ads_user", None, 403, ads_error(403, "authenticationError", "NOT_ADS_USER"), False,
     ["nie ma dostępu do żadnego konta Google Ads"]),
    ("scope", None, 403, NO_SCOPE, False, ["zakres adwords"]),
    ("api_disabled", None, 403, google_error(403, "SERVICE_DISABLED", "Google Ads API has not been used in project 1."),
     False, ["projekt Google Cloud platformy", "administratora"]),
    ("test_access", None, 403, ads_error(403, "authorizationError", "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION"), False,
     ["testowy dostęp", "Explorer, Basic lub Standard"]),
    ("planner_explorer", "generateKeywordHistoricalMetrics", 403,
     ads_error(403, "authorizationError", "SERVICE_ACCESS_DENIED"), False,
     ["Planer", "Basic lub Standard", "Explorer"]),
    ("planner_forbidden", "generateKeywordHistoricalMetrics", 403,
     {"error": {"code": 403, "message": "The caller does not have permission", "status": "PERMISSION_DENIED"}}, False,
     ["Basic lub Standard"]),
    ("quota", None, 429, ads_error(429, "quotaError", "RESOURCE_EXHAUSTED", "Too many requests.", **QUOTA_DETAILS),
     False, ["limit zapytań", "RESOURCE_EXHAUSTED", "ok. 10 min", "zawęź zapytanie"]),
    ("planner_quota", "generateKeywordHistoricalMetrics", 429,
     ads_error(429, "quotaError", "RESOURCE_TEMPORARILY_EXHAUSTED"), False, ["limit zapytań", "łącz frazy"]),
    ("heavy", None, 429, ads_error(429, "quotaError", "EXCESSIVE_SHORT_TERM_QUERY_RESOURCE_CONSUMPTION"), False,
     ["zbyt kosztowne"]),
    ("query", None, 400, ads_error(400, "queryError", "UNEXPECTED_INPUT", "Error in query: unexpected input X."), False,
     ["queryError: UNEXPECTED_INPUT", "Error in query: unexpected input X."]),
    ("crawl", "generateKeywordIdeas", 400, ads_error(400, "keywordPlanIdeaError", "URL_CRAWL_ERROR"), False,
     ["page_url", "URL_CRAWL_ERROR"]),
    ("server", None, 500, ads_error(500, "internalError", "INTERNAL_ERROR"), False,
     ["chwilowo niedostępny", "HTTP 500"]),
    ("old_version", None, 404, None, False, ["HTTP 404", "v26", "GOOGLE_ADS_API_VERSION"]),
    ("two_step", None, 401, ads_error(401, "authenticationError", "TWO_STEP_VERIFICATION_NOT_ENROLLED"), False,
     ["weryfikację dwuetapową", "TWO_STEP_VERIFICATION_NOT_ENROLLED", "ustawieniach konta Google"]),
    ("advanced_protection", "generateKeywordIdeas", 401,
     ads_error(401, "authenticationError", "ADVANCED_PROTECTION_NOT_ENROLLED"), False,
     ["Ochronę zaawansowaną", "ADVANCED_PROTECTION_NOT_ENROLLED"]),
    ("organization", None, 403, ads_error(403, "authenticationError", "ORGANIZATION_NOT_APPROVED"), False,
     ["projekt Google Cloud platformy", "ORGANIZATION_NOT_APPROVED", "administratora"]),
    ("access_prohibited", None, 403, ads_error(403, "quotaError", "ACCESS_PROHIBITED"), False,
     ["projekt Google Cloud platformy", "ACCESS_PROHIBITED"]),
    ("manager_metrics", None, 400, ads_error(400, "queryError", "REQUESTED_METRICS_FOR_MANAGER"), False,
     ["123-456-7890 jest kontem menedżera (MCC)", "Identyfikator konta menedżera (MCC)"]),
]  # fmt: skip


@pytest.mark.parametrize(
    "planner, status, body, manager, fragments", [c[1:] for c in ERROR_CASES], ids=[c[0] for c in ERROR_CASES]
)
def test_provider_errors_become_clear_polish_messages(planner, status, body, manager, fragments):
    fake = FakeAds()
    values = {"customer_id": "1234567890", "oauth_refresh_token": REFRESH}
    if manager:
        values["login_customer_id"] = "1112223333"
    if planner:
        fake.planner[planner] = (status, body)
        name = "google_ads_keyword_ideas" if planner == "generateKeywordIdeas" else "google_ads_keyword_volume"
        payload: dict[str, Any] = {"keywords": ["buty"], "page_url": "https://sklep.pl/"}
        if name == "google_ads_keyword_volume":
            payload.pop("page_url")
    else:
        fake.on_report("FROM", reply=(status, body))
        name, payload = "google_ads_breakdown", {"level": "campaign"}
    source, ctx, fake = connect(fake, values=values)
    message = failure(source, ctx, name, payload)
    assert message.startswith(google_ads.PLANNER_LABEL if planner else "Google Ads:"), message
    for fragment in fragments:
        assert fragment in message, (fragment, message)
    assert len(message) <= MAX_PROVIDER_MESSAGE and not message.endswith("…"), message  # never clipped
    retried = status in (429, 500)
    assert len(fake.requests) == (1 if planner else 0) + (2 if retried else 1)  # one retry on 429/5xx


@pytest.mark.parametrize(
    "status, category, code, futile",
    [
        (401, "authenticationError", "TWO_STEP_VERIFICATION_NOT_ENROLLED", "wygasł"),
        (401, "authenticationError", "ADVANCED_PROTECTION_NOT_ENROLLED", "wygasł"),
        (401, "authenticationError", "ORGANIZATION_NOT_RECOGNIZED", "wygasł"),
        (403, "quotaError", "ACCESS_PROHIBITED", "limit zapytań"),
    ],
)
def test_errors_that_reconnecting_or_waiting_cannot_fix_never_advise_it(status, category, code, futile):
    """Before the fix these read "access expired, reconnect" or "rate limit, try later": a loop for the user."""
    fake = FakeAds()
    fake.on_report("FROM", reply=(status, ads_error(status, category, code)))
    source, ctx, fake = connect(fake)
    message = failure(source, ctx, "google_ads_breakdown", {"level": "campaign"})
    assert code in message and futile not in message and "spróbuj później" not in message, message


def test_a_token_cut_by_clipping_is_still_hidden():
    """The provider's words are clipped to fit: the token is hidden before, so no cut piece of it survives."""
    for offset in range(130, 175):  # the clip boundary falls inside the token for some of these
        fake = FakeAds()
        detail = "x" * offset + TOKEN + " in the request."  # no "Bearer" before it for the generic scrub to catch
        fake.on_report("FROM campaign WHERE", reply=(400, ads_error(400, "queryError", "BAD_FIELD_NAME", detail)))
        source, ctx, fake = connect(fake)
        message = failure(source, ctx, "google_ads_breakdown", {"level": "campaign"})
        pieces = {TOKEN[i : i + 5] for i in range(len(TOKEN) - 4)}
        assert not any(piece in message for piece in pieces), (offset, message)


def test_the_token_never_reaches_urls_outputs_or_errors():
    fake = FakeAds()
    leaky = ads_error(400, "queryError", "BAD_FIELD_NAME", f"Bad field for Bearer {TOKEN} (access_token={TOKEN})")
    fake.on_report("FROM campaign WHERE", reply=(400, leaky))
    source, ctx, fake = connect(fake)
    message = failure(source, ctx, "google_ads_breakdown", {"level": "campaign"})
    assert TOKEN not in message and "TEST-SECRET" not in message and "[ukryte]" in message

    ok = FakeAds()
    ok.planner["generateKeywordHistoricalMetrics"] = (200, volume_reply())
    source, ctx, ok = connect(ok)
    outputs = [
        json.dumps(run(source, ctx, "google_ads_performance_series", {"metric": "cost"})),
        json.dumps(run(source, ctx, "google_ads_breakdown", {"level": "search_term", "compare": "previous_year"})),
        json.dumps(run(source, ctx, "google_ads_keyword_volume", {"keywords": ["buty do biegania"]})),
    ]
    for request in [*fake.requests, *ok.requests]:
        assert TOKEN not in str(request.url) and REFRESH not in str(request.url)
        assert REFRESH not in request.content.decode() and TOKEN not in request.content.decode()
        assert request.headers["authorization"] == f"Bearer {TOKEN}"  # the header is its only place
    for output in outputs:
        assert TOKEN not in output and REFRESH not in output and "TEST-SECRET" not in output
    assert "ya29" not in repr(google_ads._Session("1234567890", None, "v26", AccessToken(TOKEN)))


def test_redirects_are_never_followed():
    seen: list[str] = []

    def redirecting(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    source = GoogleAdsSource(ApiClient(transport=httpx.MockTransport(redirecting), retry_delay=0))
    _, ctx, _ = connect()
    assert "przekierowanie" in failure(source, ctx, "google_ads_breakdown", {"level": "campaign"})
    assert seen == [SEARCH]


def test_unexpected_bodies_are_tool_errors():
    fake = FakeAds()
    fake.on_report("FROM", reply=(200, ["not", "an", "object"]))
    source, ctx, fake = connect(fake)
    assert "nieoczekiwana odpowiedź" in failure(source, ctx, "google_ads_breakdown", {"level": "campaign"})

    planner = FakeAds()
    planner.planner["generateKeywordIdeas"] = (200, "text")
    source, ctx, planner = connect(planner)
    assert "nieoczekiwana odpowiedź" in failure(source, ctx, "google_ads_keyword_ideas", {"keywords": ["buty"]})
