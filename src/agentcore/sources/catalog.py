"""The mother agent's default data sources (inherited by every agent)."""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from .accounts import ACCOUNT_SOURCES
from .base import DataSource
from .eurostat import EurostatSource
from .gus import GusBdlSource
from .web import WebSource
from .wikipedia import WikipediaSource

if TYPE_CHECKING:
    from ..models import AgentProfile


@lru_cache(maxsize=1)
def _shared_public_sources() -> tuple[DataSource, ...]:
    # One instance per process, so each source's HTTP cache works across runs
    return (WikipediaSource(), EurostatSource(), GusBdlSource())


@lru_cache(maxsize=1)
def _shared_account_sources() -> tuple[DataSource, ...]:
    return tuple(cls() for cls in ACCOUNT_SOURCES)


def default_sources(profile: "AgentProfile") -> list[DataSource]:
    """Sources every agent gets, narrowed by profile.data_sources when set."""
    sources: list[DataSource] = []
    if profile.web_search:
        sources.append(WebSource(search_max_uses=profile.web_search_max_uses, fetch=profile.web_fetch))
    sources.extend(_shared_public_sources())
    sources.extend(_shared_account_sources())
    if profile.data_sources is not None:
        allowed = set(profile.data_sources)
        sources = [s for s in sources if s.id in allowed]
    return sources


def catalog_ids() -> list[str]:
    """All ids the mother can offer (for validation and the GUI)."""
    return ["web", *(s.id for s in _shared_public_sources()), *(s.id for s in _shared_account_sources())]
