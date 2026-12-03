"""Offline tests of the Meta Ads connector (Marketing API insights) against a fake Graph API.

The fake answers like GET /act_<id>/insights does: numbers as strings, actions as lists of
{action_type, value}, paging with cursors and a `next` URL carrying the access token, and errors
{"error": {"message", "type", "code", "error_subcode", "fbtrace_id"}} mostly with HTTP 400. It records
every request, so the tests check what was asked, what came back and that no secret leaks.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from agentcore.memory import InMemoryStore
from agentcore.sources import InMemoryCredentialStore, SourceStatus
from agentcore.sources.api import ApiClient
from agentcore.sources.credentials import AccessToken
from agentcore.sources.meta_ads import MAX_PAGES, MetaAdsSource
from agentcore.tools import ToolContext, ToolError

TODAY = date(2026, 12, 3)  # a Thursday: yesterday is 2026-12-02, the last full week ends on Sunday 2026-11-29
ACCOUNT = "1234567890123"
INSIGHTS = f"https://graph.facebook.com/v27.0/act_{ACCOUNT}/insights"
ADS_MANAGER = f"https://adsmanager.facebook.com/adsmanager/reporting/view?act={ACCOUNT}"
SYSTEM_TOKEN = "EAAGsystemUserTokenXYZ1234567890"
OAUTH_TOKEN = "EAAGoauthLongLivedTokenABC0987654321"
PROOF = "c0ffee" * 10 + "abcd"  # appsecret_proof: an HMAC of the OAuth token
TYPED = {"ad_account_id": ACCOUNT, "system_user_token": SYSTEM_TOKEN}
ROW_FIELDS = "account_currency,spend,impressions,reach,frequency,clicks,actions,action_values"
TOTAL_FIELDS = "account_currency,spend,impressions,clicks,actions,action_values"  # the parent's own row
SORT = '["spend_descending"]'


@pytest.fixture(autouse=True)
def _default_graph_version(monkeypatch):
    monkeypatch.delenv("META_GRAPH_VERSION", raising=False)


# ---------------------------------------------------------------------------
# The fake Graph API
# ---------------------------------------------------------------------------


class FakeGraph:
    """Answers requests from a list of answers (the last one repeats) and records them.

    An answer is a JSON body (HTTP 200), a (status, body) pair (body: JSON, text or None) or a
    function of the request returning an httpx.Response.
    """

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer):
            return answer(request)
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        if body is None:
            return httpx.Response(status)
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    def params(self, index: int = -1) -> dict[str, str]:
        return dict(self.requests[index].url.params)

    def json_param(self, name: str, index: int = -1) -> Any:
        return json.loads(self.params(index)[name])


def row(start: str, stop: str | None = None, **values: Any) -> dict[str, Any]:
    """An insights row as Meta sends it: numbers as strings, actions as lists."""
    out: dict[str, Any] = {"account_currency": "PLN"}
    for key, value in values.items():
        out[key] = value if isinstance(value, list) else str(value)
    out["date_start"], out["date_stop"] = start, stop or start
    return out


def acts(values: dict[str, Any]) -> list[dict[str, str]]:
    return [{"action_type": action_type, "value": str(value)} for action_type, value in values.items()]


def page(rows: list[dict[str, Any]], after: str | None = None) -> dict[str, Any]:
    """One page; with `after`, more pages follow (next is a ready URL carrying the token: never to be used)."""
    body: dict[str, Any] = {"data": rows, "paging": {"cursors": {"before": "QkVGT1JF", "after": after or "QUZURVI"}}}
    if after:
        body["paging"]["next"] = f"https://evil.example/v27.0/act_{ACCOUNT}/insights?access_token={SYSTEM_TOKEN}&after={after}"
    return body


def routed(table: dict[tuple[str, str], Any]) -> Callable[[httpx.Request], httpx.Response]:
    """An answer picked by the query's level and first day, for tools asking several queries."""

    def answer(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        return httpx.Response(200, json=table[(params["level"], json.loads(params["time_range"])["since"])])

    return answer


def asked(fake: FakeGraph) -> list[tuple[str, str]]:
    """(level, first day) of every request, in order."""
    return [(p["level"], json.loads(p["time_range"])["since"]) for p in map(fake.params, range(len(fake.requests)))]


def meta_error(code: int, message: str, subcode: int | None = None, status: int = 400) -> tuple[int, dict[str, Any]]:
    error: dict[str, Any] = {"message": message, "type": "OAuthException", "code": code, "fbtrace_id": "AbCdEf123"}
    if subcode is not None:
        error["error_subcode"] = subcode
    return status, {"error": error}


def connect(
    fake: FakeGraph, values: dict[str, str] | None = None, token: AccessToken | None = None
) -> tuple[MetaAdsSource, ToolContext]:
    store = InMemoryCredentialStore()
    store.set("u1", "meta_ads", dict(TYPED if values is None else values))
    if token is not None:
        store.set_access_token("u1", "meta_ads", token)
    source = MetaAdsSource(ApiClient(transport=httpx.MockTransport(fake), retry_delay=0))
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


def call(source: MetaAdsSource, ctx: ToolContext, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    tool = next(t for t in source.tools() if t.name == name)
    return json.loads(tool.run(payload, ctx))


def series(source: MetaAdsSource, ctx: ToolContext, **payload: Any) -> dict[str, Any]:
    return call(source, ctx, "meta_ads_performance_series", payload)


def breakdown(source: MetaAdsSource, ctx: ToolContext, **payload: Any) -> dict[str, Any]:
    return call(source, ctx, "meta_ads_breakdown", payload)


def fatigue(source: MetaAdsSource, ctx: ToolContext, **payload: Any) -> dict[str, Any]:
    return call(source, ctx, "meta_ads_creative_fatigue", payload)


def values_of(out: dict[str, Any]) -> list[Any]:
    return [p["value"] for p in out["data"]["series"]]


# ---------------------------------------------------------------------------
# The class
# ---------------------------------------------------------------------------


def test_connector_is_implemented_and_ready_with_complete_credentials():
    assert MetaAdsSource.implemented is True and MetaAdsSource.planned_tools == []
    source = MetaAdsSource()
    store = InMemoryCredentialStore()
    assert source.status("u1", store) == SourceStatus.needs_connection
    store.set("u1", "meta_ads", {"ad_account_id": f"act_{ACCOUNT}", "system_user_token": SYSTEM_TOKEN})
    assert source.status("u1", store) == SourceStatus.ready
    store.set("u1", "meta_ads", {"ad_account_id": ACCOUNT, "access_token": OAUTH_TOKEN})
    assert source.status("u1", store) == SourceStatus.ready
    info = source.info("u1", store)
    assert [line.partition(":")[0] for line in info.tools] == [
        "meta_ads_performance_series",
        "meta_ads_breakdown",
        "meta_ads_creative_fatigue",
    ]
    assert OAUTH_TOKEN not in info.model_dump_json()


def test_tool_schemas_are_closed_and_enumerated():
    tools = {t.name: t for t in MetaAdsSource().tools()}
    for t in tools.values():
        schema = t.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema.get("required", [])) <= set(schema["properties"])
        assert t.description.startswith(("Zwraca", "Sprawdza")) and "Wejście:" in t.description
    series_props = tools["meta_ads_performance_series"].input_schema["properties"]
    assert series_props["metric"]["enum"] == [
        "spend", "impressions", "reach", "frequency", "clicks", "ctr", "cpc", "cpm",
        "purchases", "purchase_value", "roas",
    ]  # fmt: skip
    assert series_props["granularity"]["enum"] == ["day", "week", "month"]
    breakdown_props = tools["meta_ads_breakdown"].input_schema["properties"]
    assert breakdown_props["dimension"]["enum"] == [
        "campaign", "adset", "ad", "publisher_platform", "age", "gender", "country", "device_platform",
    ]  # fmt: skip
    assert breakdown_props["compare"]["enum"] == ["none", "previous_period", "previous_year"]
    assert breakdown_props["top_n"]["maximum"] == 50
    assert tools["meta_ads_creative_fatigue"].input_schema["properties"]["top_n"]["maximum"] == 20


# ---------------------------------------------------------------------------
# meta_ads_performance_series
# ---------------------------------------------------------------------------


def test_daily_series_request_and_mapping():
    fake = FakeGraph(page([row("2026-11-01", spend="10.50"), row("2026-11-02", spend="20"), row("2026-11-04", spend="5.25")]))
    source, ctx = connect(fake)
    out = series(source, ctx, metric="spend", granularity="day", start_date="2026-11-01", end_date="2026-11-04")

    (request,) = fake.requests
    assert request.method == "GET" and str(request.url).startswith(INSIGHTS + "?")
    assert request.headers["authorization"] == f"Bearer {SYSTEM_TOKEN}"
    params = fake.params()
    assert params["level"] == "account" and params["fields"] == "account_currency,spend"
    assert json.loads(params["time_range"]) == {"since": "2026-11-01", "until": "2026-11-04"}
    assert params["time_increment"] == "1" and params["limit"] == "500"
    assert not {"filtering", "breakdowns", "appsecret_proof", "access_token"} & set(params)

    assert out["source"]["id"] == "meta_ads" and out["source"]["url"] == ADS_MANAGER
    data = out["data"]
    assert (data["metric"], data["granularity"], data["start_date"], data["end_date"]) == (
        "spend", "day", "2026-11-01", "2026-11-04",
    )  # fmt: skip
    assert data["series"] == [
        {"period": "2026-11-01", "value": 10.5},
        {"period": "2026-11-02", "value": 20},
        {"period": "2026-11-03", "value": 0},  # no delivery that day
        {"period": "2026-11-04", "value": 5.25},
    ]
    assert data["total"] == 35.75 and data["currency"] == "PLN"
    assert any("PLN" in n for n in out["notes"])
    assert not any("28 dni" in n for n in out["notes"])  # 29 days back: these statistics have settled


def test_weekly_series_starts_on_a_monday_and_marks_the_cut_last_week():
    fake = FakeGraph(
        page([
            row("2026-11-02", "2026-11-08", impressions=1000),
            row("2026-11-09", "2026-11-15", impressions=1200),
            row("2026-11-23", "2026-11-25", impressions=300),
        ])
    )  # fmt: skip
    source, ctx = connect(fake)
    # 2026-11-04 is a Wednesday: weeks are counted from its Monday
    out = series(source, ctx, metric="impressions", granularity="week", start_date="2026-11-04", end_date="2026-11-25")

    assert fake.params()["time_increment"] == "7"
    assert fake.json_param("time_range") == {"since": "2026-11-02", "until": "2026-11-25"}
    data = out["data"]
    assert (data["start_date"], data["end_date"]) == ("2026-11-02", "2026-11-25")
    assert data["series"] == [
        {"period": "2026-11-02", "value": 1000},
        {"period": "2026-11-09", "value": 1200},
        {"period": "2026-11-16", "value": 0},
        {"period": "2026-11-23", "value": 300, "partial": True},  # Monday to Wednesday only
    ]
    assert data["total"] == 2500 and "currency" not in data
    assert any("poniedziałek 2026-11-02" in n for n in out["notes"])
    assert any("partial: true" in n for n in out["notes"])


def test_monthly_series_marks_partial_first_and_last_months():
    fake = FakeGraph(
        page([
            row("2026-09-15", "2026-09-30", clicks=10),
            row("2026-10-01", "2026-10-31", clicks=40),
            row("2026-11-01", "2026-11-20", clicks=25),
        ])
    )  # fmt: skip
    source, ctx = connect(fake)
    out = series(source, ctx, metric="clicks", granularity="month", start_date="2026-09-15", end_date="2026-11-20")

    assert fake.params()["time_increment"] == "monthly" and fake.params()["fields"] == "account_currency,clicks"
    assert fake.json_param("time_range") == {"since": "2026-09-15", "until": "2026-11-20"}
    assert out["data"]["series"] == [
        {"period": "2026-09", "value": 10, "partial": True},
        {"period": "2026-10", "value": 40},
        {"period": "2026-11", "value": 25, "partial": True},
    ]
    assert out["data"]["total"] == 75
    assert any("wszystkie kliknięcia" in n for n in out["notes"])


@pytest.mark.parametrize(
    "granularity, since, until, points, note",
    [
        ("day", "2026-11-03", "2026-12-02", 30, False),  # up to yesterday
        ("week", "2026-09-07", "2026-11-29", 12, True),  # 12 full weeks, Monday to Sunday
        ("month", "2025-11-01", "2026-11-30", 13, True),  # 13 full months: the last one has a year-ago pair
    ],
)
def test_default_ranges_cover_full_periods(granularity, since, until, points, note):
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    out = series(source, ctx, metric="spend", granularity=granularity)

    assert fake.json_param("time_range") == {"since": since, "until": until}
    assert len(out["data"]["series"]) == points and values_of(out) == [0] * points
    assert not any(p.get("partial") for p in out["data"]["series"])
    assert any("pełne okresy" in n for n in out["notes"]) is note
    assert any("Brak wyświetleń" in n for n in out["notes"])
    assert any("28 dni" in n for n in out["notes"])  # recent statistics may still change


def test_week_is_the_default_granularity():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    out = series(source, ctx, metric="impressions")
    assert out["data"]["granularity"] == "week" and fake.params()["time_increment"] == "7"


def test_reach_and_frequency_are_never_summed_across_periods():
    rows = [
        row("2026-11-02", "2026-11-08", reach=800, frequency="1.5", impressions=1200),
        row("2026-11-09", "2026-11-15", reach=900, frequency="2.0", impressions=1800),
    ]
    fake = FakeGraph(page(rows))
    source, ctx = connect(fake)

    reach = series(source, ctx, metric="reach", granularity="week", start_date="2026-11-02", end_date="2026-11-15")
    assert fake.params()["fields"] == "account_currency,reach"
    assert reach["data"]["series"] == [{"period": "2026-11-02", "value": 800}, {"period": "2026-11-09", "value": 900}]
    assert "total" not in reach["data"] and "overall" not in reach["data"]
    assert any("nie sumuj" in n for n in reach["notes"])

    frequency = series(
        source, ctx, metric="frequency", granularity="week", start_date="2026-11-02", end_date="2026-11-15"
    )
    assert fake.params()["fields"] == "account_currency,reach,frequency,impressions"
    assert values_of(frequency) == [1.5, 2.0] and "total" not in frequency["data"]


def test_ratio_metrics_come_from_summed_counts_and_skip_periods_without_delivery():
    rows = [
        row("2026-11-01", spend="10", impressions=1000, clicks=20),
        row("2026-11-02", spend="0", impressions=0, clicks=0),
        row("2026-11-03", spend="30", impressions=3000, clicks=30),
    ]
    fake = FakeGraph(page(rows))
    source, ctx = connect(fake)
    dates = {"granularity": "day", "start_date": "2026-11-01", "end_date": "2026-11-03"}

    ctr = series(source, ctx, metric="ctr", **dates)
    assert fake.params()["fields"] == "account_currency,impressions,clicks"
    assert ctr["data"]["series"] == [{"period": "2026-11-01", "value": 2.0}, {"period": "2026-11-03", "value": 1.0}]
    assert ctr["data"]["overall"] == 1.25 and "total" not in ctr["data"]  # 50 clicks / 4000 impressions
    assert any("Pominięto" in n for n in ctr["notes"])

    cpc = series(source, ctx, metric="cpc", **dates)
    assert values_of(cpc) == [0.5, 1.0] and cpc["data"]["overall"] == 0.8 and cpc["data"]["currency"] == "PLN"
    cpm = series(source, ctx, metric="cpm", **dates)
    assert values_of(cpm) == [10.0, 10.0] and cpm["data"]["overall"] == 10.0


def test_purchases_come_from_one_action_type_in_priority_order():
    rows = [
        row(
            "2026-11-01",
            spend="100",
            actions=acts({"link_click": 30, "offsite_conversion.fb_pixel_purchase": 4, "purchase": 4, "omni_purchase": 5}),
            action_values=acts({"offsite_conversion.fb_pixel_purchase": "400.00", "purchase": "400.00", "omni_purchase": "500.00"}),
        ),
        row("2026-11-02", spend="50", actions=acts({"omni_purchase": 2}), action_values=acts({"omni_purchase": "150.5"})),
        row("2026-11-03", spend="25"),
    ]
    fake = FakeGraph(page(rows))
    source, ctx = connect(fake)
    dates = {"granularity": "day", "start_date": "2026-11-01", "end_date": "2026-11-03"}

    purchases = series(source, ctx, metric="purchases", **dates)
    assert fake.params()["fields"] == "account_currency,actions"
    assert values_of(purchases) == [5, 2, 0] and purchases["data"]["total"] == 7  # not 5 + 4 + 4
    assert purchases["data"]["purchase_action_type"] == "omni_purchase"
    assert any("jednego typu zdarzenia (omni_purchase)" in n for n in purchases["notes"])

    value = series(source, ctx, metric="purchase_value", **dates)
    assert fake.params()["fields"] == "account_currency,actions,action_values"
    assert values_of(value) == [500.0, 150.5, 0.0] and value["data"]["total"] == 650.5
    roas = series(source, ctx, metric="roas", **dates)
    assert fake.params()["fields"] == "account_currency,spend,actions,action_values"
    assert values_of(roas) == [5.0, 3.01, 0.0] and roas["data"]["overall"] == 3.72  # 650.5 / 175
    assert not any("bez ich wartości" in n for n in value["notes"] + roas["notes"])


def test_purchases_without_any_value_are_not_read_as_zero_revenue():
    # A Pixel sending Purchase without `value`: Meta counts purchases but reports no purchase value
    no_value = [row("2026-11-01", spend="100", actions=acts({"omni_purchase": 4}), action_values=acts({"link_click": 0}))]
    source, ctx = connect(FakeGraph(page(no_value)))
    out = series(source, ctx, metric="roas", granularity="day", start_date="2026-11-01", end_date="2026-11-01")
    assert out["data"]["overall"] == 0.0 and any("bez ich wartości" in n for n in out["notes"])

    campaigns = [campaign_row("111", "Sprzedaż", spend="100", impressions=1000, clicks=10, actions=acts({"omni_purchase": 4}))]
    account = [row(*NOVEMBER, spend="100", impressions=1000, clicks=10, actions=acts({"omni_purchase": 4}))]
    source, ctx = connect(FakeGraph(routed({("campaign", "2026-11-01"): page(campaigns), ("account", "2026-11-01"): page(account)})))
    out = breakdown(source, ctx, dimension="campaign", start_date=NOVEMBER[0], end_date=NOVEMBER[1])
    assert out["data"]["total"]["purchases"] == 4 and out["data"]["total"]["roas"] == 0.0
    assert any("bez ich wartości" in n for n in out["notes"])

    source, ctx = connect(FakeGraph(page([row("2026-11-01", spend="100")])))  # no purchases at all
    out = series(source, ctx, metric="roas", granularity="day", start_date="2026-11-01", end_date="2026-11-01")
    assert not any("bez ich wartości" in n for n in out["notes"]) and any("Brak zdarzeń zakupu" in n for n in out["notes"])


def test_pixel_purchases_are_used_when_nothing_better_is_reported_and_no_purchases_are_said_so():
    fake = FakeGraph(
        page([row("2026-11-01", actions=acts({"offsite_conversion.fb_pixel_purchase": 3, "link_click": 9}))]),
        page([row("2026-11-01", actions=acts({"link_click": 9}))]),
    )
    source, ctx = connect(fake)
    dates = {"granularity": "day", "start_date": "2026-11-01", "end_date": "2026-11-01"}
    pixel = series(source, ctx, metric="purchases", **dates)
    assert pixel["data"]["total"] == 3
    assert pixel["data"]["purchase_action_type"] == "offsite_conversion.fb_pixel_purchase"
    none = series(source, ctx, metric="purchases", **dates)
    assert none["data"]["total"] == 0 and none["data"]["purchase_action_type"] is None
    assert any("Brak zdarzeń zakupu" in n for n in none["notes"])


def test_different_types_for_count_and_value_are_both_named():
    mixed = row("2026-11-01", spend="10", actions=acts({"omni_purchase": 2}), action_values=acts({"purchase": 80}))
    source, ctx = connect(FakeGraph(page([mixed])))
    out = series(source, ctx, metric="roas", granularity="day", start_date="2026-11-01", end_date="2026-11-01")
    assert out["data"]["purchase_action_type"] == "purchase" and values_of(out) == [8.0]
    assert any("liczba: omni_purchase, wartość: purchase" in n for n in out["notes"])


def test_one_campaign_is_selected_by_its_validated_id():
    campaign = "120210000000000001"
    fake = FakeGraph(page([row("2026-11-01", spend="12", campaign_id=campaign, campaign_name="Black Friday")]))
    source, ctx = connect(fake)
    out = series(
        source, ctx, metric="spend", granularity="day", start_date="2026-11-01", end_date="2026-11-01", campaign_id=campaign
    )
    params = fake.params()
    assert params["level"] == "campaign" and params["fields"] == "account_currency,spend,campaign_id,campaign_name"
    assert json.loads(params["filtering"]) == [{"field": "campaign.id", "operator": "IN", "value": [campaign]}]
    assert (out["data"]["campaign_id"], out["data"]["campaign_name"]) == (campaign, "Black Friday")
    assert out["data"]["total"] == 12


@pytest.mark.parametrize("bad", ["12; DROP", "act_123", "../123", "1 OR 1=1", "１２３", "1" * 26, True, 1.5])
def test_campaign_ids_other_than_digits_are_rejected_before_any_call(bad):
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    with pytest.raises(ToolError, match="campaign_id"):
        series(source, ctx, metric="spend", campaign_id=bad)
    assert fake.requests == []


def test_start_older_than_37_months_is_moved_with_a_note():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    day = series(source, ctx, metric="spend", granularity="day", start_date="2023-06-01", end_date="2023-11-30")
    assert fake.json_param("time_range") == {"since": "2023-11-04", "until": "2023-11-30"}
    assert any("2023-11-04" in n for n in day["notes"])
    # 2023-11-04 is a Saturday and its Monday is out of reach: weeks start on the next Monday
    week = series(source, ctx, metric="spend", granularity="week", start_date="2023-06-01", end_date="2024-01-31")
    assert fake.json_param("time_range") == {"since": "2023-11-06", "until": "2024-01-31"}
    assert week["data"]["series"][0]["period"] == "2023-11-06"

    # Saturday 2023-11-04 to Sunday: no Monday-to-Sunday week left; the advice fits both weekly tools
    calls = len(fake.requests)
    for tool, extra in [("meta_ads_performance_series", {"metric": "spend", "granularity": "week"}), ("meta_ads_creative_fatigue", {})]:
        with pytest.raises(ToolError, match="Podaj dłuższy lub późniejszy zakres dat") as e:
            call(source, ctx, tool, {**extra, "start_date": "2023-11-04", "end_date": "2023-11-05"})
        assert "granularity" not in str(e.value)
    assert len(fake.requests) == calls


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool, payload, fragment",
    [
        ("meta_ads_performance_series", {}, "metric"),
        ("meta_ads_performance_series", {"metric": "conversions"}, "metric"),
        ("meta_ads_performance_series", {"metric": "spend", "granularity": "year"}, "granularity"),
        ("meta_ads_performance_series", {"metric": "spend", "start_date": "2026-13-01"}, "start_date"),
        ("meta_ads_performance_series", {"metric": "spend", "end_date": "03.12.2026"}, "end_date"),
        ("meta_ads_performance_series", {"metric": "spend", "start_date": "2026-11-10", "end_date": "2026-11-01"}, "późniejsza"),
        ("meta_ads_performance_series", {"metric": "spend", "start_date": "2026-12-03"}, "późniejsza"),  # today
        ("meta_ads_performance_series", {"metric": "spend", "granularity": "day", "start_date": "2025-01-01"}, "za długi"),
        ("meta_ads_performance_series", {"metric": "spend", "end_date": "2023-01-31"}, "37 miesięcy"),
        ("meta_ads_breakdown", {}, "dimension"),
        ("meta_ads_breakdown", {"dimension": "region"}, "dimension"),
        ("meta_ads_breakdown", {"dimension": "campaign", "top_n": 51}, "top_n"),
        ("meta_ads_breakdown", {"dimension": "campaign", "top_n": True}, "top_n"),
        ("meta_ads_breakdown", {"dimension": "campaign", "compare": "last_week"}, "compare"),
        ("meta_ads_creative_fatigue", {"top_n": 0}, "top_n"),
        ("meta_ads_creative_fatigue", {"start_date": "2026-11-23", "end_date": "2026-11-29"}, "2 pełnych tygodni"),
        ("meta_ads_creative_fatigue", {"start_date": "2026-01-01", "end_date": "2026-11-29"}, "za długi"),
    ],
)
def test_bad_tool_input_is_rejected_before_any_call(tool, payload, fragment):
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    with pytest.raises(ToolError, match=fragment):
        call(source, ctx, tool, payload)
    assert fake.requests == []


