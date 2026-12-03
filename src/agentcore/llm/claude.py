"""Claude (Anthropic API) provider: one streamed model turn per call."""

from __future__ import annotations

import copy
from typing import Any

import anthropic

from ..models import AgentProfile, Usage
from ..tools import ServerTool, Tool
from .base import LLMProvider, LLMTurn, SeenSource, ServerEvent, ToolCall

FALLBACK_BETA = "server-side-fallback-2026-07-01"
UPDATES_BETA = "thinking-display-updates-2026-08-18"

_CODE_TOOLS = {"code_execution", "bash_code_execution", "text_editor_code_execution"}
_CAP_MARKERS = ("max_uses", "limit exceeded", "too many")


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def echo_content(blocks: list[Any]) -> tuple[list[Any], list[Any]]:
    """Apply the fallback echo rule. Returns (blocks to echo, blocks of the final attempt).

    Before the last `fallback` block (the declined partial attempt) we drop
    thinking, redacted thinking, client tool_use blocks and server tool uses
    without a matching result; text and paired server-tool blocks stay. The
    fallback block keeps its position. Without a fallback block nothing changes.
    """
    boundary = None
    for i, b in enumerate(blocks):
        if _get(b, "type") == "fallback":
            boundary = i
    if boundary is None:
        return list(blocks), list(blocks)

    before, after = blocks[:boundary], blocks[boundary:]
    result_ids = {_get(b, "tool_use_id") for b in before if str(_get(b, "type", "")).endswith("_tool_result")}
    kept_use_ids: set[str] = set()
    kept: list[Any] = []
    for b in before:
        t = _get(b, "type")
        if t == "text":
            kept.append(b)
        elif t == "server_tool_use" and _get(b, "id") in result_ids:
            kept.append(b)
            kept_use_ids.add(_get(b, "id"))
        elif str(t).endswith("_tool_result") and _get(b, "tool_use_id") in kept_use_ids:
            kept.append(b)
        # everything else before the boundary is dropped (incl. unknown types)
    return kept + after, after


