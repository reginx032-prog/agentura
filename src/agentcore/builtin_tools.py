"""Tools every agent inherits from the mother agent."""

from __future__ import annotations

import statistics
from typing import Any

from .memory import MemoryItem
from .tools import ServerTool, Tool, ToolContext, ToolError, tool


@tool(
    name="calculate_trend",
    description=(
        "Liczy statystyki trendu dla szeregu czasowego (sprzedaż, ruch, "
        "zainteresowanie wyszukiwaniami, ceny). Zwraca zmianę procentową, "
        "średni wzrost na okres, nachylenie, zmienność i kierunek. Używaj "
        "zawsze, gdy masz liczby w czasie, zamiast liczyć w pamięci."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "label": {"type": "string", "description": "Nazwa metryki"},
            "series": {
                "type": "array",
                "minItems": 2,
                "items": {
                    "type": "object",
                    "properties": {
                        "period": {"type": "string"},
                        "value": {"type": "number"},
                    },
                    "required": ["period", "value"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["label", "series"],
        "additionalProperties": False,
    },
    tags=["analysis"],
)
def calculate_trend(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    series = payload.get("series") or []
    if len(series) < 2:
        raise ToolError("Potrzeba co najmniej 2 punktów w szeregu.")
    values = [float(p["value"]) for p in series]
    periods = [str(p["period"]) for p in series]
    n = len(values)

    first, last = values[0], values[-1]
    pct_change = None if first == 0 else (last - first) / abs(first) * 100

    avg_growth = None
    if first > 0 and last > 0:
        avg_growth = ((last / first) ** (1 / (n - 1)) - 1) * 100

    xs = list(range(n))
    x_mean, y_mean = statistics.fmean(xs), statistics.fmean(values)
    denom = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, values)) / denom

    stdev = statistics.pstdev(values)
    cv = None if y_mean == 0 else stdev / abs(y_mean) * 100

    rel_slope = 0 if y_mean == 0 else slope / abs(y_mean) * 100
    if rel_slope > 2:
        direction = "rising"
    elif rel_slope < -2:
        direction = "declining"
    else:
        direction = "stable"

    window = values[-3:]
    peak_i = max(range(n), key=lambda i: values[i])

    def r(v: float | None) -> float | None:
        return None if v is None else round(v, 2)

    return {
        "label": payload.get("label", ""),
        "points": n,
        "first": {"period": periods[0], "value": first},
        "last": {"period": periods[-1], "value": last},
        "pct_change_total": r(pct_change),
        "avg_growth_per_period_pct": r(avg_growth),
        "slope_per_period": r(slope),
        "slope_relative_to_mean_pct": r(rel_slope),
        "moving_avg_last_3": r(statistics.fmean(window)),
        "volatility_cv_pct": r(cv),
        "peak": {"period": periods[peak_i], "value": values[peak_i]},
        "direction": direction,
    }


@tool(
    name="save_insight",
    description=(
        "Zapisuje ważny wniosek w pamięci długoterminowej agenta, żeby można "
        "było do niego wrócić w kolejnych analizach. Zapisuj tylko wnioski "
        "trwałe (o marce, rynku, kliencie), nie szczegóły jednej rozmowy."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "topic": {"type": "string"},
            "content": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["topic", "content", "tags"],
        "additionalProperties": False,
    },
    tags=["memory"],
)
def save_insight(payload: dict[str, Any], ctx: ToolContext) -> str:
    ctx.memory.save(
        MemoryItem(
            agent_id=ctx.agent_id,
            user_id=ctx.user_id,
            topic=payload["topic"],
            content=payload["content"],
            tags=payload.get("tags", []),
        )
    )
    return "Zapisano."


@tool(
    name="recall_insights",
    description=(
        "Przeszukuje wnioski zapisane wcześniej przez tego agenta dla tego "
        "użytkownika. Wywołaj na początku analizy, żeby nie zaczynać od zera."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Fraza; pusty ciąg zwraca najnowsze wnioski",
            }
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    tags=["memory"],
)
def recall_insights(payload: dict[str, Any], ctx: ToolContext) -> Any:
    items = ctx.memory.search(ctx.agent_id, ctx.user_id, payload.get("query", ""))
    if not items:
        return "Brak zapisanych wniosków."
    return [
        {"topic": i.topic, "content": i.content, "tags": i.tags, "saved": i.created_at.date()}
        for i in items
    ]


BASE_TOOLS: list[Tool] = [calculate_trend, save_insight, recall_insights]

WEB_SEARCH = ServerTool(
    name="web_search",
    spec={"type": "web_search_20260209", "name": "web_search", "max_uses": 8},
)