def test_ad_account_id_accepts_the_act_prefix():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake, {"ad_account_id": f" act_{ACCOUNT} ", "system_user_token": SYSTEM_TOKEN})
    series(source, ctx, metric="spend")
    assert str(fake.requests[0].url).startswith(INSIGHTS + "?")


@pytest.mark.parametrize("bad", ["12a", "act_12/../../me", "123 456", "act_", "１２３", "1" * 21, "EAAGpastedTokenByMistake99"])
def test_ad_account_ids_other_than_digits_are_rejected_before_any_call(bad):
    fake = FakeGraph(page([]))
    source, ctx = connect(fake, {"ad_account_id": bad, "system_user_token": SYSTEM_TOKEN})
    with pytest.raises(ToolError, match="identyfikator konta reklamowego") as e:
        series(source, ctx, metric="spend")
    assert fake.requests == []
    assert "EAAGpastedTokenByMistake99" not in str(e.value)  # a mistyped secret is never echoed


def test_missing_credentials_are_named_without_any_call():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake, {"ad_account_id": ACCOUNT})
    with pytest.raises(ToolError, match="brakuje danych dostępowych"):
        series(source, ctx, metric="spend")
    assert fake.requests == []


def test_a_malformed_typed_token_is_rejected_without_echo():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake, {"ad_account_id": ACCOUNT, "system_user_token": "EAAG token\nwith-newline"})
    with pytest.raises(ToolError, match="nieprawidłowy format") as e:
        series(source, ctx, metric="spend")
    assert fake.requests == [] and "EAAG token" not in str(e.value)


