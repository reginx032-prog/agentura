// #/zrodla: the sources an agent uses, connected accounts (OAuth), platform
// account credentials and the user's own sources.
//
// Connections/accounts and user sources come from optional server modules:
// when a module is missing its section says "Funkcja niedostępna".
// Secrets are never prefilled or shown: the API returns key names only.

import {
  CONNECTION_STATUS,
  CONNECT_LABEL,
  PROVIDER_NAME,
  SOURCE_KIND,
  SOURCE_ORIGIN,
  SOURCE_STATUS,
  USER_SOURCE_TYPE,
  announce,
  clearInvalidOnInput,
  errorText,
  esc,
  extLink,
  flagField,
  focusTarget,
  fmtDateTime,
  isHttpUrl,
  joinList,
  label,
  plural,
  safeRedirectUrl,
  setFormBusy,
  setStatus,
  shorten,
  token,
  unavailableHtml,
  validateForm,
} from "./util.js";

// Results of the OAuth callback, passed in the hash (#/zrodla?connection_error=...).
// Only these fixed texts are ever shown: the hash is attacker-controllable.
const CONNECT_ERRORS = {
  denied: "Nie połączono konta: odmówiono dostępu albo anulowano logowanie.",
  invalid_state: "Nie połączono konta: link logowania był nieprawidłowy lub został już użyty. Spróbuj ponownie.",
  expired: "Nie połączono konta: minął czas na zalogowanie. Spróbuj ponownie.",
  exchange_failed: "Nie połączono konta: nie udało się odebrać dostępu od dostawcy. Spróbuj ponownie za chwilę.",
  not_configured: "Nie połączono konta: logowanie przez tego dostawcę nie jest skonfigurowane na serwerze.",
};

let lastAgentId = null;

export function reset() {
  lastAgentId = null;
}

const SKELETON = `
<div class="view">
  <header class="view-header">
    <p class="eyebrow">Źródła</p>
    <h1 id="src-title" tabindex="-1">Źródła danych</h1>
    <p class="muted">Każdy agent dziedziczy źródła agenta matki, m.in. internet, statystyki publiczne oraz konta
      Google i Meta. Agenci branżowi dodają do nich źródła swojej branży, np. sklepy internetowe w e-commerce.
      Tutaj połączysz konta, podasz dane dostępowe do platform i dodasz własne źródła.</p>
  </header>
  <div id="src-banner" class="banner-area" role="status" aria-live="polite"></div>

  <section class="card" aria-labelledby="src-agent-h">
    <div class="section-head">
      <h2 id="src-agent-h">Źródła agenta</h2>
      <div class="field inline">
        <label for="src-agent">Agent</label>
        <select id="src-agent"></select>
      </div>
    </div>
    <div class="agent-summary muted small">
      <p id="src-agent-origins" hidden></p>
      <p id="src-agent-summary"></p>
    </div>
    <div id="src-agent-list"><p class="muted">Wczytywanie…</p></div>
  </section>

  <section class="card" aria-labelledby="src-conn-h">
    <h2 id="src-conn-h" tabindex="-1">Połączone konta</h2>
    <p class="muted small">Połącz konto, aby agent mógł czytać Twoje dane (tylko do odczytu). Hasło wpisujesz wyłącznie
      na stronie Google lub Facebooka, nigdy tutaj.</p>
    <p id="src-conn-status" class="status" role="status" aria-live="polite"></p>
    <div id="src-providers"><p class="muted">Wczytywanie…</p></div>
    <h3 id="src-conn-list-h" class="subheading" tabindex="-1">Twoje połączenia</h3>
    <div id="src-connections"><p class="muted">Wczytywanie…</p></div>
  </section>

  <section class="card" aria-labelledby="src-acc-h">
    <h2 id="src-acc-h" tabindex="-1">Konta platform</h2>
    <p class="muted small">Dane dostępowe do kont, z których agent pobiera Twoje wyniki. Wartości tajne są szyfrowane
      i nigdy nie są pokazywane ponownie: pole zostawione puste zachowuje zapisaną wartość.</p>
    <div id="src-accounts"><p class="muted">Wczytywanie…</p></div>
  </section>

  <section class="card" aria-labelledby="src-user-h">
    <div class="section-head">
      <h2 id="src-user-h" tabindex="-1">Własne źródła</h2>
      <button type="button" id="us-add" class="btn btn-secondary btn-small" aria-controls="us-form" aria-expanded="false" hidden>Dodaj źródło</button>
    </div>
    <p class="muted small">Strony www, kanały RSS, pliki CSV i API JSON, z których agent może korzystać obok źródeł wbudowanych.</p>
    <p id="us-status" class="status" role="status" aria-live="polite"></p>
    <div id="us-list"><p class="muted">Wczytywanie…</p></div>

    <form id="us-form" class="form subcard" novalidate hidden aria-labelledby="us-form-h">
      <h3 id="us-form-h" tabindex="-1">Nowe źródło</h3>
      <div class="grid">
        <div class="field">
          <label for="us-name">Nazwa</label>
          <input id="us-name" name="name" required maxlength="80" autocomplete="off" data-label="Nazwa">
        </div>
        <div class="field">
          <label for="us-type">Typ</label>
          <select id="us-type" name="type">
            <option value="website">Strona www</option>
            <option value="rss">RSS</option>
            <option value="csv">CSV</option>
            <option value="json_api">API JSON</option>
          </select>
        </div>
      </div>
      <div class="field">
        <label for="us-url">Adres (URL)</label>
        <input id="us-url" name="url" type="url" required maxlength="4096" autocomplete="off" spellcheck="false"
          autocapitalize="off" placeholder="https://" data-label="Adres (URL)" aria-describedby="us-url-help">
        <p id="us-url-help" class="help">Pełny, publiczny adres zaczynający się od https://.</p>
      </div>
      <div class="field">
        <label for="us-description">Opis <span class="optional">(opcjonalnie)</span></label>
        <textarea id="us-description" name="description" rows="2" maxlength="300" data-label="Opis"
          aria-describedby="us-description-help"></textarea>
        <p id="us-description-help" class="help">Co zawiera źródło i kiedy agent ma z niego korzystać.</p>
      </div>
      <div id="us-own-data-wrap" hidden>
        <label class="check"><input type="checkbox" id="us-own-data" name="own_data" aria-describedby="us-own-data-help"> To są moje dane (np. eksport ze sklepu lub arkusz firmy)</label>
        <p id="us-own-data-help" class="help">Zaznacz tylko dla danych Twojej firmy. Bez oznaczenia agent traktuje je jak informacje z internetu.</p>
      </div>
      <fieldset id="us-api" class="group" hidden>
        <legend>Autoryzacja API <span class="optional">(opcjonalnie)</span></legend>
        <div class="field">
          <label for="us-auth-header">Nagłówek HTTP z kluczem</label>
          <input id="us-auth-header" name="auth_header" maxlength="64" autocomplete="off" spellcheck="false"
            autocapitalize="off" placeholder="np. Authorization lub X-API-Key" data-label="Nagłówek HTTP z kluczem"
            aria-describedby="us-auth-header-help">
          <p id="us-auth-header-help" class="help">Nazwa nagłówka, w którym serwer API oczekuje klucza. Puste pole oznacza Authorization.</p>
        </div>
        <div class="field">
          <label for="us-secret">Klucz lub token</label>
          <input id="us-secret" name="secret" type="password" maxlength="4096" autocomplete="new-password"
            spellcheck="false" data-label="Klucz lub token" aria-describedby="us-secret-help us-secret-stored">
          <p id="us-secret-help" class="help">Wysyłany tylko na adres https://. Przechowywany w postaci zaszyfrowanej i nigdy nie jest wyświetlany.</p>
          <p id="us-secret-stored" class="small" hidden><span class="tag tag-ok">klucz zapisany</span> Pozostaw puste, aby go zachować.</p>
          <label id="us-secret-remove-wrap" class="check small" hidden><input type="checkbox" id="us-secret-remove" name="secret_remove"> Usuń zapisany klucz</label>
        </div>
      </fieldset>
      <label class="check"><input type="checkbox" id="us-enabled" name="enabled" checked> Włączone (agent może korzystać z tego źródła)</label>
      <div class="actions">
        <button type="submit" class="btn btn-primary">Zapisz źródło</button>
        <button type="button" id="us-cancel" class="btn btn-secondary">Anuluj</button>
      </div>
      <p id="us-form-status" class="status" role="status" aria-live="polite"></p>
    </form>
  </section>
</div>`;

