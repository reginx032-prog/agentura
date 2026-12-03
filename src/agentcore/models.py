"""Domain models shared by every agent, the API layer and the GUI.

Plain Pydantic models with no web or LLM dependencies, so any backend
(DB, queue, billing) can import them safely.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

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

    The mother agent builds its prompt, tools and data sources from this, so
    a new industry agent is mostly a new profile plus optional extras.
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str
    industry: str
    description: str
    version: str = "0.2.0"

    # Industry knowledge layered on top of the mother prompt. These are the
    # profile author's working heuristics, not market data (the prompt says so).
    expertise: list[str] = Field(default_factory=list)
    target_audiences: list[str] = Field(default_factory=list)
    key_kpis: list[str] = Field(default_factory=list)
    channels: list[str] = Field(default_factory=list)
    seasonality: list[str] = Field(default_factory=list)
    unit_economics: list[str] = Field(default_factory=list)
    guardrails: list[str] = Field(default_factory=list)
    # Data the agent should ask for (in data_gaps) when the user did not give it
    required_data: list[str] = Field(default_factory=list)

    # Data sources: None = all of the mother's defaults; a list = only these ids.
    # Sources added by the industry agent (industry_sources) are always on.
    data_sources: list[str] | None = None
    web_search: bool = True
    web_search_max_uses: int = Field(default=10, ge=1, le=30)
    web_fetch: bool = True

    # Runtime settings
    language: str = "pl"
    timezone: str = "Europe/Warsaw"
    model: str = "claude-opus-5-5"
    effort: Effort = Effort.high
    max_tokens: int = 64000
    max_iterations: int = 14
    # Per-run budget: past it the agent must finish its report within 2 turns
    max_run_output_tokens: int = 150_000
    max_run_searches: int = 30
    max_tool_calls_per_turn: int = 20
    max_tool_calls_per_run: int = 80

    task_templates: list[TaskTemplate] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

MAX_DATA_CHARS = 100_000


class TaskContext(BaseModel):
    """Business context the user gives with a task (all optional)."""

    brand: str | None = Field(default=None, max_length=500)
    market: str | None = Field(default=None, max_length=500)
    # Horizon: either explicit dates, or a number of months from today,
    # or free text the model interprets (e.g. "styczeń-czerwiec 2027").
    horizon: str | None = Field(default=None, max_length=500)
    horizon_months: int | None = Field(default=None, ge=1, le=36)
    horizon_start: date | None = None
    horizon_end: date | None = None
    budget: str | None = Field(default=None, max_length=500)
    goals: list[str] = Field(default_factory=list, max_length=10)
    notes: str | None = Field(default=None, max_length=2000)
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("goals")
    @classmethod
    def _short_goals(cls, goals: list[str]) -> list[str]:
        cleaned = [g.strip() for g in goals if g and g.strip()]
        if any(len(g) > 300 for g in cleaned):
            raise ValueError("each goal must be at most 300 characters")
        return cleaned

    @field_validator("data")
    @classmethod
    def _bounded_data(cls, data: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(data, ensure_ascii=False, default=str)) > MAX_DATA_CHARS:
            raise ValueError(f"data is larger than {MAX_DATA_CHARS} characters")
        return data

    @model_validator(mode="after")
    def _consistent_horizon(self) -> "TaskContext":
        if (self.horizon_start is None) != (self.horizon_end is None):
            raise ValueError("horizon_start and horizon_end must be given together")
        if self.horizon_start and self.horizon_end and self.horizon_start > self.horizon_end:
            raise ValueError("horizon_start is after horizon_end")
        return self


class AgentTask(BaseModel):
    query: str = Field(min_length=3, max_length=4000)
    context: TaskContext = Field(default_factory=TaskContext)
    # Who asked: filled by the API layer from the authenticated session
    user_id: str | None = None


# ---------------------------------------------------------------------------
# Output (the agent's final, structured answer)
# ---------------------------------------------------------------------------

Level = Literal["high", "medium", "low"]
EvidenceType = Literal["client_data", "market_data", "interest_data", "media", "vendor"]
SourceKindName = Literal["web", "statistics", "interest", "account", "user_data", "memory"]


class Trend(BaseModel):
    name: str
    direction: Literal["rising", "stable", "declining", "emerging"]
    evidence: str
    evidence_type: EvidenceType
    confidence: Level


class Insight(BaseModel):
    title: str
    detail: str


class Recommendation(BaseModel):
    title: str
    rationale: str
    actions: list[str]
    priority: Level
    confidence: Level
    kpis: list[str]
    timeframe: str
    start_date: date
    end_date: date


class Risk(BaseModel):
    risk: str
    mitigation: str


class Source(BaseModel):
    title: str
    url: str
    kind: SourceKindName
    # Filled by the platform after the report is accepted, never by the model
    verified: bool | None = None
    page_age: str | None = None


class AgentReport(BaseModel):
    summary: str
    horizon_start: date
    horizon_end: date
    trends: list[Trend]
    insights: list[Insight]
    recommendations: list[Recommendation]
    risks: list[Risk]
    sources: list[Source]
    assumptions: list[str]
    data_gaps: list[str]


# ---------------------------------------------------------------------------
# Run record + events (GUI timeline, audit trail, billing later)
# ---------------------------------------------------------------------------


class EventType(str, Enum):
    run_started = "run_started"
    model_turn = "model_turn"
    progress = "progress"  # the model's own short note between tool calls
    tool_call = "tool_call"
    tool_result = "tool_result"
    server_tool = "server_tool"
    report_submitted = "report_submitted"
    report_rejected = "report_rejected"
    notice = "notice"  # a platform notice (budget used up, limits)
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
    reference_date: date | None = None
    report: AgentReport | None = None
    error: str | None = None
    # Problems the platform's own checks found in an accepted report (never written by the model)
    platform_warnings: list[str] = Field(default_factory=list)
    events: list[AgentEvent] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    served_models: list[str] = Field(default_factory=list)
    started_at: datetime
    finished_at: datetime | None = None


class RunSummary(BaseModel):
    """Lightweight row for run lists (no report, no events)."""

    id: str
    agent_id: str
    query: str
    status: RunStatus
    started_at: datetime
    finished_at: datetime | None = None

    @classmethod
    def of(cls, run: AgentRun) -> "RunSummary":
        return cls(
            id=run.id,
            agent_id=run.agent_id,
            query=run.task.query,
            status=run.status,
            started_at=run.started_at,
            finished_at=run.finished_at,
        )