# ---------------------------------------------------------------------------
# Tokens, versions, paging, redirects
# ---------------------------------------------------------------------------


def test_the_meta_connection_sends_its_token_with_appsecret_proof():
    fake = FakeGraph(page([row("2026-11-01", spend="1")]))
    token = AccessToken(OAUTH_TOKEN, params={"appsecret_proof": PROOF}, provider="meta")
    source, ctx = connect(fake, {"ad_account_id": ACCOUNT, "access_token": OAUTH_TOKEN}, token=token)
    out = call(source, ctx, "meta_ads_performance_series", {"metric": "spend", "granularity": "day"})
    request = fake.requests[0]
    assert request.headers["authorization"] == f"Bearer {OAUTH_TOKEN}"
    assert fake.params()["appsecret_proof"] == PROOF
    assert OAUTH_TOKEN not in str(request.url)
    assert OAUTH_TOKEN not in json.dumps(out) and PROOF not in json.dumps(out)


def test_a_typed_system_user_token_goes_without_appsecret_proof():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    out = series(source, ctx, metric="spend")
    assert "appsecret_proof" not in fake.params()
    assert fake.requests[0].headers["authorization"] == f"Bearer {SYSTEM_TOKEN}"
    assert SYSTEM_TOKEN not in str(fake.requests[0].url) and SYSTEM_TOKEN not in json.dumps(out)


