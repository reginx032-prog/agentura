from fastapi.testclient import TestClient

from agentcore.llm import FakeProvider
from webapi.app import create_app


def client() -> TestClient:
    return TestClient(create_app(provider=FakeProvider()))


def test_health_and_agents():
    c = client()
    assert c.get("/api/health").json() == {"status": "ok", "provider": "demo"}
    agents = c.get("/api/agents").json()
    assert any(a["id"] == "ecommerce-fashion" for a in agents)


def test_run_and_history():
    c = client()
    res = c.post("/api/agents/ecommerce-fashion/runs", json={"query": "Plan na sezon"})
    assert res.status_code == 200
    run = res.json()
    assert run["status"] == "succeeded"
    assert run["task"]["user_id"] == "anonymous"
    assert c.get(f"/api/runs/{run['id']}").json()["id"] == run["id"]
    assert [r["id"] for r in c.get("/api/runs").json()] == [run["id"]]


def test_errors():
    c = client()
    assert c.post("/api/agents/nope/runs", json={"query": "abc"}).status_code == 404
    assert c.post("/api/agents/ecommerce-fashion/runs", json={"query": ""}).status_code == 422
    assert c.get("/api/runs/missing").status_code == 404


def test_gui_is_served():
    c = client()
    assert "Agent Platform" in c.get("/").text
