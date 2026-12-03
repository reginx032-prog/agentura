// App shell: session state, hash router, top bar and global notices.
// Views live in ./views/*.js and render into <main>.

import { api, clearSession, onSessionChanged, onUnauthorized } from "./api.js";
import { CHANNEL_NAME, SIGNED_OUT_NOTICE, createSessionSync } from "./session-sync.js";
import { mountAuth } from "./views/auth.js";
import * as accountView from "./views/account.js";
import * as analysisView from "./views/analysis.js";
import * as memoryView from "./views/memory.js";
import * as sourcesView from "./views/sources.js";
import { errorText } from "./views/util.js";

const APP_NAME = "Agent Platform";
const DEFAULT_ROUTE = "analiza";
const ROUTES = {
  analiza: { title: "Analiza", view: analysisView },
  zrodla: { title: "Źródła danych", view: sourcesView },
  pamiec: { title: "Pamięć agentów", view: memoryView },
  konto: { title: "Konto", view: accountView },
};

const $ = (id) => document.getElementById(id);

const state = { user: null, health: null, agentsPromise: null };
let current = null; // the mounted view: { name, instance }
let previousUserId = null; // who was signed in before the last sign-out (memory only)

// What the views get: the API, the signed-in user and a few shell services.
const ctx = {
  api,
  get user() {
    return state.user;
  },
  get health() {
    return state.health;
  },
  /** Real model (costs money) unless the server says it runs the demo provider. */
  isPaidProvider: () => state.health?.provider !== "demo",
  /** Agents list, fetched once per session. */
  agents() {
    if (!state.agentsPromise) {
      state.agentsPromise = api.agents().catch((err) => {
        state.agentsPromise = null;
        throw err;
      });
    }
    return state.agentsPromise;
  },
  /**
   * Fresh details of the signed-in user (never signs anyone in: ignored after a
   * sign-out or an account switch). renewedSession: the server issued a new
   * session (password change), so the other tabs resync.
   */
  setUser(user, { renewedSession = false } = {}) {
    if (!state.user || !user || state.user.id !== user.id) return;
    state.user = user;
    renderUser();
    if (renewedSession) tellOtherTabs("password");
  },
  notify,
  signOut,
  /** The account was deleted on the server: back to sign-in, other tabs follow. */
  accountDeleted: () => signedOut("Konto zostało usunięte.", { tell: "logout" }),
};

// ---------------------------------------------------------------- notices

/** A dismissible message under the top bar; link must be an internal #/ link. */
function notify(message, { kind = "info", link = null } = {}) {
  const box = document.createElement("div");
  box.className = `notice notice-${kind}`;
  const text = document.createElement("p");
  text.textContent = message;
  if (link && typeof link.href === "string" && link.href.startsWith("#/")) {
    const a = document.createElement("a");
    a.href = link.href;
    a.textContent = link.text;
    a.addEventListener("click", () => box.remove());
    text.append(" ", a);
  }
  const close = document.createElement("button");
  close.type = "button";
  close.className = "btn-link small";
  close.textContent = "Zamknij";
  close.addEventListener("click", () => box.remove());
  box.append(text, close);
  $("notice").replaceChildren(box);
}

// ---------------------------------------------------------------- router

function parseHash() {
  const raw = location.hash.startsWith("#/") ? location.hash.slice(2) : "";
  const q = raw.indexOf("?");
  const name = (q === -1 ? raw : raw.slice(0, q)) || DEFAULT_ROUTE;
  return { name, params: new URLSearchParams(q === -1 ? "" : raw.slice(q + 1)) };
}

