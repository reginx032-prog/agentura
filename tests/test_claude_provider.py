"""ClaudeProvider over a mocked, streamed HTTP transport: no network, no API key."""

from __future__ import annotations

import json

import anthropic
import httpx2
from anthropic import DefaultHttpxClient

from agentcore import AgentTask
from agentcore.base_agent import SEARCH_CAP_NOTICE
from agentcore.llm.claude import FALLBACK_BETA, UPDATES_BETA, ClaudeProvider, echo_content
from agentcore.models import EventType, RunStatus
from industry_agents.ecommerce_fashion import FashionEcommerceAgent
from tests.helpers import message, report, sse


def _client(responses: list[dict], captured: list):
    def handler(request):
        captured.append((dict(request.headers), json.loads(request.content)))
        body = sse(responses[len(captured) - 1])
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    transport = httpx2.MockTransport(handler)
    return anthropic.Anthropic(api_key="test", http_client=DefaultHttpxClient(transport=transport))


SOURCE_URL = "https://gus.example.pl/raport-2026"


def test_full_loop_request_shape_usage_and_events():
    captured: list = []
    responses = [
        message(
            1,
            [
                {"type": "thinking", "thinking": "Sprawdzam dane rynkowe.", "signature": "s1"},
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "trendy len"}},
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_1",
                    "content": [{"type": "web_search_result", "url": SOURCE_URL, "title": "Raport", "page_age": "2026-11-01", "encrypted_content": "x"}],
                },
                {"type": "server_tool_use", "id": "srvtoolu_2", "name": "code_execution", "input": {"code": "print(1)"}},
                {
                    "type": "code_execution_tool_result",
                    "tool_use_id": "srvtoolu_2",
                    "content": {"type": "code_execution_result", "stdout": "1", "stderr": "", "return_code": 0, "content": []},
                },
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "calculate_trend",
                    "input": {"label": "x", "series": [{"period": "2026-01", "value": 1}, {"period": "2026-02", "value": 2}]},
                },
            ],
        ),
        message(2, [{"type": "tool_use", "id": "toolu_2", "name": "submit_report",
                     "input": report(sources=[{"title": "Raport", "url": SOURCE_URL, "kind": "web"}])}]),
    ]
    run = FashionEcommerceAgent(ClaudeProvider(_client(responses, captured))).run(AgentTask(query="Skan trendów"))

    assert run.status == RunStatus.succeeded, run.error
    assert run.usage.model_turns == 2
    assert run.usage.cache_creation_input_tokens == 14
    assert run.usage.web_search_requests == 2
    assert run.served_models == ["claude-opus-5-5"]
    assert [e.message for e in run.events if e.type == EventType.progress] == ["Sprawdzam dane rynkowe."]
    server = [e for e in run.events if e.type == EventType.server_tool]
    assert server[0].message == "Wyszukiwanie: trendy len" and server[0].data["results"] == 1
    assert server[1].data["code"] == "print(1)" and server[1].data["stdout"] == "1"
    source = run.report.sources[0]
    assert source.verified is True and source.page_age == "2026-11-01"

    headers, body = captured[0]
    betas = headers.get("anthropic-beta", "")
    assert FALLBACK_BETA in betas and UPDATES_BETA in betas
    assert body["stream"] is True
    assert body["max_tokens"] == 64000
    assert body["fallbacks"] == "default"
    assert body["thinking"] == {"type": "adaptive", "display": "updates"}
    assert body["output_config"] == {"effort": "high"}
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    tools = {t["name"]: t for t in body["tools"]}
    assert tools["submit_report"]["strict"] is True
    assert tools["web_search"]["type"] == "web_search_20260209"
    assert tools["web_fetch"]["type"] == "web_fetch_20260209"
    assert "eurostat_indicator" in tools and "estimate_campaign" in tools

    # Second request replays the assistant turn unchanged, then the tool result
    second = captured[1][1]["messages"]
    assert [b["type"] for b in second[1]["content"]] == [
        "thinking", "server_tool_use", "web_search_tool_result", "server_tool_use", "code_execution_tool_result", "tool_use",
    ]
    assert [b["type"] for b in second[2]["content"]] == ["tool_result"]


def test_search_cap_from_result_error_reaches_the_model():
    captured: list = []
    responses = [
        message(
            1,
            [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "q"}},
                {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
                 "content": {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}},
                {"type": "tool_use", "id": "toolu_1", "name": "save_insight",
                 "input": {"topic": "t", "content": "c", "kind": "fact", "source_urls": [], "tags": []}},
            ],
        ),
        message(2, [{"type": "tool_use", "id": "toolu_2", "name": "submit_report", "input": report()}]),
    ]
    FashionEcommerceAgent(ClaudeProvider(_client(responses, captured))).run(AgentTask(query="abc def"))
    last_user = captured[1][1]["messages"][-1]["content"]
    assert last_user[-1] == {"type": "text", "text": SEARCH_CAP_NOTICE}


def test_refusal_fails_the_run_cleanly():
    captured: list = []
    refusal = message(1, [], stop="refusal", stop_details={"type": "refusal", "category": None, "explanation": "nie"})
    run = FashionEcommerceAgent(ClaudeProvider(_client([refusal], captured))).run(AgentTask(query="abc def"))
    assert run.status == RunStatus.failed
    assert "odmówił" in run.error


def test_betas_can_be_disabled():
    captured: list = []
    responses = [message(1, [{"type": "tool_use", "id": "t", "name": "submit_report", "input": report()}])]
    provider = ClaudeProvider(_client(responses, captured), refusal_fallbacks=False, progress_updates=False)
    FashionEcommerceAgent(provider).run(AgentTask(query="abc def"))
    headers, body = captured[0]
    assert "fallbacks" not in body and "thinking" not in body
    assert "anthropic-beta" not in headers


def test_fallback_echo_rule_and_tool_calls_after_boundary():
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "a"},
        {"type": "text", "text": "Zaczynam."},
        {"type": "tool_use", "id": "old", "name": "calculate_trend", "input": {}},
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}},
        {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []},
        {"type": "server_tool_use", "id": "s2", "name": "web_search", "input": {"query": "unpaired"}},
        {"type": "fallback", "from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-4-8"}},
        {"type": "thinking", "thinking": "", "signature": "b"},
        {"type": "tool_use", "id": "new", "name": "calculate_trend", "input": {}},
    ]
    echo, final = echo_content(blocks)
    assert [b.get("id") or b["type"] for b in echo] == ["text", "s1", "web_search_tool_result", "fallback", "thinking", "new"]
    assert [b.get("id") for b in final if b["type"] == "tool_use"] == ["new"]
    assert echo_content(blocks[:3]) == (blocks[:3], blocks[:3])  # no fallback: unchanged