def test_a_lost_connection_falls_back_to_the_typed_token_or_asks_to_reconnect():
    both = {"ad_account_id": ACCOUNT, "access_token": OAUTH_TOKEN, "system_user_token": SYSTEM_TOKEN}
    fake = FakeGraph(page([]))
    source, ctx = connect(fake, both)  # the connection gives no token (expired, revoked)
    series(source, ctx, metric="spend")
    assert fake.requests[0].headers["authorization"] == f"Bearer {SYSTEM_TOKEN}"

    fake = FakeGraph(page([]))
    source, ctx = connect(fake, {"ad_account_id": ACCOUNT, "access_token": OAUTH_TOKEN})
    with pytest.raises(ToolError, match="Połącz konto"):
        series(source, ctx, metric="spend")
    assert fake.requests == []


def test_the_api_version_comes_from_the_environment_at_call_time(monkeypatch):
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    monkeypatch.setenv("META_GRAPH_VERSION", "v28.0")
    series(source, ctx, metric="spend")
    assert str(fake.requests[-1].url).startswith(f"https://graph.facebook.com/v28.0/act_{ACCOUNT}/insights?")

    for bad in ("28.0", "v28.0/../../me", "v28"):
        monkeypatch.setenv("META_GRAPH_VERSION", bad)
        with pytest.raises(ToolError, match="META_GRAPH_VERSION"):
            series(source, ctx, metric="spend")
    assert len(fake.requests) == 1

    monkeypatch.setenv("META_GRAPH_VERSION", " ")
    series(source, ctx, metric="spend")
    assert str(fake.requests[-1].url).startswith(INSIGHTS + "?")


def test_pages_are_read_with_the_after_cursor_and_next_is_never_followed():
    fake = FakeGraph(page([row("2026-11-01", spend="1")], after="Q1VSU09SMg=="), page([row("2026-11-02", spend="2")]))
    source, ctx = connect(fake)
    out = series(source, ctx, metric="spend", granularity="day", start_date="2026-11-01", end_date="2026-11-02")

    assert len(fake.requests) == 2
    assert all(str(r.url).startswith(INSIGHTS + "?") for r in fake.requests)  # never evil.example from paging.next
    assert "after" not in fake.params(0) and fake.params(1)["after"] == "Q1VSU09SMg=="
    assert fake.params(1)["time_range"] == fake.params(0)["time_range"]
    assert all(SYSTEM_TOKEN not in str(r.url) for r in fake.requests)
    assert values_of(out) == [1.0, 2.0]


def test_paging_stops_at_the_page_limit_and_says_so():
    endless = page([row("2026-11-01", "2026-11-30", campaign_id="1", campaign_name="A", spend="1")], after="TkVYVA==")
    account_total = page([row("2026-11-01", "2026-11-30", spend="25")])
    fake = FakeGraph(routed({("campaign", "2026-11-01"): endless, ("account", "2026-11-01"): account_total}))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="campaign", start_date="2026-11-01", end_date="2026-11-30")
    # The listed rows stop at the page limit; the account's own row is a single call
    assert asked(fake) == [("campaign", "2026-11-01")] * MAX_PAGES + [("account", "2026-11-01")]
    assert out["data"]["rows"][0]["spend"] == MAX_PAGES * 1.0 and out["data"]["total"]["spend"] == 25.0
    (note,) = [n for n in out["notes"] if "Pobrano tylko pierwsze" in n]
    assert "pola total obejmują jednak wszystkie dane" in note
    assert not any("zarchiwizowanych" in n for n in out["notes"])  # cut rows are not blamed on archiving


