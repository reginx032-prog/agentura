// #/analiza: agents, run history, the task form and the run result.
//
// A run is one long POST (2-4 min with the real model). Its state lives at
// module level, so the user can switch views while it runs; when it finishes
// the result is shown only if the user is still waiting for it, otherwise
// they get a link (we never replace a report they opened in the meantime).

import {
  clearInvalidOnInput,
  errorText,
  esc,
  flagField,
  fmtClock,
  fmtDateTime,
  fmtNumber,
  setStatus,
  shorten,
  validateForm,
} from "./util.js";
import { renderPendingHtml, renderRunHtml } from "./report.js";

const PAID_CONFIRM = "Analiza z prawdziwym modelem trwa 2–4 min i kosztuje ok. 0,4–0,8 USD. Uruchomić?";
const MAX_DATA_CHARS = 100000;
const MAX_GOALS = 10;
const MAX_GOAL_CHARS = 300;
const RUN_CACHE_SIZE = 12;

// ---------------------------------------------------------------- module state
// Survives navigation between views; reset() clears it on sign-out so the
// next user of this browser never sees it.

let appCtx = null;
let draft = {}; // form values by field name
let selectedAgentId = null;
let pending = null; // { agentId, agentName, task, startedAt }
let display = { kind: "empty" }; // what the result area shows: empty | pending | run
let view = null; // the mounted view, if any
const runCache = new Map();

export function reset() {
  draft = {};
  selectedAgentId = null;
  pending = null;
  display = { kind: "empty" };
  view = null;
  runCache.clear();
}

function cacheRun(run) {
  runCache.delete(run.id);
  runCache.set(run.id, run);
  while (runCache.size > RUN_CACHE_SIZE) runCache.delete(runCache.keys().next().value);
}

const runHref = (id) => `#/analiza?run=${encodeURIComponent(id)}`;

function launch(agent, task) {
  const job = { agentId: agent.id, agentName: agent.name, task, startedAt: Date.now() };
  pending = job;
  display = { kind: "pending" };
  view?.showPending({ focus: true });
  appCtx.api.startRun(agent.id, task).then(
    (run) => settle(job, run, null),
    (err) => settle(job, null, err),
  );
}

function settle(job, run, err) {
  if (job !== pending) return; // signed out in the meantime: drop it
  pending = null;
  if (run) {
    cacheRun(run);
    const waiting = display.kind === "pending";
    if (waiting) display = { kind: "run", runId: run.id };
    if (view) {
      view.runFinished(run, waiting);
    } else {
      const ok = run.status === "succeeded";
      appCtx.notify(ok ? "Analiza jest gotowa." : "Analiza zakończyła się błędem.", {
        kind: ok ? "success" : "error",
        link: { href: runHref(run.id), text: "Pokaż wynik" },
      });
    }
  } else {
    if (display.kind === "pending") display = { kind: "empty" };
    if (view) view.runFailed(err);
    else appCtx.notify(`Analiza nie została wykonana: ${errorText(err)}`, { kind: "error" });
  }
}

// ---------------------------------------------------------------- markup

