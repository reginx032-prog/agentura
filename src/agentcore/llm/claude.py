"""Claude (Anthropic API) provider."""

from __future__ import annotations

from typing import Any

import anthropic

from ..models import AgentProfile, Usage
from ..tools import ServerTool, Tool
from .base import LLMProvider, LLMTurn, ToolCall

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeProvider(LLMProvider):
    name = "claude"

    def __init__(
        self,
        client: anthropic.Anthropic | None = None,
        *,
        refusal_fallbacks: bool = True,
    ) -> None:
        # No key passed: the SDK resolves ANTHROPIC_API_KEY / `ant auth login`.
        self.client = client or anthropic.Anthropic()
        # On a safety decline the API re-runs the turn on a fallback model
        # chosen per refusal category, inside the same call.
        self.refusal_fallbacks = refusal_fallbacks

    def _tool_spec(self, t: Tool) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "name": t.name,
            "description": t.description,
            "input_schema": t.input_schema,
        }
        if t.strict:
            spec["strict"] = True
        return spec

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Tool],
        server_tools: list[ServerTool],
        profile: AgentProfile,
    ) -> LLMTurn:
        params: dict[str, Any] = dict(
            model=profile.model,
            max_tokens=profile.max_tokens,
            # Stable prefix (system + tools) is cached across turns and runs
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=[self._tool_spec(t) for t in tools] + [s.spec for s in server_tools],
            messages=messages,
            output_config={"effort": profile.effort.value},
        )
        if self.refusal_fallbacks:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"

        response = self.client.beta.messages.create(**params)

        calls: list[ToolCall] = []
        texts: list[str] = []
        server_events: list[str] = []
        for block in response.content:
            if block.type == "tool_use":
                calls.append(ToolCall(id=block.id, name=block.name, input=dict(block.input)))
            elif block.type == "text":
                texts.append(block.text)
            elif block.type == "server_tool_use":
                query = getattr(block, "input", {}) or {}
                server_events.append(f"{block.name}: {query.get('query') or query.get('url') or ''}")

        u = response.usage
        server_use = getattr(u, "server_tool_use", None)
        usage = Usage(
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_creation_input_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cache_read_input_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
            web_search_requests=getattr(server_use, "web_search_requests", 0) or 0,
            model_turns=1,
        )

        refusal = None
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            refusal = getattr(details, "explanation", None) or "Model odmówił odpowiedzi."

        return LLMTurn(
            stop_reason=response.stop_reason or "end_turn",
            # Full content goes back unchanged: thinking, server-tool and
            # fallback blocks must be preserved between turns.
            assistant_message={"role": "assistant", "content": response.content},
            tool_calls=calls,
            text="\n".join(texts),
            server_events=server_events,
            usage=usage,
            refusal_detail=refusal,
        )
