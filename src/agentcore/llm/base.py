"""LLM provider interface.

The mother agent owns the agent loop; a provider performs ONE model turn
and translates tools/messages into its own wire format. That keeps the
loop testable (FakeProvider) and makes swapping providers a local change.

Conversation history uses the Messages API shape (role + content blocks),
the canonical format inside a run. History is append-only.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..models import AgentProfile, Usage
from ..tools import ServerTool, Tool


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ToolResult:
    tool_use_id: str
    content: str
    is_error: bool = False


@dataclass
class ServerEvent:
    """Something a provider-side tool did (search, page fetch, code run)."""

    tool: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SeenSource:
    """A URL the model actually received in this turn (search result or fetched page)."""

    url: str
    title: str | None = None
    page_age: str | None = None


@dataclass
class LLMTurn:
    # "end_turn" | "tool_use" | "pause_turn" | "max_tokens" | "refusal" | ...
    stop_reason: str
    # Append this to history verbatim (provider already applied any echo rules)
    assistant_message: dict[str, Any]
    tool_calls: list[ToolCall] = field(default_factory=list)
    text: str = ""
    # Short progress notes the model wrote between tool calls
    notes: list[str] = field(default_factory=list)
    server_events: list[ServerEvent] = field(default_factory=list)
    seen_sources: list[SeenSource] = field(default_factory=list)
    search_capped: bool = False
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    fell_back: bool = False
    refusal_detail: str | None = None
    refusal_category: str | None = None
    request_id: str | None = None


class LLMProvider(ABC):
    name: str = "base"

    @abstractmethod
    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Tool],
        server_tools: list[ServerTool],
        profile: AgentProfile,
    ) -> LLMTurn: ...

    def tool_results_message(
        self, results: list[ToolResult], extra_text: str | None = None
    ) -> dict[str, Any]:
        """All results of one turn go back in a single user message.

        `extra_text` (e.g. a notice that the search limit was hit) goes after
        the tool results in the same message, which keeps history append-only.
        """
        content: list[dict[str, Any]] = [
            {
                "type": "tool_result",
                "tool_use_id": r.tool_use_id,
                "content": r.content,
                **({"is_error": True} if r.is_error else {}),
            }
            for r in results
        ]
        if extra_text:
            content.append({"type": "text", "text": extra_text})
        return {"role": "user", "content": content}
