"""Catalogue of available agents (what the GUI lists and the API runs) and of their data sources.

The registry also answers which account sources the platform offers: the
mother's (Google, Meta) plus every account source a registered industry agent
adds (e.g. the shops of e-commerce agents). The auth layer reads it to know
which accounts a user can connect and which OAuth scopes they need.
"""

from __future__ import annotations

from typing import TypeVar

from .base_agent import MOTHER_LABEL, ORIGIN_BASE, ORIGIN_INDUSTRY, BaseAgent
from .models import AgentProfile
from .sources.accounts import AccountSource
from .sources.base import DataSource

A = TypeVar("A", bound=type[BaseAgent])


class AgentRegistry:
    def __init__(self) -> None:
        self._agents: dict[str, type[BaseAgent]] = {}

    def register(self, cls: A) -> A:
        """Usable as a class decorator: @registry.register"""
        if not hasattr(cls, "profile"):
            raise TypeError(f"{cls.__name__} has no profile")
        problems = cls.definition_problems()
        if problems:
            raise TypeError(f"{cls.__name__}: " + "; ".join(problems))
        agent_id = cls.profile.id
        if agent_id in self._agents:
            raise ValueError(f"Agent id already registered: {agent_id}")
        # Credentials, OAuth bindings and the GUI address a source by id across agents
        known = {source_cls.id: source_cls for source_cls in self.source_classes()}
        for source_cls, _ in cls.source_classes():
            other = known.get(source_cls.id)
            if other is not None and other is not source_cls:
                raise ValueError(
                    f"{cls.__name__}: data source id {source_cls.id!r} already belongs to {other.__name__} "
                    "(declared by another agent); give the new source its own id"
                )
        self._agents[agent_id] = cls
        return cls

    def get(self, agent_id: str) -> type[BaseAgent] | None:
        return self._agents.get(agent_id)

    def agents(self) -> list[type[BaseAgent]]:
        return list(self._agents.values())

    def profiles(self) -> list[AgentProfile]:
        return [cls.profile for cls in self._agents.values()]

    # -- Data sources across agents -------------------------------------------

    def source_classes(self) -> list[type[DataSource]]:
        """Every source class the mother or a registered agent declares: the mother's first."""
        found: dict[str, type[DataSource]] = {}
        for agent_cls in (BaseAgent, *self._agents.values()):
            for source_cls, _ in agent_cls.source_classes():
                found.setdefault(source_cls.id, source_cls)
        return list(found.values())

    def account_sources(self) -> list[type[AccountSource]]:
        """Accounts a user can connect: the mother's (Google, Meta), then those industry agents add."""
        return [cls for cls in self.source_classes() if issubclass(cls, AccountSource)]

    def agents_using(self, source_id: str) -> list[type[BaseAgent]]:
        """Registered agents that use this source (after their profile's narrowing)."""
        return [
            agent_cls
            for agent_cls in self._agents.values()
            if any(source_cls.id == source_id for source_cls, _ in agent_cls.declared_sources())
        ]

    def source_origin(self, source_id: str) -> tuple[str, str] | None:
        """(origin, label): inherited from the mother, or added by an industry class; None if unknown."""
        if any(source_cls.id == source_id for source_cls, _ in BaseAgent.source_classes()):
            return ORIGIN_BASE, MOTHER_LABEL
        for agent_cls in self._agents.values():
            for source_cls, klass in agent_cls.source_classes():
                if source_cls.id == source_id:
                    return ORIGIN_INDUSTRY, agent_cls.source_level_label(klass)
        return None


# Default global registry; industry modules register into it on import
registry = AgentRegistry()
