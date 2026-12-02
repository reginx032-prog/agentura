"""ClaudeProvider against a mocked HTTP transport: no network, no API key."""

from __future__ import annotations

import json

import anthropic
import httpx2
from anthropic import DefaultHttpxClient

from agentcore import AgentTask
from agentcore.llm.claude import FALLBACK_BETA, ClaudeProvider
from agentcore.models import RunStatus
from industry_agents.ecommerce_fashion import FashionEcommerceAgent

REPORT = {
    "summary": "s",
    "trends": [],
    "insights": [],
    "risks": [],
    "sources": [],
    "assumptions": [],
    "recommendations": [
        {
            "title": "t",
            "rationale": "r",
            "actions": ["a"],
            "priority": "high",
            "confidence": "low",
            "kpis": ["ROAS"],
            "timeframe": "1m",
        }
    ],
}


def _message(n: int, content: list, stop: str = "tool_use") -> dict:
    return {
        "id": f"msg_{n}",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_creation_input_tokens": 7,
            "cache_read_input_tokens": 50,
            "server_tool_use": {"web_search_requests": 1},
        },
    }


def _client(responses: list[dict], captured: list):
    def handler(request):
        captured.append((dict(request.headers), json.loads(request.content)))
        return httpx2.Response(200, json=responses[len(captured) - 1])

    transport = httpx2.MockTransport(handler)
    return anthropic.Anthropic(api_key="test", http_client=DefaultHttpxClient(transport=transport))


def test_full_loop_request_shape_and_usage():
    captured: list = []
    responses = [
        _message(
            1,
            [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "trendy"}},
                {"type": "text", "text": "Liczę."},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "calculate_trend",
                    "input": {"label": "x", "series": [{"period": "a", "value": 1}, {"period": "b", "value": 2}]},
                },
            ],
        ),
        _message(2, [{"type": "tool_use", "id": "toolu_2", "name": "submit_report", "input": REPORT}]),
    ]
    provider = ClaudeProvider(_client(responses, captured))
    run = FashionEcommerceAgent(provider).run(AgentTask(query="Skan trendów"))

    assert run.status == RunStatus.succeeded, run.error
    assert run.usage.model_turns == 2
    assert run.usage.cache_creation_input_tokens == 14
    assert run.usage.web_search_requests == 2
    assert any(e.type.value == "server_tool" for e in run.events)

    headers, body = captured[0]
    assert FALLBACK_BETA in headers.get("anthropic-beta", "")
    assert body["fallbacks"] == "default"
    assert body["output_config"] == {"effort": "high"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    tools = {t["name"]: t for t in body["tools"]}
    assert tools["submit_report"]["strict"] is True
    assert tools["web_search"]["type"] == "web_search_20260209"

    # Second request replays the assistant turn unchanged, then the tool results
    second = captured[1][1]["messages"]
    assert [b["type"] for b in second[1]["content"]] == ["server_tool_use", "text", "tool_use"]
    assert [b["type"] for b in second[2]["content"]] == ["tool_result"]


def test_refusal_fails_the_run_cleanly():
    captured: list = []
    refusal = _message(1, [], stop="refusal")
    refusal["stop_details"] = {"type": "refusal", "category": None, "explanation": "nie"}
    run = FashionEcommerceAgent(ClaudeProvider(_client([refusal], captured))).run(AgentTask(query="abc def"))
    assert run.status == RunStatus.failed
    assert "odmówił" in run.error


def test_fallbacks_can_be_disabled():
    captured: list = []
    responses = [_message(1, [{"type": "tool_use", "id": "t", "name": "submit_report", "input": REPORT}])]
    provider = ClaudeProvider(_client(responses, captured), refusal_fallbacks=False)
    FashionEcommerceAgent(provider).run(AgentTask(query="abc def"))
    headers, body = captured[0]
    assert "fallbacks" not in body
    assert FALLBACK_BETA not in headers.get("anthropic-beta", "")
