"""LLM provider interface.

The mother agent owns the agent loop; a provider only performs ONE model
turn and translates tools/messages into its own wire format. That keeps the
loop testable (FakeProvider) and makes swapping or mixing providers a local
change.

Conversation history uses the Messages API shape (role + content blocks),
which is the canonical format inside a run.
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
class LLMTurn:
    # "end_turn" | "tool_use" | "pause_turn" | "max_tokens" | "refusal" | ...
    stop_reason: str
    # Append this to history verbatim (keeps thinking/server-tool blocks intact)
    assistant_message: dict[str, Any]
    tool_calls: list[ToolCall] = field(default_factory=list)
    text: str = ""
    server_events: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    refusal_detail: str | None = None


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

    def tool_results_message(self, results: list[ToolResult]) -> dict[str, Any]:
        """All results of one turn go back in a single user message."""
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": r.tool_use_id,
                    "content": r.content,
                    **({"is_error": True} if r.is_error else {}),
                }
                for r in results
            ],
        }
