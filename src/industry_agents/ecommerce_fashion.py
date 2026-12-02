"""Example industry agent: fashion e-commerce.

Use this file as the pattern for every new industry:
  1. write an AgentProfile,
  2. optionally add industry tools / instructions / report checks,
  3. register the class.
"""

from __future__ import annotations

from typing import Any

from agentcore import (
    AgentProfile,
    AgentReport,
    BaseAgent,
    TaskTemplate,
    Tool,
    ToolContext,
    ToolError,
    registry,
    tool,
)


@tool(
    name="estimate_campaign",
    description=(
        "Szacuje wynik kampanii płatnej: kliknięcia, zamówienia, przychód, "
        "ROAS, CPA i zysk na marży. Używaj, gdy rekomendujesz budżet."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "budget": {"type": "number", "description": "Budżet w PLN"},
            "cpc": {"type": "number", "description": "Koszt kliknięcia w PLN"},
            "conversion_rate_pct": {"type": "number"},
            "avg_order_value": {"type": "number", "description": "Średnia wartość koszyka (AOV) w PLN"},
            "gross_margin_pct": {"type": "number"},
        },
        "required": ["budget", "cpc", "conversion_rate_pct", "avg_order_value", "gross_margin_pct"],
        "additionalProperties": False,
    },
)
def estimate_campaign(p: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if p["cpc"] <= 0 or p["budget"] <= 0:
        raise ToolError("budget i cpc muszą być większe od zera")
    clicks = p["budget"] / p["cpc"]
    orders = clicks * p["conversion_rate_pct"] / 100
    revenue = orders * p["avg_order_value"]
    gross_profit = revenue * p["gross_margin_pct"] / 100 - p["budget"]
    return {
        "clicks": round(clicks),
        "orders": round(orders, 1),
        "revenue_pln": round(revenue, 2),
        "roas": round(revenue / p["budget"], 2),
        "cpa_pln": round(p["budget"] / orders, 2) if orders else None,
        "profit_after_ads_pln": round(gross_profit, 2),
        "break_even_roas": round(100 / p["gross_margin_pct"], 2) if p["gross_margin_pct"] else None,
    }


@registry.register
class FashionEcommerceAgent(BaseAgent):
    profile = AgentProfile(
        id="ecommerce-fashion",
        name="Strateg e-commerce: moda",
        industry="E-commerce / odzież i obuwie",
        description=(
            "Analizuje trendy modowe i zachowania kupujących online, "
            "planuje kampanie sezonowe i alokację budżetu."
        ),
        expertise=[
            "Cykle trendów modowych: od wybiegów i TikToka do masowej sprzedaży",
            "Merchandising, kolekcje kapsułowe, wyprzedaże końca sezonu",
            "Performance marketing: Meta Ads, Google Shopping, Performance Max",
            "Influencer marketing i UGC",
        ],
        target_audiences=["Gen Z (16–26)", "Millenialsi (27–42)", "Klienci premium 40+"],
        key_kpis=["ROAS", "CAC", "AOV", "współczynnik konwersji", "zwroty %", "LTV"],
        channels=["Meta Ads", "TikTok", "Google Shopping", "e-mail / CRM", "influencerzy"],
        seasonality=[
            "Wiosna/lato: premiery od lutego, szczyt maj–czerwiec",
            "Black Friday / Cyber Monday i święta: listopad–grudzień",
            "Wyprzedaże: styczeń i lipiec",
        ],
        guardrails=[
            "Uwzględniaj wpływ zwrotów na rentowność (w modzie 20–40%).",
            "Nie rekomenduj obniżek ceny bez oceny wpływu na marżę.",
        ],
        task_templates=[
            TaskTemplate(
                id="season-plan",
                label="Plan kampanii na sezon",
                query="Przygotuj plan marketingowy na nadchodzący sezon: trendy, kanały, podział budżetu.",
            ),
            TaskTemplate(
                id="trend-scan",
                label="Skan trendów",
                query="Jakie trendy modowe rosną teraz w Polsce i które warto wykorzystać w ciągu 3 miesięcy?",
            ),
            TaskTemplate(
                id="sales-diagnosis",
                label="Diagnoza sprzedaży",
                query="Przeanalizuj moje dane sprzedażowe i powiedz, co się dzieje i co zrobić.",
            ),
        ],
    )

    def industry_tools(self) -> list[Tool]:
        return [estimate_campaign]

    def industry_instructions(self) -> str:
        return (
            "Gdy rekomendujesz budżet kampanii, policz go narzędziem "
            "estimate_campaign i porównaj ROAS z progiem rentowności "
            "(break_even_roas)."
        )

    def validate_report(self, report: AgentReport) -> list[str]:
        problems = super().validate_report(report)
        for r in report.recommendations:
            if not r.kpis:
                problems.append(f"Rekomendacja „{r.title}” nie ma KPI.")
        return problems
