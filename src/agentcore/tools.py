"""Provider-neutral tools.

A Tool is a name, a description, a JSON input schema and a Python handler.
LLM providers translate it into their own format; agents just list tools.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .memory import MemoryStore
    from .sources.credentials import AccessToken


@dataclass
class ToolContext:
    """What a tool handler may know about the current run."""

    agent_id: str
    run_id: str
    user_id: str | None
    memory: "MemoryStore"
    brand: str | None = None
    # Per-run counters (e.g. how many notes this run saved)
    saved_insights: int = 0
    # This run's user's stored credentials for an account source (connectors
    # read them here at call time; source instances are shared, never per user)
    credentials: Callable[[str], dict[str, str] | None] | None = None
    # A fresh OAuth access token of this run's user for an account source;
    # raises sources.credentials.CredentialError when there is none
    access_token: Callable[[str], "AccessToken"] | None = None
    # The run's reference date ("today" in the agent's time zone)
    today: date | None = None


ToolHandler = Callable[[dict[str, Any], ToolContext], Any]


class ToolError(Exception):
    """Raise inside a handler to send a clean error back to the model."""


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    tags: list[str] = field(default_factory=list)
    # Ask the provider to guarantee schema-valid input (schema must be closed)
    strict: bool = False

    def run(self, payload: dict[str, Any], ctx: ToolContext) -> str:
        result = self.handler(payload, ctx)
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)


@dataclass(frozen=True)
class ServerTool:
    """A tool executed by the LLM provider itself (e.g. web search).

    `spec` is passed to the provider verbatim; there is no local handler.
    """

    name: str
    spec: dict[str, Any]


def tool(
    name: str,
    description: str,
    input_schema: dict[str, Any],
    tags: list[str] | None = None,
) -> Callable[[ToolHandler], Tool]:
    """Decorator turning a function into a Tool."""

    def wrap(fn: ToolHandler) -> Tool:
        return Tool(name, description, input_schema, fn, tags or [])

    return wrap


class ToolRegistry:
    """Ordered set of tools for one agent (order is kept stable for caching)."""

    def __init__(self, tools: list[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for t in tools or []:
            self.add(t)

    def add(self, t: Tool) -> None:
        if t.name in self._tools:
            raise ValueError(f"Duplicate tool name: {t.name}")
        self._tools[t.name] = t

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def __iter__(self):
        return iter(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)

    def names(self) -> list[str]:
        return list(self._tools)
