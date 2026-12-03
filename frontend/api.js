// Thin API client: the only place in the GUI that knows URLs, keeps the CSRF
// token and turns HTTP errors into Polish messages. Another frontend (React,
// mobile) or an auth change only has to touch this file.

const BASE = "/api";
const UNSAFE = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export const UNAVAILABLE_MESSAGE = "Funkcja niedostępna";

// Kept in memory only (never in localStorage): it comes back from login,
// register, password change and /auth/me, together with the user it belongs to.
let csrfToken = null;
let sessionUserId = null;
let unauthorizedHandler = null;
let sessionChangedHandler = null;

export class ApiError extends Error {
  constructor(message, { status = 0, retryAfter = null, unavailable = false, sessionChanged = false } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryAfter = retryAfter;
    this.unavailable = unavailable;
    this.sessionChanged = sessionChanged;
  }
}

const SESSION_CHANGED_MESSAGE =
  "W innej karcie zalogowano się na inne konto, więc operacja nie została wykonana. Sprawdź dane i spróbuj ponownie.";

/** Called on 401 from any request except sign-in ones (the session ended). */
export function onUnauthorized(handler) {
  unauthorizedHandler = handler;
}

/**
 * Called when the browser's session cookie turned out to belong to another
 * user (someone signed in again in another tab): the app must forget this
 * user's screens and resynchronise with the server.
 */
export function onSessionChanged(handler) {
  sessionChangedHandler = handler;
}

/** Forgets the CSRF token and its user (after logout or an expired session). */
export function clearSession() {
  csrfToken = null;
  sessionUserId = null;
}

function remember(body) {
  if (body && typeof body.csrf_token === "string" && body.csrf_token) {
    csrfToken = body.csrf_token;
    sessionUserId = typeof body.user?.id === "string" ? body.user.id : null;
  }
  return body;
}

// ---------------------------------------------------------------- transport

const INVALID = Symbol("invalid-body");

async function readBody(res) {
  if (res.status === 204) return null;
  let text;
  try {
    text = await res.text();
  } catch {
    return INVALID;
  }
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return INVALID;
  }
}

