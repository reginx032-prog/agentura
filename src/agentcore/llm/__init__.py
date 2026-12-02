from .base import LLMProvider, LLMTurn, ToolCall, ToolResult
from .fake import FakeProvider

__all__ = ["FakeProvider", "LLMProvider", "LLMTurn", "ToolCall", "ToolResult"]


def make_provider(kind: str) -> LLMProvider:
    """Factory used by the app layer: "claude" or "demo"."""
    if kind == "demo":
        return FakeProvider()
    if kind == "claude":
        from .claude import ClaudeProvider  # imported lazily: optional dependency

        return ClaudeProvider()
    raise ValueError(f"Unknown provider: {kind}")
