"""Deterministic offline provider.

Used by tests and by the GUI "demo mode" when no API credentials are set.
It walks the real agent loop: calls tools, reads their results, then
submits a report, so everything except the model itself is exercised.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..models import AgentProfile, Usage
from ..tools import ServerTool, Tool
from .base import LLMProvider, LLMTurn, ToolCall

SAMPLE_SERIES = [
    {"period": "2026-06", "value": 120},
    {"period": "2026-07", "value": 135},
    {"period": "2026-08", "value": 150},
    {"period": "2026-09", "value": 149},
    {"period": "2026-10", "value": 172},
    {"period": "2026-11", "value": 190},
]


def _user_text(messages: list[dict[str, Any]]) -> str:
    content = messages[0]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))


def _series_from(text: str) -> list[dict[str, Any]]:
    m = re.search(r"<data>\s*(\{.*?\})\s*</data>", text, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            series = data.get("series")
            if isinstance(series, list) and len(series) >= 2:
                return series
        except json.JSONDecodeError:
            pass
    return SAMPLE_SERIES


def _last_tool_results(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Map tool_use_id -> result content of the latest user message."""
    for msg in reversed(messages):
        if msg["role"] == "user" and isinstance(msg["content"], list):
            return {
                b["tool_use_id"]: b["content"]
                for b in msg["content"]
                if isinstance(b, dict) and b.get("type") == "tool_result"
            }
    return {}


class FakeProvider(LLMProvider):
    name = "demo"

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Tool],
        server_tools: list[ServerTool],
        profile: AgentProfile,
    ) -> LLMTurn:
        turn = sum(1 for m in messages if m["role"] == "assistant")
        usage = Usage(input_tokens=0, output_tokens=0, model_turns=1)
        tool_names = {t.name for t in tools}

        if turn == 0:
            calls = [
                ToolCall("demo_1", "recall_insights", {"query": ""}),
                ToolCall(
                    "demo_2",
                    "calculate_trend",
                    {"label": "Główna metryka", "series": _series_from(_user_text(messages))},
                ),
            ]
            calls = [c for c in calls if c.name in tool_names]
            return self._turn("tool_use", "Sprawdzam pamięć i liczę trend.", calls, usage)

        trend = json.loads(_last_tool_results(messages).get("demo_2", "{}") or "{}")
        report = self._report(profile, _user_text(messages), trend)
        call = ToolCall(f"demo_submit_{turn}", "submit_report", report)
        return self._turn("tool_use", "Przygotowuję raport.", [call], usage)

    @staticmethod
    def _turn(stop: str, text: str, calls: list[ToolCall], usage: Usage) -> LLMTurn:
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        content += [
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls
        ]
        return LLMTurn(
            stop_reason=stop,
            assistant_message={"role": "assistant", "content": content},
            tool_calls=calls,
            text=text,
            usage=usage,
        )

    @staticmethod
    def _report(profile: AgentProfile, query: str, trend: dict[str, Any]) -> dict[str, Any]:
        direction = trend.get("direction", "stable")
        change = trend.get("pct_change_total")
        kpi = profile.key_kpis[0] if profile.key_kpis else "konwersja"
        channel = profile.channels[0] if profile.channels else "kanał główny"
        return {
            "summary": (
                f"[TRYB DEMO: odpowiedź bez modelu AI] Agent „{profile.name}” "
                f"przeanalizował zadanie. Metryka zmieniła się o {change}% "
                f"(kierunek: {direction})."
            ),
            "trends": [
                {
                    "name": trend.get("label", "Główna metryka"),
                    "direction": direction if direction in ("rising", "stable", "declining") else "stable",
                    "evidence": (
                        f"Zmiana {change}%, średnio {trend.get('avg_growth_per_period_pct')}% "
                        f"na okres, zmienność {trend.get('volatility_cv_pct')}%."
                    ),
                    "confidence": "medium",
                }
            ],
            "insights": [
                {
                    "title": "Dane z narzędzia calculate_trend",
                    "detail": f"Szczyt w okresie {trend.get('peak', {}).get('period')}.",
                }
            ],
            "recommendations": [
                {
                    "title": f"Zwiększ nakłady w kanale: {channel}",
                    "rationale": "Przykładowa rekomendacja trybu demo, oparta na kierunku trendu.",
                    "actions": ["Przesuń 10% budżetu testowo", "Ustaw test A/B na 2 tygodnie"],
                    "priority": "high" if direction == "rising" else "medium",
                    "confidence": "low",
                    "kpis": [kpi],
                    "timeframe": "2–4 tygodnie",
                }
            ],
            "risks": [
                {
                    "risk": "Tryb demo nie korzysta z prawdziwego modelu.",
                    "mitigation": "Ustaw ANTHROPIC_API_KEY i uruchom ponownie.",
                }
            ],
            "sources": [],
            "assumptions": [f"Zapytanie: {query[:120]}"],
        }
