"""Shared helpers of account connectors: ApiClient (authorized JSON calls) and periods. Offline."""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from agentcore.sources import api as api_module
from agentcore.sources.api import ApiClient, clip, provider_message, scrub
from agentcore.sources.credentials import AccessToken
from agentcore.sources.periods import (
    DateRange,
    all_periods,
    check_granularity,
    date_range,
    group_by_period,
    is_partial,
    parse_date,
    period_label,
)
from agentcore.tools import ToolError

TOKEN = AccessToken("ya29.SECRET-TOKEN-123", params={"appsecret_proof": "PROOF-456"}, provider="meta")
URL = "https://api.example.test/v1/report"


def client(handler, sleeps: list[float] | None = None) -> ApiClient:
    return ApiClient(
        transport=httpx.MockTransport(handler),
        retry_delay=0.25,
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
    )


# ---------------------------------------------------------------------------
# ApiClient
# ---------------------------------------------------------------------------


def test_token_travels_only_in_the_authorization_header():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"rows": [1]})

    data = client(handler).request("POST", URL, label="Test", token=TOKEN, params={"a": "1", "b": None}, json={"q": 1})
    assert data == {"rows": [1]}
    (request,) = seen
    assert request.headers["authorization"] == "Bearer ya29.SECRET-TOKEN-123"
    assert "SECRET-TOKEN" not in str(request.url)
    assert dict(request.url.params) == {"a": "1", "appsecret_proof": "PROOF-456"}  # None values dropped
    assert request.content == b'{"q":1}' and request.headers["accept"] == "application/json"


def test_redirects_are_never_followed():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    with pytest.raises(ToolError, match="przekierowanie"):
        client(handler).request("GET", URL, label="Test", token=TOKEN)
    assert len(seen) == 1 and seen[0].startswith(URL)  # the redirect target was never asked


def test_one_retry_on_rate_limit_honours_a_short_retry_after():
    replies = iter([httpx.Response(429, headers={"retry-after": "2"}), httpx.Response(200, json={"ok": True})])
    sleeps: list[float] = []
    assert client(lambda r: next(replies), sleeps).request("GET", URL, label="Test") == {"ok": True}
    assert sleeps == [2.0]

    calls: list[int] = []

    def long_wait(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "120"})

    sleeps = []
    with pytest.raises(ToolError, match="limit zapytań"):
        client(long_wait, sleeps).request("GET", URL, label="Test")
    assert calls == [1] and sleeps == []  # a long pause asked for: fail fast, no futile retry

    replies = iter([httpx.Response(503), httpx.Response(503)])
    sleeps = []
    with pytest.raises(ToolError, match="chwilowo niedostępny"):
        client(lambda r: next(replies), sleeps).request("GET", URL, label="Test")
    assert sleeps == [0.25]


def test_timeouts_are_retried_once():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ToolError, match="przekroczony czas"):
        client(handler).request("GET", URL, label="Test")
    assert len(calls) == 2


@pytest.mark.parametrize(
    "status, fragment",
    [
        (400, "odrzucił zapytanie"),
        (401, "połączenie konta"),
        (403, "brak uprawnień"),
        (404, "nie znaleziono"),
        (429, "limit zapytań"),
        (500, "chwilowo niedostępny"),
    ],
)
def test_errors_become_polish_tool_errors_without_secrets(status, fragment):
    body = {"error": {"code": status, "message": "Bad field ya29.SECRET-TOKEN-123 (access_token=abcdef12345)"}}
    with pytest.raises(ToolError) as e:
        client(lambda r: httpx.Response(status, json=body)).request("GET", URL, label="Test", token=TOKEN)
    message = str(e.value)
    assert message.startswith("Test: ") and fragment in message
    assert "SECRET-TOKEN" not in message and "abcdef12345" not in message
    if status in (400, 403, 404):
        assert "Bad field [ukryte]" in message  # the provider's own words, scrubbed


def test_the_connector_sees_a_scrubbed_body_so_clipping_cannot_leak_a_secret_half():
    seen: list[object] = []

    def explain(status: int, body: object) -> str:
        seen.append(body)
        return f"Błąd: {str(provider_message(body))[:20]}"  # a cut that would fall inside the token

    body = {"error": {"message": "Echo ya29.SECRET-TOKEN-123 here", "details": [{"t": "ya29.SECRET-TOKEN-123"}]}}
    with pytest.raises(ToolError) as e:
        client(lambda r: httpx.Response(400, json=body)).request("GET", URL, label="T", token=TOKEN, explain=explain)
    assert "SECRET" not in str(e.value) and "ya29" not in str(e.value)
    assert "SECRET" not in repr(seen)


