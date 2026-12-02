"""Domain models shared by every agent, the API layer and the GUI.

These are plain Pydantic models with no web or LLM dependencies, so any
future backend (DB, queue, billing) can import them safely.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Agent configuration ("DNA" of an industry agent)
# ---------------------------------------------------------------------------


class Effort(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    xhigh = "xhigh"
    max = "max"


class TaskTemplate(BaseModel):
    """A ready-made task shown in the GUI as a one-click starting point."""

    id: str
    label: str
    query: str


class AgentProfile(BaseModel):
    """Declarative description of an agent.

    The mother agent reads this to build its system prompt and settings, so a
    new industry agent is mostly a new profile plus optional extra tools.
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str
    industry: str
    description: str
    version: str = "0.1.0"

    # Industry knowledge layered on top of the mother prompt
    expertise: list[str] = Field(default_factory=list)
    target_audiences: list[str] = Field(default_factory=list)
    key_kpis: list[str] = Field(default_factory=list)
    channels: list[str] = Field(default_factory=list)
    seasonality: list[str] = Field(default_factory=list)
    guardrails: list[str] = Field(default_factory=list)

    # Runtime settings
    language: str = "pl"
    model: str = "claude-opus-5-5"
    effort: Effort = Effort.high
    max_tokens: int = 16000
    max_iterations: int = 12
    web_search: bool = True

    task_templates: list[TaskTemplate] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


class TaskContext(BaseModel):
    """Business context the user gives with a task (all optional)."""

    brand: str | None = None
    market: str | None = None
    horizon: str | None = None
    budget: str | None = None
    goals: list[str] = Field(default_factory=list)
    notes: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class AgentTask(BaseModel):
    query: str = Field(min_length=3)
    context: TaskContext = Field(default_factory=TaskContext)
    # Who asked: filled by the API layer once auth exists
    user_id: str | None = None


# ---------------------------------------------------------------------------
# Output (the agent's final, structured answer)
# ---------------------------------------------------------------------------


Priority = Literal["high", "medium", "low"]
Confidence = Literal["high", "medium", "low"]


class Trend(BaseModel):
    name: str
    direction: Literal["rising", "stable", "declining", "emerging"]
    evidence: str
    confidence: Confidence


class Insight(BaseModel):
    title: str
    detail: str


class Recommendation(BaseModel):
    title: str
    rationale: str
    actions: list[str]
    priority: Priority
    confidence: Confidence
    kpis: list[str]
    timeframe: str


class Risk(BaseModel):
    risk: str
    mitigation: str


class Source(BaseModel):
    title: str
    url: str


class AgentReport(BaseModel):
    summary: str
    trends: list[Trend]
    insights: list[Insight]
    recommendations: list[Recommendation]
    risks: list[Risk]
    sources: list[Source]
    assumptions: list[str]


# ---------------------------------------------------------------------------
# Run record + events (for the GUI timeline, logs, billing later)
# ---------------------------------------------------------------------------


class EventType(str, Enum):
    run_started = "run_started"
    model_turn = "model_turn"
    tool_call = "tool_call"
    tool_result = "tool_result"
    server_tool = "server_tool"
    run_finished = "run_finished"
    run_failed = "run_failed"


class AgentEvent(BaseModel):
    type: EventType
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Usage(BaseModel):
    """Token and tool counters, summed over all model turns of a run."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    web_search_requests: int = 0
    model_turns: int = 0

    def add(self, other: "Usage") -> None:
        for name in type(self).model_fields:
            setattr(self, name, getattr(self, name) + getattr(other, name))


class RunStatus(str, Enum):
    succeeded = "succeeded"
    failed = "failed"


class AgentRun(BaseModel):
    id: str
    agent_id: str
    agent_version: str
    provider: str
    status: RunStatus
    task: AgentTask
    report: AgentReport | None = None
    error: str | None = None
    events: list[AgentEvent] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    started_at: datetime
    finished_at: datetime | None = None
