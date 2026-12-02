import { api } from "./api.js";

const $ = (id) => document.getElementById(id);
const state = { agents: [], agent: null };

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const LABELS = {
  high: "wysoki", medium: "średni", low: "niski",
  rising: "rośnie", stable: "stabilny", declining: "spada", emerging: "wschodzący",
};
// URLs come from the model (and indirectly from web pages it read):
// only http(s) may become a link, never javascript: or data:.
const safeUrl = (u) => {
  try {
    const url = new URL(String(u));
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
};

const tag = (value, prefix = "") =>
  `<span class="tag ${esc(value)}">${esc(prefix)}${esc(LABELS[value] ?? value)}</span>`;

// ---------------------------------------------------------------- sidebar

function renderAgents() {
  $("agent-list").innerHTML = state.agents
    .map(
      (a) => `<li><button data-id="${esc(a.id)}" class="${state.agent?.id === a.id ? "active" : ""}">
        ${esc(a.name)}<small>${esc(a.industry)}</small></button></li>`
    )
    .join("");
  $("agent-list").querySelectorAll("button").forEach((b) =>
    b.addEventListener("click", () => selectAgent(b.dataset.id))
  );
}

async function renderRuns() {
  const runs = await api.runs();
  $("run-list").innerHTML = runs.length
    ? runs
        .map(
          (r) => `<li><button data-id="${esc(r.id)}">${esc(r.task.query.slice(0, 48))}
          <small>${new Date(r.started_at).toLocaleString("pl-PL")} · ${r.status === "succeeded" ? "OK" : "błąd"}</small></button></li>`
        )
        .join("")
    : `<li class="status">Brak analiz</li>`;
  $("run-list").querySelectorAll("button").forEach((b) =>
    b.addEventListener("click", async () => renderRun(await api.run(b.dataset.id)))
  );
}

function selectAgent(id) {
  state.agent = state.agents.find((a) => a.id === id);
  renderAgents();
  const a = state.agent;
  $("agent-header").innerHTML = `<h1>${esc(a.name)}</h1><p>${esc(a.description)}</p>`;
  $("templates").innerHTML = a.task_templates
    .map((t) => `<button type="button" class="chip" data-q="${esc(t.query)}">${esc(t.label)}</button>`)
    .join("");
  $("templates").querySelectorAll(".chip").forEach((c) =>
    c.addEventListener("click", () => ($("query").value = c.dataset.q))
  );
}

// ---------------------------------------------------------------- run

function readTask() {
  let data = {};
  const raw = $("data").value.trim();
  if (raw) data = JSON.parse(raw); // throws -> shown to the user
  const val = (id) => $(id).value.trim() || null;
  return {
    query: $("query").value.trim(),
    context: {
      brand: val("brand"), market: val("market"), horizon: val("horizon"),
      budget: val("budget"), notes: val("notes"), data,
    },
  };
}

async function onSubmit(e) {
  e.preventDefault();
  if (!state.agent) return;
  let task;
  try {
    task = readTask();
  } catch (err) {
    $("status").innerHTML = `<span class="error">Niepoprawny JSON w danych: ${esc(err.message)}</span>`;
    return;
  }
  $("run-btn").disabled = true;
  $("status").textContent = "Agent pracuje… (z prawdziwym modelem to może potrwać kilka minut)";
  $("result").innerHTML = "";
  try {
    const run = await api.startRun(state.agent.id, task);
    renderRun(run);
    $("status").textContent = "";
    renderRuns();
  } catch (err) {
    $("status").innerHTML = `<span class="error">${esc(err.message)}</span>`;
  } finally {
    $("run-btn").disabled = false;
  }
}

// ---------------------------------------------------------------- report

function section(title, body) {
  return body ? `<div class="card result"><h2>${title}</h2>${body}</div>` : "";
}

function list(items, fn) {
  return items?.length ? `<div class="items">${items.map(fn).join("")}</div>` : "";
}

function renderRun(run) {
  const r = run.report;
  const timeline = `<ol class="timeline">${run.events
    .map((ev) => `<li><code>${esc(ev.type)}</code> ${esc(ev.message)}</li>`)
    .join("")}</ol>`;
  const usage = run.usage;
  const seconds = run.finished_at
    ? Math.round((new Date(run.finished_at) - new Date(run.started_at)) / 1000)
    : null;
  const footer = `<p class="status">Agent ${esc(run.agent_id)} v${esc(run.agent_version)} · provider: ${esc(run.provider)}
    · kroki modelu: ${usage.model_turns} · wyszukiwania: ${usage.web_search_requests}
    · tokeny wej.: ${usage.input_tokens} (cache: odczyt ${usage.cache_read_input_tokens}, zapis ${usage.cache_creation_input_tokens})
    · wyj.: ${usage.output_tokens}${seconds !== null ? ` · czas: ${seconds} s` : ""}</p>`;

  if (!r) {
    $("result").innerHTML =
      section("Błąd", `<p class="error">${esc(run.error)}</p>`) + section("Przebieg", timeline);
    return;
  }

  $("result").innerHTML = [
    section("Podsumowanie", `<p class="summary">${esc(r.summary)}</p>`),
    section(
      "Rekomendacje",
      list(
        r.recommendations,
        (x) => `<div class="item"><h3>${esc(x.title)}</h3><p>${esc(x.rationale)}</p>
          <ul>${x.actions.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>
          <div class="meta">${tag(x.priority, "priorytet: ")}${tag(x.confidence, "pewność: ")}
          <span class="tag">${esc(x.timeframe)}</span>${x.kpis.map((k) => `<span class="tag">KPI: ${esc(k)}</span>`).join("")}</div></div>`
      )
    ),
    section(
      "Trendy",
      list(
        r.trends,
        (t) => `<div class="item"><h3>${esc(t.name)}</h3><p>${esc(t.evidence)}</p>
          <div class="meta">${tag(t.direction)}${tag(t.confidence, "pewność: ")}</div></div>`
      )
    ),
    section("Wnioski", list(r.insights, (i) => `<div class="item"><h3>${esc(i.title)}</h3><p>${esc(i.detail)}</p></div>`)),
    section("Ryzyka", list(r.risks, (x) => `<div class="item"><p><strong>${esc(x.risk)}</strong></p><p>${esc(x.mitigation)}</p></div>`)),
    section(
      "Źródła",
      r.sources.length
        ? `<ul>${r.sources
            .map((s) => {
              const href = safeUrl(s.url);
              return href
                ? `<li><a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(s.title)}</a></li>`
                : `<li>${esc(s.title)} <span class="status">(${esc(s.url)})</span></li>`;
            })
            .join("")}</ul>`
        : ""
    ),
    section("Założenia", r.assumptions.length ? `<ul>${r.assumptions.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>` : ""),
    section("Przebieg pracy agenta", timeline + footer),
  ].join("");
}

// ---------------------------------------------------------------- boot

async function boot() {
  const health = await api.health();
  const badge = $("provider-badge");
  if (health.provider === "demo") {
    badge.textContent = "Tryb demo: bez modelu AI";
    badge.classList.add("demo");
  } else {
    badge.textContent = `Model: ${health.provider}`;
    badge.classList.add("live");
  }
  state.agents = await api.agents();
  renderAgents();
  if (state.agents.length) selectAgent(state.agents[0].id);
  $("task-form").addEventListener("submit", onSubmit);
  renderRuns();
}

boot().catch((err) => ($("status").innerHTML = `<span class="error">${esc(err.message)}</span>`));
