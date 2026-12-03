"""Agents, runs, the sources an agent uses, and the user's agent memory."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from agentcore import AgentProfile, AgentRun, AgentTask, RunSummary
from agentcore.sources import SourceInfo
from auth import PublicUser
from storage.orm import utcnow

from ..deps import AuthContext, current_user, get_services, require_csrf
from ..services import RunBusy, Services

router = APIRouter(prefix="/api", tags=["agents"])


class AgentSummary(BaseModel):
    id: str
    name: str
    industry: str
    description: str
    version: str
    task_templates: list[dict]

    @classmethod
    def of(cls, p: AgentProfile) -> "AgentSummary":
        return cls(
            id=p.id,
            name=p.name,
            industry=p.industry,
            description=p.description,
            version=p.version,
            task_templates=[t.model_dump() for t in p.task_templates],
        )


class MemoryView(BaseModel):
    id: str
    agent_id: str
    brand: str | None
    kind: str
    topic: str
    content: str
    source_urls: list[str]
    created_at: datetime


def _check_run_allowed(services: Services, user: PublicUser) -> None:
    """Who may spend model budget, and how much (before any slot is taken)."""
    s = services.settings
    paid = services.provider.name != "demo"
    if paid and s.effective_run_access == "admins" and not (user.is_admin or user.plan != "free"):
        raise HTTPException(403, "Analizy z prawdziwym modelem są dostępne dla administratorów i płatnych planów.")
    day_ago = utcnow() - timedelta(days=1)
    if services.runs.count_since(day_ago, user.id) >= s.max_runs_per_user_per_day:
        raise HTTPException(
            429,
            f"Wykorzystano dzienny limit analiz ({s.max_runs_per_user_per_day}). Spróbuj ponownie później.",
            headers={"Retry-After": "3600"},
        )
    if services.runs.count_since(day_ago, all_users=True) >= s.max_runs_per_day:
        raise HTTPException(
            429, "Dzienny limit analiz na platformie został wyczerpany. Spróbuj później.", headers={"Retry-After": "3600"}
        )


def _agent_cls(services: Services, agent_id: str):
    cls = services.agents.get(agent_id)
    if cls is None:
        raise HTTPException(404, "Nie ma takiego agenta.")
    return cls


@router.get("/agents", response_model=list[AgentSummary])
def list_agents(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    return [AgentSummary.of(p) for p in services.agents.profiles()]


@router.get("/agents/{agent_id}/sources")
def agent_sources(
    agent_id: str, user: PublicUser = Depends(current_user), services: Services = Depends(get_services)
) -> list[dict[str, Any]]:
    """Every source this agent would use for this user, with its status and origin.

    origin: "base" (inherited from the mother), "industry" (added by the agent's
    industry class) or "user" (the user's own source). Serialized per source so
    account sources keep their extra fields (credential_fields,
    missing_credentials, ...); stored values never appear.
    """
    agent = services.agent_for(_agent_cls(services, agent_id))
    infos: list[SourceInfo] = agent.source_infos(user.id)
    return [info.model_dump(mode="json") for info in infos]


@router.post("/agents/{agent_id}/runs", response_model=AgentRun)
def run_agent(
    agent_id: str,
    task: AgentTask,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    cls = _agent_cls(services, agent_id)
    _check_run_allowed(services, auth.user)
    task = task.model_copy(update={"user_id": auth.user.id})
    try:
        with services.run_slots.acquire(auth.user.id):
            run = services.agent_for(cls).run(task)
    except RunBusy as e:
        raise HTTPException(429, str(e)) from None
    services.runs.save(run)
    return run


@router.get("/runs", response_model=list[RunSummary])
def list_runs(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    return services.runs.list_summaries(user.id)


@router.get("/runs/{run_id}", response_model=AgentRun)
def get_run(run_id: str, user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    run = services.runs.get(run_id, user.id)
    if run is None:
        raise HTTPException(404, "Nie ma takiego uruchomienia.")
    return run


@router.get("/memory", response_model=list[MemoryView])
def list_memory(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    """What the agents remember about this user (so it can be checked and corrected)."""
    return [
        MemoryView(
            id=i.id,
            agent_id=i.agent_id,
            brand=i.brand,
            kind=i.kind.value,
            topic=i.topic,
            content=i.content if len(i.content) <= 4000 else i.content[:4000] + "…",
            source_urls=i.source_urls,
            created_at=i.created_at,
        )
        for i in services.memory.list_items(user.id)
    ]


@router.delete("/memory/{item_id}", status_code=204)
def delete_memory(item_id: str, auth: AuthContext = Depends(require_csrf), services: Services = Depends(get_services)):
    if not services.memory.delete(item_id, auth.user.id):
        raise HTTPException(404, "Nie ma takiego wpisu.")
    return Response(status_code=204)