def test_redirects_are_not_followed():
    fake = FakeGraph(lambda request: httpx.Response(302, headers={"Location": "https://evil.example/steal"}))
    source, ctx = connect(fake)
    with pytest.raises(ToolError, match="przekierowanie"):
        series(source, ctx, metric="spend")
    assert len(fake.requests) == 1 and fake.requests[0].url.host == "graph.facebook.com"


@pytest.mark.parametrize("answer, fragment", [({"data": "nie lista"}, "nieoczekiwana"), ((200, "<html>"), "JSON")])
def test_unexpected_answers_are_tool_errors(answer, fragment):
    source, ctx = connect(FakeGraph(answer))
    with pytest.raises(ToolError, match=fragment):
        series(source, ctx, metric="spend")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer, fragments, calls",
    [
        (meta_error(190, "Error validating access token: Session has expired.", 463), ["kod 190", "nowy token"], 1),
        (
            meta_error(200, "(#200) Ad account owner has NOT grant ads_management or ads_read permission"),
            ["kod 200", f"act_{ACCOUNT}", "ads_read", "Ad account owner"],
            1,
        ),
        (meta_error(10, "(#10) Application does not have permission for this action"), ["kod 10", "ads_read"], 1),
        (meta_error(17, "(#17) User request limit reached", 2446079), ["kod 17", "ogranicza"], 1),
        (meta_error(4, "(#4) Application request limit reached", 1504022), ["kod 4", "ogranicza"], 1),
        (meta_error(613, "(#613) Calls to this api have exceeded the rate limit."), ["kod 613", "ogranicza"], 1),
        (meta_error(80004, "There have been too many calls to this ad-account."), ["kod 80004", "ogranicza"], 1),
        (meta_error(100, "(#100) Filtering field campaign.idd is invalid."), ["kod 100", "campaign.idd is invalid"], 1),
        (meta_error(100, f"Unsupported get request. Object with ID 'act_{ACCOUNT}' does not exist", 33), ["nie istnieje"], 1),
        (meta_error(100, "Too much data", 1487534), ["za dużo danych"], 1),
        (meta_error(2635, "(#2635) You are calling a deprecated version of the Ads API."), ["META_GRAPH_VERSION", "v27.0"], 1),
        (meta_error(3018, "The start date of the time range cannot be beyond 37 months"), ["37 miesięcy"], 1),
        (meta_error(1, "Please reduce the amount of data you're asking for, then retry your request"), ["Skróć zakres"], 1),
        (meta_error(2, "An unexpected error has occurred.", status=500), ["kod 2", "Spróbuj ponownie"], 2),  # retried once
        ((401, None), ["HTTP 401", "ponowne połączenie"], 1),
        ((403, "<html>Forbidden</html>"), ["HTTP 403"], 1),
        ((429, None), ["HTTP 429"], 2),
        ((502, None), ["HTTP 502"], 2),
    ],
)
def test_meta_errors_become_clear_polish_messages(answer, fragments, calls):
    fake = FakeGraph(answer)
    source, ctx = connect(fake)
    with pytest.raises(ToolError) as e:
        series(source, ctx, metric="spend")
    message = str(e.value)
    assert message.startswith("Meta Ads") and len(message) <= 300
    for fragment in fragments:
        assert fragment in message, (fragment, message)
    assert len(fake.requests) == calls
    assert SYSTEM_TOKEN not in message and "[ukryte]" not in message  # nothing secret, nothing mangled


def test_a_temporary_server_error_is_retried_once():
    fake = FakeGraph((503, None), page([row("2026-11-01", spend="7")]))
    source, ctx = connect(fake)
    out = series(source, ctx, metric="spend", granularity="day", start_date="2026-11-01", end_date="2026-11-01")
    assert len(fake.requests) == 2 and out["data"]["total"] == 7


def test_appsecret_proof_and_expiry_are_explained_per_kind_of_token():
    required = meta_error(100, "API calls from the server require an appsecret_proof argument")
    source, ctx = connect(FakeGraph(required))
    with pytest.raises(ToolError, match="„Połącz z Facebook”") as typed:
        series(source, ctx, metric="spend")
    assert "„appsecret_proof” (ustawienie „Require App Secret”)" in str(typed.value)
    assert "[ukryte]" not in str(typed.value)

    token = AccessToken(OAUTH_TOKEN, params={"appsecret_proof": PROOF}, provider="meta")
    oauth = {"ad_account_id": ACCOUNT, "access_token": OAUTH_TOKEN}
    source, ctx = connect(FakeGraph(meta_error(100, "Invalid appsecret_proof provided in the API argument")), oauth, token)
    with pytest.raises(ToolError, match="META_APP_SECRET") as connection:
        series(source, ctx, metric="spend")
    assert "„appsecret_proof” połączenia z Facebook" in str(connection.value)
    source, ctx = connect(FakeGraph(meta_error(190, "Error validating access token", 460)), oauth, token)
    with pytest.raises(ToolError, match="połączenie z Facebook wygasło"):
        series(source, ctx, metric="spend")


def test_secrets_in_provider_messages_are_hidden():
    leaky = [
        meta_error(100, f"Invalid parameter: access_token {SYSTEM_TOKEN} is malformed"),
        (400, {"error": {"message": f"Bad request for token {SYSTEM_TOKEN}"}}),  # no code: the generic message
    ]
    for answer in leaky:
        source, ctx = connect(FakeGraph(answer))
        with pytest.raises(ToolError) as e:
            series(source, ctx, metric="spend")
        assert SYSTEM_TOKEN not in str(e.value) and "[ukryte]" in str(e.value)

    token = AccessToken(OAUTH_TOKEN, params={"appsecret_proof": PROOF}, provider="meta")
    oauth = {"ad_account_id": ACCOUNT, "access_token": OAUTH_TOKEN}
    echo = meta_error(100, f"Unknown field for token {OAUTH_TOKEN} and proof {PROOF}")
    source, ctx = connect(FakeGraph(echo), oauth, token)
    with pytest.raises(ToolError) as e:
        series(source, ctx, metric="spend")
    assert OAUTH_TOKEN not in str(e.value) and PROOF not in str(e.value)


# ---------------------------------------------------------------------------
# meta_ads_breakdown
# ---------------------------------------------------------------------------

NOVEMBER = ("2026-11-01", "2026-11-30")


def campaign_row(campaign_id: str, name: str, **values: Any) -> dict[str, Any]:
    return row(*NOVEMBER, campaign_id=campaign_id, campaign_name=name, **values)


CURRENT_CAMPAIGNS = [
    campaign_row(
        "111", "Prospecting", spend="300", impressions=30000, reach=20000, frequency="1.5", clicks=600,
        actions=acts({"omni_purchase": 30}), action_values=acts({"omni_purchase": 3000}),
    ),
    campaign_row(
        "222", "Remarketing", spend="500", impressions=40000, reach=25000, frequency="1.6", clicks=400,
        actions=acts({"omni_purchase": 20}), action_values=acts({"omni_purchase": 1000}),
    ),
    campaign_row("333", "Test", spend="100", impressions=5000, reach=4000, frequency="1.25", clicks=50),
]  # fmt: skip
PREVIOUS_CAMPAIGNS = [
    campaign_row(
        "111", "Prospecting", spend="200", impressions=25000, clicks=500,
        actions=acts({"omni_purchase": 10}), action_values=acts({"omni_purchase": 1500}),
    ),
    campaign_row(
        "222", "Remarketing", spend="500", impressions=50000, clicks=500,
        actions=acts({"omni_purchase": 25}), action_values=acts({"omni_purchase": 1250}),
    ),
]  # fmt: skip


