// Thin API client. The only place in the GUI that knows URLs, so a future
// frontend (React, mobile) or auth headers change only here.

const BASE = "/api";

async function request(path, options = {}) {
  const res = await fetch(BASE + path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail ?? detail; } catch {}
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return res.json();
}

export const api = {
  health: () => request("/health"),
  agents: () => request("/agents"),
  runs: () => request("/runs"),
  run: (id) => request(`/runs/${id}`),
  startRun: (agentId, task) =>
    request(`/agents/${agentId}/runs`, { method: "POST", body: JSON.stringify(task) }),
};