const SKELETON = `
<div class="view analysis">
<header class="view-header">
  <p class="eyebrow">Analiza</p>
  <h1 id="an-title" tabindex="-1">Analiza trendów</h1>
  <p id="an-desc" class="muted"></p>
</header>
<div class="analysis-layout">
  <aside class="sidebar" aria-label="Agenci i historia analiz">
    <h2 id="an-agents-h" class="sidebar-h">Agenci</h2>
    <ul id="an-agents" class="agent-list" aria-labelledby="an-agents-h"></ul>
    <div class="sidebar-row">
      <h2 id="an-history-h" class="sidebar-h">Historia analiz</h2>
      <button type="button" id="an-history-refresh" class="btn-link small">Odśwież<span class="visually-hidden"> historię</span></button>
    </div>
    <ul id="an-history" class="run-list" aria-labelledby="an-history-h"><li class="muted small">Wczytywanie…</li></ul>
  </aside>

  <div class="content">
    <form id="an-form" class="card form" novalidate aria-labelledby="an-form-h">
      <h2 id="an-form-h" class="card-title">Nowa analiza</h2>
      <fieldset id="an-fieldset" class="plain">
        <legend class="visually-hidden">Zadanie i kontekst analizy</legend>
        <div id="an-templates" class="chips" role="group" aria-label="Gotowe zadania"></div>

        <div class="field">
          <label for="an-query">Zadanie</label>
          <textarea id="an-query" name="query" rows="3" required minlength="3" maxlength="4000"
            data-label="Zadanie" aria-describedby="an-query-help"></textarea>
          <p id="an-query-help" class="help">Np. „Jakie trendy rosną w mojej kategorii i jak rozdzielić budżet na I kwartał?”. Gotowe zadania wstawisz przyciskami powyżej.</p>
        </div>

        <div class="grid">
          <div class="field">
            <label for="an-brand">Marka <span class="optional">(opcjonalnie)</span></label>
            <input id="an-brand" name="brand" maxlength="500" autocomplete="off" placeholder="np. Moja Marka" data-label="Marka">
          </div>
          <div class="field">
            <label for="an-market">Rynek <span class="optional">(opcjonalnie)</span></label>
            <input id="an-market" name="market" maxlength="500" autocomplete="off" placeholder="np. Polska, online" data-label="Rynek">
          </div>
          <div class="field">
            <label for="an-budget">Budżet <span class="optional">(opcjonalnie)</span></label>
            <input id="an-budget" name="budget" maxlength="500" autocomplete="off" placeholder="np. 20 000 PLN / mies." data-label="Budżet">
          </div>
          <div class="field">
            <label for="an-horizon-mode">Horyzont</label>
            <select id="an-horizon-mode" name="horizon_mode">
              <option value="1">1 miesiąc</option>
              <option value="3" selected>3 miesiące</option>
              <option value="6">6 miesięcy</option>
              <option value="12">12 miesięcy</option>
              <option value="custom">Własny zakres dat</option>
              <option value="none">Bez określenia (agent dobierze)</option>
            </select>
          </div>
        </div>

        <div id="an-range" class="grid" hidden>
          <div class="field">
            <label for="an-start">Początek horyzontu</label>
            <input id="an-start" name="horizon_start" type="date" data-label="Początek horyzontu">
          </div>
          <div class="field">
            <label for="an-end">Koniec horyzontu</label>
            <input id="an-end" name="horizon_end" type="date" data-label="Koniec horyzontu">
          </div>
        </div>

        <div class="field">
          <label for="an-goals">Cele <span class="optional">(opcjonalnie)</span></label>
          <input id="an-goals" name="goals" maxlength="3300" autocomplete="off" data-label="Cele"
            aria-describedby="an-goals-help" placeholder="np. więcej sprzedaży online; niższy koszt pozyskania klienta">
          <p id="an-goals-help" class="help">Oddziel cele średnikami (najwyżej 10).</p>
        </div>

        <div class="field">
          <label for="an-notes">Uwagi <span class="optional">(opcjonalnie)</span></label>
          <textarea id="an-notes" name="notes" rows="2" maxlength="2000" data-label="Uwagi"
            placeholder="Cokolwiek, co agent powinien wiedzieć"></textarea>
        </div>

        <details id="an-advanced" class="advanced">
          <summary>Opcje zaawansowane</summary>
          <div class="field">
            <label for="an-horizon-text">Horyzont opisowo</label>
            <input id="an-horizon-text" name="horizon" maxlength="500" autocomplete="off" data-label="Horyzont opisowo"
              aria-describedby="an-horizon-text-help" placeholder="np. sezon wiosna–lato 2027">
            <p id="an-horizon-text-help" class="help">Agent użyje opisu, gdy w polu „Horyzont” wybierzesz „Bez określenia”.</p>
            <p id="an-horizon-text-warn" class="help warn" hidden>Ten opis zostanie pominięty, bo wybrano konkretny horyzont.</p>
          </div>
          <div class="field">
            <label for="an-data">Dane (JSON)</label>
            <textarea id="an-data" name="data" rows="5" spellcheck="false" class="mono" data-label="Dane (JSON)"
              aria-describedby="an-data-help"
              placeholder='{"series": [{"period": "2026-09", "value": 120}, {"period": "2026-10", "value": 150}]}'></textarea>
            <p id="an-data-help" class="help">Obiekt JSON, np. miesięczna sprzedaż. Agent zapamięta te dane, aby nie pytać o nie ponownie (możesz je usunąć w zakładce Pamięć).</p>
          </div>
        </details>
      </fieldset>

      <div class="actions">
        <button id="an-submit" type="submit" class="btn btn-primary">Uruchom analizę</button>
        <span id="an-timer" class="timer" aria-hidden="true" hidden></span>
      </div>
      <p id="an-status" class="status" role="status" aria-live="polite"></p>
    </form>

    <div id="an-banner" class="banner-area" role="status" aria-live="polite"></div>
    <div id="an-result" class="result"></div>
  </div>
</div>
</div>`;

