"""Catalogue of available agents (what the GUI lists and the API runs)."""

from __future__ import annotations

from typing import TypeVar

from .base_agent import BaseAgent
from .models import AgentProfile

A = TypeVar("A", bound=type[BaseAgent])


class AgentRegistry:
    def __init__(self) -> None:
        self._agents: dict[str, type[BaseAgent]] = {}

    def register(self, cls: A) -> A:
        """Usable as a class decorator: @registry.register"""
        if not hasattr(cls, "profile"):
            raise TypeError(f"{cls.__name__} has no profile")
        agent_id = cls.profile.id
        if agent_id in self._agents:
            raise ValueError(f"Agent id already registered: {agent_id}")
        self._agents[agent_id] = cls
        return cls

    def get(self, agent_id: str) -> type[BaseAgent] | None:
        return self._agents.get(agent_id)

    def profiles(self) -> list[AgentProfile]:
        return [cls.profile for cls in self._agents.values()]


# Default global registry; industry modules register into it on import
registry = AgentRegistry()
