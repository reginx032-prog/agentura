"""Example industry agent: fashion e-commerce.

Use this file as the pattern for every new industry:
  1. subclass BaseAgent (or a shared industry level such as EcommerceAgent),
  2. write an AgentProfile,
  3. optionally add data sources (`sources = (...)`), industry tools,
     instructions and report checks,
  4. register the class.

Sources of this agent: the mother's (web, Wikipedia, Eurostat, GUS, Google
Analytics, Google Ads, Search Console, Meta Ads) + EcommerceAgent's shops.
"""

from __future__ import annotations

from typing import Any

from agentcore import (
    AgentProfile,
    TaskTemplate,
    Tool,
    ToolContext,
    ToolError,
    registry,
    tool,
)

from .ecommerce import EcommerceAgent

VAT_PL = 1.23


@tool(
    name="estimate_campaign",
    description=(
        "Szacuje wynik kampanii płatnej: kliknięcia, zamówienia, przychód, ROAS, CPA i zysk na marży. "
        "Rozdziela dwie bazy ROAS: panelową (tak jak pokazują Meta/Google: wartość konwersji, często "
        "z VAT i zawsze przed zwrotami) oraz netto (bez VAT, po zwrotach), i dla obu podaje próg "
        "rentowności. Koszty bez kliknięć (influencerzy, produkcja treści, CRM) podawaj w non_click_spend. "
        "Używaj, gdy rekomendujesz budżet."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "budget": {"type": "number", "description": "Cały budżet w PLN"},
            "cpc": {"type": "number", "description": "Koszt kliknięcia w PLN"},
            "conversion_rate_pct": {"type": "number"},
            "avg_order_value": {"type": "number", "description": "Średnia wartość koszyka (AOV) w PLN, jak w panelu"},
            "gross_margin_pct": {"type": "number", "description": "Marża brutto w % (od przychodu bez VAT)"},
            "returns_rate_pct": {"type": "number", "description": "Odsetek zwrotów w %, domyślnie 0"},
            "revenue_includes_vat": {
                "type": "boolean",
                "description": "Czy AOV/wartość konwersji w panelu zawiera VAT; domyślnie false",
            },
            "non_click_spend": {
                "type": "number",
                "description": "Część budżetu bez kliknięć (influencerzy, treści), domyślnie 0",
            },
        },
        "required": ["budget", "cpc", "conversion_rate_pct", "avg_order_value", "gross_margin_pct"],
        "additionalProperties": False,
    },
)
def estimate_campaign(p: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    budget, cpc = float(p["budget"]), float(p["cpc"])
    cr, aov, margin = float(p["conversion_rate_pct"]), float(p["avg_order_value"]), float(p["gross_margin_pct"])
    returns = float(p.get("returns_rate_pct") or 0)
    non_click = float(p.get("non_click_spend") or 0)
    vat = VAT_PL if p.get("revenue_includes_vat") else 1.0
    if budget <= 0 or cpc <= 0:
        raise ToolError("budget i cpc muszą być większe od zera.")
    if not 0 < margin <= 100 or not 0 <= returns < 100 or cr < 0 or aov < 0:
        raise ToolError("gross_margin_pct w (0, 100], returns_rate_pct w [0, 100), cr i aov ≥ 0.")
    if not 0 <= non_click <= budget:
        raise ToolError("non_click_spend musi być między 0 a budget.")

    clicks = (budget - non_click) / cpc
    orders = clicks * cr / 100
    revenue_panel = orders * aov
    revenue_net = revenue_panel / vat * (1 - returns / 100)
    profit = revenue_net * margin / 100 - budget
    break_even_net = 100 / margin
    return {
        "basis": (
            f"ROAS panelowy: {'z VAT' if vat > 1 else 'bez VAT'}, przed zwrotami; "
            f"ROAS netto: bez VAT, po zwrotach {returns:g}%."
        ),
        "clicks": round(clicks),
        "orders": round(orders, 1),
        "revenue_panel_pln": round(revenue_panel, 2),
        "revenue_net_pln": round(revenue_net, 2),
        "roas_panel": round(revenue_panel / budget, 2),
        "roas_net": round(revenue_net / budget, 2),
        "break_even_roas_panel": round(break_even_net * vat / (1 - returns / 100), 2),
        "break_even_roas_net": round(break_even_net, 2),
        "cpa_pln": round(budget / orders, 2) if orders else None,
        "profit_after_ads_pln": round(profit, 2),
    }


@registry.register
class FashionEcommerceAgent(EcommerceAgent):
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
        key_kpis=["ROAS (z podaną bazą)", "CAC", "AOV", "współczynnik konwersji", "zwroty %", "LTV"],
        channels=["Meta Ads", "TikTok", "Google Shopping", "e-mail / CRM", "influencerzy"],
        seasonality=[
            "Wiosna/lato: premiery od lutego, szczyt maj–czerwiec",
            "Black Friday / Cyber Monday i święta: listopad–grudzień",
            "Wyprzedaże: styczeń i lipiec",
        ],
        unit_economics=[
            "Zwroty w modzie online często 20–40%, zależnie od kategorii i rozmiarówki",
            "Wartość konwersji w Meta i Google w polskich sklepach często zawiera VAT (23%)",
        ],
        guardrails=[
            "Uwzględniaj wpływ zwrotów na rentowność.",
            "Nie rekomenduj obniżek ceny bez oceny wpływu na marżę.",
            "ROAS z paneli porównuj z progiem rentowności liczonym na tej samej bazie. Jeśli klient nie "
            "podał bazy (VAT, zwroty), pokaż próg w obu wariantach i zapisz to w assumptions.",
        ],
        required_data=[
            "Sprzedaż miesięczna (przychód, zamówienia) z ostatnich 24 miesięcy",
            "Wydatki i ROAS per kanał z bazą (z VAT czy bez, przed zwrotami czy po)",
            "Marża brutto i odsetek zwrotów",
            "Średnia wartość koszyka",
            "Stany magazynowe kluczowych produktów na sezon",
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
                query="Jakie trendy modowe rosną teraz w Polsce i które warto wykorzystać w horyzoncie analizy?",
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
            "Gdy rekomendujesz budżet kampanii, policz go narzędziem estimate_campaign i porównaj ROAS z "
            "progiem rentowności na tej samej bazie (roas_panel z break_even_roas_panel albo roas_net z "
            "break_even_roas_net). Każdą wartość wejściową estimate_campaign, która nie pochodzi od klienta, "
            "wpisz do assumptions. Wydatki na influencerów, produkcję treści i CRM podawaj jako "
            "non_click_spend, chyba że masz podstawę do przypisania im przychodu. Przy zmianie budżetu "
            "kanału licz krańcowy ROAS (przyrost przychodu do przyrostu wydatku) i zwiększaj budżet tylko, "
            "gdy przekracza on próg. Plan na kilka miesięcy porównaj z wariantem bazowym narzędziem "
            "compare_budget_plans."
        )
