// #/pamiec: what the agents remember about this user, with deletion.

import { MEMORY_KIND, errorText, esc, extLink, fmtDateTime, fmtNumber, label, plural, setStatus, token } from "./util.js";

const SKELETON = `
<div class="view narrow">
  <header class="view-header">
    <p class="eyebrow">Pamięć</p>
    <h1 id="mem-title" tabindex="-1">Pamięć agentów</h1>
    <p class="muted">Fakty, wnioski, założenia i Twoje dane, które agenci zapamiętali z analiz i wykorzystują w kolejnych.
      Usuń wpisy nieaktualne lub błędne: agent przestanie z nich korzystać.</p>
  </header>
  <div class="toolbar">
    <div class="field inline">
      <label for="mem-kind">Rodzaj</label>
      <select id="mem-kind">
        <option value="">Wszystkie</option>
        <option value="fact">Fakty</option>
        <option value="conclusion">Wnioski</option>
        <option value="assumption">Założenia</option>
        <option value="user_data">Dane klienta</option>
      </select>
    </div>
    <p id="mem-count" class="muted small"></p>
  </div>
  <p id="mem-status" class="status" role="status" aria-live="polite"></p>
  <ul id="mem-list" class="mem-list" aria-busy="true"><li class="muted">Wczytywanie…</li></ul>
</div>`;

function prettyContent(text) {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return String(text ?? "");
  }
}

export function mount(container, ctx) {
  container.innerHTML = SKELETON;
  const list = container.querySelector("#mem-list");
  const kindSelect = container.querySelector("#mem-kind");
  const count = container.querySelector("#mem-count");
  const status = container.querySelector("#mem-status");
  let alive = true;
  let items = [];
  let agentNames = new Map();

  function itemHtml(m) {
    const meta = [agentNames.get(m.agent_id) || m.agent_id];
    if (m.brand) meta.push(`marka: ${m.brand}`);
    meta.push(fmtDateTime(m.created_at));
    const content =
      m.kind === "user_data"
        ? `<details><summary>Pokaż dane (${esc(fmtNumber(String(m.content ?? "").length))} ${plural(String(m.content ?? "").length, "znak", "znaki", "znaków")})</summary>
             <pre class="code">${esc(prettyContent(m.content))}</pre></details>`
        : `<p class="pre-line">${esc(m.content)}</p>`;
    const urls = Array.isArray(m.source_urls) ? m.source_urls : [];
    const sources = urls.length
      ? `<p class="sublabel">Źródła</p><ul class="bullets small">${urls.map((u) => `<li class="break">${extLink(u, u)}</li>`).join("")}</ul>`
      : "";
    return `<li class="card mem-item" data-id="${esc(m.id)}">
      <div class="meta">
        <span class="tag kind-${token(m.kind)}">${esc(label(MEMORY_KIND, m.kind))}</span>
        <span class="muted small">${esc(meta.join(" · "))}</span>
      </div>
      <h2 class="mem-topic">${esc(m.topic)}</h2>
      ${content}
      ${sources}
      <div class="actions">
        <button type="button" class="btn btn-danger btn-small" data-delete="${esc(m.id)}">Usuń<span class="visually-hidden"> wpis: ${esc(m.topic)}</span></button>
      </div>
    </li>`;
  }

  function render() {
    const kind = kindSelect.value;
    const shown = kind ? items.filter((m) => m.kind === kind) : items;
    count.textContent = `${shown.length} ${plural(shown.length, "wpis", "wpisy", "wpisów")}`;
    list.removeAttribute("aria-busy");
    if (!shown.length) {
      list.innerHTML = `<li class="muted">${items.length ? "Brak wpisów tego rodzaju." : "Agenci jeszcze niczego nie zapamiętali."}</li>`;
      return;
    }
    list.innerHTML = shown.map(itemHtml).join("");
  }

  async function load() {
    try {
      const [memory, agents] = await Promise.all([ctx.api.memory(), ctx.agents().catch(() => [])]);
      if (!alive) return;
      agentNames = new Map((agents || []).map((a) => [a.id, a.name]));
      items = Array.isArray(memory) ? memory : [];
      render();
    } catch (err) {
      if (!alive) return;
      list.removeAttribute("aria-busy");
      list.innerHTML = "";
      setStatus(status, `Nie udało się wczytać pamięci: ${errorText(err)}`, "error");
    }
  }

  async function remove(button) {
    const id = button.dataset.delete;
    const item = items.find((m) => m.id === id);
    if (!item) return;
    if (!window.confirm(`Usunąć wpis „${item.topic}”? Agent przestanie z niego korzystać. Tej operacji nie można cofnąć.`)) return;
    button.disabled = true;
    try {
      await ctx.api.deleteMemory(id);
      if (!alive) return;
      const next = button.closest("li")?.nextElementSibling?.querySelector("button[data-delete]")?.dataset.delete;
      items = items.filter((m) => m.id !== id);
      render();
      setStatus(status, "Usunięto wpis z pamięci.", "success");
      const target = next && list.querySelector(`button[data-delete="${CSS.escape(next)}"]`);
      (target || container.querySelector("#mem-title")).focus();
    } catch (err) {
      if (!alive) return;
      button.disabled = false;
      setStatus(status, `Nie udało się usunąć wpisu: ${errorText(err)}`, "error");
    }
  }

  kindSelect.addEventListener("change", render);
  list.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-delete]");
    if (button) remove(button);
  });

  load();
  return {
    unmount() {
      alive = false;
    },
  };
}