// ---------------------------------------------------------------- text helpers

const ABBREVIATION_END = /(?:^|[\s(])(?:np|m\.in|tj|ok|tzw|itd|itp|ang|wg|godz|min|mln|mld|tys|ul|nr|ds|jw|zob|por|r)\.$/i;

/** First sentence of a description (Polish abbreviations like "np." do not end it). */
function firstSentence(text) {
  const s = String(text ?? "").trim();
  const re = /[.!?](?=\s|$)/g;
  let m;
  while ((m = re.exec(s))) {
    const head = s.slice(0, m.index + 1);
    if (!ABBREVIATION_END.test(head)) return head;
  }
  return s;
}

/** Labels of the missing credentials; alternatives of a group joined with "lub". */
function missingText(info) {
  const missing = new Set(Array.isArray(info.missing_credentials) ? info.missing_credentials : []);
  if (!missing.size) return "";
  const fields = Array.isArray(info.credential_fields) ? info.credential_fields : [];
  const parts = [];
  const groups = new Set();
  for (const f of fields) {
    if (!missing.has(f.key)) continue;
    if (f.group) {
      if (groups.has(f.group)) continue;
      groups.add(f.group);
      parts.push(
        fields
          .filter((x) => x.group === f.group && missing.has(x.key))
          .map((x) => x.label)
          .join(" lub "),
      );
    } else {
      parts.push(f.label);
    }
  }
  for (const key of missing) if (!fields.some((f) => f.key === key)) parts.push(key);
  return parts.join("; ");
}

const statusBadge = (status) =>
  `<span class="badge badge-${token(status)}">${esc(label(SOURCE_STATUS, status))}</span>`;

const list = (value) => (Array.isArray(value) ? value : []);

const trimmed = (value) => (typeof value === "string" ? value.trim() : "");

// ---------------------------------------------------------------- origins and account groups
// Pure functions (exported for the checks in frontend/tests). Every agent
// inherits the mother's sources (origin "base"), industry classes add theirs
// ("industry", origin_label: the level's name such as "E-commerce") and the
// user adds their own ("user").

/** A small tag saying where a source comes from; "" when the server did not say. */
export function originTagHtml(origin, originLabel) {
  if (!trimmed(origin)) return "";
  const name = trimmed(originLabel) || label(SOURCE_ORIGIN, origin);
  // The hidden comma keeps a screen reader from running the tag into the text after it
  return `<span class="tag origin-tag origin-${token(origin)}"><span class="visually-hidden">Pochodzenie: </span>${esc(
    name,
  )}<span class="visually-hidden">,</span></span>`;
}

/**
 * How many of an agent's sources come from the mother, from each industry
 * level (in the server's order) and from the user, as plain text:
 * "8 źródeł od agenta matki · 3 źródła branżowe (E-commerce) · 1 Twoje źródło".
 * "" when no source carries an origin (an older server).
 */
export function originSummary(items) {
  let base = 0;
  let user = 0;
  const levels = new Map(); // industry level name -> count
  for (const s of list(items)) {
    if (s?.origin === "base") base += 1;
    else if (s?.origin === "user") user += 1;
    else if (s?.origin === "industry") {
      const name = trimmed(s.origin_label);
      levels.set(name, (levels.get(name) || 0) + 1);
    }
  }
  if (!base && !user && !levels.size) return "";
  const parts = [];
  if (base) parts.push(`${base} ${plural(base, "źródło", "źródła", "źródeł")} od agenta matki`);
  for (const [name, n] of levels) {
    parts.push(`${n} ${plural(n, "źródło branżowe", "źródła branżowe", "źródeł branżowych")}${name ? ` (${name})` : ""}`);
  }
  parts.push(user ? `${user} ${plural(user, "Twoje źródło", "Twoje źródła", "Twoich źródeł")}` : "brak Twoich źródeł");
  return parts.join(" · ");
}

const ACCOUNT_GROUPS = [
  {
    origin: "base",
    title: "Wspólne dla wszystkich agentów",
    note: "Konta agenta matki, np. Google i Meta. Wystarczy podłączyć je raz, a korzystają z nich wszyscy agenci (wyjątki są opisane przy koncie).",
  },
  {
    origin: "industry",
    title: "Branżowe",
    note: "Konta, które dodają agenci branżowi, np. sklepy internetowe w e-commerce. Przy każdym koncie widać, którzy agenci z niego korzystają.",
  },
];

/**
 * "Konta platform" split into the mother's accounts and the industry ones, in
 * the server's order, empty groups left out. When no account says where it
 * comes from (an older server) one untitled group keeps them all: a wrong
 * split would put the shops among the accounts "for every agent".
 */
export function groupAccounts(accounts) {
  const items = list(accounts);
  if (!items.some((a) => trimmed(a?.origin))) return items.length ? [{ origin: "", title: "", note: "", items }] : [];
  // The server's own default for an account it cannot place is the mother's
  const originOf = (a) => (a?.origin === "industry" ? "industry" : "base");
  return ACCOUNT_GROUPS.map((g) => ({ ...g, items: items.filter((a) => originOf(a) === g.origin) })).filter(
    (g) => g.items.length,
  );
}

/**
 * The groups of "Konta platform" as HTML. cardHtml(account, level) renders one
 * account card with an <h{level}>: 4 under a group's <h3>, 3 in the untitled list.
 */
export function accountGroupsHtml(accounts, cardHtml) {
  return groupAccounts(accounts)
    .map((g) => {
      if (!g.title) return `<div class="account-list">${g.items.map((a) => cardHtml(a, 3)).join("")}</div>`;
      const h = `acc-group-${token(g.origin)}-h`;
      return `<section class="account-group" aria-labelledby="${h}">
        <h3 id="${h}" class="subheading">${esc(g.title)}</h3>
        <p class="muted small">${esc(g.note)}</p>
        <div class="account-list">${g.items.map((a) => cardHtml(a, 4)).join("")}</div>
      </section>`;
    })
    .join("");
}

/**
 * What an account card lists under its description: the agent's tools once
 * the connector is implemented, the planned ones of a connector still to build.
 */
export function accountTools(a) {
  const implemented = Boolean(a?.implemented);
  const items = list(implemented ? a.tools : a?.planned_tools).filter((t) => trimmed(t));
  if (!items.length) return { heading: "", items, summary: "Opis" };
  return implemented
    ? { heading: "Narzędzia agenta", items, summary: "Opis i narzędzia agenta" }
    : { heading: "Planowane narzędzia", items, summary: "Opis i planowane narzędzia" };
}

const TOOL_LINE = /^([a-z][a-z0-9_]*):\s+(.+)$/s;

/** Tool lines ("ga4_breakdown: what it returns") as a list: "<code>ga4_breakdown</code> – what it returns". */
export function toolListHtml(items) {
  const li = (line) => {
    const m = TOOL_LINE.exec(String(line));
    return `<li>${m ? `<code>${esc(m[1])}</code> – ${esc(m[2])}` : esc(line)}</li>`;
  };
  return `<ul class="bullets tool-list">${list(items).map(li).join("")}</ul>`;
}

/**
 * The usage line of an account card: an industry account names its agents; a
 * mother's account says something only when some agent left it out (its
 * profile narrowed the mother's sources), since its group promises every agent.
 */
export function accountUsageText(a) {
  const usedBy = usedByText(a?.used_by);
  if (a?.origin === "industry") return usedBy;
  if (a?.used_by_all === false) return usedBy || "Nie korzysta z niego żaden agent.";
  return "";
}

/** Plain text "Używa: „A”" / "Używają: „A” i „B”"; "" when no agent uses the account. */
export function usedByText(names) {
  const quoted = list(names)
    .filter((n) => trimmed(n))
    .map((n) => `„${trimmed(n)}”`);
  if (!quoted.length) return "";
  return `${quoted.length === 1 ? "Używa" : "Używają"}: ${joinList(quoted)}`;
}

// ---------------------------------------------------------------- user source form logic
// Pure functions (exported for the checks in frontend/tests): `v` holds the
// trimmed form values {name, type, url, description, enabled, header, secret,
// removeSecret, ownData}; `editing` is the stored source being edited, or null.

const HEADER_NAME = /^[A-Za-z0-9-]{1,64}$/;
// Only these types can be marked as the user's own data (the server refuses the rest)
const OWN_DATA_TYPES = new Set(["csv", "json_api"]);
const canBeOwnData = (type) => OWN_DATA_TYPES.has(type);

/** The first problem as [field name, Polish message], or null. */
export function userSourceProblem(v, editing) {
  if (!isHttpUrl(v.url)) return ["url", "Adres musi zaczynać się od https:// (lub http://)."];
  if (v.type !== "json_api") return null;
  if (v.header && !HEADER_NAME.test(v.header)) {
    return ["auth_header", "Nazwa nagłówka może zawierać tylko litery, cyfry i myślniki."];
  }
  const keepsSecret = Boolean(editing?.has_secret) && !v.removeSecret;
  // A header without a key is pointless, except while the stored key is being removed
  if (v.header && !v.secret && !keepsSecret && !v.removeSecret) {
    return ["secret", `Podaj klucz lub token dla nagłówka „${v.header}”.`];
  }
  if ((v.secret || keepsSecret) && !/^https:\/\//i.test(v.url)) {
    return ["url", "Klucz jest wysyłany tylko szyfrowanym połączeniem: podaj adres zaczynający się od https://."];
  }
  return null;
}

/** POST body for a new source, or a PATCH body with the changed fields only. */
export function userSourcePayload(v, editing) {
  const isApi = v.type === "json_api";
  // Never assumed: only a ticked box on a CSV or JSON API source marks it as the user's data
  const ownData = canBeOwnData(v.type) && Boolean(v.ownData);
  if (!editing) {
    const body = { name: v.name, type: v.type, url: v.url, enabled: v.enabled };
    if (v.description) body.description = v.description;
    if (isApi && v.header) body.auth_header = v.header;
    if (isApi && v.secret) body.secret = v.secret;
    if (ownData) body.own_data = true;
    return body;
  }
  const body = {};
  if (v.name !== editing.name) body.name = v.name;
  if (v.type !== editing.type) body.type = v.type;
  if (v.url !== editing.url) body.url = v.url;
  if (v.description !== (editing.description || "")) body.description = v.description;
  if (v.enabled !== Boolean(editing.enabled)) body.enabled = v.enabled;
  if (ownData !== Boolean(editing.own_data)) body.own_data = ownData;
  if (isApi && v.header !== (editing.auth_header || "")) body.auth_header = v.header;
  if (isApi && v.secret) body.secret = v.secret;
  else if (isApi && v.removeSecret) body.secret = ""; // an empty secret removes the stored one
  return body;
}

// ---------------------------------------------------------------- view

export function mount(container, ctx, params) {
  container.innerHTML = SKELETON;
  const $ = (id) => container.querySelector(`#${id}`);
  const refs = {
    banner: $("src-banner"),
    agentSelect: $("src-agent"),
    agentOrigins: $("src-agent-origins"),
    agentSummary: $("src-agent-summary"),
    agentList: $("src-agent-list"),
    connStatus: $("src-conn-status"),
    providers: $("src-providers"),
    connections: $("src-connections"),
    connListHeading: $("src-conn-list-h"),
    connHeading: $("src-conn-h"),
    accounts: $("src-accounts"),
    accHeading: $("src-acc-h"),
    usHeading: $("src-user-h"),
    usAdd: $("us-add"),
    usStatus: $("us-status"),
    usList: $("us-list"),
    usForm: $("us-form"),
    usFormTitle: $("us-form-h"),
    usFormStatus: $("us-form-status"),
    usType: $("us-type"),
    usApi: $("us-api"),
    usOwnDataWrap: $("us-own-data-wrap"),
    usSecretStored: $("us-secret-stored"),
    usSecretRemoveWrap: $("us-secret-remove-wrap"),
    usCancel: $("us-cancel"),
  };

  let alive = true;
  let agentToken = 0;
  const names = new Map(); // source id -> human name
  let agentSources = null; // the last list shown in "Źródła agenta"
  let accounts = [];
  let accountsError = null;
  let providers = null; // null until loaded
  let providersError = null;
  let connections = [];
  let connectionsError = null;
  let userSources = [];
  let userSourcesError = null;
  const testResults = new Map(); // user source id -> last test result shown in this view
  const unticked = new Map(); // provider id -> source ids the user unticked (kept across re-renders)
  let editing = null; // user source being edited (null: a new one)
  let formTrigger = null;

  const sourceName = (id) => names.get(id) || id;
  // The server's provider names when loaded ("Meta (Facebook)"), the built-in ones before
  const providerName = (id) => list(providers).find((p) => p.id === id)?.name || label(PROVIDER_NAME, id);

  // ------------------------------------------------------------ banner

  function showBanner(p) {
    const connected = p.get("connected");
    const failed = p.get("connection_error");
    // A success message only for providers we know (anyone can craft this link)
    const knownSuccess = Object.hasOwn(PROVIDER_NAME, connected ?? "");
    if (!knownSuccess && !failed) {
      if (connected !== null) history.replaceState(null, "", "#/zrodla");
      return;
    }
    let text;
    let kind;
    if (failed) {
      text = Object.hasOwn(CONNECT_ERRORS, failed) ? CONNECT_ERRORS[failed] : "Nie udało się połączyć konta. Spróbuj ponownie.";
      kind = "error";
    } else {
      text = `Połączono konto ${PROVIDER_NAME[connected]}.`;
      kind = "success";
    }
    const box = document.createElement("div");
    box.className = `banner banner-${kind}`;
    const p1 = document.createElement("p");
    p1.textContent = text;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "btn-link small";
    close.textContent = "Zamknij";
    close.addEventListener("click", () => refs.banner.replaceChildren());
    box.append(p1, close);
    // Set after the region exists so screen readers announce it
    setTimeout(() => alive && refs.banner.replaceChildren(box), 60);
    // A reload should not repeat the message
    history.replaceState(null, "", "#/zrodla");
  }

  // ------------------------------------------------------------ agent sources

  function sourceCard(s) {
    const head = firstSentence(s.description);
    const rest = String(s.description ?? "").trim().slice(head.length).trim();
    const caps = list(s.capabilities);
    const more =
      rest || caps.length
        ? `<details class="small"><summary>Więcej<span class="visually-hidden"> o źródle ${esc(s.name)}</span></summary>
            ${rest ? `<p>${esc(rest)}</p>` : ""}
            ${caps.length ? `<p class="sublabel">Co zawiera</p><ul class="bullets">${caps.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}
          </details>`
        : "";
    // The agent's list may carry only the basic SourceInfo fields: for account
    // sources the account view (/api/accounts) adds missing keys, docs and so on.
    const account = s.kind === "account" ? accounts.find((a) => a.id === s.id) : null;
    const info = account ? { ...account, ...s } : s;
    let hint = "";
    if (s.status === "needs_connection") {
      const missing = missingText(info);
      hint = `<p class="small">${missing ? `Brakuje: ${esc(missing)}.` : "Wymaga podłączenia konta."}</p>`;
      if (s.kind === "account") {
        hint += `<button type="button" class="btn-link small" data-goto-account="${esc(s.id)}">Uzupełnij w sekcji „Konta platform”<span class="visually-hidden">: ${esc(s.name)}</span></button>`;
      }
    } else if (s.status === "unavailable") {
      hint = `<p class="small muted">${
        s.kind === "account" && info.implemented === false
          ? "Dane zapisane, ale konektor jest jeszcze w przygotowaniu."
          : "Źródło jest chwilowo niedostępne."
      }</p>`;
    }
    const links = [s.homepage ? extLink(s.homepage, "strona") : "", info.docs_url ? extLink(info.docs_url, "dokumentacja API") : ""]
      .filter(Boolean)
      .join(" · ");
    const origin = originTagHtml(s.origin, s.origin_label);
    return `<li class="source-card status-${token(s.status)}">
      <div class="source-head"><h3>${esc(s.name)}</h3>${statusBadge(s.status)}</div>
      <p class="muted small">${origin ? `${origin} ` : ""}${esc(label(SOURCE_KIND, s.kind))}${links ? ` · ${links}` : ""}</p>
      <p class="small">${esc(head)}</p>
      ${hint}
      ${more}
    </li>`;
  }

  /** Renders the agent's sources; true when they brought source names not known before. */
  function renderAgentSources(items) {
    agentSources = items;
    let newNames = false;
    for (const s of items) {
      if (names.get(s.id) !== s.name) newNames = true;
      names.set(s.id, s.name);
    }
    const counts = { ready: 0, needs_connection: 0, unavailable: 0 };
    for (const s of items) if (Object.hasOwn(counts, s.status)) counts[s.status] += 1;
    const origins = originSummary(items);
    refs.agentOrigins.textContent = origins;
    refs.agentOrigins.hidden = !origins;
    refs.agentSummary.textContent = items.length
      ? `Gotowe: ${counts.ready} · wymaga połączenia: ${counts.needs_connection} · niedostępne: ${counts.unavailable}`
      : "";
    refs.agentList.removeAttribute("aria-busy");
    refs.agentList.innerHTML = items.length
      ? `<ul class="source-grid">${items.map(sourceCard).join("")}</ul>`
      : `<p class="muted">Ten agent nie ma jeszcze żadnych źródeł.</p>`;
    return newNames;
  }

  async function loadAgentSources() {
    const id = refs.agentSelect.value;
    if (!id) return;
    const t = ++agentToken;
    refs.agentList.setAttribute("aria-busy", "true");
    try {
      const items = await ctx.api.agentSources(id);
      if (!alive || t !== agentToken) return;
      // Providers list source names: redraw them only when new names arrived
      // (a redraw would move keyboard focus away from a provider's checkboxes)
      if (renderAgentSources(list(items))) renderProviders();
    } catch (err) {
      if (!alive || t !== agentToken) return;
      refs.agentList.removeAttribute("aria-busy");
      refs.agentOrigins.textContent = "";
      refs.agentOrigins.hidden = true;
      refs.agentSummary.textContent = "";
      refs.agentList.innerHTML = `<p class="status is-error">${esc(errorText(err))}</p>`;
    }
  }

  async function loadAgents() {
    try {
      const agents = list(await ctx.agents());
      if (!alive) return;
      if (!agents.length) {
        refs.agentSelect.disabled = true;
        refs.agentList.innerHTML = `<p class="muted">Brak agentów.</p>`;
        return;
      }
      refs.agentSelect.innerHTML = agents.map((a) => `<option value="${esc(a.id)}">${esc(a.name)}</option>`).join("");
      refs.agentSelect.value = agents.some((a) => a.id === lastAgentId) ? lastAgentId : agents[0].id;
      loadAgentSources();
    } catch (err) {
      if (!alive) return;
      refs.agentList.innerHTML = `<p class="status is-error">${esc(errorText(err))}</p>`;
    }
  }

  // ------------------------------------------------------------ connections

  function providerHtml(p) {
    const name = p.name || label(PROVIDER_NAME, p.id);
    const sources = list(p.sources);
    const hintId = `prov-${token(p.id)}-hint`;
    const off = unticked.get(p.id);
    const access =
      sources.length > 1 && p.configured
        ? `<fieldset class="plain checks"><legend class="small">Dostęp do</legend>${sources
            .map(
              (sid) =>
                `<label class="check small"><input type="checkbox" name="src" value="${esc(sid)}"${
                  off?.has(sid) ? "" : " checked"
                }> ${esc(sourceName(sid))}</label>`,
            )
            .join("")}</fieldset>`
        : `<p class="small muted">Dostęp do: ${esc(sources.map(sourceName).join(", ") || "–")}</p>`;
    const notConfigured = p.configured
      ? ""
      : `<p id="${hintId}" class="small muted">Logowanie przez ${esc(name)} nie jest jeszcze skonfigurowane na serwerze.
           Poproś administratora o dodanie danych aplikacji OAuth.</p>${
             ctx.user?.is_admin && p.redirect_uri
               ? `<p class="small">Adres przekierowania (redirect URI) do konsoli dostawcy: <code class="break">${esc(p.redirect_uri)}</code></p>`
               : ""
           }`;
    const button = Object.hasOwn(CONNECT_LABEL, p.id) ? CONNECT_LABEL[p.id] : `Połącz z ${name}`;
    return `<li class="provider" data-provider="${esc(p.id)}">
      <div class="provider-info"><h3>${esc(name)}</h3>${access}${notConfigured}</div>
      <button type="button" class="btn ${p.configured ? "btn-primary" : "btn-secondary"}" data-connect="${esc(p.id)}"${
        p.configured ? "" : ` disabled aria-describedby="${hintId}"`
      }>${esc(button)}</button>
    </li>`;
  }

  function renderProviders() {
    if (providersError) {
      refs.providers.innerHTML = unavailableHtml(providersError);
      return;
    }
    if (!providers) return;
    refs.providers.innerHTML = providers.length
      ? `<ul class="provider-list">${providers.map(providerHtml).join("")}</ul>`
      : `<p class="muted">Brak dostawców logowania.</p>`;
  }

  function connectionHtml(c) {
    const provider = providerName(c.provider);
    const scopes = list(c.scopes);
    const dates = [`połączono: ${fmtDateTime(c.created_at)}`];
    if (c.expires_at) dates.push(`ważne do: ${fmtDateTime(c.expires_at)}`);
    const renew = ["expired", "revoked", "error"].includes(c.status)
      ? `<p class="small">Połącz konto ponownie, aby odnowić dostęp.</p>`
      : "";
    return `<li class="conn">
      <div class="conn-info">
        <p><strong>${esc(provider)}</strong>${c.account_label ? ` · ${esc(c.account_label)}` : ""}
          <span class="badge badge-conn-${token(c.status)}">${esc(label(CONNECTION_STATUS, c.status))}</span></p>
        <p class="muted small">${esc(dates.join(" · "))}</p>
        ${renew}
        ${
          scopes.length
            ? `<details class="small"><summary>Uprawnienia (${scopes.length})</summary><ul class="bullets">${scopes
                .map((s) => `<li class="break">${esc(s)}</li>`)
                .join("")}</ul></details>`
            : ""
        }
      </div>
      <button type="button" class="btn btn-secondary btn-small" data-disconnect="${esc(c.id)}">Odłącz<span class="visually-hidden"> konto ${esc(provider)} ${esc(c.account_label || "")}</span></button>
    </li>`;
  }

  function renderConnections() {
    if (connectionsError) {
      refs.connListHeading.hidden = Boolean(connectionsError.unavailable);
      refs.connections.innerHTML = connectionsError.unavailable && providersError?.unavailable ? "" : unavailableHtml(connectionsError);
      return;
    }
    refs.connListHeading.hidden = false;
    refs.connections.innerHTML = connections.length
      ? `<ul class="conn-list">${connections.map(connectionHtml).join("")}</ul>`
      : `<p class="muted">Nie masz jeszcze połączonych kont.</p>`;
  }

  async function connect(button) {
    const id = button.dataset.connect;
    const provider = (providers || []).find((p) => p.id === id);
    if (!provider) return;
    const item = button.closest("[data-provider]");
    const all = list(provider.sources);
    const sources =
      all.length > 1 ? [...item.querySelectorAll('input[name="src"]:checked')].map((i) => i.value) : all;
    if (!sources.length) {
      setStatus(refs.connStatus, "Zaznacz co najmniej jedno źródło, do którego chcesz dać dostęp.", "error");
      item.querySelector('input[name="src"]')?.focus();
      return;
    }
    const name = provider.name || label(PROVIDER_NAME, id);
    button.disabled = true;
    setStatus(refs.connStatus, `Przekierowuję do logowania: ${name}…`);
    try {
      const result = await ctx.api.startConnection(id, sources);
      if (!alive) return; // the user went elsewhere (or signed out) in the meantime
      // Only the provider's https page (never javascript:, data: or plain http elsewhere)
      const url = safeRedirectUrl(result?.authorization_url);
      if (!url) throw new Error("Serwer zwrócił niepoprawny adres logowania.");
      window.location.assign(url);
    } catch (err) {
      if (!alive) return;
      button.disabled = false;
      setStatus(refs.connStatus, errorText(err), "error");
    }
  }

  async function disconnect(button) {
    const c = connections.find((x) => x.id === button.dataset.disconnect);
    if (!c) return;
    const what = `${providerName(c.provider)}${c.account_label ? ` (${c.account_label})` : ""}`;
    if (!window.confirm(`Odłączyć konto ${what}? Agenci stracą dostęp do danych z tego konta.`)) return;
    button.disabled = true;
    try {
      await ctx.api.deleteConnection(c.id);
      if (!alive) return;
      setStatus(refs.connStatus, `Odłączono konto ${what}.`, "success");
      await loadConnectionsAndAccounts();
      loadAgentSources();
      focusTarget(refs.connListHeading);
    } catch (err) {
      if (!alive) return;
      button.disabled = false;
      setStatus(refs.connStatus, `Nie udało się odłączyć konta: ${errorText(err)}`, "error");
    }
  }

  // ------------------------------------------------------------ accounts

  function fieldHtml(a, f, stored, oauth, oauthName) {
    const base = `acc-${token(a.id)}-${token(f.key)}`;
    const isStored = stored.has(f.key);
    const storedTag = isStored ? `<span class="tag tag-ok">zapisano</span>` : "";
    if (oauth.has(f.key)) {
      const how = oauthName
        ? `Uzupełniane automatycznie po połączeniu konta ${oauthName} w sekcji „Połączone konta”.`
        : "Uzupełniane automatycznie przez połączenie konta, gdy ta możliwość będzie dostępna.";
      return `<div class="field oauth-field">
        <p class="field-label">${esc(f.label)} ${storedTag}</p>
        <p class="small">${esc(how)} Tej wartości nie wpisuje się ręcznie.</p>
      </div>`;
    }
    const optional = !f.required && !f.group ? ` <span class="optional">(opcjonalnie)</span>` : "";
    const described = [`${base}-help`];
    if (isStored) described.push(`${base}-stored`);
    const placeholder = isStored ? ` placeholder="${f.secret ? "zapisano (ukryte)" : "zapisano"}"` : "";
    return `<div class="field">
      <label for="${base}">${esc(f.label)}${optional}</label>
      <input id="${base}" data-key="${esc(f.key)}" type="${f.secret ? "password" : "text"}"
        autocomplete="${f.secret ? "new-password" : "off"}" spellcheck="false" autocapitalize="off" maxlength="20000"
        data-label="${esc(f.label)}" aria-describedby="${described.join(" ")}"${placeholder}>
      <p id="${base}-help" class="help">${esc(f.help)}</p>
      ${
        isStored
          ? `<p id="${base}-stored" class="small">${storedTag} Pozostaw puste, aby zachować zapisaną wartość.</p>
             <label class="check small"><input type="checkbox" name="delete" value="${esc(f.key)}"> Usuń zapisaną wartość<span class="visually-hidden">: ${esc(f.label)}</span></label>`
          : ""
      }
    </div>`;
  }

  function accountStatusLine(a) {
    if (a.status === "ready") return "Gotowe: agent korzysta z tego konta.";
    if (a.status === "unavailable") {
      return a.implemented === false
        ? "Dane zapisane. Konektor jest jeszcze w przygotowaniu: agent użyje ich, gdy będzie gotowy."
        : "Konto jest chwilowo niedostępne.";
    }
    const missing = missingText(a);
    return missing ? `Brakuje: ${missing}.` : "Wymaga połączenia.";
  }

  /** One account card; level: its heading's level (4 inside a group of "Konta platform", 3 without groups). */
  function accountHtml(a, level = 4) {
    const id = token(a.id);
    const h = level === 3 ? "h3" : "h4";
    const stored = new Set(list(a.stored_keys));
    const oauth = new Set(list(a.oauth_fields));
    const fields = list(a.credential_fields);
    const oauthName = a.oauth_provider ? providerName(a.oauth_provider) : "";
    const blocks = [];
    const groups = new Set();
    let manual = 0;
    for (const f of fields) {
      if (f.group) {
        if (groups.has(f.group)) continue;
        groups.add(f.group);
        const members = fields.filter((x) => x.group === f.group);
        manual += members.filter((m) => !oauth.has(m.key)).length;
        blocks.push(`<fieldset class="group"><legend>Dostęp: wystarczy jedna z możliwości</legend>${members
          .map((m) => fieldHtml(a, m, stored, oauth, oauthName))
          .join('<p class="or" aria-hidden="true">albo</p>')}</fieldset>`);
      } else {
        if (!oauth.has(f.key)) manual += 1;
        blocks.push(fieldHtml(a, f, stored, oauth, oauthName));
      }
    }
    const oauthLine = a.oauth_provider
      ? `<p class="small">${
          a.connected
            ? `<span class="tag tag-ok">połączono z ${esc(oauthName)}</span>`
            : `Część danych uzupełni połączenie konta ${esc(oauthName)}.`
        } <button type="button" class="btn-link small" data-goto-connections="1">Przejdź do sekcji „Połączone konta”</button></p>`
      : "";
    const caps = list(a.capabilities);
    // The agent's tools once the connector works, the planned ones before
    const tools = accountTools(a);
    const about = `<details class="small"><summary>${esc(tools.summary)}<span class="visually-hidden">: ${esc(a.name)}</span></summary>
      <p>${esc(a.description)}</p>
      ${caps.length ? `<p class="sublabel">Co zawiera</p><ul class="bullets">${caps.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}
      ${tools.items.length ? `<p class="sublabel">${esc(tools.heading)}</p>${toolListHtml(tools.items)}` : ""}
      ${a.docs_url ? `<p>${extLink(a.docs_url, "Dokumentacja API")}</p>` : ""}
    </details>`;
    // An industry account names its agents; a mother's account only the exceptions to "every agent"
    const usage = accountUsageText(a);
    const originLine =
      a.origin === "industry"
        ? `<p class="small muted">${originTagHtml(a.origin, a.origin_label)}${usage ? ` ${esc(usage)}` : ""}</p>`
        : usage
          ? `<p class="small muted">${esc(usage)}</p>`
          : "";
    return `<article class="account subcard" data-account-card="${esc(a.id)}" id="acc-${id}" tabindex="-1" aria-labelledby="acc-${id}-h">
      <div class="source-head"><${h} id="acc-${id}-h">${esc(a.name)}</${h}>${statusBadge(a.status)}</div>
      ${originLine}
      <p class="small">${esc(accountStatusLine(a))}</p>
      ${oauthLine}
      ${about}
      <form class="form account-form" data-account="${esc(a.id)}" novalidate aria-label="Dane dostępowe: ${esc(a.name)}">
        ${blocks.join("")}
        <div class="actions">
          ${manual ? `<button type="submit" class="btn btn-primary btn-small">Zapisz<span class="visually-hidden"> dane konta ${esc(a.name)}</span></button>` : ""}
          ${stored.size ? `<button type="button" class="btn btn-danger btn-small" data-clear="${esc(a.id)}">Usuń zapisane dane<span class="visually-hidden"> konta ${esc(a.name)}</span></button>` : ""}
        </div>
        <p class="status" role="status" aria-live="polite"></p>
      </form>
    </article>`;
  }

  function renderAccounts() {
    if (accountsError) {
      refs.accounts.innerHTML = unavailableHtml(accountsError);
      return;
    }
    // "Wspólne dla wszystkich agentów" (the mother's: Google, Meta), then "Branżowe"
    refs.accounts.innerHTML = accounts.length
      ? accountGroupsHtml(accounts, accountHtml)
      : `<p class="muted">Brak kont do skonfigurowania.</p>`;
  }

  function cardOf(id) {
    return refs.accounts.querySelector(`[data-account-card="${CSS.escape(id)}"]`);
  }

  /** Re-renders one account card only, so values typed in the other cards survive. */
  function replaceCard(id) {
    const account = accounts.find((a) => a.id === id);
    const old = cardOf(id);
    if (!account || !old) {
      renderAccounts();
      return;
    }
    const tpl = document.createElement("template");
    tpl.innerHTML = accountHtml(account, old.closest(".account-group") ? 4 : 3);
    old.replaceWith(tpl.content);
  }

  function showAccountMessage(id, message, kind) {
    const card = cardOf(id);
    if (!card) return;
    focusTarget(card);
    announce(card.querySelector(".status"), message, kind);
  }

  async function saveAccount(form) {
    const id = form.dataset.account;
    const status = form.querySelector(".status");
    const values = {};
    for (const input of form.querySelectorAll("input[data-key]")) {
      const value = input.value.trim();
      if (value) values[input.dataset.key] = value;
    }
    for (const box of form.querySelectorAll('input[name="delete"]:checked')) {
      if (!(box.value in values)) values[box.value] = ""; // an empty string deletes the key
    }
    if (!Object.keys(values).length) {
      setStatus(status, "Wpisz nową wartość albo zaznacz, którą zapisaną wartość usunąć.", "error");
      return;
    }
    setFormBusy(form, true);
    setStatus(status, "Zapisuję…");
    try {
      const updated = await ctx.api.saveAccountCredentials(id, values);
      if (!alive) return;
      if (updated && typeof updated === "object" && updated.id === id) {
        accounts = accounts.map((a) => (a.id === id ? updated : a));
        replaceCard(id);
      } else {
        await reloadAccount(id);
      }
      showAccountMessage(id, "Zapisano dane konta.", "success");
      loadAgentSources();
    } catch (err) {
      if (!alive) return;
      setFormBusy(form, false);
      setStatus(status, errorText(err), "error");
    }
  }

  async function clearAccount(button) {
    const id = button.dataset.clear;
    const account = accounts.find((a) => a.id === id);
    if (!account) return;
    if (!window.confirm(`Usunąć wszystkie zapisane dane konta „${account.name}”? Agenci stracą do niego dostęp.`)) return;
    const status = button.closest("form")?.querySelector(".status");
    button.disabled = true;
    try {
      await ctx.api.deleteAccountCredentials(id);
      if (!alive) return;
      await reloadAccount(id);
      showAccountMessage(id, "Usunięto zapisane dane konta.", "success");
      loadAgentSources();
    } catch (err) {
      if (!alive) return;
      button.disabled = false;
      setStatus(status, `Nie udało się usunąć danych: ${errorText(err)}`, "error");
    }
  }

  /** Fetches the account views again and redraws only the given card. */
  async function reloadAccount(id) {
    try {
      accounts = list(await ctx.api.accounts());
      accountsError = null;
      for (const a of accounts) names.set(a.id, a.name);
    } catch (err) {
      accountsError = err;
    }
    if (!alive) return;
    if (accountsError) renderAccounts();
    else replaceCard(id);
  }

  async function loadConnectionsAndAccounts() {
    const [p, c, a] = await Promise.allSettled([ctx.api.providers(), ctx.api.connections(), ctx.api.accounts()]);
    if (!alive) return;
    if (a.status === "fulfilled") {
      accounts = list(a.value);
      accountsError = null;
      for (const x of accounts) names.set(x.id, x.name);
    } else {
      accountsError = a.reason;
    }
    if (p.status === "fulfilled") {
      providers = list(p.value);
      providersError = null;
    } else {
      providersError = p.reason;
    }
    if (c.status === "fulfilled") {
      connections = list(c.value);
      connectionsError = null;
    } else {
      connectionsError = c.reason;
    }
    renderProviders();
    renderConnections();
    renderAccounts();
    if (agentSources && !accountsError) renderAgentSources(agentSources); // now with the missing-key details
  }

  // ------------------------------------------------------------ user sources

  function testResultHtml(r) {
    if (!r) return "";
    let preview = "";
    if (r.preview !== undefined && r.preview !== null && r.preview !== "") {
      const text = typeof r.preview === "string" ? r.preview : JSON.stringify(r.preview, null, 2);
      preview = `<details><summary>Podgląd danych</summary><pre class="code">${esc(shorten(text, 6000))}</pre></details>`;
    }
    return `<div class="test-box ${r.ok ? "test-ok" : "test-err"}">
      <p><strong>${r.ok ? "Test udany" : "Test nieudany"}</strong>${r.summary ? `: ${esc(r.summary)}` : ""}</p>
      ${r.error ? `<p class="error small">${esc(r.error)}</p>` : ""}
      ${preview}
    </div>`;
  }

  function userSourceHtml(s) {
    const lastTest = s.last_test_at
      ? `Ostatni test: ${fmtDateTime(s.last_test_at)}, ${s.last_test_ok ? "udany" : `nieudany${s.last_error ? ` (${s.last_error})` : ""}`}`
      : "Jeszcze nie testowano.";
    const meta = [];
    if (s.source_id) meta.push(`Identyfikator w raportach: <code>${esc(s.source_id)}</code>`);
    if (s.own_data && canBeOwnData(s.type)) meta.push("oznaczone jako Twoje dane");
    if (s.auth_header) meta.push(`nagłówek: <code>${esc(s.auth_header)}</code>`);
    if (s.has_secret) meta.push("klucz zapisany");
    const name = esc(s.name);
    return `<li class="us-item subcard" data-user-source="${esc(s.id)}">
      <div class="source-head">
        <h3>${name}</h3>
        <span class="tag">${esc(label(USER_SOURCE_TYPE, s.type))}</span>
        <span class="badge ${s.enabled ? "badge-ready" : "badge-off"}">${s.enabled ? "włączone" : "wyłączone"}</span>
      </div>
      <p class="small break">${extLink(s.url, s.url)}</p>
      ${s.description ? `<p class="small">${esc(s.description)}</p>` : ""}
      ${meta.length ? `<p class="muted small">${meta.join(" · ")}</p>` : ""}
      <p class="small ${s.last_test_at && !s.last_test_ok ? "error" : "muted"}">${esc(lastTest)}</p>
      <div class="actions">
        <button type="button" class="btn btn-secondary btn-small" data-act="test" data-id="${esc(s.id)}">Testuj<span class="visually-hidden"> źródło ${name}</span></button>
        <button type="button" class="btn btn-secondary btn-small" data-act="edit" data-id="${esc(s.id)}">Edytuj<span class="visually-hidden"> źródło ${name}</span></button>
        <button type="button" class="btn btn-secondary btn-small" data-act="toggle" data-id="${esc(s.id)}">${s.enabled ? "Wyłącz" : "Włącz"}<span class="visually-hidden"> źródło ${name}</span></button>
        <button type="button" class="btn btn-danger btn-small" data-act="delete" data-id="${esc(s.id)}">Usuń<span class="visually-hidden"> źródło ${name}</span></button>
      </div>
      <div class="test-result">${testResultHtml(testResults.get(s.id))}</div>
    </li>`;
  }

  function renderUserSources() {
    if (userSourcesError) {
      refs.usAdd.hidden = true;
      refs.usList.innerHTML = unavailableHtml(userSourcesError);
      return;
    }
    refs.usAdd.hidden = false;
    refs.usList.innerHTML = userSources.length
      ? `<ul class="us-list">${userSources.map(userSourceHtml).join("")}</ul>`
      : `<p class="muted">Nie dodano jeszcze własnych źródeł.</p>`;
  }

  async function loadUserSources() {
    try {
      userSources = list(await ctx.api.userSources());
      userSourcesError = null;
    } catch (err) {
      userSourcesError = err;
    }
    if (alive) renderUserSources();
  }

  const actionButton = (act, id) => refs.usList.querySelector(`button[data-act="${act}"][data-id="${CSS.escape(id)}"]`);

  function syncType() {
    refs.usApi.hidden = refs.usType.value !== "json_api";
    refs.usOwnDataWrap.hidden = !canBeOwnData(refs.usType.value);
  }

  function openForm(source, trigger) {
    editing = source || null;
    formTrigger = trigger || refs.usAdd;
    const f = refs.usForm.elements;
    refs.usForm.reset();
    refs.usForm.hidden = false;
    refs.usAdd.setAttribute("aria-expanded", "true");
    refs.usFormTitle.textContent = source ? `Edytuj źródło: ${source.name}` : "Nowe źródło";
    f.namedItem("name").value = source?.name || "";
    f.namedItem("type").value = Object.hasOwn(USER_SOURCE_TYPE, source?.type ?? "") ? source.type : "website";
    f.namedItem("url").value = source?.url || "";
    f.namedItem("description").value = source?.description || "";
    f.namedItem("auth_header").value = source?.auth_header || "";
    f.namedItem("enabled").checked = source ? Boolean(source.enabled) : true;
    f.namedItem("own_data").checked = Boolean(source?.own_data);
    refs.usSecretStored.hidden = !source?.has_secret;
    refs.usSecretRemoveWrap.hidden = !source?.has_secret;
    for (const el of refs.usForm.querySelectorAll("[aria-invalid]")) el.removeAttribute("aria-invalid");
    setStatus(refs.usFormStatus, "");
    syncType();
    f.namedItem("name").focus();
  }

  function closeForm({ restoreFocus = true } = {}) {
    refs.usForm.reset();
    refs.usForm.hidden = true;
    refs.usAdd.setAttribute("aria-expanded", "false");
    editing = null;
    if (restoreFocus) (formTrigger && formTrigger.isConnected ? formTrigger : refs.usAdd).focus();
  }

  function readUserSourceForm() {
    const f = refs.usForm.elements;
    const type = f.namedItem("type").value;
    const isApi = type === "json_api";
    return {
      name: f.namedItem("name").value.trim(),
      type,
      url: f.namedItem("url").value.trim(),
      description: f.namedItem("description").value.trim(),
      enabled: f.namedItem("enabled").checked,
      header: isApi ? f.namedItem("auth_header").value.trim() : "",
      secret: isApi ? f.namedItem("secret").value.trim() : "",
      removeSecret: isApi && f.namedItem("secret_remove").checked,
      ownData: canBeOwnData(type) && f.namedItem("own_data").checked,
    };
  }

  async function saveUserSource(event) {
    event.preventDefault();
    const form = refs.usForm;
    const problem = validateForm(form);
    if (problem) {
      setStatus(refs.usFormStatus, problem.message, "error");
      flagField(problem.el);
      return;
    }
    const values = readUserSourceForm();
    const bad = userSourceProblem(values, editing);
    if (bad) {
      setStatus(refs.usFormStatus, bad[1], "error");
      flagField(form.elements.namedItem(bad[0]));
      return;
    }
    const body = userSourcePayload(values, editing);
    if (editing && !Object.keys(body).length) {
      setStatus(refs.usFormStatus, "Brak zmian do zapisania.");
      return;
    }
    const name = values.name;

    setFormBusy(form, true);
    setStatus(refs.usFormStatus, "Zapisuję…");
    try {
      const saved = editing
        ? await ctx.api.updateUserSource(editing.id, body)
        : await ctx.api.createUserSource(body);
      if (!alive) return;
      setFormBusy(form, false);
      closeForm({ restoreFocus: false });
      await loadUserSources();
      setStatus(refs.usStatus, `Zapisano źródło „${name}”.`, "success");
      const target = saved?.id ? actionButton("edit", saved.id) : null;
      (target || refs.usAdd).focus();
      loadAgentSources();
    } catch (err) {
      if (!alive) return;
      setFormBusy(form, false);
      setStatus(refs.usFormStatus, errorText(err), "error");
    }
  }

  async function userSourceAction(button) {
    const id = button.dataset.id;
    const source = userSources.find((s) => s.id === id);
    if (!source) return;
    const act = button.dataset.act;

    if (act === "edit") {
      openForm(source, button);
      return;
    }
    if (act === "delete") {
      if (!window.confirm(`Usunąć źródło „${source.name}”? Agent przestanie z niego korzystać.`)) return;
      button.disabled = true;
      try {
        await ctx.api.deleteUserSource(id);
        if (!alive) return;
        testResults.delete(id);
        if (editing?.id === id) closeForm({ restoreFocus: false });
        await loadUserSources();
        setStatus(refs.usStatus, `Usunięto źródło „${source.name}”.`, "success");
        focusTarget(refs.usHeading);
        loadAgentSources();
      } catch (err) {
        if (!alive) return;
        button.disabled = false;
        setStatus(refs.usStatus, `Nie udało się usunąć źródła: ${errorText(err)}`, "error");
      }
      return;
    }
    if (act === "toggle") {
      button.disabled = true;
      try {
        await ctx.api.updateUserSource(id, { enabled: !source.enabled });
        if (!alive) return;
        await loadUserSources();
        setStatus(refs.usStatus, `Źródło „${source.name}” jest teraz ${source.enabled ? "wyłączone" : "włączone"}.`, "success");
        actionButton("toggle", id)?.focus();
        loadAgentSources();
      } catch (err) {
        if (!alive) return;
        button.disabled = false;
        setStatus(refs.usStatus, `Nie udało się zmienić źródła: ${errorText(err)}`, "error");
      }
      return;
    }
    if (act === "test") {
      button.disabled = true;
      setStatus(refs.usStatus, `Testuję źródło „${source.name}”…`);
      let result;
      try {
        result = await ctx.api.testUserSource(id);
      } catch (err) {
        result = { ok: false, error: errorText(err) };
      }
      if (!alive) return;
      testResults.set(id, result && typeof result === "object" ? result : { ok: false, error: "Nieczytelny wynik testu." });
      await loadUserSources();
      const ok = Boolean(testResults.get(id).ok);
      setStatus(refs.usStatus, `Test źródła „${source.name}”: ${ok ? "udany" : "nieudany"}.`, ok ? "success" : "error");
      actionButton("test", id)?.focus();
    }
  }

  // ------------------------------------------------------------ events

  refs.agentSelect.addEventListener("change", () => {
    lastAgentId = refs.agentSelect.value;
    loadAgentSources();
  });

  refs.agentList.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-goto-account]");
    if (!button) return;
    const card = cardOf(button.dataset.gotoAccount);
    focusTarget(card || refs.accHeading);
  });

  refs.providers.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-connect]");
    if (button && !button.disabled) connect(button);
  });
  // Remember unticked sources, so a redraw (new names, a reload) keeps the user's choice
  refs.providers.addEventListener("change", (e) => {
    const box = e.target.closest('input[name="src"]');
    const id = box?.closest("[data-provider]")?.dataset.provider;
    if (!box || !id) return;
    if (!unticked.has(id)) unticked.set(id, new Set());
    if (box.checked) unticked.get(id).delete(box.value);
    else unticked.get(id).add(box.value);
  });

  refs.connections.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-disconnect]");
    if (button) disconnect(button);
  });

  refs.accounts.addEventListener("submit", (e) => {
    const form = e.target.closest("form[data-account]");
    if (!form) return;
    e.preventDefault();
    saveAccount(form);
  });
  refs.accounts.addEventListener("click", (e) => {
    const clear = e.target.closest("button[data-clear]");
    if (clear) {
      clearAccount(clear);
      return;
    }
    if (e.target.closest("button[data-goto-connections]")) focusTarget(refs.connHeading);
  });
  refs.accounts.addEventListener("input", (e) => {
    if (e.target instanceof Element) e.target.removeAttribute("aria-invalid");
  });

  refs.usAdd.addEventListener("click", () => openForm(null, refs.usAdd));
  refs.usCancel.addEventListener("click", () => closeForm());
  refs.usType.addEventListener("change", syncType);
  refs.usForm.addEventListener("submit", saveUserSource);
  clearInvalidOnInput(refs.usForm);
  refs.usList.addEventListener("click", (e) => {
    const button = e.target.closest("button[data-act]");
    if (button && !button.disabled) userSourceAction(button);
  });

  // ------------------------------------------------------------ start

  showBanner(params);
  loadAgents();
  loadConnectionsAndAccounts();
  loadUserSources();

  return {
    update(next) {
      showBanner(next);
      loadConnectionsAndAccounts();
    },
    unmount() {
      alive = false;
    },
  };
}
