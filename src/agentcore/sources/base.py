"""Data sources: the mother agent's pluggable connectors to the outside world.

A DataSource bundles what the model needs to use one origin of data:
  * a description for the system prompt (what it measures, when to use it),
  * tools (local, executed by us) and/or server tools (executed by the LLM
    provider, e.g. web search),
  * a status for a given user (ready / needs a connected account / unavailable).

Agents declare the source classes they add (BaseAgent.sources): every agent
inherits the mother's sources (web, public statistics, Google, Meta), each
industry class adds its own on top (e.g. shops for e-commerce, Otomoto for
automotive), and a profile can narrow the mother's ones down
(AgentProfile.data_sources). DataSource.for_agent() makes the instance an agent
uses: by default one shared instance per process, so HTTP caches serve every run.

Contract for source tools: return `source_result(...)` so every number the
model receives carries its provenance (name, kind, URL to cite, date).
"""

from __future__ import annotations

import re
from abc import ABC
from datetime import date
from enum import Enum
from threading import Lock
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from pydantic import BaseModel

from ..tools import ServerTool, Tool

if TYPE_CHECKING:
    from ..models import AgentProfile
    from .credentials import CredentialStore

S = TypeVar("S", bound="DataSource")

SOURCE_ID = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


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
    # Where the agent got it from: "base" (the mother), "industry" (an industry class), "user".
    # Set by BaseAgent.source_infos(); a source alone does not know which agent uses it.
    origin: str | None = None
    origin_label: str | None = None  # e.g. "Agent matka", "E-commerce", "Twoje źródło"


class DataSource(ABC):
    """Base class for every data source. Set the class attributes, override tools()."""

    id: ClassVar[str]  # short, [a-z0-9_]; also the prefix of its tool names
    name: ClassVar[str]  # human name shown in the GUI and the prompt
    kind: ClassVar[SourceKind]
    description: ClassVar[str]  # for the model: what it measures and when to use it
    capabilities: ClassVar[list[str]] = []
    homepage: ClassVar[str] = ""
    requires_credentials: ClassVar[bool] = False

    @classmethod
    def definition_problems(cls) -> list[str]:
        """What keeps this class from being declared by an agent (empty when it is fine)."""
        problems = [f"missing class attribute {a!r}" for a in ("id", "name", "kind", "description") if not getattr(cls, a, None)]
        source_id = getattr(cls, "id", None)
        if isinstance(source_id, str) and not SOURCE_ID.fullmatch(source_id):
            problems.append(f"id {source_id!r} must match {SOURCE_ID.pattern}")
        return problems

    @classmethod
    def for_agent(cls, profile: "AgentProfile") -> "DataSource | None":
        """The instance an agent with this profile uses; None leaves the source out.

        Default: one instance per process (shared_instance), so a source's HTTP cache
        and rate-limit state serve every agent and run. Override when the instance
        depends on the profile (WebSource) or when the source must sit out.
        """
        return shared_instance(cls)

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


_shared: dict[type, "DataSource"] = {}
_shared_lock = Lock()


def shared_instance(cls: type[S]) -> S:
    """The process-wide instance of a source class, created on first use."""
    with _shared_lock:
        instance = _shared.get(cls)
        if instance is None:
            instance = cls()
            _shared[cls] = instance
        return instance  # type: ignore[return-value]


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
    # Notes before data: if the platform ever has to cut an oversized result, the caveats survive
    return {
        "source": {
            "id": source.id,
            "name": source.name,
            "kind": source.kind.value,
            "url": url,
            "retrieved": date.today().isoformat(),
        },
        "notes": notes or [],
        "data": data,
    }
