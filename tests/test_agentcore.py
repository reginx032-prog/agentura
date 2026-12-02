from __future__ import annotations

from typing import Any

import pytest

from agentcore import AgentProfile, AgentReport, AgentTask, BaseAgent, TaskContext
from agentcore.builtin_tools import calculate_trend
from agentcore.llm import FakeProvider, LLMProvider, LLMTurn, ToolCall
from agentcore.memory import InMemoryStore
from agentcore.models import RunStatus
from agentcore.report_schema import REPORT_SCHEMA
from agentcore.tools import ToolContext
from industry_agents.ecommerce_fashion import FashionEcommerceAgent


def ctx() -> ToolContext:
    return ToolContext(agent_id="t", run_id="r", user_id=None, memory=InMemoryStore())


def test_report_schema_matches_model():
    assert set(REPORT_SCHEMA["properties"]) == set(AgentReport.model_fields)


def test_calculate_trend_rising():
    out = calculate_trend.handler(
        {"label": "x", "series": [{"period": str(i), "value": v} for i, v in enumerate([100, 110, 121])]},
        ctx(),
    )
    assert out["pct_change_total"] == 21.0
    assert out["avg_growth_per_period_pct"] == 10.0
    assert out["direction"] == "rising"


def test_agent_without_profile_is_rejected():
    class Broken(BaseAgent):
        pass

    with pytest.raises(TypeError):
        Broken(FakeProvider())


def test_system_prompt_is_deterministic_and_layers_industry():
    agent = FashionEcommerceAgent(FakeProvider())
    a, b = agent.build_system_prompt(), agent.build_system_prompt()
    assert a == b
    assert "Strateg e-commerce: moda" in a
    assert "estimate_campaign" in a  # industry instructions
    assert "submit_report" in a  # mother contract


def test_fashion_agent_runs_end_to_end_in_demo():
    agent = FashionEcommerceAgent(FakeProvider())
    events = []
    series = [{"period": "a", "value": 50}, {"period": "b", "value": 40}, {"period": "c", "value": 30}]
    run = agent.run(
        AgentTask(query="Co się dzieje ze sprzedażą?", context=TaskContext(data={"series": series})),
        on_event=events.append,
    )
    assert run.status == RunStatus.succeeded, run.error
    assert run.report.trends[0].direction == "declining"
    assert {"recall_insights", "calculate_trend"} <= {e.message for e in run.events if e.type == "tool_call"}
    assert events == run.events
    assert "estimate_campaign" in agent.tools.names()


class ScriptedProvider(LLMProvider):
    """Plays back a fixed list of turns."""

    name = "scripted"

    def __init__(self, turns: list[list[ToolCall]]):
        self.turns = turns
        self.seen: list[list[dict[str, Any]]] = []

    def complete(self, *, system, messages, tools, server_tools, profile) -> LLMTurn:
        self.seen.append(list(messages))
        calls = self.turns.pop(0)
        content = [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
        return LLMTurn(
            stop_reason="tool_use" if calls else "end_turn",
            assistant_message={"role": "assistant", "content": content or [{"type": "text", "text": "hm"}]},
            tool_calls=calls,
        )


def _report(**over) -> dict[str, Any]:
    base = {
        "summary": "s",
        "trends": [],
        "insights": [],
        "recommendations": [
            {
                "title": "R",
                "rationale": "why",
                "actions": ["a"],
                "priority": "high",
                "confidence": "medium",
                "kpis": ["ROAS"],
                "timeframe": "1m",
            }
        ],
        "risks": [],
        "sources": [],
        "assumptions": [],
    }
    base.update(over)
    return base


def test_invalid_report_is_sent_back_for_correction():
    bad = _report(recommendations=[])
    provider = ScriptedProvider(
        [[ToolCall("1", "submit_report", bad)], [ToolCall("2", "submit_report", _report())]]
    )
    run = FashionEcommerceAgent(provider).run(AgentTask(query="test zadania"))
    assert run.status == RunStatus.succeeded
    feedback = provider.seen[1][-1]["content"][0]
    assert feedback["is_error"] is True
    assert "rekomendacj" in feedback["content"]


def test_agent_nudges_then_fails_without_report():
    provider = ScriptedProvider([[], [], []])
    run = FashionEcommerceAgent(provider).run(AgentTask(query="test zadania"))
    assert run.status == RunStatus.failed
    assert "submit_report" in run.error


def test_tool_errors_do_not_kill_the_run():
    provider = ScriptedProvider(
        [
            [ToolCall("1", "estimate_campaign", {"budget": 0, "cpc": 1, "conversion_rate_pct": 1,
                                                 "avg_order_value": 1, "gross_margin_pct": 1}),
             ToolCall("2", "no_such_tool", {})],
            [ToolCall("3", "submit_report", _report())],
        ]
    )
    run = FashionEcommerceAgent(provider).run(AgentTask(query="test zadania"))
    assert run.status == RunStatus.succeeded
    results = provider.seen[1][-1]["content"]
    assert all(r["is_error"] for r in results)


def test_memory_persists_between_runs_of_same_user():
    memory = InMemoryStore()
    save = ToolCall("1", "save_insight", {"topic": "marka", "content": "klienci kochają len", "tags": []})
    p1 = ScriptedProvider([[save], [ToolCall("2", "submit_report", _report())]])
    FashionEcommerceAgent(p1, memory=memory).run(AgentTask(query="pierwsza analiza", user_id="u1"))

    p2 = ScriptedProvider([[ToolCall("3", "recall_insights", {"query": "len"})],
                           [ToolCall("4", "submit_report", _report())]])
    FashionEcommerceAgent(p2, memory=memory).run(AgentTask(query="druga analiza", user_id="u1"))
    assert "klienci kochają len" in p2.seen[1][-1]["content"][0]["content"]


def test_new_industry_agent_needs_only_a_profile():
    class Bakery(BaseAgent):
        profile = AgentProfile(id="bakery", name="Piekarnia", industry="Gastronomia", description="d",
                               web_search=False)

    run = Bakery(FakeProvider()).run(AgentTask(query="Jak zwiększyć sprzedaż?"))
    assert run.status == RunStatus.succeeded
    assert Bakery(FakeProvider()).server_tools() == []