class ClaudeProvider(LLMProvider):
    name = "claude"

    def __init__(
        self,
        client: anthropic.Anthropic | None = None,
        *,
        refusal_fallbacks: bool = True,
        progress_updates: bool = True,
        timeout_seconds: float = 600.0,
    ) -> None:
        # No key passed: the SDK resolves ANTHROPIC_API_KEY / `ant auth login`.
        self.client = client or anthropic.Anthropic(
            timeout=anthropic.Timeout(timeout_seconds, connect=10.0), max_retries=2
        )
        # On a safety decline the API re-runs the turn on a fallback model
        # chosen per refusal category, inside the same call.
        self.refusal_fallbacks = refusal_fallbacks
        # Return the model's short notes between tool calls as text
        self.progress_updates = progress_updates

    @staticmethod
    def _tool_spec(t: Tool) -> dict[str, Any]:
        spec: dict[str, Any] = {"name": t.name, "description": t.description, "input_schema": t.input_schema}
        if t.strict:
            spec["strict"] = True
        return spec

    def build_params(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Tool],
        server_tools: list[ServerTool],
        profile: AgentProfile,
    ) -> dict[str, Any]:
        params: dict[str, Any] = dict(
            model=profile.model,
            max_tokens=profile.max_tokens,
            # Breakpoint 1: the stable prefix (tools + system) shared by all runs
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=[self._tool_spec(t) for t in tools] + [s.spec for s in server_tools],
            messages=messages,
            output_config={"effort": profile.effort.value},
            # Breakpoint 2 (automatic): the growing history, re-read from cache each turn
            cache_control={"type": "ephemeral"},
        )
        betas: list[str] = []
        if self.progress_updates:
            params["thinking"] = {"type": "adaptive", "display": "updates"}
            betas.append(UPDATES_BETA)
        if self.refusal_fallbacks:
            params["fallbacks"] = "default"
            betas.append(FALLBACK_BETA)
        if betas:
            params["betas"] = betas
        return params

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[Tool],
        server_tools: list[ServerTool],
        profile: AgentProfile,
    ) -> LLMTurn:
        params = self.build_params(
            system=system, messages=messages, tools=tools, server_tools=server_tools, profile=profile
        )
        # Streaming: no HTTP timeout on long turns and room for a 64k max_tokens
        with self.client.beta.messages.stream(**params) as stream:
            response = stream.get_final_message()
        return self.parse_response(response, server_tools)

    def parse_response(self, response: Any, server_tools: list[ServerTool]) -> LLMTurn:
        blocks = list(response.content)
        echo, final_attempt = echo_content(blocks)

        calls: list[ToolCall] = []
        texts: list[str] = []
        notes: list[str] = []
        events: dict[str, ServerEvent] = {}
        order: list[str] = []
        seen: list[SeenSource] = []
        capped = False
        fell_back = False

        for block in blocks:
            t = _get(block, "type")
            if t == "fallback":
                fell_back = True
            elif t == "text":
                texts.append(_get(block, "text", ""))
            elif t == "thinking":
                note = (_get(block, "thinking") or "").strip()
                if note:
                    notes.append(note)
            elif t == "server_tool_use":
                name = _get(block, "name", "")
                inp = _get(block, "input") or {}
                if name == "web_search":
                    ev = ServerEvent("web_search", f"Wyszukiwanie: {_get(inp, 'query', '')}")
                elif name == "web_fetch":
                    ev = ServerEvent("web_fetch", f"Pobranie strony: {_get(inp, 'url', '')}")
                elif name in _CODE_TOOLS:
                    ev = ServerEvent("code", "Analiza wyników (kod)", {"code": str(_get(inp, "code", ""))[:4000]})
                else:
                    ev = ServerEvent(name, name)
                bid = _get(block, "id") or f"_{len(order)}"
                events[bid] = ev
                order.append(bid)
            elif t == "web_search_tool_result":
                content = _get(block, "content")
                ev = events.get(_get(block, "tool_use_id"))
                if isinstance(content, list):
                    urls = []
                    for r in content:
                        url = _get(r, "url")
                        if url:
                            seen.append(SeenSource(url, _get(r, "title"), _get(r, "page_age")))
                            urls.append(url)
                    if ev:
                        ev.detail["results"] = len(urls)
                else:
                    code = _get(content, "error_code")
                    capped = capped or code == "max_uses_exceeded"
                    if ev:
                        ev.detail["error"] = code
            elif t == "web_fetch_tool_result":
                content = _get(block, "content")
                url = _get(content, "url")
                ev = events.get(_get(block, "tool_use_id"))
                if url:
                    document = _get(content, "content") or {}
                    seen.append(SeenSource(url, _get(document, "title")))
                elif ev:
                    ev.detail["error"] = _get(content, "error_code")
            elif str(t).endswith("code_execution_tool_result"):
                content = _get(block, "content") or {}
                stderr = str(_get(content, "stderr") or "")
                ev = events.get(_get(block, "tool_use_id"))
                if ev:
                    stdout = _get(content, "stdout")
                    ev.detail.update(
                        {
                            "return_code": _get(content, "return_code"),
                            # stdout of the search sandbox may be encrypted (unreadable)
                            "stdout": str(stdout)[:4000] if stdout else None,
                            "stderr": stderr[-1000:] or None,
                        }
                    )
                if any(m in stderr.lower() for m in _CAP_MARKERS):
                    capped = True

        # Client tool calls only from the attempt that produced the message
        for block in final_attempt:
            if _get(block, "type") == "tool_use":
                calls.append(
                    ToolCall(id=_get(block, "id"), name=_get(block, "name"), input=copy.deepcopy(dict(_get(block, "input") or {})))
                )

        u = response.usage
        server_use = _get(u, "server_tool_use")
        searches = _get(server_use, "web_search_requests", 0) or 0
        max_uses = next((s.spec.get("max_uses") for s in server_tools if s.name == "web_search"), None)
        if max_uses and searches >= max_uses:
            capped = True

        fields = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        totals = {f: _get(u, f, 0) or 0 for f in fields}
        iterations = _get(u, "iterations") or []
        if iterations:
            summed = {f: sum(_get(it, f, 0) or 0 for it in iterations) for f in fields}
            if summed["input_tokens"] + summed["output_tokens"] > 0:
                totals = summed  # per-attempt usage is the source of truth after a fallback
            fell_back = fell_back or any(_get(it, "type") == "fallback_message" for it in iterations)
        usage = Usage(**totals, web_search_requests=searches, model_turns=1)

        refusal = category = None
        if response.stop_reason == "refusal":
            details = _get(response, "stop_details")
            refusal = _get(details, "explanation") or "Model odmówił odpowiedzi."
            category = _get(details, "category")

        return LLMTurn(
            stop_reason=response.stop_reason or "end_turn",
            # Echo the content unchanged (apart from the fallback rule): thinking
            # and server-tool blocks must be preserved between turns.
            assistant_message={"role": "assistant", "content": echo},
            tool_calls=calls,
            text="\n".join(t for t in texts if t),
            notes=notes,
            server_events=[events[i] for i in order],
            seen_sources=seen,
            search_capped=capped,
            usage=usage,
            model=_get(response, "model"),
            fell_back=fell_back,
            refusal_detail=refusal,
            refusal_category=category,
            request_id=_get(response, "_request_id"),
        )