// ---------------------------------------------------------------- view

export function mount(container, ctx, params) {
  appCtx = ctx;
  container.innerHTML = SKELETON;
  const $ = (id) => container.querySelector(`#${id}`);
  const refs = {
    agents: $("an-agents"),
    history: $("an-history"),
    historyRefresh: $("an-history-refresh"),
    title: $("an-title"),
    desc: $("an-desc"),
    form: $("an-form"),
    fieldset: $("an-fieldset"),
    templates: $("an-templates"),
    mode: $("an-horizon-mode"),
    range: $("an-range"),
    horizonWarn: $("an-horizon-text-warn"),
    advanced: $("an-advanced"),
    submit: $("an-submit"),
    timer: $("an-timer"),
    status: $("an-status"),
    banner: $("an-banner"),
    result: $("an-result"),
  };
  const field = (name) => refs.form.elements.namedItem(name);

  let alive = true;
  let agents = [];
  let runs = null;
  let timerId = null;
  let loadToken = 0;

  // ------------------------------------------------------------ helpers

  const agentById = (id) => agents.find((a) => a.id === id);
  const agentName = (id) => agentById(id)?.name || id || "Agent";
  const currentAgent = () => agentById(selectedAgentId);

  function syncHorizon() {
    const mode = refs.mode.value;
    refs.range.hidden = mode !== "custom";
    refs.horizonWarn.hidden = mode === "none" || !field("horizon").value.trim();
  }

  function restoreDraft() {
    for (const [name, value] of Object.entries(draft)) {
      const el = field(name);
      if (el && typeof value === "string") el.value = value;
    }
    if ((draft.horizon || "").trim() || (draft.data || "").trim()) refs.advanced.open = true;
    syncHorizon();
  }

  function setBusy(busy) {
    refs.fieldset.disabled = busy;
    refs.submit.disabled = busy;
    refs.submit.textContent = busy ? "Analiza w toku…" : "Uruchom analizę";
    refs.form.setAttribute("aria-busy", busy ? "true" : "false");
    for (const b of refs.agents.querySelectorAll("button")) b.disabled = busy;
  }

  function tick() {
    if (pending) refs.timer.textContent = `Czas: ${fmtClock(Date.now() - pending.startedAt)}`;
  }

  function startTimer() {
    stopTimer();
    refs.timer.hidden = false;
    tick();
    timerId = setInterval(tick, 1000);
  }

  function stopTimer() {
    if (timerId) clearInterval(timerId);
    timerId = null;
    refs.timer.hidden = true;
  }

  function clearBanner() {
    refs.banner.replaceChildren();
  }

  function showBanner(run) {
    const ok = run.status === "succeeded";
    const box = document.createElement("div");
    box.className = `banner ${ok ? "banner-success" : "banner-error"}`;
    const text = document.createElement("p");
    text.textContent = ok
      ? "Nowa analiza jest gotowa. Nie zmieniliśmy raportu, który teraz przeglądasz. "
      : "Nowa analiza zakończyła się błędem. ";
    const link = document.createElement("a");
    link.href = runHref(run.id);
    link.textContent = ok ? "Pokaż nowy wynik" : "Pokaż szczegóły";
    text.append(link);
    const close = document.createElement("button");
    close.type = "button";
    close.className = "btn-link small";
    close.textContent = "Zamknij";
    close.addEventListener("click", clearBanner);
    box.append(text, close);
    refs.banner.replaceChildren(box);
  }

  // ------------------------------------------------------------ agents

  function renderAgents() {
    if (!agents.length) {
      refs.agents.innerHTML = `<li class="muted small">Brak dostępnych agentów.</li>`;
      return;
    }
    refs.agents.innerHTML = agents
      .map(
        (a) => `<li><button type="button" class="agent-btn" data-agent="${esc(a.id)}"
          aria-pressed="${a.id === selectedAgentId ? "true" : "false"}"${pending ? " disabled" : ""}>
          <span class="agent-name">${esc(a.name)}</span>
          <span class="agent-industry">${esc(a.industry)}</span></button></li>`,
      )
      .join("");
  }

  function selectAgent(id) {
    const agent = agentById(id) || agents[0];
    if (!agent) return;
    selectedAgentId = agent.id;
    renderAgents();
    refs.title.textContent = agent.name;
    refs.desc.textContent = agent.description || "";
    const templates = Array.isArray(agent.task_templates) ? agent.task_templates : [];
    refs.templates.hidden = !templates.length;
    refs.templates.innerHTML = templates
      .map((t, i) => `<button type="button" class="chip" data-template="${i}">${esc(t.label)}</button>`)
      .join("");
  }

  // ------------------------------------------------------------ history

  function markHistory() {
    const current = display.kind === "run" ? display.runId : null;
    for (const a of refs.history.querySelectorAll("a[data-run]")) {
      if (a.dataset.run === current) a.setAttribute("aria-current", "true");
      else a.removeAttribute("aria-current");
    }
  }

  function renderHistory() {
    if (!runs) return;
    if (!runs.length) {
      refs.history.innerHTML = `<li class="muted small">Brak analiz. Uruchom pierwszą.</li>`;
      return;
    }
    const many = agents.length > 1;
    refs.history.innerHTML = runs
      .map((r) => {
        const ok = r.status === "succeeded";
        const meta = [fmtDateTime(r.started_at)];
        if (many) meta.push(agentName(r.agent_id));
        return `<li><a href="${esc(runHref(r.id))}" data-run="${esc(r.id)}" title="${esc(r.query)}">
          <span class="run-q">${esc(shorten(r.query, 80))}</span>
          <span class="run-meta">${esc(meta.join(" · "))} · <span class="${ok ? "run-ok" : "run-err"}">${ok ? "gotowa" : "błąd"}</span></span>
        </a></li>`;
      })
      .join("");
    markHistory();
  }

  async function refreshHistory() {
    try {
      const list = await ctx.api.runs();
      if (!alive) return;
      runs = Array.isArray(list) ? list : [];
      renderHistory();
    } catch (err) {
      if (!alive) return;
      refs.history.innerHTML = `<li class="status is-error small">${esc(errorText(err))}</li>`;
    }
  }

  // ------------------------------------------------------------ result area

  function showEmpty() {
    refs.result.replaceChildren();
    refs.result.removeAttribute("aria-busy");
  }

  function showRun(run, { focus = false } = {}) {
    refs.result.innerHTML = renderRunHtml(run, agentName(run.agent_id));
    refs.result.removeAttribute("aria-busy");
    markHistory();
    if (focus) refs.result.querySelector("#an-result-title")?.focus();
  }

  async function openRun(id, { focus = false } = {}) {
    display = { kind: "run", runId: id };
    markHistory();
    const banner = refs.banner.querySelector("a");
    if (banner && banner.getAttribute("href") === runHref(id)) clearBanner();
    const token = ++loadToken;
    const cached = runCache.get(id);
    if (cached) {
      showRun(cached, { focus });
      return;
    }
    refs.result.setAttribute("aria-busy", "true");
    refs.result.innerHTML = `<p class="muted">Wczytywanie analizy…</p>`;
    try {
      const run = await ctx.api.run(id);
      cacheRun(run);
      if (!alive || token !== loadToken) return;
      showRun(run, { focus });
    } catch (err) {
      if (!alive || token !== loadToken) return;
      refs.result.removeAttribute("aria-busy");
      refs.result.innerHTML = `<section class="card"><h2 id="an-result-title" tabindex="-1">Nie można wyświetlić analizy</h2>
        <p class="status is-error">${esc(errorText(err))}</p></section>`;
      if (focus) refs.result.querySelector("#an-result-title")?.focus();
    }
  }

  function showPending({ focus = false } = {}) {
    if (!pending) return;
    setBusy(true);
    startTimer();
    clearBanner();
    if (display.kind === "pending") {
      refs.result.setAttribute("aria-busy", "true");
      refs.result.innerHTML = renderPendingHtml(pending, ctx.isPaidProvider());
      // The focused submit button was just disabled: keep keyboard users oriented.
      if (focus) refs.result.querySelector("#an-result-title")?.focus();
    }
    setStatus(
      refs.status,
      ctx.isPaidProvider()
        ? "Agent pracuje… Analiza z prawdziwym modelem trwa zwykle 2–4 minuty."
        : "Agent pracuje… (tryb demo)",
    );
  }

  // ------------------------------------------------------------ form

  function fieldError(name, message) {
    const err = new Error(message);
    err.field = name;
    return err;
  }

  function jsonErrorText(err) {
    const msg = String(err?.message || "");
    const lc = /line (\d+) column (\d+)/i.exec(msg);
    if (lc) return ` (wiersz ${lc[1]}, kolumna ${lc[2]})`;
    const pos = /position (\d+)/i.exec(msg);
    return pos ? ` (znak ${Number(pos[1]) + 1})` : "";
  }

  function readTask() {
    const text = (name) => field(name).value.trim();
    const query = text("query");
    if (query.length < 3) throw fieldError("query", "Zadanie musi mieć co najmniej 3 znaki.");

    const context = {};
    for (const key of ["brand", "market", "budget", "notes"]) {
      const value = text(key);
      if (value) context[key] = value;
    }

    const mode = refs.mode.value;
    if (mode === "custom") {
      const start = field("horizon_start").value;
      const end = field("horizon_end").value;
      if (!start) throw fieldError("horizon_start", "Podaj początek własnego zakresu horyzontu.");
      if (!end) throw fieldError("horizon_end", "Podaj koniec własnego zakresu horyzontu.");
      if (start > end) throw fieldError("horizon_end", "Koniec horyzontu musi przypadać po jego początku.");
      context.horizon_start = start;
      context.horizon_end = end;
    } else if (mode === "none") {
      const described = text("horizon");
      if (described) context.horizon = described;
    } else {
      context.horizon_months = Number(mode);
    }

    const goals = text("goals")
      .split(";")
      .map((g) => g.trim())
      .filter(Boolean);
    if (goals.length > MAX_GOALS) throw fieldError("goals", `Podaj najwyżej ${MAX_GOALS} celów (oddzielonych średnikami).`);
    if (goals.some((g) => g.length > MAX_GOAL_CHARS)) {
      throw fieldError("goals", `Każdy cel może mieć najwyżej ${MAX_GOAL_CHARS} znaków.`);
    }
    if (goals.length) context.goals = goals;

    const raw = text("data");
    if (raw) {
      let data;
      try {
        data = JSON.parse(raw);
      } catch (err) {
        throw fieldError("data", `Niepoprawny JSON w polu „Dane”${jsonErrorText(err)}. Sprawdź cudzysłowy, przecinki i nawiasy.`);
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        throw fieldError("data", 'Pole „Dane” musi zawierać obiekt JSON, np. {"series": [...]}.');
      }
      if (JSON.stringify(data).length > MAX_DATA_CHARS) {
        throw fieldError("data", `Dane są za duże (najwyżej ${fmtNumber(MAX_DATA_CHARS)} znaków).`);
      }
      context.data = data;
    }
    return { query, context };
  }

  function onSubmit(event) {
    event.preventDefault();
    if (pending) return;
    const agent = currentAgent();
    if (!agent) {
      setStatus(refs.status, "Brak dostępnego agenta. Odśwież stronę.", "error");
      return;
    }
    const problem = validateForm(refs.form);
    if (problem) {
      setStatus(refs.status, problem.message, "error");
      flagField(problem.el);
      return;
    }
    let task;
    try {
      task = readTask();
    } catch (err) {
      setStatus(refs.status, err.message, "error");
      if (err.field) flagField(field(err.field));
      return;
    }
    if (ctx.isPaidProvider() && !window.confirm(PAID_CONFIRM)) {
      setStatus(refs.status, "Nie uruchomiono analizy.");
      return;
    }
    launch(agent, task);
  }

  // Enter in a single-line field must not start a paid run by accident.
  refs.form.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing) return;
    const t = e.target;
    if (t instanceof HTMLInputElement && !["submit", "button", "checkbox", "radio"].includes(t.type)) {
      e.preventDefault();
    }
  });
  refs.form.addEventListener("submit", onSubmit);
  refs.form.addEventListener("input", (e) => {
    const t = e.target;
    if (t.name && t.name !== "horizon_mode") draft[t.name] = t.value;
    if (t.name === "horizon") syncHorizon();
  });
  refs.form.addEventListener("change", (e) => {
    const t = e.target;
    if (t.name) draft[t.name] = t.value;
    if (t === refs.mode) syncHorizon();
  });
  clearInvalidOnInput(refs.form);

  refs.templates.addEventListener("click", (e) => {
    const chip = e.target.closest("button[data-template]");
    const template = chip && currentAgent()?.task_templates?.[Number(chip.dataset.template)];
    if (!template) return;
    const query = field("query");
    query.value = template.query;
    query.removeAttribute("aria-invalid");
    draft.query = template.query;
    query.focus();
  });

  refs.agents.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-agent]");
    if (button && !pending) selectAgent(button.dataset.agent);
  });

  refs.historyRefresh.addEventListener("click", () => refreshHistory());

  // ------------------------------------------------------------ lifecycle

  const instance = {
    update(next) {
      const id = next.get("run");
      if (id) openRun(id, { focus: true });
    },
    unmount() {
      alive = false;
      stopTimer();
      if (view === instance) view = null;
    },
    showPending,
    runFinished(run, waiting) {
      stopTimer();
      setBusy(false);
      refreshHistory();
      const ok = run.status === "succeeded";
      if (waiting) {
        const active = document.activeElement;
        const moveFocus = !active || active === document.body || refs.form.contains(active) || refs.result.contains(active);
        showRun(run, { focus: moveFocus });
        history.replaceState(null, "", runHref(run.id));
        setStatus(
          refs.status,
          ok ? "Analiza zakończona. Wynik poniżej." : "Analiza zakończyła się błędem. Szczegóły poniżej.",
          ok ? "success" : "error",
        );
      } else {
        setStatus(refs.status, "");
        showBanner(run);
      }
    },
    runFailed(err) {
      stopTimer();
      setBusy(false);
      // The pending card (where focus was moved) disappears: keep keyboard users in the form
      const clearing = display.kind === "empty";
      const active = document.activeElement;
      const focusLost = !active || active === document.body || (clearing && refs.result.contains(active));
      if (clearing) showEmpty();
      let message = `Nie udało się wykonać analizy: ${errorText(err)}`;
      if (!err?.status || err.status >= 500) {
        message += " Jeśli analiza zdążyła się zakończyć, znajdziesz ją w historii.";
      }
      setStatus(refs.status, message, "error");
      if (focusLost) refs.submit.focus();
      refreshHistory();
    },
  };
  view = instance;

  restoreDraft();
  if (pending) showPending();

  ctx
    .agents()
    .then((list) => {
      if (!alive) return;
      agents = Array.isArray(list) ? list : [];
      if (!agents.length) {
        refs.title.textContent = "Brak agentów";
        refs.desc.textContent = "Na serwerze nie ma jeszcze żadnego agenta.";
        refs.fieldset.disabled = true;
        refs.submit.disabled = true;
        renderAgents();
        return;
      }
      selectAgent(pending?.agentId || selectedAgentId || agents[0].id);
      renderHistory();
    })
    .catch((err) => {
      if (!alive) return;
      setStatus(refs.status, `Nie udało się wczytać agentów: ${errorText(err)}`, "error");
    })
    .finally(() => {
      if (!alive) return;
      const requested = params.get("run");
      if (requested) openRun(requested);
      else if (display.kind === "run") openRun(display.runId);
      else if (display.kind !== "pending") showEmpty();
      // (a pending run was already shown by showPending() above)
    });
  refreshHistory();

  return instance;
}
