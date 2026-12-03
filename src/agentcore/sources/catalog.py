"""The mother agent's data sources: inherited by every agent (BaseAgent.sources).

Public data (web, Wikipedia, Eurostat, GUS) and the user's Google and Meta
accounts, because every industry markets through them. An industry agent adds
its own on top (industry_agents.ecommerce adds the shops; a future automotive
agent would add e.g. Otomoto) and can narrow these with AgentProfile.data_sources.
"""

from __future__ import annotations

from .base import DataSource
from .eurostat import EurostatSource
from .google_ads import GoogleAdsSource
from .google_analytics import GA4Source
from .gus import GusBdlSource
from .meta_ads import MetaAdsSource
from .search_console import SearchConsoleSource
from .web import WebSource
from .wikipedia import WikipediaSource

MOTHER_SOURCES: tuple[type[DataSource], ...] = (
    WebSource,
    WikipediaSource,
    EurostatSource,
    GusBdlSource,
    GA4Source,
    GoogleAdsSource,
    SearchConsoleSource,
    MetaAdsSource,
)


def mother_source_ids() -> list[str]:
    """Ids the mother offers: the values AgentProfile.data_sources may name."""
    return [cls.id for cls in MOTHER_SOURCES]
