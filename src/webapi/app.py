"""HTTP API + static GUI.

Run:  .venv\\Scripts\\python -m uvicorn webapi.app:app --app-dir src --reload
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import industry_agents  # noqa: F401  (registers industry agents)
from agentcore import AgentProfile, AgentRegistry, AgentRun, AgentTask, InMemoryStore, MemoryStore
from agentcore import registry as default_registry
from agentcore.llm import LLMProvider, make_provider

from .auth import User, current_user
from .config import Settings
from .storage import InMemoryRunStore, RunStore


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


def create_app(
    settings: Settings | None = None,
    *,
    provider: LLMProvider | None = None,
    agents: AgentRegistry | None = None,
    runs: RunStore | None = None,
    memory: MemoryStore | None = None,
) -> FastAPI:
    settings = settings or Settings()
    provider = provider or make_provider(settings.provider)
    agents = agents or default_registry
    runs = runs or InMemoryRunStore()
    memory = memory or InMemoryStore()

    app = FastAPI(title="Agent Platform", version="0.1.0")
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "provider": provider.name}

    @app.get("/api/agents", response_model=list[AgentSummary])
    def list_agents(user: User = Depends(current_user)):
        return [AgentSummary.of(p) for p in agents.profiles()]

    @app.post("/api/agents/{agent_id}/runs", response_model=AgentRun)
    def run_agent(agent_id: str, task: AgentTask, user: User = Depends(current_user)):
        cls = agents.get(agent_id)
        if cls is None:
            raise HTTPException(404, "Nie ma takiego agenta")
        task = task.model_copy(update={"user_id": user.id})
        # Plan/credit checks for payments will go here.
        run = cls(provider, memory=memory).run(task)
        runs.save(run)
        return run

    @app.get("/api/runs", response_model=list[AgentRun])
    def list_runs(user: User = Depends(current_user)):
        return runs.list_for_user(user.id)

    @app.get("/api/runs/{run_id}", response_model=AgentRun)
    def get_run(run_id: str, user: User = Depends(current_user)):
        run = runs.get(run_id)
        if run is None or run.task.user_id != user.id:
            raise HTTPException(404, "Nie ma takiego uruchomienia")
        return run

    if settings.frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.frontend_dir, html=True), name="frontend")

    return app


app = create_app()
