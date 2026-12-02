from __future__ import annotations

import httpx
import pytest

from agentcore.sources import (
    DataSource,
    HttpJson,
    InMemoryCredentialStore,
    SourceKind,
    SourceStatus,
    source_result,
)
from agentcore.tools import ToolError


def make_http(handler, **kw) -> HttpJson:
    return HttpJson(transport=httpx.MockTransport(handler), retry_delay=0, **kw)


def test_get_caches_identical_requests():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    http = make_http(handler)
    assert http.get("https://example.test/a", {"x": 1, "y": None}) == {"ok": True}
    assert http.get("https://example.test/a", {"x": 1}) == {"ok": True}
    assert len(calls) == 1
    assert "y=" not in calls[0]


def test_retries_once_on_503_then_succeeds():
    responses = iter([httpx.Response(503), httpx.Response(200, json=[1])])
    http = make_http(lambda request: next(responses))
    assert http.get("https://example.test/b") == [1]


@pytest.mark.parametrize(
    "response, fragment",
    [
        (httpx.Response(404), "404"),
        (httpx.Response(429), "limit"),
        (httpx.Response(400), "HTTP 400"),
        (httpx.Response(200, content=b"<html>"), "JSON"),
    ],
)
def test_failures_become_tool_errors(response, fragment):
    http = make_http(lambda request: response)
    with pytest.raises(ToolError, match=fragment):
        http.get("https://example.test/c", label="Test")


def test_timeout_becomes_tool_error_after_retry():
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ToolError, match="czas"):
        make_http(handler).get("https://example.test/d")
    assert len(calls) == 2


def test_user_agent_is_generic_and_overridable(monkeypatch):
    seen = []
    handler = lambda request: (seen.append(request.headers["user-agent"]), httpx.Response(200, json={}))[1]
    make_http(handler).get("https://example.test/e")
    monkeypatch.setenv("SOURCES_USER_AGENT", "custom/1.0")
    make_http(handler).get("https://example.test/e")
    assert seen[0].startswith("agent-platform/")
    assert seen[1] == "custom/1.0"


class _Dummy(DataSource):
    id = "dummy"
    name = "Dummy"
    kind = SourceKind.statistics
    description = "d"


def test_source_result_envelope_and_info():
    out = source_result(_Dummy(), url="https://x.test/data", data=[1, 2], notes=["n"])
    assert out["source"]["id"] == "dummy"
    assert out["source"]["kind"] == "statistics"
    assert out["data"] == [1, 2]
    info = _Dummy().info(None, None)
    assert info.status == SourceStatus.ready
    assert info.requires_credentials is False


def test_credential_store_scopes_by_user():
    store = InMemoryCredentialStore()
    store.set("u1", "ga4", {"token": "t"})
    assert store.get("u1", "ga4") == {"token": "t"}
    assert store.get("u2", "ga4") is None
    assert store.get(None, "ga4") is None
    store.delete("u1", "ga4")
    assert store.get("u1", "ga4") is None