def test_the_connector_can_explain_errors_itself():
    def explain(status: int, body: object) -> str | None:
        return f"Konto bez dostępu ({provider_message(body)})" if status == 403 else None

    body = {"error": {"message": "denied for ya29.SECRET-TOKEN-123"}}
    with pytest.raises(ToolError) as e:
        client(lambda r: httpx.Response(403, json=body)).request("GET", URL, label="T", token=TOKEN, explain=explain)
    assert str(e.value) == "Konto bez dostępu (denied for [ukryte])"
    with pytest.raises(ToolError, match="odrzucił"):  # None from explain: the generic message
        client(lambda r: httpx.Response(400, json=body)).request("GET", URL, label="T", explain=explain)


def test_bad_bodies_and_oversized_responses_are_tool_errors(monkeypatch):
    with pytest.raises(ToolError, match="JSON"):
        client(lambda r: httpx.Response(200, content=b"<html>")).request("GET", URL, label="T")
    monkeypatch.setattr(api_module, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(ToolError, match="za duża"):
        client(lambda r: httpx.Response(200, json={"rows": list(range(100))})).request("GET", URL, label="T")


def test_provider_message_scrub_and_clip():
    assert provider_message({"error": {"message": "x"}}) == "x"
    assert provider_message([{"error": {"message": "streamed"}}]) == "streamed"
    assert provider_message({"error": "invalid_grant", "error_description": "Token expired"}) == "Token expired"
    assert provider_message({"error": "invalid_grant"}) == "invalid_grant"
    assert provider_message("text") is None and provider_message({"ok": 1}) is None
    assert scrub("Bearer abcdef.123456 access_token=XYZ123&x=1") == "Bearer [ukryte] access_token=[ukryte]&x=1"
    assert scrub("client_secret: s3cr3t-value, next") == "client_secret: [ukryte], next"
    assert scrub("short ab", ["ab"]) == "short ab"  # too short to be a secret
    # Explanations that merely name a parameter keep their words
    assert scrub("Meta wymaga appsecret_proof dla tego tokenu") == "Meta wymaga appsecret_proof dla tego tokenu"
    assert clip("a  b\n c") == "a b c" and len(clip("x" * 500)) == api_module.MAX_PROVIDER_MESSAGE


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------


def test_date_range_defaults_and_clipping():
    latest = date(2026, 12, 2)
    r = date_range({}, latest=latest, default_days=30)
    assert (r.start, r.end, r.notes, r.days) == (date(2026, 11, 3), latest, [], 30)

    r = date_range({"start_date": "2020-01-01", "end_date": "2027-01-01"}, latest=latest, default_days=30,
                   earliest=date(2025, 8, 1))
    assert (r.start, r.end) == (date(2025, 8, 1), latest)
    assert len(r.notes) == 2 and "2026-12-02" in r.notes[0] and "2025-08-01" in r.notes[1]

    with pytest.raises(ToolError, match="późniejsza"):
        date_range({"start_date": "2026-12-01", "end_date": "2026-11-01"}, latest=latest, default_days=30)
    with pytest.raises(ToolError, match="maks. 90 dni"):
        date_range({"start_date": "2026-01-01"}, latest=latest, default_days=30, max_days=90)
    for bad in ("2026-13-01", "01.12.2026", "2026-12-1", 20261201):
        with pytest.raises(ToolError, match="RRRR-MM-DD"):
            parse_date(bad, "start_date")


def test_period_labels_match_calculate_trend():
    d = date(2026, 12, 3)  # a Thursday
    assert period_label(d, "day") == "2026-12-03"
    assert period_label(d, "week") == "2026-11-30"  # the Monday that starts the week
    assert period_label(d, "month") == "2026-12"
    with pytest.raises(ToolError):
        check_granularity("quarter")


def test_partial_periods_and_all_periods():
    within = DateRange(date(2026, 10, 15), date(2026, 12, 2))
    months = all_periods(within, "month")
    assert months == [date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)]
    assert [is_partial(m, "month", within) for m in months] == [True, False, True]
    weeks = all_periods(DateRange(date(2026, 11, 30), date(2026, 12, 13)), "week")
    assert weeks == [date(2026, 11, 30), date(2026, 12, 7)]
    assert not is_partial(weeks[1], "week", DateRange(date(2026, 11, 30), date(2026, 12, 13)))


def test_grouping_and_comparison_ranges():
    days = [(date(2026, 1, 30), 1), (date(2026, 2, 1), 2), (date(2026, 1, 2), 3)]
    assert group_by_period(days, "month") == {date(2026, 1, 1): [1, 3], date(2026, 2, 1): [2]}
    r = DateRange(date(2026, 3, 1), date(2026, 3, 31))
    assert (r.previous().start, r.previous().end) == (date(2026, 1, 29), date(2026, 2, 28))
    leap = DateRange(date(2028, 2, 29), date(2028, 3, 1)).year_before()
    assert (leap.start, leap.end) == (date(2027, 2, 28), date(2027, 3, 1))
