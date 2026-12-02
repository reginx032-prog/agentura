"""Data sources: the mother agent's pluggable connectors to the outside world.

A DataSource bundles what the model needs to use one origin of data:
  * a description for the system prompt (what it measures, when to use it),
  * tools (local, executed by us) and/or server tools (executed by the LLM
    provider, e.g. web search),
  * a status for a given user (ready / needs a connected account / unavailable).

Every industry agent inherits the mother's default sources; a profile can
narrow them down (AgentProfile.data_sources) and an industry agent can add
its own (BaseAgent.industry_sources()).

Contract for source tools: return `source_result(...)` so every number the
model receives carries its provenance (name, kind, URL to cite, date).
"""

from __future__ import annotations

from abc import ABC
from datetime import date
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

from ..tools import ServerTool, Tool

if TYPE_CHECKING:
    from .credentials import CredentialStore


class SourceKind(str, Enum):
    web = "web"  # web search / page fetch
    statistics = "statistics"  # official statistics (GUS, Eurostat)
    interest = "interest"  # attention signals over time (Wikipedia pageviews)
    account = "account"  # the user's own accounts (GA4, ads, shop)
    user_data = "user_data"  # data the user pasted or uploaded
    memory = "memory"  # the agent's long-term memory


class SourceStatus(str, Enum):
    ready = "ready"
    needs_connection = "needs_connection"  # account source without credentials
    unavailable = "unavailable"  # e.g. connector not implemented yet


class SourceInfo(BaseModel):
    """What the API/GUI shows about a source."""

    id: str
    name: str
    kind: SourceKind
    description: str
    capabilities: list[str]
    status: SourceStatus
    requires_credentials: bool
    homepage: str


class DataSource(ABC):
    """Base class for every data source. Set the class attributes, override tools()."""

    id: ClassVar[str]  # short, [a-z0-9_]; also the prefix of its tool names
    name: ClassVar[str]  # human name shown in the GUI and the prompt
    kind: ClassVar[SourceKind]
    description: ClassVar[str]  # for the model: what it measures and when to use it
    capabilities: ClassVar[list[str]] = []
    homepage: ClassVar[str] = ""
    requires_credentials: ClassVar[bool] = False

    def tools(self) -> list[Tool]:
        """Local tools the model may call when the source is ready."""
        return []

    def server_tools(self) -> list[ServerTool]:
        """Provider-executed tools (e.g. web search) when the source is ready."""
        return []

    def status(self, user_id: str | None, credentials: "CredentialStore | None") -> SourceStatus:
        return SourceStatus.ready

    def info(self, user_id: str | None, credentials: "CredentialStore | None") -> SourceInfo:
        return SourceInfo(
            id=self.id,
            name=self.name,
            kind=self.kind,
            description=self.description,
            capabilities=list(self.capabilities),
            status=self.status(user_id, credentials),
            requires_credentials=self.requires_credentials,
            homepage=self.homepage,
        )


def source_result(
    source: DataSource,
    *,
    url: str,
    data: Any,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """Standard envelope for a source tool's output (provenance travels with data).

    `url` should be the most human-checkable address of the data (a dataset
    page or the exact API query), so the model can cite it in report.sources.
    """
    return {
        "source": {
            "id": source.id,
            "name": source.name,
            "kind": source.kind.value,
            "url": url,
            "retrieved": date.today().isoformat(),
        },
        "data": data,
        "notes": notes or [],
    }