async function send(method, path, body) {
  const headers = { Accept: "application/json" };
  const init = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  if (UNSAFE.has(method) && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  try {
    return await fetch(BASE + path, init);
  } catch {
    throw new ApiError("Brak połączenia z serwerem. Sprawdź połączenie z internetem i spróbuj ponownie.");
  }
}

/**
 * options.optional: the endpoint belongs to a module that may not be installed;
 *   a route-level 404/405 then becomes "Funkcja niedostępna".
 * options.signIn: a 401 is an expected answer (login, /auth/me at start), so the
 *   global "session ended" handler is not called.
 */
async function request(method, path, { body, optional = false, signIn = false, retried = false } = {}) {
  const res = await send(method, path, body);
  const data = await readBody(res);
  if (res.ok) {
    if (data === INVALID) {
      throw new ApiError("Serwer zwrócił nieczytelną odpowiedź. Spróbuj ponownie.", { status: res.status });
    }
    return data;
  }
  if (res.status === 403 && UNSAFE.has(method) && !retried && isCsrfProblem(data)) {
    // The token went stale (e.g. another tab signed in again): refresh it once.
    // Safe to repeat: the server rejected the first attempt before doing anything.
    const refreshed = await refreshCsrf();
    if (refreshed === "same-user") return request(method, path, { body, optional, signIn, retried: true });
    if (refreshed === "other-user") throw new ApiError(SESSION_CHANGED_MESSAGE, { status: 403, sessionChanged: true });
  }
  if (res.status === 401 && !signIn && unauthorizedHandler) unauthorizedHandler();
  throw toError(res, data, optional);
}

function isCsrfProblem(data) {
  return Boolean(data && data !== INVALID && typeof data.detail === "string" && data.detail.includes("CSRF"));
}

/**
 * Fetches a fresh CSRF token. The cookie may now belong to someone else (a
 * different account signed in in another tab): a request prepared for one user
 * is never replayed as another, and the app is told to resynchronise.
 * Returns "same-user", "other-user" or "failed".
 */
async function refreshCsrf() {
  let me;
  try {
    me = await request("GET", "/auth/me");
  } catch {
    return "failed";
  }
  const userId = typeof me?.user?.id === "string" ? me.user.id : null;
  if (!userId || userId !== sessionUserId) {
    sessionChangedHandler?.();
    return "other-user";
  }
  remember(me);
  return "same-user";
}

// ---------------------------------------------------------------- errors

const GENERIC = {
  400: "Niepoprawne żądanie.",
  401: "Zaloguj się.",
  403: "Brak uprawnień do tej operacji.",
  404: "Nie znaleziono.",
  405: "Ta operacja nie jest dostępna.",
  408: "Przekroczono czas oczekiwania na odpowiedź serwera.",
  409: "Konflikt danych. Odśwież stronę i spróbuj ponownie.",
  413: "Żądanie jest za duże.",
  500: "Błąd serwera. Spróbuj ponownie za chwilę.",
  502: "Serwer jest chwilowo niedostępny. Spróbuj ponownie za chwilę.",
  503: "Usługa jest chwilowo niedostępna. Spróbuj ponownie za chwilę.",
  504: "Serwer nie odpowiedział na czas. Spróbuj ponownie za chwilę.",
};

// Default details of the framework itself (not ours): a route that does not
// exist, i.e. a module that is not installed.
const FRAMEWORK_DETAILS = new Set(["Not Found", "Method Not Allowed"]);

function toError(res, data, optional) {
  const status = res.status;
  const detail = data && data !== INVALID && typeof data === "object" ? data.detail : undefined;

  if (optional && (status === 404 || status === 405) && (detail === undefined || FRAMEWORK_DETAILS.has(detail))) {
    return new ApiError(UNAVAILABLE_MESSAGE, { status, unavailable: true });
  }
  if (status === 422) return new ApiError(validationMessage(detail), { status });
  if (status === 429) {
    const retryAfter = parseRetryAfter(res.headers.get("Retry-After"));
    let message = typeof detail === "string" && detail ? detail : "Zbyt wiele prób w krótkim czasie.";
    if (retryAfter) {
      message = `${message.replace(/\s*Spróbuj(?: ponownie)?(?: za chwilę| później)?\.?\s*$/u, "")} Spróbuj ponownie za ${waitText(retryAfter)}.`;
    }
    return new ApiError(message, { status, retryAfter });
  }
  if (typeof detail === "string" && detail && !FRAMEWORK_DETAILS.has(detail)) return new ApiError(detail, { status });
  return new ApiError(GENERIC[status] || `Nieoczekiwany błąd serwera (kod ${status}).`, { status });
}

function parseRetryAfter(value) {
  if (!value) return null;
  const seconds = Number(value);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.ceil(seconds);
  const at = Date.parse(value);
  return Number.isNaN(at) ? null : Math.max(1, Math.ceil((at - Date.now()) / 1000));
}

function waitText(seconds) {
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours} godz. ${rest} min` : `${hours} godz.`;
}

// 422 from FastAPI/Pydantic: a list of {type, loc, msg, ctx}.
const FIELD_NAMES = {
  query: "Zadanie",
  brand: "Marka",
  market: "Rynek",
  horizon: "Horyzont (opis)",
  horizon_months: "Horyzont",
  horizon_start: "Początek horyzontu",
  horizon_end: "Koniec horyzontu",
  budget: "Budżet",
  goals: "Cele",
  notes: "Uwagi",
  data: "Dane",
  email: "E-mail",
  password: "Hasło",
  display_name: "Imię lub nazwa",
  current_password: "Obecne hasło",
  new_password: "Nowe hasło",
  name: "Nazwa",
  type: "Typ",
  url: "Adres",
  description: "Opis",
  auth_header: "Nagłówek",
  secret: "Klucz",
  enabled: "Włączone",
  values: "Dane konta",
  sources: "Źródła",
};
// loc[0] says where the value was (body, query string...); "query" is also a
// field name (the task text), so roots are only skipped in the first position.
const ROOTS = new Set(["body", "query", "path", "header", "cookie"]);
const CONTAINERS = new Set(["context"]);

const VALUE_ERRORS = [
  [/horizon_start and horizon_end must be given together/i, () => "podaj obie daty horyzontu (początek i koniec)"],
  [/horizon_start is after horizon_end/i, () => "początek horyzontu jest późniejszy niż koniec"],
  [/each goal must be at most (\d+) characters/i, (m) => `każdy cel może mieć najwyżej ${m[1]} znaków`],
  [/data is larger than (\d+) characters/i, (m) => `dane są za duże (najwyżej ${m[1]} znaków)`],
];

function validationMessage(detail) {
  if (typeof detail === "string" && detail) return detail;
  if (!Array.isArray(detail) || !detail.length) return "Niepoprawne dane formularza.";
  const parts = [...new Set(detail.slice(0, 6).map(describeProblem))];
  return `Popraw dane: ${parts.join("; ")}.`;
}

function describeProblem(item) {
  const loc = Array.isArray(item?.loc) ? item.loc : [];
  let field = "";
  let index = null;
  for (const [i, part] of loc.entries()) {
    if (i === 0 && ROOTS.has(part)) continue;
    if (typeof part === "number") index = part;
    else if (!CONTAINERS.has(part)) {
      field = Object.hasOwn(FIELD_NAMES, part) ? FIELD_NAMES[part] : String(part);
      index = null;
    }
  }
  const where = field ? `${field}${index !== null ? ` (pozycja ${index + 1})` : ""}` : "";
  const text = problemText(item);
  return where ? `${where} – ${text}` : text;
}

function problemText(item) {
  const c = item && typeof item.ctx === "object" && item.ctx ? item.ctx : {};
  const msg = String(item?.msg || "");
  switch (String(item?.type || "")) {
    case "missing":
      return "pole jest wymagane";
    case "string_too_short":
      return `za mało znaków (minimum ${c.min_length})`;
    case "string_too_long":
      return `za dużo znaków (maksimum ${c.max_length})`;
    case "too_short":
      return `za mało pozycji (minimum ${c.min_length})`;
    case "too_long":
      return `za dużo pozycji (maksimum ${c.max_length})`;
    case "greater_than_equal":
      return `wartość musi wynosić co najmniej ${c.ge}`;
    case "greater_than":
      return `wartość musi być większa niż ${c.gt}`;
    case "less_than_equal":
      return `wartość może wynosić najwyżej ${c.le}`;
    case "less_than":
      return `wartość musi być mniejsza niż ${c.lt}`;
    case "int_parsing":
    case "int_type":
    case "int_from_float":
      return "podaj liczbę całkowitą";
    case "float_parsing":
    case "float_type":
      return "podaj liczbę";
    case "bool_parsing":
    case "bool_type":
      return "podaj wartość tak lub nie";
    case "date_parsing":
    case "date_type":
    case "date_from_datetime_parsing":
    case "date_from_datetime_inexact":
      return "podaj datę w formacie RRRR-MM-DD";
    case "string_type":
      return "podaj tekst";
    case "dict_type":
    case "model_type":
    case "model_attributes_type":
      return "oczekiwano obiektu";
    case "list_type":
      return "oczekiwano listy";
    case "json_invalid":
      return "niepoprawny format JSON";
    case "literal_error":
    case "enum":
      return "niedozwolona wartość";
    case "url_parsing":
    case "url_scheme":
    case "url_type":
    case "url_syntax_violation":
      return "niepoprawny adres URL";
    case "extra_forbidden":
      return "nieznane pole";
    case "value_error":
    case "assertion_error":
      return valueErrorText(msg);
    default:
      return msg || "niepoprawna wartość";
  }
}

function valueErrorText(msg) {
  const text = msg.replace(/^(Value|Assertion) error,?\s*/i, "");
  for (const [re, out] of VALUE_ERRORS) {
    const m = re.exec(text);
    if (m) return out(m);
  }
  return text || "niepoprawna wartość";
}

// ---------------------------------------------------------------- endpoints

const enc = encodeURIComponent;
const OPTIONAL = { optional: true };

export const api = {
  // Public
  health: () => request("GET", "/health", { signIn: true }),

  // Account and sessions
  me: () => request("GET", "/auth/me", { signIn: true }).then(remember),
  login: (email, password) =>
    request("POST", "/auth/login", { body: { email, password }, signIn: true }).then(remember),
  register: (email, password, displayName) =>
    request("POST", "/auth/register", {
      body: { email, password, display_name: displayName || null },
      signIn: true,
    }).then(remember),
  logout: () => request("POST", "/auth/logout", { signIn: true }).finally(clearSession),
  changePassword: (currentPassword, newPassword) =>
    request("POST", "/auth/password", {
      body: { current_password: currentPassword, new_password: newPassword },
    }).then(remember),
  sessions: () => request("GET", "/auth/sessions"),
  revokeSession: (id) => request("DELETE", `/auth/sessions/${enc(id)}`),
  deleteAccount: (password) =>
    request("DELETE", "/auth/account", { body: { password } }).then((r) => {
      clearSession();
      return r;
    }),

  // Agents, runs, memory
  agents: () => request("GET", "/agents"),
  agentSources: (agentId) => request("GET", `/agents/${enc(agentId)}/sources`),
  startRun: (agentId, task) => request("POST", `/agents/${enc(agentId)}/runs`, { body: task }),
  runs: () => request("GET", "/runs"),
  run: (id) => request("GET", `/runs/${enc(id)}`),
  memory: () => request("GET", "/memory"),
  deleteMemory: (id) => request("DELETE", `/memory/${enc(id)}`),

  // Connected accounts (optional module)
  providers: () => request("GET", "/connections/providers", OPTIONAL),
  connections: () => request("GET", "/connections", OPTIONAL),
  startConnection: (provider, sources) =>
    request("POST", `/connections/${enc(provider)}/start`, { body: { sources }, optional: true }),
  deleteConnection: (id) => request("DELETE", `/connections/${enc(id)}`, OPTIONAL),
  accounts: () => request("GET", "/accounts", OPTIONAL),
  saveAccountCredentials: (sourceId, values) =>
    request("PUT", `/accounts/${enc(sourceId)}/credentials`, { body: { values }, optional: true }),
  deleteAccountCredentials: (sourceId) => request("DELETE", `/accounts/${enc(sourceId)}/credentials`, OPTIONAL),

  // User-defined sources (optional module)
  userSources: () => request("GET", "/user-sources", OPTIONAL),
  createUserSource: (body) => request("POST", "/user-sources", { body, optional: true }),
  updateUserSource: (id, body) => request("PATCH", `/user-sources/${enc(id)}`, { body, optional: true }),
  deleteUserSource: (id) => request("DELETE", `/user-sources/${enc(id)}`, OPTIONAL),
  testUserSource: (id) => request("POST", `/user-sources/${enc(id)}/test`, OPTIONAL),
};
