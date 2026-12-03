// #/konto: account details, password change and active sessions.

import {
  clearInvalidOnInput,
  errorText,
  esc,
  flagField,
  fmtDateTime,
  label,
  setFormBusy,
  setStatus,
  validateForm,
} from "./util.js";

const PLAN = { free: "bezpłatny" };

const SKELETON = `
<div class="view narrow">
  <header class="view-header">
    <p class="eyebrow">Konto</p>
    <h1 id="acct-title" tabindex="-1">Twoje konto</h1>
  </header>

  <section class="card" aria-labelledby="acct-info-h">
    <h2 id="acct-info-h">Dane konta</h2>
    <dl id="acct-info" class="kv"></dl>
  </section>

  <section class="card" aria-labelledby="acct-pw-h">
    <h2 id="acct-pw-h">Zmiana hasła</h2>
    <form id="acct-pw-form" class="form" novalidate>
      <div class="field">
        <label for="acct-pw-current">Obecne hasło</label>
        <input id="acct-pw-current" name="current_password" type="password" required maxlength="128"
          autocomplete="current-password" data-label="Obecne hasło">
      </div>
      <div class="field">
        <label for="acct-pw-new">Nowe hasło</label>
        <input id="acct-pw-new" name="new_password" type="password" required minlength="12" maxlength="128"
          autocomplete="new-password" data-label="Nowe hasło" aria-describedby="acct-pw-help">
        <p id="acct-pw-help" class="help">Co najmniej 12 znaków. Po zmianie pozostałe sesje zostaną zakończone.</p>
      </div>
      <div class="field">
        <label for="acct-pw-repeat">Powtórz nowe hasło</label>
        <input id="acct-pw-repeat" name="repeat_password" type="password" required maxlength="128"
          autocomplete="new-password" data-label="Powtórz nowe hasło">
      </div>
      <div class="actions">
        <button type="submit" class="btn btn-primary">Zmień hasło</button>
      </div>
      <p id="acct-pw-status" class="status" role="status" aria-live="polite"></p>
    </form>
  </section>

  <section class="card" aria-labelledby="acct-sess-h">
    <div class="section-head">
      <h2 id="acct-sess-h" tabindex="-1">Aktywne sesje</h2>
      <button type="button" id="acct-sess-refresh" class="btn-link small">Odśwież<span class="visually-hidden"> listę sesji</span></button>
    </div>
    <p class="muted small">Urządzenia i przeglądarki, na których zalogowano się na Twoje konto. Wyloguj sesje, których nie rozpoznajesz.</p>
    <p id="acct-sess-status" class="status" role="status" aria-live="polite"></p>
    <ul id="acct-sessions" class="session-list" aria-busy="true"><li class="muted">Wczytywanie…</li></ul>
  </section>

  <section class="card" aria-labelledby="acct-del-h">
    <h2 id="acct-del-h">Usuń konto</h2>
    <p class="muted small">Usuwa konto i wszystkie jego dane: historię analiz, pamięć agentów, własne źródła
      i zapisane klucze. Połączenia z Google i Facebookiem zostaną najpierw odłączone u dostawców.
      Tej operacji nie można cofnąć.</p>
    <form id="acct-del-form" class="form" novalidate>
      <div class="field">
        <label for="acct-del-password">Hasło (potwierdzenie)</label>
        <input id="acct-del-password" name="password" type="password" required maxlength="128"
          autocomplete="current-password" data-label="Hasło">
      </div>
      <div class="actions">
        <button type="submit" class="btn btn-secondary">Usuń konto na zawsze</button>
      </div>
      <p id="acct-del-status" class="status" role="status" aria-live="polite"></p>
    </form>
  </section>
</div>`;

