"""Deterministic offline provider.

Used by tests and by the GUI "demo mode" when no API credentials are set.
It walks the real agent loop (tools, report checks) without a model. It
never invents data: without a usable series in the user's data it skips
the trend calculation and says so in the report.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

from ..models import AgentProfile, Usage
from ..tools import ServerTool, Tool
from .base import LLMProvider, LLMTurn, ToolCall

_HORIZON = re.compile(r"Horyzont analizy: od (\d{4}-\d{2}-\d{2}) do (\d{4}-\d{2}-\d{2})")
_TODAY = re.compile(r"Data odniesienia[^:]*: (\d{4}-\d{2}-\d{2})")
_QUERY = re.compile(r"^Zadanie: (.+)$", re.M)
_DATA = re.compile(r"<data[^>]*>\s*(\{.*?\})\s*</data>", re.S)


def _first_user_text(messages: list[dict[str, Any]]) -> str:
    content = messages[0]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))


def _series_from(text: str) -> list[dict[str, Any]] | None:
    m = _DATA.search(text)
    if not m:
        return None
    try:
        series = json.loads(m.group(1)).get("series")
    except (json.JSONDecodeError, AttributeError):
        return None
    if isinstance(series, list) and len(series) >= 2:
        return series
    return None


def _horizon(text: str) -> tuple[date, date]:
    if m := _HORIZON.search(text):
        return date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
    today = date.fromisoformat(m.group(1)) if (m := _TODAY.search(text)) else date.today()
    return today, today + timedelta(days=89)


def _last_tool_results(messages: list[dict[str, Any]]) -> dict[str, str]:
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
        text = _first_user_text(messages)
        series = _series_from(text)
        tool_names = {t.name for t in tools}

        if turn == 0 and series and "calculate_trend" in tool_names:
            call = ToolCall("demo_trend", "calculate_trend", {"label": "Metryka z danych użytkownika", "series": series})
            return self._turn("Liczę trend na danych użytkownika.", [call])

        raw = _last_tool_results(messages).get("demo_trend")
        trend = json.loads(raw) if raw and raw.startswith("{") else None
        report = self._report(profile, text, trend)
        return self._turn("Przygotowuję raport.", [ToolCall(f"demo_submit_{turn}", "submit_report", report)])

    @staticmethod
    def _turn(note: str, calls: list[ToolCall]) -> LLMTurn:
        content: list[dict[str, Any]] = [{"type": "text", "text": note}]
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls]
        return LLMTurn(
            stop_reason="tool_use",
            assistant_message={"role": "assistant", "content": content},
            tool_calls=calls,
            text=note,
            usage=Usage(model_turns=1),
            model="demo",
        )

    @staticmethod
    def _report(profile: AgentProfile, text: str, trend: dict[str, Any] | None) -> dict[str, Any]:
        start, end = _horizon(text)
        query = m.group(1).strip() if (m := _QUERY.search(text)) else ""
        kpi = profile.key_kpis[0] if profile.key_kpis else "konwersja"
        channel = profile.channels[0] if profile.channels else "kanał główny"
        rec_end = min(start + timedelta(days=27), end)

        trends: list[dict[str, Any]] = []
        assumptions = [f"Zadanie: {query[:200]}", "Tryb demo: odpowiedź bez modelu AI, wyłącznie do testów interfejsu."]
        sources: list[dict[str, Any]] = []
        if trend:
            direction = trend.get("direction", "stable")
            trends.append(
                {
                    "name": trend.get("label", "Metryka"),
                    "direction": direction,
                    "evidence": (
                        f"Zmiana {trend.get('pct_change_total')}% od {trend['first']['period']} do "
                        f"{trend['last']['period']}; ostrzeżenia: {', '.join(trend.get('warnings', [])) or 'brak'}."
                    ),
                    "evidence_type": "client_data",
                    "confidence": "medium",
                }
            )
            sources.append({"title": "Dane od użytkownika", "url": "", "kind": "user_data"})
            summary = f"[TRYB DEMO] Metryka z danych użytkownika: kierunek {direction}, zmiana {trend.get('pct_change_total')}%."
        else:
            direction = "stable"
            assumptions.append("Brak szeregu czasowego w danych: obliczenie trendu pominięto.")
            summary = "[TRYB DEMO] Brak danych liczbowych od użytkownika, więc nie policzono trendu."

        return {
            "summary": summary,
            "horizon_start": start.isoformat(),
            "horizon_end": end.isoformat(),
            "trends": trends,
            "insights": [{"title": "Przykładowy wniosek", "detail": "Tryb demo pokazuje układ raportu, a nie analizę."}],
            "recommendations": [
                {
                    "title": f"Przykład: test w kanale {channel}",
                    "rationale": "Przykładowa rekomendacja trybu demo.",
                    "actions": ["Przesuń 10% budżetu testowo", "Ustaw test A/B na 2 tygodnie"],
                    "priority": "high" if direction == "rising" else "medium",
                    "confidence": "low",
                    "kpis": [f"{kpi}: cel do ustalenia do {rec_end.isoformat()}"],
                    "timeframe": "4 tygodnie",
                    "start_date": start.isoformat(),
                    "end_date": rec_end.isoformat(),
                }
            ],
            "risks": [{"risk": "Tryb demo nie korzysta z modelu AI.", "mitigation": "Ustaw ANTHROPIC_API_KEY w .env."}],
            "sources": sources,
            "assumptions": assumptions,
            "data_gaps": profile.required_data[:3] or ["Sprzedaż miesięczna z ostatnich 24 miesięcy"],
        }