def account_row(start: str, stop: str, spend: str, impressions: int, clicks: int, purchases: int, value: int) -> dict[str, Any]:
    """The account's own row: Meta counts archived and deleted campaigns in it, though not in the listed rows."""
    return row(
        start, stop, spend=spend, impressions=impressions, clicks=clicks,
        actions=acts({"omni_purchase": purchases}), action_values=acts({"omni_purchase": value}),
    )  # fmt: skip


# Every campaign still live: the account rows are the sums of the listed campaigns
NOVEMBER_ACCOUNT = account_row(*NOVEMBER, spend="900", impressions=75000, clicks=1050, purchases=50, value=4000)
OCTOBER_ACCOUNT = account_row("2026-10-02", "2026-10-31", spend="700", impressions=75000, clicks=1000, purchases=35, value=2750)
CAMPAIGNS_AND_ACCOUNT = {
    ("campaign", "2026-11-01"): page(CURRENT_CAMPAIGNS),
    ("account", "2026-11-01"): page([NOVEMBER_ACCOUNT]),
    ("campaign", "2026-10-02"): page(PREVIOUS_CAMPAIGNS),
    ("account", "2026-10-02"): page([OCTOBER_ACCOUNT]),
}


def test_breakdown_ranks_campaigns_by_spend_and_compares_with_the_previous_period():
    fake = FakeGraph(routed(CAMPAIGNS_AND_ACCOUNT))
    source, ctx = connect(fake)
    out = breakdown(
        source, ctx, dimension="campaign", start_date=NOVEMBER[0], end_date=NOVEMBER[1], top_n=2, compare="previous_period"
    )

    # The listed campaigns and the account's own row, for the period and for the 30 days before
    assert asked(fake) == [
        ("campaign", "2026-11-01"), ("account", "2026-11-01"), ("campaign", "2026-10-02"), ("account", "2026-10-02"),
    ]  # fmt: skip
    current, previous = fake.params(0), fake.params(2)
    assert current["level"] == "campaign" and current["fields"] == f"campaign_id,campaign_name,{ROW_FIELDS}"
    assert current["sort"] == SORT and "breakdowns" not in current and "filtering" not in current
    assert json.loads(current["time_range"]) == {"since": "2026-11-01", "until": "2026-11-30"}
    assert json.loads(previous["time_range"]) == {"since": "2026-10-02", "until": "2026-10-31"}  # the 30 days before
    assert previous["fields"] == current["fields"] and previous["sort"] == SORT
    assert fake.params(1) == {
        "level": "account", "fields": TOTAL_FIELDS, "time_range": current["time_range"], "limit": "500",
    }  # fmt: skip

    data = out["data"]
    assert (data["dimension"], data["rows_count"], data["top_n"]) == ("campaign", 3, 2)
    assert (data["currency"], data["purchase_action_type"]) == ("PLN", "omni_purchase")
    remarketing, prospecting = data["rows"]
    assert (remarketing["id"], remarketing["name"], prospecting["id"]) == ("222", "Remarketing", "111")
    assert {k: remarketing[k] for k in (
        "spend", "impressions", "reach", "frequency", "clicks", "ctr", "cpc", "cpm",
        "purchases", "purchase_value", "roas", "share_of_spend_pct",
    )} == {
        "spend": 500.0, "impressions": 40000, "reach": 25000, "frequency": 1.6, "clicks": 400, "ctr": 1.0,
        "cpc": 1.25, "cpm": 12.5, "purchases": 20, "purchase_value": 1000.0, "roas": 2.0, "share_of_spend_pct": 55.6,
    }  # fmt: skip
    assert remarketing["change"]["spend"] == {"abs": 0.0, "pct": 0.0}
    assert remarketing["change"]["impressions"] == {"abs": -10000, "pct": -20.0}
    assert remarketing["change"]["roas"] == {"abs": -0.5, "pct": -20.0}
    assert prospecting["previous"]["spend"] == 200.0 and prospecting["previous"]["roas"] == 7.5
    assert prospecting["change"]["spend"] == {"abs": 100.0, "pct": 50.0}
    assert prospecting["change"]["purchases"] == {"abs": 20, "pct": 200.0}
    assert prospecting["change"]["cpc"] == {"abs": 0.1, "pct": 25.0}
    assert prospecting["change"]["roas"] == {"abs": 2.5, "pct": 33.3}
    assert "new" not in prospecting

    total = data["total"]
    assert (total["spend"], total["impressions"], total["purchases"], total["roas"]) == (900.0, 75000, 50, 4.44)
    assert "reach" not in total and "frequency" not in total  # unique counts are not summed over rows
    comparison = data["comparison"]
    assert (comparison["type"], comparison["start_date"], comparison["end_date"]) == (
        "previous_period", "2026-10-02", "2026-10-31",
    )  # fmt: skip
    assert comparison["total"]["spend"] == 700.0 and comparison["change"]["spend"] == {"abs": 200.0, "pct": 28.6}
    assert out["source"]["url"] == ADS_MANAGER
    assert any("nie sumuj" in n for n in out["notes"])
    assert not any("zarchiwizowanych" in n for n in out["notes"])  # the rows cover the whole spend


def test_breakdown_totals_count_archived_and_deleted_objects_the_ranking_leaves_out():
    # Meta lists only live objects at level=campaign/adset/ad, but their parent's own row counts every
    # object ("Manage your ad object's status"). Here 300 of 1200 now and 700 of 1400 a month earlier
    # belong to campaigns archived or deleted since: summing the listed rows would claim spend grew 28.6%.
    fake = FakeGraph(
        routed({
            **CAMPAIGNS_AND_ACCOUNT,
            ("account", "2026-11-01"): page([account_row(*NOVEMBER, "1200", 90000, 1300, 60, 4600)]),
            ("account", "2026-10-02"): page([account_row("2026-10-02", "2026-10-31", "1400", 140000, 2000, 70, 5600)]),
        })
    )  # fmt: skip
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="campaign", start_date=NOVEMBER[0], end_date=NOVEMBER[1], compare="previous_period")

    data = out["data"]
    assert (data["total"]["spend"], data["total"]["impressions"], data["total"]["purchases"]) == (1200.0, 90000, 60)
    assert data["total"]["roas"] == 3.83 and data["total"]["ctr"] == 1.44  # 4600 / 1200, 1300 / 90000
    assert [r["share_of_spend_pct"] for r in data["rows"]] == [41.7, 25.0, 8.3]  # of 1200, not of the listed 900
    assert data["rows_count"] == 3 and data["rows"][0]["spend"] == 500.0  # the listed rows themselves are unchanged
    assert data["comparison"]["total"]["spend"] == 1400.0
    assert data["comparison"]["change"]["spend"] == {"abs": -200.0, "pct": -14.3}
    (note,) = [n for n in out["notes"] if "zarchiwizowanych" in n]
    assert "usuniętych kampanii" in note
    assert "25.0% wydatków okresu i 50.0% wydatków okresu porównawczego" in note


def test_breakdown_reports_the_account_total_when_no_object_is_listed():
    fake = FakeGraph(
        routed({("ad", "2026-11-01"): page([]), ("account", "2026-11-01"): page([account_row(*NOVEMBER, "300", 20000, 200, 0, 0)])})
    )
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="ad", start_date=NOVEMBER[0], end_date=NOVEMBER[1])
    assert out["data"]["rows"] == [] and out["data"]["total"]["spend"] == 300.0
    assert not any("Brak wyświetleń" in n for n in out["notes"])  # the account did deliver
    assert any("usuniętych reklam: przypada na nie 100.0% wydatków okresu" in n for n in out["notes"])