/** A short, readable name for a User-Agent string. */
function describeAgent(ua) {
  if (!ua) return "Nieznane urządzenie";
  let browser = "Przeglądarka";
  if (/Edg\//.test(ua)) browser = "Edge";
  else if (/OPR\//.test(ua)) browser = "Opera";
  else if (/Firefox\//.test(ua)) browser = "Firefox";
  else if (/Chrome\//.test(ua)) browser = "Chrome";
  else if (/Safari\//.test(ua)) browser = "Safari";
  else if (/httpx|curl|requests|okhttp/i.test(ua)) browser = "Program (klient API)";
  let os = "";
  if (/Windows/.test(ua)) os = "Windows";
  else if (/Android/.test(ua)) os = "Android";
  else if (/iPhone|iPad|iOS/.test(ua)) os = "iOS";
  else if (/Mac OS X|Macintosh/.test(ua)) os = "macOS";
  else if (/Linux/.test(ua)) os = "Linux";
  return os ? `${browser}, ${os}` : browser;
}

export function mount(container, ctx) {
  container.innerHTML = SKELETON;
  const $ = (id) => container.querySelector(`#${id}`);
  const info = $("acct-info");
  const form = $("acct-pw-form");
  const pwStatus = $("acct-pw-status");
  const list = $("acct-sessions");
  const sessStatus = $("acct-sess-status");
  let alive = true;
  let sessions = [];

  function renderInfo() {
    const u = ctx.user || {};
    const rows = [
      ["E-mail", u.email],
      ["Imię lub nazwa", u.display_name || "nie podano"],
      ["Plan", label(PLAN, u.plan)],
      ["Rola", u.is_admin ? "administrator" : "użytkownik"],
      ["E-mail potwierdzony", u.email_verified ? "tak" : "nie"],
      ["Konto założone", fmtDateTime(u.created_at)],
    ];
    info.innerHTML = rows.map(([k, v]) => `<div class="kv-row"><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("");
  }

  function renderSessions() {
    list.removeAttribute("aria-busy");
    if (!sessions.length) {
      list.innerHTML = `<li class="muted">Brak aktywnych sesji.</li>`;
      return;
    }
    list.innerHTML = sessions
      .map((s) => {
        const name = describeAgent(s.user_agent);
        return `<li class="session${s.current ? " is-current" : ""}">
          <div class="session-info">
            <p><strong>${esc(name)}</strong> ${s.current ? '<span class="tag tag-ok">ta sesja</span>' : ""}</p>
            <p class="muted small">Adres IP: ${esc(s.ip || "nieznany")} · zalogowano: ${esc(fmtDateTime(s.created_at))} · ostatnia aktywność: ${esc(fmtDateTime(s.last_seen_at))}</p>
            ${s.user_agent ? `<details class="small"><summary>Szczegóły przeglądarki</summary><p class="break">${esc(s.user_agent)}</p></details>` : ""}
          </div>
          <button type="button" class="btn btn-secondary btn-small" data-session="${esc(s.id)}">Wyloguj tę sesję<span class="visually-hidden">: ${esc(name)}${s.current ? " (bieżąca)" : ""}</span></button>
        </li>`;
      })
      .join("");
  }

  async function loadSessions() {
    try {
      const data = await ctx.api.sessions();
      if (!alive) return;
      sessions = Array.isArray(data) ? data : [];
      renderSessions();
    } catch (err) {
      if (!alive) return;
      list.removeAttribute("aria-busy");
      list.innerHTML = "";
      setStatus(sessStatus, `Nie udało się wczytać sesji: ${errorText(err)}`, "error");
    }
  }

  async function revoke(button) {
    const session = sessions.find((s) => s.id === button.dataset.session);
    if (!session) return;
    if (session.current) {
      if (window.confirm("To jest bieżąca sesja: ta przeglądarka zostanie wylogowana. Kontynuować?")) ctx.signOut();
      return;
    }
    if (!window.confirm(`Wylogować sesję „${describeAgent(session.user_agent)}” (IP: ${session.ip || "nieznany"})?`)) return;
    button.disabled = true;
    try {
      await ctx.api.revokeSession(session.id);
      if (!alive) return;
      setStatus(sessStatus, "Sesja została zakończona.", "success");
      await loadSessions();
      $("acct-sess-h").focus();
    } catch (err) {
      if (!alive) return;
      button.disabled = false;
      setStatus(sessStatus, `Nie udało się wylogować sesji: ${errorText(err)}`, "error");
    }
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const problem = validateForm(form);
    if (problem) {
      setStatus(pwStatus, problem.message, "error");
      flagField(problem.el);
      return;
    }
    const current = form.elements.namedItem("current_password");
    const next = form.elements.namedItem("new_password");
    const repeat = form.elements.namedItem("repeat_password");
    if (next.value !== repeat.value) {
      setStatus(pwStatus, "Nowe hasło i jego powtórzenie się różnią.", "error");
      flagField(repeat);
      return;
    }
    setFormBusy(form, true);
    setStatus(pwStatus, "Zmieniam hasło…");
    try {
      const me = await ctx.api.changePassword(current.value, next.value);
      // The server ended every session and opened a new one for this browser
      ctx.setUser(me.user, { renewedSession: true });
      if (!alive) return;
      setFormBusy(form, false);
      form.reset();
      setStatus(pwStatus, "Hasło zostało zmienione. Pozostałe sesje zostały zakończone.", "success");
      renderInfo();
      loadSessions();
    } catch (err) {
      if (!alive) return;
      setFormBusy(form, false); // before flagField(): a disabled field cannot take focus
      setStatus(pwStatus, errorText(err), "error");
      // 403 is also used for CSRF/origin refusals: only "Obecne hasło jest nieprawidłowe." is about the field
      if (err.status === 403 && /hasło/i.test(err.message)) flagField(current);
      else if (err.status === 400) flagField(next);
    }
  });
  clearInvalidOnInput(form);

  const delForm = $("acct-del-form");
  const delStatus = $("acct-del-status");
  delForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const problem = validateForm(delForm);
    if (problem) {
      setStatus(delStatus, problem.message, "error");
      flagField(problem.el);
      return;
    }
    if (!window.confirm("Na pewno usunąć konto i wszystkie jego dane? Tej operacji nie można cofnąć.")) return;
    const password = delForm.elements.namedItem("password");
    setFormBusy(delForm, true);
    setStatus(delStatus, "Usuwam konto…");
    try {
      await ctx.api.deleteAccount(password.value);
      // The server deleted the account and its sessions; return to the sign-in screen
      ctx.accountDeleted();
    } catch (err) {
      if (!alive) return;
      setFormBusy(delForm, false);
      setStatus(delStatus, errorText(err), "error");
      if (err.status === 403 && /hasło/i.test(err.message)) flagField(password);
    }
  });
  clearInvalidOnInput(delForm);

  list.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-session]");
    if (button) revoke(button);
  });
  $("acct-sess-refresh").addEventListener("click", () => {
    setStatus(sessStatus, "");
    loadSessions();
  });

  renderInfo();
  loadSessions();
  return {
    unmount() {
      alive = false;
    },
  };
}