function updateNav(name) {
  for (const a of document.querySelectorAll("#main-nav a[data-route]")) {
    if (a.dataset.route === name) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
}

function unmountCurrent() {
  try {
    current?.instance?.unmount?.();
  } catch {
    /* a broken view must not block navigation */
  }
  current = null;
}

function route({ focus = false } = {}) {
  if (!state.user) return;
  let { name, params } = parseHash();
  // Own keys only: "#/constructor" or "#/__proto__" are unknown routes, not Object.prototype
  if (!Object.hasOwn(ROUTES, name)) {
    history.replaceState(null, "", `#/${DEFAULT_ROUTE}`);
    ({ name, params } = parseHash());
  }
  const def = ROUTES[name];
  document.title = `${def.title} · ${APP_NAME}`;
  updateNav(name);
  if (current?.name === name && current.instance?.update) {
    current.instance.update(params);
    return;
  }
  unmountCurrent();
  const main = $("main");
  main.replaceChildren();
  try {
    current = { name, instance: def.view.mount(main, ctx, params) || {} };
  } catch (err) {
    main.innerHTML = "";
    const p = document.createElement("p");
    p.className = "status is-error";
    p.textContent = `Nie udało się wyświetlić tej strony: ${errorText(err)}`;
    main.append(p);
    current = { name, instance: {} };
  }
  if (focus) main.querySelector("h1")?.focus();
}

// ---------------------------------------------------------------- session

function renderUser() {
  const u = state.user;
  const labelEl = $("user-label");
  labelEl.textContent = u ? u.display_name || u.email : "";
  labelEl.title = u ? u.email : "";
}

function renderProvider() {
  const badge = $("provider-badge");
  const provider = state.health?.provider;
  if (!provider) {
    badge.hidden = true;
    return;
  }
  const demo = provider === "demo";
  badge.hidden = false;
  badge.classList.toggle("demo", demo);
  badge.classList.toggle("live", !demo);
  badge.textContent = demo ? "Tryb demo: bez modelu AI" : `Model AI: ${provider === "claude" ? "Claude" : provider}`;
}

function signedIn(user, { focus = true, tell = null } = {}) {
  // A deep link (e.g. #/analiza?run=...) survives signing in again as the same
  // person, never a switch to another account.
  if (previousUserId && previousUserId !== user.id) history.replaceState(null, "", `#/${DEFAULT_ROUTE}`);
  previousUserId = null;
  state.user = user;
  state.agentsPromise = null;
  $("main-nav").hidden = false;
  $("user-menu").hidden = false;
  renderUser();
  if (!location.hash.startsWith("#/")) history.replaceState(null, "", `#/${DEFAULT_ROUTE}`);
  unmountCurrent();
  route({ focus });
  if (tell) tellOtherTabs(tell);
}

/** Forgets everything about the signed-in user: views, drafts, caches, notices. */
function forgetUser() {
  if (state.user) previousUserId = state.user.id;
  state.user = null;
  state.agentsPromise = null;
  unmountCurrent();
  for (const def of Object.values(ROUTES)) def.view.reset?.();
  $("notice").replaceChildren();
  renderUser();
}

/** Shows the sign-in screen and forgets everything about the previous user. */
function signedOut(notice = "", { tell = null } = {}) {
  clearSession();
  forgetUser();
  $("main-nav").hidden = true;
  $("user-menu").hidden = true;
  document.title = `Logowanie · ${APP_NAME}`;
  mountAuth($("main"), { api, notice, onSignedIn: (user) => signedIn(user, { tell: "login" }) });
  if (tell) tellOtherTabs(tell);
}

async function signOut() {
  const button = $("logout-btn");
  button.disabled = true;
  try {
    await api.logout();
  } catch (err) {
    if (err.status !== 401) {
      button.disabled = false;
      // The screen may already have moved on (the session ended or changed meanwhile)
      if (state.user && !err.sessionChanged) notify(`Nie udało się wylogować: ${errorText(err)}`, { kind: "error" });
      return;
    }
  }
  button.disabled = false;
  signedOut("Wylogowano.", { tell: "logout" });
}

// A 401 from any request: the session expired or was ended elsewhere.
onUnauthorized(() => {
  if (state.user) signedOut(SIGNED_OUT_NOTICE.expired, { tell: "expired" });
});

// ---------------------------------------------------------------- other tabs
// See session-sync.js: every tab of this browser follows the one signed-in user.

const sessionSync = createSessionSync({
  me: () => api.me(), // also keeps the fresh CSRF token of the session it reports
  currentUserId: () => state.user?.id ?? null,
  onSameUser: (user) => ctx.setUser(user),
  onOtherUser(user) {
    const switched = Boolean(state.user);
    if (switched) forgetUser(); // nothing of the previous account may stay on screen
    signedIn(user, { focus: false });
    if (switched) notify(`W innej karcie zalogowano się na inne konto (${user.email}). Widzisz teraz jego dane.`);
  },
  onSignedOut: (notice) => signedOut(notice),
  channel: typeof BroadcastChannel === "function" ? new BroadcastChannel(CHANNEL_NAME) : null,
});

function tellOtherTabs(reason) {
  sessionSync.tell(reason);
}

// The session cookie belongs to another user now (seen while refreshing a CSRF token)
onSessionChanged(() => sessionSync.resync());

// ---------------------------------------------------------------- boot

function showFatal(err) {
  const main = $("main");
  main.innerHTML = "";
  const box = document.createElement("section");
  box.className = "card";
  const h = document.createElement("h1");
  h.textContent = "Nie udało się uruchomić aplikacji";
  const p = document.createElement("p");
  p.className = "status is-error";
  p.textContent = errorText(err);
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "btn btn-primary";
  retry.textContent = "Spróbuj ponownie";
  retry.addEventListener("click", () => location.reload());
  box.append(h, p, retry);
  main.append(box);
}

async function boot() {
  $("logout-btn").addEventListener("click", () => signOut());
  $("skip-link").addEventListener("click", () => $("main").focus());
  window.addEventListener("hashchange", () => route({ focus: true }));

  api
    .health()
    .then((health) => {
      state.health = health;
    })
    .catch(() => {
      state.health = null;
    })
    .finally(renderProvider);

  try {
    const me = await api.me();
    signedIn(me.user, { focus: false });
  } catch (err) {
    if (err.status === 401) signedOut();
    else showFatal(err);
  }
}

boot();