def test_breakdown_marks_rows_new_in_the_period_and_works_without_comparison():
    fake = FakeGraph(routed(CAMPAIGNS_AND_ACCOUNT))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="campaign", start_date=NOVEMBER[0], end_date=NOVEMBER[1], compare="previous_period")
    test_campaign = out["data"]["rows"][2]
    assert test_campaign["id"] == "333" and test_campaign["new"] is True
    assert test_campaign["previous"]["spend"] == 0.0 and test_campaign["change"]["spend"] == {"abs": 100.0, "pct": None}

    last_30_days = ("2026-11-03", "2026-12-02")
    fake = FakeGraph(
        routed({
            ("campaign", last_30_days[0]): page(CURRENT_CAMPAIGNS),
            ("account", last_30_days[0]): page([account_row(*last_30_days, "900", 75000, 1050, 50, 4000)]),
        })
    )  # fmt: skip
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="campaign")
    assert asked(fake) == [("campaign", last_30_days[0]), ("account", last_30_days[0])]
    assert "comparison" not in out["data"] and "previous" not in out["data"]["rows"][0]
    assert fake.json_param("time_range") == {"since": "2026-11-03", "until": "2026-12-02"}  # the last 30 days


def test_breakdown_leaves_the_comparison_unknown_beyond_the_fetched_pages():
    # The comparison period has more rows than the page cap: campaign 333 may have spent there, unseen
    calls = {"pages": 0}

    def answer(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        key = (params["level"], json.loads(params["time_range"])["since"])
        if key != ("campaign", "2026-10-02"):
            return httpx.Response(200, json=CAMPAIGNS_AND_ACCOUNT[key])
        calls["pages"] += 1
        if calls["pages"] == 1:
            return httpx.Response(200, json=page(PREVIOUS_CAMPAIGNS, after="UEFHRTI="))
        filler = [campaign_row(f"9{calls['pages']:03d}", "Inna", spend="1")]  # cheaper campaigns, page after page
        return httpx.Response(200, json=page(filler, after=f"UEFHRT{calls['pages']}"))

    fake = FakeGraph(answer)
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="campaign", start_date=NOVEMBER[0], end_date=NOVEMBER[1], compare="previous_period")
    assert calls["pages"] == MAX_PAGES  # the cap was hit
    rows = {r["id"]: r for r in out["data"]["rows"]}
    assert rows["111"]["previous"]["spend"] == 200.0  # found on the fetched pages: compared as usual
    unseen = rows["333"]
    assert unseen["previous"] is None and unseen["change"] is None and "new" not in unseen
    (note,) = [n for n in out["notes"] if "nie traktuj ich jako nowych" in n]
    assert "dla 1 pozycji" in note


def test_breakdown_of_ads_and_ad_sets_names_their_parents():
    ad = row(*NOVEMBER, ad_id="901", ad_name="Wideo A", adset_name="Remarketing 30 dni", campaign_name="Sprzedaż", spend="5")
    fake = FakeGraph(
        routed({("ad", "2026-11-01"): page([ad]), ("campaign", "2026-11-01"): page([campaign_row("111", "Sprzedaż", spend="8")])})
    )
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="ad", start_date=NOVEMBER[0], end_date=NOVEMBER[1], campaign_id="111")
    params, parent = fake.params(0), fake.params(1)
    assert params["level"] == "ad" and params["fields"] == f"ad_id,ad_name,adset_name,campaign_name,{ROW_FIELDS}"
    campaign_filter = [{"field": "campaign.id", "operator": "IN", "value": ["111"]}]
    assert json.loads(params["filtering"]) == campaign_filter
    # Totals of one campaign come from that campaign's own row
    assert (parent["level"], parent["fields"], json.loads(parent["filtering"])) == ("campaign", TOTAL_FIELDS, campaign_filter)
    (first,) = out["data"]["rows"]
    assert (first["id"], first["name"], first["adset_name"], first["campaign_name"]) == (
        "901", "Wideo A", "Remarketing 30 dni", "Sprzedaż",
    )  # fmt: skip
    assert out["data"]["campaign_id"] == "111"
    assert out["data"]["total"]["spend"] == 8.0 and first["share_of_spend_pct"] == 62.5

    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="adset")
    assert [fake.params(i)["level"] for i in range(len(fake.requests))] == ["adset", "account"]
    assert fake.params(0)["fields"].startswith("adset_id,adset_name,campaign_name,")
    assert out["data"]["rows"] == [] and any("Brak wyświetleń" in n for n in out["notes"])

    # One campaign's own row is the only row of dimension=campaign: no second query
    fake = FakeGraph(page([campaign_row("111", "Sprzedaż", spend="8")]))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="campaign", start_date=NOVEMBER[0], end_date=NOVEMBER[1], campaign_id="111")
    assert len(fake.requests) == 1 and out["data"]["total"]["spend"] == 8.0


def test_breakdown_by_audience_segment_uses_the_breakdowns_parameter():
    current = [
        row(*NOVEMBER, age="25-34", spend="60", impressions=6000, clicks=60),
        row(*NOVEMBER, age="35-44", spend="40", impressions=5000, clicks=40),
        row(*NOVEMBER, age="unknown", spend="1", impressions=100, clicks=1),
    ]
    year_ago = [row("2025-11-01", "2025-11-30", age="25-34", spend="30", impressions=3000, clicks=30)]
    fake = FakeGraph(page(current), page(year_ago))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="age", start_date=NOVEMBER[0], end_date=NOVEMBER[1], compare="previous_year")

    # Segments sum to the account: no separate totals query
    assert asked(fake) == [("account", "2026-11-01"), ("account", "2025-11-01")]
    params = fake.params(0)
    assert (params["level"], params["breakdowns"], params["fields"]) == ("account", "age", ROW_FIELDS)
    assert fake.json_param("time_range", 1) == {"since": "2025-11-01", "until": "2025-11-30"}
    rows = out["data"]["rows"]
    assert [r["segment"] for r in rows] == ["25-34", "35-44", "unknown"]
    assert rows[0]["change"]["spend"] == {"abs": 30.0, "pct": 100.0} and rows[1]["new"] is True
    assert out["data"]["total"]["spend"] == 101.0 and rows[0]["share_of_spend_pct"] == 59.4
    assert out["data"]["comparison"]["type"] == "previous_year"
    # Only the year-ago range starts over 13 months back, and the comparison carries no reach: no note
    assert not any("13 miesięcy" in n for n in out["notes"])

    fake = FakeGraph(page(current))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="publisher_platform", campaign_id="222")
    params = fake.params()
    assert len(fake.requests) == 1 and (params["level"], params["breakdowns"]) == ("campaign", "publisher_platform")
    assert json.loads(params["filtering"]) == [{"field": "campaign.id", "operator": "IN", "value": ["222"]}]
    assert not any("13 miesięcy" in n for n in out["notes"])

    # A range starting over 13 months back: the listed rows come without reach, and the note says why
    old = [row("2025-09-01", "2025-09-30", country="PL", spend="10", impressions=1000, clicks=10)]
    fake = FakeGraph(page(old))
    source, ctx = connect(fake)
    out = breakdown(source, ctx, dimension="country", start_date="2025-09-01", end_date="2025-09-30")
    assert fake.params()["breakdowns"] == "country" and out["data"]["rows"][0]["reach"] is None
    assert any("13 miesięcy" in n for n in out["notes"])


def test_a_comparison_beyond_the_retention_is_skipped_with_a_note():
    fake = FakeGraph(page([]))
    source, ctx = connect(fake)
    out = breakdown(
        source, ctx, dimension="campaign", start_date="2023-12-01", end_date="2023-12-31", compare="previous_year"
    )
    assert asked(fake) == [("campaign", "2023-12-01"), ("account", "2023-12-01")]  # nothing for 2022
    assert "comparison" not in out["data"]
    assert any("Porównania nie wykonano" in n for n in out["notes"])


