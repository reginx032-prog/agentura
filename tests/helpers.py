"""Shared test helpers: SSE encoding of Messages API responses, report builder."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

TODAY = datetime.now(ZoneInfo("Europe/Warsaw")).date()


def sse(message: dict[str, Any]) -> bytes:
    """Encode a complete Messages API message as the event stream the API sends."""
    usage = dict(message.get("usage", {}))
    start = {**{k: v for k, v in message.items() if k not in ("content", "stop_details")}, "content": []}
    start["stop_reason"] = None
    start["usage"] = usage
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"type": "message_start", "message": start})]
    for i, block in enumerate(message["content"]):
        t = block["type"]
        if t == "text":
            events.append(("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}))
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": block["text"]}}))
        elif t in ("tool_use", "server_tool_use"):
            events.append(("content_block_start", {"type": "content_block_start", "index": i, "content_block": {**block, "input": {}}}))
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}}))
        elif t == "thinking":
            events.append(("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}))
            if block.get("thinking"):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "thinking_delta", "thinking": block["thinking"]}}))
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "signature_delta", "signature": block.get("signature", "sig")}}))
        else:  # server tool results, fallback blocks...: complete in the start event
            events.append(("content_block_start", {"type": "content_block_start", "index": i, "content_block": block}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": i}))
    delta: dict[str, Any] = {"stop_reason": message["stop_reason"], "stop_sequence": None}
    if message.get("stop_details"):
        delta["stop_details"] = message["stop_details"]
    events.append(("message_delta", {"type": "message_delta", "delta": delta, "usage": {"output_tokens": usage.get("output_tokens", 0)}}))
    events.append(("message_stop", {"type": "message_stop"}))
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


def message(n: int, content: list[dict[str, Any]], stop: str = "tool_use", **extra: Any) -> dict[str, Any]:
    return {
        "id": f"msg_{n}",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_creation_input_tokens": 7,
            "cache_read_input_tokens": 50,
            "server_tool_use": {"web_search_requests": 1},
        },
        **extra,
    }


def report(
    start: date | None = None,
    end: date | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A valid report (as the model would submit it) within the given horizon."""
    start = start or TODAY
    end = end or start + timedelta(days=89)
    base: dict[str, Any] = {
        "summary": "s",
        "horizon_start": start.isoformat(),
        "horizon_end": end.isoformat(),
        "trends": [],
        "insights": [],
        "recommendations": [rec(start, start + timedelta(days=30))],
        "risks": [],
        "sources": [],
        "assumptions": [],
        "data_gaps": [],
    }
    base.update(overrides)
    return base


def rec(start: date, end: date, title: str = "R", priority: str = "high", **overrides: Any) -> dict[str, Any]:
    base = {
        "title": title,
        "rationale": "why",
        "actions": ["a"],
        "priority": priority,
        "confidence": "medium",
        "kpis": ["ROAS ≥ 3 do końca okresu"],
        "timeframe": "1 miesiąc",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
    }
    base.update(overrides)
    return base
