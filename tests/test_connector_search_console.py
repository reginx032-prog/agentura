"""Offline tests for the Google Search Console connector (search_console_series, search_console_top).

FakeSearchConsole answers like the Search Analytics endpoint (reference and v1 discovery
document, Dec 2026): it filters ("contains", case-insensitive), groups by the requested
dimensions, leaves anonymized queries out when grouping or filtering by query, sorts by
date or clicks, cuts at rowLimit and omits "rows" when nothing matches. The tests
therefore check what the connector asks for, not canned answers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from agentcore.builtin_tools import calculate_trend
from agentcore.memory import InMemoryStore
from agentcore.sources import InMemoryCredentialStore, SourceStatus
from agentcore.sources.api import ApiClient
from agentcore.sources.credentials import AccessToken
from agentcore.sources.search_console import SearchConsoleSource, normalize_site_url
from agentcore.tools import ToolContext, ToolError

TODAY = date(2026, 12, 3)  # Thursday: final data ends by default on Monday 2026-11-30, the 16 months on 2025-08-05
TOKEN = "ya29.TEST-ACCESS-TOKEN-0123456789"
REFRESH = "1//TEST-REFRESH-TOKEN-SECRET"
SITE = "sc-domain:example.pl"
HOST = "searchconsole.googleapis.com"
PATH = "/webmasters/v3/sites/sc-domain%3Aexample.pl/searchAnalytics/query"
REPORT = "https://search.google.com/search-console/performance/search-analytics?resource_id=sc-domain%3Aexample.pl"
NOV_2, NOV_22 = date(2026, 11, 2), date(2026, 11, 22)  # Monday .. Sunday: three whole weeks


# ---------------------------------------------------------------------------
# The fake API
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fact:
    """One day of one query on one page (query None: an anonymized query)."""

    day: date
    query: str | None
    page: str
    clicks: int
    impressions: int
    position: float
    country: str = "pol"
    device: str = "MOBILE"


def facts(
    start: date,
    end: date,
    query: str | None = "buty",
    *,
    page: str = "https://example.pl/",
    clicks: int = 10,
    impressions: int = 100,
    position: float = 5.0,
    **extra: Any,
) -> list[Fact]:
    """The same numbers on every day from start to end."""
    span = (end - start).days + 1
    return [Fact(start + timedelta(days=i), query, page, clicks, impressions, position, **extra) for i in range(span)]


def _value(fact: Fact, dimension: str) -> str | None:
    return fact.day.isoformat() if dimension == "date" else getattr(fact, dimension)


def _matches(fact: Fact, rule: dict[str, Any]) -> bool:
    assert rule["operator"] == "contains"
    value = _value(fact, rule["dimension"])
    return value is not None and rule["expression"].lower() in value.lower()


def _row(keys: tuple[str, ...], group: list[Fact]) -> dict[str, Any]:
    clicks = sum(f.clicks for f in group)
    impressions = sum(f.impressions for f in group)
    position = sum(f.position * f.impressions for f in group) / impressions
    return {
        "keys": list(keys),
        "clicks": float(clicks),
        "impressions": float(impressions),
        "ctr": clicks / impressions,
        "position": position,
    }


class FakeSearchConsole:
    def __init__(
        self,
        data: list[Fact] | None = None,
        *,
        first_incomplete: str | None = None,
        answers: list[httpx.Response] | None = None,
    ) -> None:
        self.data = data or []
        self.first_incomplete = first_incomplete  # metadata.firstIncompleteDate for dataState "all"
        self.answers = list(answers or [])  # served first, one per request (errors, redirects)
        self.requests: list[httpx.Request] = []

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answers:
            return self.answers.pop(0)
        body = json.loads(request.content)
        start, end = date.fromisoformat(body["startDate"]), date.fromisoformat(body["endDate"])
        dims: list[str] = body["dimensions"]
        rules = [rule for group in body.get("dimensionFilterGroups", []) for rule in group["filters"]]
        filtered = {rule["dimension"] for rule in rules}
        selected = [f for f in self.data if start <= f.day <= end and all(_matches(f, r) for r in rules)]
        if "query" in dims or "query" in filtered:
            selected = [f for f in selected if f.query is not None]  # anonymized queries have no rows
        groups: dict[tuple[str, ...], list[Fact]] = {}
        for fact in selected:
            groups.setdefault(tuple(_value(fact, d) for d in dims), []).append(fact)
        rows = [_row(keys, group) for keys, group in groups.items()]
        rows.sort(key=(lambda r: r["keys"][0]) if dims == ["date"] else (lambda r: -r["clicks"]))
        by_page = "page" in dims or "page" in filtered
        answer: dict[str, Any] = {"responseAggregationType": "byPage" if by_page else "byProperty"}
        if rows:
            answer["rows"] = rows[: body["rowLimit"]]
        if body.get("dataState") == "all" and "date" in dims and self.first_incomplete:
            answer["metadata"] = {"firstIncompleteDate": self.first_incomplete}
        return httpx.Response(200, json=answer)


def google_error(status: int, message: str, *, reason: str | None = None, detail: str | None = None) -> httpx.Response:
    error: dict[str, Any] = {"code": status, "message": message, "status": "ERROR"}
    if reason:
        error["errors"] = [{"message": message, "domain": "global", "reason": reason}]
    if detail:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": detail}]
    return httpx.Response(status, json={"error": error})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_store(site: str = SITE, *, token: str | None = TOKEN) -> InMemoryCredentialStore:
    store = InMemoryCredentialStore()
    store.set("u1", "search_console", {"site_url": site, "oauth_refresh_token": REFRESH})
    if token is not None:
        store.set_access_token("u1", "search_console", AccessToken(token, provider="google"))
    return store


def make_ctx(store: InMemoryCredentialStore, today: date = TODAY) -> ToolContext:
    return ToolContext(
        agent_id="a",
        run_id="r",
        user_id="u1",
        memory=InMemoryStore(),
        credentials=lambda sid: store.get("u1", sid),
        access_token=lambda sid: store.access_token("u1", sid),
        today=today,
    )


def connect(
    fake: FakeSearchConsole, store: InMemoryCredentialStore | None = None, today: date = TODAY
) -> tuple[SearchConsoleSource, ToolContext]:
    source = SearchConsoleSource(ApiClient(transport=httpx.MockTransport(fake), retry_delay=0))
    return source, make_ctx(store or make_store(), today)


def call(
    fake: FakeSearchConsole,
    name: str,
    payload: dict[str, Any],
    store: InMemoryCredentialStore | None = None,
    *,
    today: date = TODAY,
) -> dict[str, Any]:
    source, ctx = connect(fake, store, today)
    tool = next(t for t in source.tools() if t.name == name)
    text = tool.run(payload, ctx)
    assert TOKEN not in text and REFRESH not in text  # secrets never reach the model
    return json.loads(text)


def failure(fake: FakeSearchConsole, name: str, payload: dict[str, Any], store: InMemoryCredentialStore | None = None) -> str:
    source, ctx = connect(fake, store)
    tool = next(t for t in source.tools() if t.name == name)
    with pytest.raises(ToolError) as caught:
        tool.run(payload, ctx)
    message = str(caught.value)
    assert TOKEN not in message and REFRESH not in message
    return message


def series(fake: FakeSearchConsole, **payload: Any) -> dict[str, Any]:
    return call(fake, "search_console_series", payload)


def top(fake: FakeSearchConsole, **payload: Any) -> dict[str, Any]:
    return call(fake, "search_console_top", payload)


def points(result: dict[str, Any]) -> list[tuple[str, Any]]:
    return [(p["period"], p["value"]) for p in result["data"]["series"]]


def partial(result: dict[str, Any]) -> list[str]:
    return [p["period"] for p in result["data"]["series"] if p.get("partial")]


def notes(result: dict[str, Any]) -> str:
    return " ".join(result["notes"])


# Weekly fixture: "buty" plus an anonymized query; the second week is twice as strong
WEEKS = [
    *facts(NOV_2, NOV_22, "buty", clicks=10, impressions=100, position=4.0),
    *facts(NOV_2, NOV_22, None, clicks=2, impressions=50, position=10.0),
]
WEEKS = [f for f in WEEKS if not (date(2026, 11, 9) <= f.day <= date(2026, 11, 15) and f.query)] + facts(
    date(2026, 11, 9), date(2026, 11, 15), "buty", clicks=20, impressions=200, position=3.0
)
THREE_WEEKS = {"granularity": "week", "start_date": "2026-11-02", "end_date": "2026-11-22"}


# ---------------------------------------------------------------------------
# The connector as the platform sees it
# ---------------------------------------------------------------------------


def test_implemented_and_ready_with_complete_credentials():
    assert SearchConsoleSource.implemented is True
    assert SearchConsoleSource.planned_tools == []
    source = SearchConsoleSource()
    store = InMemoryCredentialStore()
    assert source.status("u1", store) == SourceStatus.needs_connection
    store.set("u1", "search_console", {"site_url": SITE, "oauth_refresh_token": REFRESH})
    assert source.status("u1", store) == SourceStatus.ready
    info = source.info("u1", store)
    assert [line.partition(":")[0] for line in info.tools] == ["search_console_series", "search_console_top"]
    assert REFRESH not in info.model_dump_json()


def test_tool_schemas_are_closed_and_enumerate_the_choices():
    schemas = {t.name: t.input_schema for t in SearchConsoleSource().tools()}
    for schema in schemas.values():
        assert schema["type"] == "object" and schema["additionalProperties"] is False
    s, t = schemas["search_console_series"], schemas["search_console_top"]
    assert s["required"] == ["metric"] and t["required"] == ["dimension"]
    assert s["properties"]["metric"]["enum"] == ["clicks", "impressions", "ctr", "position"]
    assert s["properties"]["granularity"]["enum"] == ["day", "week", "month"]
    assert t["properties"]["dimension"]["enum"] == ["query", "page", "country", "device"]
    assert t["properties"]["compare"]["enum"] == ["previous_period", "previous_year", "none"]
    assert t["properties"]["limit"]["maximum"] == 50
    types = ["web", "image", "video", "news", "discover", "googleNews"]
    assert s["properties"]["search_type"]["enum"] == t["properties"]["search_type"]["enum"] == types


# ---------------------------------------------------------------------------
# search_console_series
# ---------------------------------------------------------------------------


def test_series_sends_one_authorized_post_with_the_documented_body():
    fake = FakeSearchConsole(WEEKS)
    result = series(fake, metric="clicks", **THREE_WEEKS)

    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request.method == "POST"
    assert (request.url.scheme, request.url.host, request.url.raw_path) == ("https", HOST, PATH.encode())
    assert request.url.query == b""  # nothing in the query string, the token least of all
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert fake.bodies[0] == {
        "startDate": "2026-11-02",
        "endDate": "2026-11-22",
        "dimensions": ["date"],
        "type": "web",
        "rowLimit": 1000,
        "dataState": "final",
    }
    assert result["source"]["id"] == "search_console"
    assert result["source"]["url"] == REPORT


def test_weekly_series_sums_days_into_monday_labelled_weeks():
    result = series(FakeSearchConsole(WEEKS), metric="clicks", **THREE_WEEKS)
    data = result["data"]
    # week 1: (10 + 2) x 7; week 2: (20 + 2) x 7; anonymized queries count in the property's totals
    assert points(result) == [("2026-11-02", 84), ("2026-11-09", 154), ("2026-11-16", 84)]
    assert partial(result) == []
    assert (data["metric"], data["granularity"], data["start_date"], data["end_date"]) == (
        "clicks",
        "week",
        "2026-11-02",
        "2026-11-22",
    )
    assert (data["property"], data["search_type"], data["data_state"]) == (SITE, "web", "final")
    assert data["total"] == 322
    # CTR from sums, position weighted by impressions: (6.0 x 1050 + 4.4 x 1750 + 6.0 x 1050) / 3850
    assert data["summary"] == {"clicks": 322, "impressions": 3850, "ctr": 8.36, "position": 5.27}
    assert "calculate_trend" in notes(result)


def test_ctr_and_position_are_recomputed_per_period_not_averaged():
    ctr = series(FakeSearchConsole(WEEKS), metric="ctr", **THREE_WEEKS)
    position = series(FakeSearchConsole(WEEKS), metric="position", **THREE_WEEKS)
    assert points(ctr) == [("2026-11-02", 8.0), ("2026-11-09", 8.8), ("2026-11-16", 8.0)]
    # week 2: (3.0 x 1400 + 10.0 x 350) / 1750 = 4.4, while a plain mean of the two would be 6.5
    assert points(position) == [("2026-11-02", 6.0), ("2026-11-09", 4.4), ("2026-11-16", 6.0)]
    assert "total" not in ctr["data"] and "total" not in position["data"]
    assert ctr["data"]["unit"].startswith("%")
    assert "poprawę" in notes(position)


def test_series_goes_straight_into_calculate_trend():
    result = series(FakeSearchConsole(WEEKS), metric="clicks", **THREE_WEEKS)
    store = make_store()
    trend = json.loads(calculate_trend.run({"label": "kliknięcia", "series": result["data"]["series"]}, make_ctx(store)))
    assert trend["points"] == 3 and trend["period_unit"] == "dzień"
    assert trend["first"] == {"period": "2026-11-02", "value": 84}


def test_weeks_cut_by_the_range_are_partial():
    data = facts(date(2026, 11, 1), date(2026, 11, 30))
    result = series(FakeSearchConsole(data), metric="clicks", granularity="week", start_date="2026-11-04", end_date="2026-11-25")
    assert points(result) == [("2026-11-02", 50), ("2026-11-09", 70), ("2026-11-16", 70), ("2026-11-23", 30)]
    assert partial(result) == ["2026-11-02", "2026-11-23"]
    assert "partial=true" in notes(result)


def test_monthly_default_range_is_twelve_whole_months_to_the_last_final_day():
    data = facts(date(2025, 12, 1), date(2026, 11, 30), clicks=1, impressions=10)
    fake = FakeSearchConsole(data)
    result = series(fake, metric="impressions", granularity="month")
    assert (fake.bodies[0]["startDate"], fake.bodies[0]["endDate"]) == ("2025-12-01", "2026-11-30")
    got = points(result)
    assert [period for period, _ in got] == ["2025-12", *[f"2026-{m:02d}" for m in range(1, 12)]]
    assert dict(got)["2026-02"] == 280 and dict(got)["2026-11"] == 300
    assert partial(result) == [] and result["data"]["total"] == 3650


def trend(result: dict[str, Any]) -> dict[str, Any]:
    """calculate_trend on the points the notes allow (without partial ones)."""
    whole = [{"period": p["period"], "value": p["value"]} for p in result["data"]["series"] if not p.get("partial")]
    return json.loads(calculate_trend.run({"label": "x", "series": whole}, make_ctx(make_store())))


def test_weekly_default_range_is_26_whole_weeks_to_the_last_final_sunday():
    data = facts(date(2026, 5, 25), date(2026, 11, 30))  # the same clicks every day: a flat trend
    fake = FakeSearchConsole(data)
    result = series(fake, metric="clicks")
    # final data reaches Monday 30 Nov (today-3): a 1-day week would read as a -86% drop, so it is left out
    assert (fake.bodies[0]["startDate"], fake.bodies[0]["endDate"]) == ("2026-06-01", "2026-11-29")
    got = points(result)
    assert len(got) == 26 and got[0] == ("2026-06-01", 70) and got[-1] == ("2026-11-23", 70)
    assert partial(result) == [] and result["data"]["granularity"] == "week"
    text = notes(result)
    assert "Domyślnie pokazano pełne tygodnie do 2026-11-29; bieżący, niepełny tydzień pominięto" in text
    assert "series można przekazać wprost do calculate_trend" in text
    flat = trend(result)
    assert (flat["points"], flat["direction"], flat["pct_change_total"]) == (26, "stable", 0.0)


def test_monthly_default_in_mid_month_stops_at_the_last_whole_month():
    data = facts(date(2025, 9, 1), date(2026, 12, 14))
    fake = FakeSearchConsole(data)
    result = call(fake, "search_console_series", {"metric": "clicks", "granularity": "month"}, today=date(2026, 12, 17))
    assert (fake.bodies[0]["startDate"], fake.bodies[0]["endDate"]) == ("2025-12-01", "2026-11-30")
    assert [period for period, _ in points(result)] == ["2025-12", *[f"2026-{m:02d}" for m in range(1, 12)]]
    assert partial(result) == [] and "pełne miesiące do 2026-11-30" in notes(result)
    assert trend(result)["direction"] == "stable"  # a 14-day December would have read as -55%


def test_given_start_or_fresh_data_keep_the_newest_partial_week_and_say_to_skip_it():
    data = facts(date(2026, 11, 2), date(2026, 12, 2))
    fresh = series(FakeSearchConsole(data, first_incomplete="2026-12-01"), metric="clicks", include_fresh=True)
    assert fresh["data"]["end_date"] == "2026-12-02" and partial(fresh) == ["2026-11-30"]
    started = series(FakeSearchConsole(data), metric="clicks", start_date="2026-11-02")
    assert (started["data"]["start_date"], started["data"]["end_date"]) == ("2026-11-02", "2026-11-30")
    assert points(started)[-1] == ("2026-11-30", 10) and partial(started) == ["2026-11-30"]
    for result in (fresh, started):
        text = notes(result)
        assert "pomiń je w calculate_trend" in text and "wprost do calculate_trend" not in text
        assert "Domyślnie pokazano pełne" not in text
    assert trend(started)["direction"] == "stable"


def test_days_without_rows_are_zero_but_an_unpublished_tail_is_cut():
    data = [f for f in facts(date(2026, 11, 20), date(2026, 11, 27)) if f.day != date(2026, 11, 24)]
    fake = FakeSearchConsole(data)
    result = series(fake, metric="clicks", granularity="day", start_date="2026-11-20", end_date="2026-12-02")
    assert fake.bodies[0]["endDate"] == "2026-12-02"
    values = [value for _, value in points(result)]
    # 24 Nov had no impressions; 28 Nov should be published (zero); 29 Nov - 2 Dec may not be yet
    assert values == [10, 10, 10, 10, 0, 10, 10, 10, 0]
    assert result["data"]["end_date"] == "2026-11-28"
    assert "Zakres skrócono do 2026-11-28" in notes(result)


def test_ctr_skips_periods_without_impressions():
    data = facts(date(2026, 11, 2), date(2026, 11, 8)) + facts(date(2026, 11, 16), date(2026, 11, 22))
    clicks = series(FakeSearchConsole(data), metric="clicks", **THREE_WEEKS)
    ctr = series(FakeSearchConsole(data), metric="ctr", **THREE_WEEKS)
    assert points(clicks) == [("2026-11-02", 70), ("2026-11-09", 0), ("2026-11-16", 70)]
    assert points(ctr) == [("2026-11-02", 10.0), ("2026-11-16", 10.0)]
    assert "Pominięto okresy bez wyświetleń (1)" in notes(ctr)


def test_fresh_data_is_requested_and_marked_partial():
    data = facts(date(2026, 11, 25), date(2026, 12, 2))
    fake = FakeSearchConsole(data, first_incomplete="2026-12-01")
    result = series(fake, metric="clicks", granularity="day", start_date="2026-11-25", include_fresh=True)
    assert fake.bodies[0]["dataState"] == "all" and fake.bodies[0]["endDate"] == "2026-12-02"
    assert result["data"]["data_state"] == "all"
    assert partial(result) == ["2026-12-01", "2026-12-02"]
    assert "Dane od 2026-12-01 są wstępne" in notes(result)


def test_fresh_days_are_marked_whichever_spelling_the_metadata_uses():
    class SnakeCase(FakeSearchConsole):  # the reference prose spells the field first_incomplete_date
        def __call__(self, request: httpx.Request) -> httpx.Response:
            answer = super().__call__(request).json()
            answer["metadata"] = {"first_incomplete_date": answer["metadata"].pop("firstIncompleteDate")}
            return httpx.Response(200, json=answer)

    fake = SnakeCase(facts(date(2026, 11, 25), date(2026, 12, 2)), first_incomplete="2026-12-01")
    result = series(fake, metric="clicks", granularity="day", start_date="2026-11-25", include_fresh=True)
    assert partial(result) == ["2026-12-01", "2026-12-02"]
    assert "Dane od 2026-12-01 są wstępne" in notes(result)


def test_a_sparse_filter_tail_is_cut_without_claiming_the_data_is_unpublished():
    data = [
        *facts(date(2026, 11, 1), date(2026, 11, 30), "buty"),
        *facts(date(2026, 11, 1), date(2026, 11, 26), "rzadka fraza", clicks=1, impressions=3),
    ]
    payload = {"metric": "clicks", "granularity": "day", "start_date": "2026-11-20", "end_date": "2026-11-30"}
    result = series(FakeSearchConsole(data), query_contains="rzadka", **payload)
    assert result["data"]["end_date"] == "2026-11-28"
    text = notes(result)
    assert "brak wierszy dla filtrów" in text and "nie policzono ich jako zer" in text
    assert "jeszcze nie ma" not in text  # the property's data for 29-30 Nov may well be published


def test_free_text_filters_go_only_into_the_json_body():
    text = '  Buty  "damskie" /../?x=1&y=2 OR 1=1  '
    clean = 'Buty "damskie" /../?x=1&y=2 OR 1=1'
    fake = FakeSearchConsole(WEEKS)
    result = series(fake, metric="clicks", query_contains=text, page_contains="/kategoria/", **THREE_WEEKS)
    request = fake.requests[0]
    assert request.url.raw_path == PATH.encode() and request.url.query == b""
    assert fake.bodies[0]["dimensionFilterGroups"] == [
        {
            "groupType": "and",
            "filters": [
                {"dimension": "query", "operator": "contains", "expression": clean},
                {"dimension": "page", "operator": "contains", "expression": "/kategoria/"},
            ],
        }
    ]
    assert result["data"]["filters"] == {"query_contains": clean, "page_contains": "/kategoria/"}
    assert result["data"]["series"] == []  # nothing matches: no fake zeros
    assert "Brak danych dla filtrów" in notes(result)


def test_query_filter_leaves_out_anonymized_and_other_queries():
    data = [*WEEKS, *facts(NOV_2, NOV_22, "sandały", clicks=5, impressions=100)]
    all_clicks = series(FakeSearchConsole(data), metric="clicks", **THREE_WEEKS)
    buty = series(FakeSearchConsole(data), metric="clicks", query_contains="BUTY", **THREE_WEEKS)
    assert points(all_clicks)[0] == ("2026-11-02", 119)  # (10 + 2 + 5) x 7
    assert points(buty) == [("2026-11-02", 70), ("2026-11-09", 140), ("2026-11-16", 70)]
    assert "anonimizowane" in notes(buty)


def test_page_aggregation_is_noted():
    data = facts(NOV_2, NOV_22, page="https://example.pl/blog/a")
    result = series(FakeSearchConsole(data), metric="impressions", page_contains="/blog/", **THREE_WEEKS)
    assert points(result)[0] == ("2026-11-02", 700)
    assert "per adres URL" in notes(result)


def test_no_data_for_the_property_explains_the_usual_cause():
    result = series(FakeSearchConsole([]), metric="clicks", **THREE_WEEKS)
    data = result["data"]
    assert data["series"] == [] and data["total"] == 0
    assert data["summary"] == {"clicks": 0, "impressions": 0, "ctr": None, "position": None}
    assert "nie ma żadnych danych" in notes(result) and "sc-domain:" in notes(result)


def test_discover_has_no_position():
    data = facts(NOV_2, NOV_22, None)
    fake = FakeSearchConsole(data)
    result = series(fake, metric="clicks", search_type="discover", **THREE_WEEKS)
    assert fake.bodies[0]["type"] == "discover"
    assert result["data"]["summary"] == {"clicks": 210, "impressions": 2100, "ctr": 10.0}


def test_dates_are_clipped_to_the_sixteen_months_search_console_keeps():
    data = facts(date(2025, 8, 1), date(2026, 11, 30), clicks=1, impressions=10)
    fake = FakeSearchConsole(data)
    result = series(fake, metric="clicks", granularity="month", start_date="2025-01-01", end_date="2027-01-15")
    assert (fake.bodies[0]["startDate"], fake.bodies[0]["endDate"]) == ("2025-08-05", "2026-12-02")
    text = notes(result)
    assert "Początek zakresu przesunięto na 2025-08-05" in text
    assert "Koniec zakresu przesunięto na 2026-12-02" in text
    assert "Zakres skrócono do 2026-11-30" in text  # final data stops there
    assert points(result)[0] == ("2025-08", 27) and partial(result) == ["2025-08"]
    assert points(result)[-1] == ("2026-11", 30)


# ---------------------------------------------------------------------------
# search_console_top
# ---------------------------------------------------------------------------

CURRENT = (date(2026, 11, 3), date(2026, 11, 30))  # default: 28 days to the last final day
PREVIOUS = (date(2026, 10, 6), date(2026, 11, 2))
TOP_DATA = [
    *facts(*CURRENT, "buty damskie", clicks=10, impressions=100, position=3.0),
    *facts(*CURRENT, "sandały", clicks=5, impressions=100, position=8.0),
    *facts(*CURRENT, "kozaki", clicks=1, impressions=50, position=12.0),
    *facts(*CURRENT, None, clicks=4, impressions=40, position=9.0),
    *facts(*PREVIOUS, "buty damskie", clicks=5, impressions=100, position=4.0),
    *facts(*PREVIOUS, "kozaki", clicks=20, impressions=200, position=2.0),
    *facts(*PREVIOUS, None, clicks=4, impressions=40, position=9.0),
]


def test_top_queries_with_the_previous_period():
    fake = FakeSearchConsole(TOP_DATA)
    result = top(fake, dimension="query", limit=2)
    data = result["data"]

    assert fake.bodies == [
        {"startDate": "2026-10-06", "endDate": "2026-11-30", "dimensions": ["date"], "type": "web", "rowLimit": 1000, "dataState": "final"},
        {"startDate": "2026-11-03", "endDate": "2026-11-30", "dimensions": ["query"], "type": "web", "rowLimit": 5000, "dataState": "final"},
        {"startDate": "2026-10-06", "endDate": "2026-11-02", "dimensions": ["query"], "type": "web", "rowLimit": 5000, "dataState": "final"},
    ]  # fmt: skip
    assert all(r.url.host == HOST and r.url.raw_path == PATH.encode() for r in fake.requests)
    assert (data["dimension"], data["start_date"], data["end_date"], data["sorted_by"]) == (
        "query",
        "2026-11-03",
        "2026-11-30",
        "clicks",
    )
    # the property's totals include the anonymized query, the rows cannot
    assert data["overall"] == {"clicks": 560, "impressions": 8120, "ctr": 6.9, "position": 7.1}
    assert data["rows_clicks_share_pct"] == 75.0
    assert data["rows"] == [
        {
            "rank": 1,
            "key": "buty damskie",
            "clicks": 280,
            "impressions": 2800,
            "ctr": 10.0,
            "position": 3.0,
            "clicks_share_pct": 50.0,
            "previous": {"clicks": 140, "impressions": 2800, "ctr": 5.0, "position": 4.0},
            "change": {
                "clicks": 140,
                "clicks_pct": 100.0,
                "impressions": 0,
                "impressions_pct": 0.0,
                "ctr_pp": 5.0,
                "position": -1.0,
            },
        },
        {
            "rank": 2,
            "key": "sandały",
            "clicks": 140,
            "impressions": 2800,
            "ctr": 5.0,
            "position": 8.0,
            "clicks_share_pct": 25.0,
            "previous": None,
            "change": None,
        },
    ]
    assert data["comparison"] == {
        "type": "previous_period",
        "start_date": "2026-10-06",
        "end_date": "2026-11-02",
        "overall": {"clicks": 812, "impressions": 9520, "ctr": 8.53, "position": 3.41},
        "overall_change": {
            "clicks": -252,
            "clicks_pct": -31.03,
            "impressions": -1400,
            "impressions_pct": -14.71,
            "ctr_pp": -1.63,
            "position": 3.69,
        },
    }
    # last period's leader fell out of the top 2: the biggest loss is reported
    assert data["dropped_out"] == [
        {
            "key": "kozaki",
            "previous": {"clicks": 560, "impressions": 5600, "ctr": 10.0, "position": 2.0},
            "now": {"clicks": 28, "impressions": 1400, "ctr": 2.0, "position": 12.0},
            "change": {
                "clicks": -532,
                "clicks_pct": -95.0,
                "impressions": -4200,
                "impressions_pct": -75.0,
                "ctr_pp": -8.0,
                "position": 10.0,
            },
        }
    ]
    text = notes(result)
    assert "anonimizuje" in text and "previous = null" in text
    assert result["source"]["url"] == REPORT


def test_top_same_days_a_year_earlier():
    data = [
        *facts(date(2026, 11, 1), date(2026, 11, 30), None, device="MOBILE", clicks=6),
        *facts(date(2026, 11, 1), date(2026, 11, 30), None, device="DESKTOP", clicks=2),
        *facts(date(2025, 11, 1), date(2025, 11, 30), None, device="MOBILE", clicks=3),
        *facts(date(2025, 11, 1), date(2025, 11, 30), None, device="DESKTOP", clicks=4),
    ]
    fake = FakeSearchConsole(data)
    result = top(fake, dimension="device", start_date="2026-11-01", end_date="2026-11-30", compare="previous_year")
    bodies = fake.bodies
    assert [(b["startDate"], b["endDate"], b["dimensions"]) for b in bodies] == [
        ("2025-11-01", "2026-11-30", ["date"]),
        ("2026-11-01", "2026-11-30", ["device"]),
        ("2025-11-01", "2025-11-30", ["device"]),
    ]
    rows = {row["key"]: row for row in result["data"]["rows"]}
    assert rows["MOBILE"]["change"]["clicks"] == 90 and rows["MOBILE"]["change"]["clicks_pct"] == 100.0
    assert rows["DESKTOP"]["change"]["clicks_pct"] == -50.0
    comparison = result["data"]["comparison"]
    assert (comparison["type"], comparison["start_date"], comparison["end_date"]) == (
        "previous_year",
        "2025-11-01",
        "2025-11-30",
    )
    assert result["data"]["dropped_out"] == []


def test_top_without_comparison_asks_only_for_the_top_rows():
    fake = FakeSearchConsole(TOP_DATA)
    result = top(fake, dimension="query", limit=5, compare="none")
    assert len(fake.requests) == 2
    assert fake.bodies[0]["startDate"] == "2026-11-03" and fake.bodies[1]["rowLimit"] == 5
    assert [row["key"] for row in result["data"]["rows"]] == ["buty damskie", "sandały", "kozaki"]
    assert all("previous" not in row and "change" not in row for row in result["data"]["rows"])
    assert "comparison" not in result["data"] and "dropped_out" not in result["data"]


def test_top_cuts_unpublished_days_before_comparing_equal_periods():
    data = [f for f in TOP_DATA if f.day <= date(2026, 11, 26)]  # final data stops 4 days early
    fake = FakeSearchConsole(data)
    result = top(fake, dimension="query")
    # 26 Nov is the newest day, 27-28 Nov are old enough to be zeros, later days are cut
    assert (result["data"]["start_date"], result["data"]["end_date"]) == ("2026-11-03", "2026-11-28")
    assert result["data"]["comparison"]["start_date"] == "2026-10-08"  # 26 days before, like the cut range
    assert (fake.bodies[1]["endDate"], fake.bodies[2]["startDate"]) == ("2026-11-28", "2026-10-08")
    assert "Zakres skrócono do 2026-11-28" in notes(result)


def test_top_countries_use_upper_case_iso_codes():
    data = [
        *facts(*CURRENT, None, country="pol", clicks=9),
        *facts(*CURRENT, None, country="deu", clicks=1),
    ]
    result = top(FakeSearchConsole(data), dimension="country", compare="none")
    assert [(row["key"], row["clicks_share_pct"]) for row in result["data"]["rows"]] == [("POL", 90.0), ("DEU", 10.0)]
    assert "ISO 3166-1 alfa-3" in notes(result)


def test_top_pages_note_the_page_aggregation():
    data = [
        *facts(*CURRENT, "buty", page="https://example.pl/buty/", clicks=3),
        *facts(*CURRENT, "kozaki", page="https://example.pl/kozaki/", clicks=1),
    ]
    result = top(FakeSearchConsole(data), dimension="page", compare="none")
    assert [row["key"] for row in result["data"]["rows"]] == ["https://example.pl/buty/", "https://example.pl/kozaki/"]
    assert result["data"]["rows_clicks_share_pct"] == 100.0
    assert "per adres URL" in notes(result)


def test_top_for_discover_has_no_position():
    data = facts(*CURRENT, None, page="https://example.pl/news/")
    result = top(FakeSearchConsole(data), dimension="page", search_type="discover", compare="none")
    row = result["data"]["rows"][0]
    assert "position" not in row and "position" not in result["data"]["overall"]


def test_a_query_gone_since_the_previous_period_keeps_the_comparison():
    data = [
        *facts(*PREVIOUS, "stara marka", clicks=50, impressions=500, position=2.0),
        *facts(PREVIOUS[0], CURRENT[1], "buty", clicks=1, impressions=10),
    ]
    fake = FakeSearchConsole(data)
    result = top(fake, dimension="query", query_contains="stara marka")
    out = result["data"]
    # nothing now: only the previous period is asked for its queries
    assert [(b["startDate"], b["dimensions"]) for b in fake.bodies] == [("2026-10-06", ["date"]), ("2026-10-06", ["query"])]
    assert out["rows"] == [] and out["overall"] == {"clicks": 0, "impressions": 0, "ctr": None, "position": None}
    change = out["comparison"]["overall_change"]
    assert out["comparison"]["overall"]["clicks"] == 1400
    assert (change["clicks"], change["clicks_pct"], change["impressions_pct"]) == (-1400, -100.0, -100.0)
    assert out["dropped_out"] == [
        {
            "key": "stara marka",
            "previous": {"clicks": 1400, "impressions": 14000, "ctr": 10.0, "position": 2.0},
            "now": None,
        }
    ]
    text = notes(result)
    assert "spadek do zera" in text and "inna wersja usługi" not in text and "now = null" in text


def test_without_rows_in_the_compared_period_its_request_is_skipped():
    fake = FakeSearchConsole(facts(*CURRENT, "nowość", clicks=3, impressions=30))
    result = top(fake, dimension="query")
    assert [b["dimensions"] for b in fake.bodies] == [["date"], ["query"]]
    row = result["data"]["rows"][0]
    assert (row["key"], row["clicks"], row["previous"], row["change"]) == ("nowość", 84, None, None)
    comparison = result["data"]["comparison"]
    assert comparison["overall"]["clicks"] == 0 and comparison["overall_change"]["clicks_pct"] is None
    assert result["data"]["dropped_out"] == []


def test_top_without_data_returns_no_rows_and_skips_the_other_requests():
    fake = FakeSearchConsole([])
    result = top(fake, dimension="query")
    assert len(fake.requests) == 1
    assert result["data"]["rows"] == [] and "comparison" not in result["data"]
    assert "nie ma żadnych danych" in notes(result)


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"dimension": "query", "start_date": "2026-01-01", "end_date": "2026-01-31", "compare": "previous_year"}, "od 2025-01-01"),
        ({"dimension": "query", "start_date": "2026-01-01", "end_date": "2026-11-30"}, "16 miesięcy"),
    ],
)
def test_comparisons_must_fit_in_sixteen_months(payload, fragment):
    fake = FakeSearchConsole(TOP_DATA)
    assert fragment in failure(fake, "search_console_top", payload)
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Input validation: refused before any request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, payload, fragment",
    [
        ("search_console_series", {}, "metric"),
        ("search_console_series", {"metric": "sessions"}, "metric"),
        ("search_console_series", {"metric": "clicks", "granularity": "year"}, "granularity"),
        ("search_console_series", {"metric": "clicks", "start_date": "2026/11/01"}, "RRRR-MM-DD"),
        ("search_console_series", {"metric": "clicks", "start_date": "2026-11-20", "end_date": "2026-11-10"}, "późniejsza"),
        ("search_console_series", {"metric": "clicks", "end_date": "2024-01-31"}, "16 miesięcy"),
        ("search_console_series", {"metric": "clicks", "site_url": "sc-domain:evil.pl"}, "Nieznane pole: site_url"),
        ("search_console_series", {"metric": "clicks", "granularity": "day", "start_date": "2025-09-01", "end_date": "2026-11-30"}, "maks. 400 dni"),
        ("search_console_series", {"metric": "clicks", "query_contains": "x" * 201}, "maks. 200"),
        ("search_console_series", {"metric": "clicks", "query_contains": 5}, "query_contains"),
        ("search_console_series", {"metric": "clicks", "page_contains": "a\x00b"}, "sterujące"),
        ("search_console_series", {"metric": "clicks", "include_fresh": "tak"}, "include_fresh"),
        ("search_console_series", {"metric": "clicks", "search_type": "shopping"}, "search_type"),
        ("search_console_series", {"metric": "position", "search_type": "discover"}, "średniej pozycji"),
        ("search_console_series", {"metric": "clicks", "search_type": "googleNews", "query_contains": "buty"}, "zapytań"),
        ("search_console_top", {}, "dimension"),
        ("search_console_top", {"dimension": "keyword"}, "dimension"),
        ("search_console_top", {"dimension": "query", "limit": 0}, "limit"),
        ("search_console_top", {"dimension": "query", "limit": 51}, "limit"),
        ("search_console_top", {"dimension": "query", "limit": True}, "limit"),
        ("search_console_top", {"dimension": "query", "compare": "last_year"}, "compare"),
        ("search_console_top", {"dimension": "query", "search_type": "discover"}, "zapytań"),
        ("search_console_top", {"dimension": "query", "start_date": "2026-13-01"}, "RRRR-MM-DD"),
    ],
)
def test_bad_input_is_refused_before_any_request(name, payload, fragment):
    fake = FakeSearchConsole(TOP_DATA)
    assert fragment in failure(fake, name, payload)
    assert fake.requests == []


def test_lenient_spellings_are_accepted():
    fake = FakeSearchConsole(WEEKS)
    result = series(
        fake, metric="Clicks", granularity="weekly", search_type="WEB", start_date="2026-11-02", end_date="2026-11-22"
    )
    assert result["data"]["granularity"] == "week" and fake.bodies[0]["type"] == "web"
    result = top(FakeSearchConsole(TOP_DATA), dimension="query", limit="3", compare="none")
    assert len(result["data"]["rows"]) == 3


# ---------------------------------------------------------------------------
# The property (site_url) and credentials
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("sc-domain:example.pl", "sc-domain:example.pl"),
        ("  SC-Domain:Example.PL ", "sc-domain:example.pl"),
        ("sc-domain:łódź.pl", "sc-domain:xn--d-uga0v4h.pl"),
        ("https://www.example.pl/", "https://www.example.pl/"),
        ("https://www.Example.pl", "https://www.example.pl/"),
        ("HTTP://example.pl/blog", "http://example.pl/blog/"),
        ("https://example.pl/sklep/buty/", "https://example.pl/sklep/buty/"),
        ("https://example.pl:8443/", "https://example.pl:8443/"),
        ("https://example.pl/%C5%82/", "https://example.pl/%C5%82/"),
    ],
)
def test_site_url_is_normalized_to_the_api_name(raw, expected):
    assert normalize_site_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "example.pl",
        "www.example.pl/",
        "sc-domain:",
        "sc-domain:example",
        "sc-domain:exa mple.pl",
        "sc-domain:example.pl/../../x",
        "sc-domain:https://example.pl/",
        "ftp://example.pl/",
        "javascript:alert(1)",
        "https://user:pass@example.pl/",
        "https://example.pl/?q=1",
        "https://example.pl/#x",
        "https://example.pl/../admin/",
        "https://example.pl/a//b/",
        "https://example.pl/a b/",
        "https://example.pl:99999/",
        "https://example.pl:80x/",
        "https://localhost/",
        "https://[::1]/",
        "https://example.pl\\@evil.pl/",
        "https://" + "a" * 64 + ".pl/",
    ],
)
def test_bad_site_url_is_refused_before_any_request(raw):
    fake = FakeSearchConsole(WEEKS)
    message = failure(fake, "search_console_series", {"metric": "clicks"}, make_store(raw))
    assert "nieprawidłowa usługa" in message and "sc-domain:" in message and "zakładce Źródła" in message
    assert fake.requests == []


def test_url_prefix_property_is_one_encoded_path_segment():
    fake = FakeSearchConsole(WEEKS)
    result = call(fake, "search_console_series", {"metric": "clicks", **THREE_WEEKS}, make_store("https://www.example.pl"))
    assert fake.requests[0].url.raw_path == (
        b"/webmasters/v3/sites/https%3A%2F%2Fwww.example.pl%2F/searchAnalytics/query"
    )
    assert result["data"]["property"] == "https://www.example.pl/"
    assert result["source"]["url"].endswith("?resource_id=https%3A%2F%2Fwww.example.pl%2F")


def test_missing_credentials_or_connection_stop_before_any_request():
    fake = FakeSearchConsole(WEEKS)
    empty = InMemoryCredentialStore()
    assert "brakuje danych dostępowych" in failure(fake, "search_console_series", {"metric": "clicks"}, empty)
    no_token = make_store(token=None)
    assert "Połącz konto" in failure(fake, "search_console_top", {"dimension": "query"}, no_token)
    assert fake.requests == []


# ---------------------------------------------------------------------------
# Provider errors, redirects and secrets
# ---------------------------------------------------------------------------

FORBIDDEN = (
    "User does not have sufficient permission for site 'sc-domain:example.pl'. "
    "See also: https://support.google.com/webmasters/answer/2451999."
)


@pytest.mark.parametrize(
    "answers, fragments, attempts",
    [
        ([google_error(401, "Request had invalid authentication credentials.")], ["HTTP 401", "ponowne połączenie"], 1),
        ([google_error(403, FORBIDDEN, reason="forbidden")], ["nie ma dostępu do usługi sc-domain:example.pl", "https://www.domena.pl/"], 1),
        ([google_error(403, "Request had insufficient authentication scopes.", detail="ACCESS_TOKEN_SCOPE_INSUFFICIENT")], ["webmasters.readonly", "ponowne połączenie"], 1),
        ([google_error(403, "Google Search Console API has not been used in project 123 before or it is disabled.", detail="SERVICE_DISABLED")], ["administrator platformy"], 1),
        ([google_error(403, "Quota exceeded for quota group.", reason="rateLimitExceeded")], ["limit zapytań", "15 minut"], 1),
        ([google_error(429, "Quota exceeded.")] * 2, ["HTTP 429", "15 minut"], 2),
        ([google_error(400, "Request contains an invalid argument.")], ["HTTP 400", "sc-domain:example.pl", "Komunikat Google: Request contains an invalid argument."], 1),
        ([google_error(500, "Internal error.")] * 2, ["HTTP 500", "chwilowo niedostępny"], 2),
        ([httpx.Response(302, headers={"Location": "https://evil.example/steal"})], ["przekierowanie"], 1),
    ],
)  # fmt: skip
def test_provider_errors_become_clear_polish_tool_errors(answers, fragments, attempts):
    fake = FakeSearchConsole(WEEKS, answers=answers)
    message = failure(fake, "search_console_series", {"metric": "clicks", **THREE_WEEKS})
    for fragment in fragments:
        assert fragment in message
    assert len(fake.requests) == attempts  # one retry on 429/5xx only; a redirect is never followed
    assert all(r.url.host == HOST for r in fake.requests)


def test_one_retry_recovers_from_a_temporary_error():
    fake = FakeSearchConsole(WEEKS, answers=[google_error(503, "Backend unavailable.")])
    result = series(fake, metric="clicks", **THREE_WEEKS)
    assert len(fake.requests) == 2 and points(result)[0] == ("2026-11-02", 84)


def test_a_token_echoed_by_the_provider_is_hidden():
    answer = google_error(400, f"Invalid Credentials for Bearer {TOKEN} (token {TOKEN})")
    message = failure(FakeSearchConsole(answers=[answer]), "search_console_top", {"dimension": "query"})
    assert "[ukryte]" in message


def test_a_long_provider_message_never_leaves_part_of_the_token():
    # No "Bearer" before it, and it straddles the point where clipping Google's text first would cut it
    answer = google_error(400, f"{'x' * 100} {TOKEN} {'y' * 300}")
    message = failure(FakeSearchConsole(answers=[answer]), "search_console_series", {"metric": "clicks", **THREE_WEEKS})
    assert "ya29." not in message and "[ukryte]" in message
    assert "Sprawdź nazwę usługi sc-domain:example.pl i zakres dat." in message  # the hint survives the clip


def test_a_property_named_like_a_quota_error_still_gets_the_access_message():
    forbidden = "User does not have sufficient permission for site 'sc-domain:quotapolska.pl'."
    fake = FakeSearchConsole(answers=[google_error(403, forbidden, reason="forbidden")])
    store = make_store("sc-domain:quotapolska.pl")
    message = failure(fake, "search_console_series", {"metric": "clicks", **THREE_WEEKS}, store)
    assert "nie ma dostępu do usługi sc-domain:quotapolska.pl" in message and "limit zapytań" not in message


def test_secrets_never_leave_the_authorization_header():
    fake = FakeSearchConsole(TOP_DATA)
    outputs = [
        call(fake, "search_console_series", {"metric": "clicks", "include_fresh": True}),
        call(fake, "search_console_top", {"dimension": "page"}),
    ]
    assert len(fake.requests) == 4
    for request in fake.requests:
        assert TOKEN not in str(request.url) and REFRESH not in str(request.url)
        assert TOKEN not in request.content.decode() and REFRESH not in request.content.decode()
        assert REFRESH not in str(request.headers)
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
    for output in outputs:
        dumped = json.dumps(output, ensure_ascii=False)
        assert TOKEN not in dumped and REFRESH not in dumped
        assert output["source"]["url"] == REPORT