def test_no_data_for_one_campaign_names_archiving_among_the_reasons():
    # Account-level queries filtered to a campaign leave out archived and deleted campaigns
    for tool, payload in [
        ("meta_ads_performance_series", {"metric": "spend", "campaign_id": "120210000000000001"}),
        ("meta_ads_breakdown", {"dimension": "age", "campaign_id": "120210000000000001"}),
        ("meta_ads_breakdown", {"dimension": "ad", "campaign_id": "120210000000000001"}),
    ]:
        source, ctx = connect(FakeGraph(page([])))
        notes = call(source, ctx, tool, payload)["notes"]
        assert any("zarchiwizowana lub usunięta" in n for n in notes), tool

    source, ctx = connect(FakeGraph(page([])))
    notes = series(source, ctx, metric="spend")["notes"]
    assert "Brak wyświetleń w tym okresie: konto nie emitowało reklam." in notes
    assert not any("zarchiwizowana" in n for n in notes)


# ---------------------------------------------------------------------------
# meta_ads_creative_fatigue
# ---------------------------------------------------------------------------

WEEKS = ["2026-10-19", "2026-10-26", "2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"]


def ad_row(ad_id: str, name: str, spend: str, impressions: int) -> dict[str, Any]:
    return row(
        "2026-10-19", "2026-11-29", ad_id=ad_id, ad_name=name, adset_name="Zestaw", campaign_name="Sprzedaż",
        spend=spend, impressions=impressions,
    )  # fmt: skip


TOP_ADS = [
    ad_row("901", "Wideo A", "600", 57000),
    ad_row("902", "Karuzela B", "400", 48000),
    ad_row("903", "Grafika C", "50", 800),
    ad_row("904", "Wyłączona", "0", 0),
]


def weekly_rows(ad_id: str, weeks: list[tuple[int, int, str, int]]) -> list[dict[str, Any]]:
    """(impressions, reach, frequency, clicks) per week from WEEKS[0]."""
    rows = []
    for monday, (impressions, reach, frequency, clicks) in zip(WEEKS, weeks):
        start = date.fromisoformat(monday)
        stop = date.fromordinal(start.toordinal() + 6).isoformat()
        rows.append(row(monday, stop, ad_id=ad_id, spend="10", impressions=impressions, reach=reach, frequency=frequency, clicks=clicks))
    return rows


TIRED = weekly_rows(
    "901",
    [(10000, 6250, "1.6", 200), (10000, 5000, "2.0", 180), (9500, 4000, "2.375", 150),
     (9500, 3500, "2.71", 120), (9000, 3000, "3.0", 100), (9000, 2500, "3.6", 90)],
)  # fmt: skip
STEADY = weekly_rows(
    "902",
    [(8000, 5333, "1.5", 120), (8000, 5300, "1.51", 118), (8000, 5250, "1.52", 118),
     (8000, 5200, "1.54", 118), (8000, 5100, "1.57", 117), (8000, 5000, "1.6", 116)],
)  # fmt: skip
SMALL = weekly_rows("903", [(400, 300, "1.33", 4), (400, 300, "1.33", 4)])


def test_creative_fatigue_flags_ads_whose_frequency_rises_while_ctr_falls():
    fake = FakeGraph(page(TOP_ADS), page(TIRED + STEADY + SMALL))
    source, ctx = connect(fake)
    out = fatigue(source, ctx, top_n=3)  # default range: the last 6 full weeks

    assert len(fake.requests) == 2
    top, weekly = fake.params(0), fake.params(1)
    assert top["level"] == "ad" and top["sort"] == SORT and "time_increment" not in top
    assert top["fields"] == "ad_id,ad_name,adset_name,campaign_name,spend,impressions,account_currency"
    assert json.loads(top["time_range"]) == {"since": "2026-10-19", "until": "2026-11-29"}
    assert (weekly["level"], weekly["time_increment"]) == ("ad", "7")
    assert weekly["fields"] == "ad_id,spend,impressions,reach,frequency,clicks"
    assert json.loads(weekly["filtering"]) == [{"field": "ad.id", "operator": "IN", "value": ["901", "902", "903"]}]

    data = out["data"]
    assert data["flagged"] == ["901"] and data["currency"] == "PLN"
    tired, steady, small = data["ads"]
    assert (tired["ad_id"], tired["ad_name"], tired["spend"], tired["fatigue"]) == ("901", "Wideo A", 600.0, True)
    assert data["week_columns"] == ["period", "impressions", "frequency", "ctr"]
    assert tired["weeks"][0] == ["2026-10-19", 10000, 1.6, 2.0]
    assert [w[0] for w in tired["weeks"]] == WEEKS and data["partial_weeks"] == []
    assert tired["first_week"] == {"period": "2026-10-19", "frequency": 1.6, "ctr": 2.0}
    assert tired["last_week"] == {"period": "2026-11-23", "frequency": 3.6, "ctr": 1.0}
    assert (tired["frequency_change_pct"], tired["ctr_change_pct"]) == (125.0, -50.0)
    assert tired["assessment"].startswith("Objawy zmęczenia")
    assert steady["fatigue"] is False and steady["ctr_change_pct"] == -3.3
    assert small["fatigue"] is False and small["assessment"].startswith("Za mało danych")
    assert "904" not in [a["ad_id"] for a in data["ads"]]  # no spend, nothing to judge
    assert any("heurystyka" in n for n in out["notes"])


def test_creative_fatigue_output_stays_compact_at_its_maximum():
    # 20 ads x 26 weeks with long names: the result must stay far below the platform's 60,000-character cut
    long_name = "Kampania " + "N" * 150
    ads = [
        row("2026-06-01", "2026-11-29", ad_id=str(1000 + i), ad_name=long_name, adset_name=long_name,
            campaign_name=long_name, spend=str(500 - i), impressions=50000)
        for i in range(25)
    ]  # fmt: skip
    mondays = [date(2026, 6, 1) + timedelta(weeks=k) for k in range(26)]
    weekly = [
        row(m.isoformat(), (m + timedelta(days=6)).isoformat(), ad_id=str(1000 + i), spend="19", impressions=1923,
            reach=1500, frequency="1.282", clicks=31)
        for i in range(20)
        for m in mondays
    ]  # fmt: skip
    fake = FakeGraph(page(ads), page(weekly))
    source, ctx = connect(fake)
    out = fatigue(source, ctx, start_date="2026-06-01", end_date="2026-11-29", top_n=20)
    assert len(out["data"]["ads"]) == 20 and all(len(ad["weeks"]) == 26 for ad in out["data"]["ads"])
    assert all(len(ad["ad_name"]) <= 80 for ad in out["data"]["ads"])
    assert len(json.dumps(out, ensure_ascii=False)) < 40_000


def test_creative_fatigue_compares_full_weeks_only():
    cut = [r if r["date_start"] != "2026-11-23" else {**r, "date_stop": "2026-11-25"} for r in TIRED]
    fake = FakeGraph(page(TOP_ADS[:1]), page(cut))
    source, ctx = connect(fake)
    # Wednesday to Wednesday: weeks from Monday 2026-10-19; the last one (to 2026-11-25) is cut
    out = fatigue(source, ctx, start_date="2026-10-21", end_date="2026-11-25", top_n=1)
    assert fake.json_param("time_range", 1) == {"since": "2026-10-19", "until": "2026-11-25"}
    assert json.loads(fake.params(1)["filtering"])[0]["value"] == ["901"]
    (ad,) = out["data"]["ads"]
    assert out["data"]["partial_weeks"] == [ad["weeks"][-1][0]] == ["2026-11-23"]
    assert ad["last_week"]["period"] == "2026-11-16" and ad["fatigue"] is True  # 1.6 -> 3.0, CTR 2.0 -> 1.11
    assert any("poniedziałek 2026-10-19" in n for n in out["notes"])


def test_creative_fatigue_without_spending_ads_asks_once():
    fake = FakeGraph(page([ad_row("904", "Wyłączona", "0", 0)]))
    source, ctx = connect(fake)
    out = fatigue(source, ctx)
    assert len(fake.requests) == 1
    assert out["data"]["ads"] == [] and out["data"]["flagged"] == []
    assert any("Brak reklam z wydatkami" in n for n in out["notes"])
