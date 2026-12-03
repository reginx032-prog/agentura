// Shared view helpers: escaping, safe links, formatting, Polish labels and
// small form utilities. Every dynamic string that ends up in innerHTML must
// pass through esc() (or be set with textContent).

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

/** Escapes any value for HTML text and for quoted attribute values. */
export const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ESCAPES[c]);

/** Keeps only safe characters for ids and class names built from server values. */
export const token = (value) => String(value ?? "").replace(/[^a-zA-Z0-9_-]/g, "_");

/**
 * URLs come from the model, web pages it read and other users' input: only
 * absolute http(s) URLs may become links, never javascript:, data: and the like.
 */
export function safeUrl(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  try {
    const url = new URL(value.trim());
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

/**
 * Where "Połącz z ..." may send the browser. Providers' authorization pages are
 * always https; plain http is accepted only for this app's own origin (a local
 * test server bouncing to our callback). URLs with credentials are refused, so
 * a tampered response cannot turn the button into an open redirect.
 */
export function safeRedirectUrl(value, origin = globalThis.location?.origin) {
  const href = safeUrl(value);
  if (!href) return null;
  const url = new URL(href);
  if (url.username || url.password) return null;
  if (url.protocol === "https:") return url.href;
  return origin && url.origin === origin ? url.href : null;
}

/** An external link when the URL is http(s); otherwise the escaped text alone. */
export function extLink(url, text) {
  const href = safeUrl(url);
  const label = esc(text || url || "");
  if (!href) return label;
  return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${label}<span class="visually-hidden"> (otwiera się w nowej karcie)</span></a>`;
}

// ---------------------------------------------------------------- formatting

const LOCALE = "pl-PL";
const dateFmt = new Intl.DateTimeFormat(LOCALE, { day: "numeric", month: "short", year: "numeric" });
const dateTimeFmt = new Intl.DateTimeFormat(LOCALE, {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});
const timeFmt = new Intl.DateTimeFormat(LOCALE, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const numberFmt = new Intl.NumberFormat(LOCALE);
const decimalFmt = new Intl.NumberFormat(LOCALE, { maximumFractionDigits: 1 });

/** "2026-12-02" -> "2 gru 2026" (a calendar date: no time-zone shift). */
export function fmtDate(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value ?? ""));
  if (!m) return value ? String(value) : "";
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return Number.isNaN(d.getTime()) ? String(value) : dateFmt.format(d);
}

export function fmtRange(start, end) {
  if (!start && !end) return "";
  return `${fmtDate(start)} – ${fmtDate(end)}`;
}

export function fmtDateTime(value) {
  if (!value) return "";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? String(value) : dateTimeFmt.format(d);
}

export function fmtTime(value) {
  if (!value) return "";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? "" : timeFmt.format(d);
}

export function fmtNumber(value) {
  const n = Number(value);
  return value !== null && value !== undefined && Number.isFinite(n) ? numberFmt.format(n) : "–";
}

export function fmtSeconds(value) {
  const n = Number(value);
  return Number.isFinite(n) ? `${decimalFmt.format(n)} s` : "";
}

/** 151 -> "2 min 31 s" */
export function fmtDuration(totalSeconds) {
  const s = Math.max(0, Math.round(Number(totalSeconds) || 0));
  if (s < 60) return `${s} s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h) return m ? `${h} godz. ${m} min` : `${h} godz.`;
  return r ? `${m} min ${r} s` : `${m} min`;
}

/** Milliseconds -> "1:05" (for a running timer). */
export function fmtClock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** Polish plural: plural(2, "wynik", "wyniki", "wyników") -> "wyniki". */
export function plural(n, one, few, many) {
  const abs = Math.abs(Number(n) || 0);
  if (abs === 1) return one;
  const d = abs % 10;
  const dd = abs % 100;
  return d >= 2 && d <= 4 && !(dd >= 12 && dd <= 14) ? few : many;
}

/** ["A", "B", "C"] -> "A, B i C" (Polish "and" before the last item). */
export function joinList(items) {
  const xs = Array.isArray(items) ? items.map(String) : [];
  return xs.length > 1 ? `${xs.slice(0, -1).join(", ")} i ${xs[xs.length - 1]}` : xs.join("");
}

export function shorten(text, max) {
  const s = String(text ?? "");
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

// ---------------------------------------------------------------- labels

// "priorytet" is masculine, "pewność" feminine.
export const PRIORITY = { high: "wysoki", medium: "średni", low: "niski" };
export const CONFIDENCE = { high: "wysoka", medium: "średnia", low: "niska" };
// Adjectives agreeing with "trend" (shown as "trend rosnący", "trend wschodzący"...)
export const DIRECTION = { rising: "rosnący", stable: "stabilny", declining: "malejący", emerging: "wschodzący" };
export const EVIDENCE = {
  client_data: "dane klienta",
  market_data: "dane rynkowe",
  interest_data: "zainteresowanie",
  media: "media",
  vendor: "firmy usługowe",
};
// Kind of a source cited in a report
export const REPORT_SOURCE_KIND = {
  web: "strona www",
  statistics: "statystyki",
  interest: "zainteresowanie",
  account: "konto",
  user_data: "dane użytkownika",
  memory: "pamięć agenta",
};
// Kind of a data source an agent can use
export const SOURCE_KIND = {
  web: "internet",
  statistics: "statystyki publiczne",
  interest: "zainteresowanie",
  account: "konto użytkownika",
  user_data: "własne źródło",
  memory: "pamięć agenta",
};
export const SOURCE_STATUS = { ready: "gotowe", needs_connection: "wymaga połączenia", unavailable: "niedostępne" };
// Where an agent's source comes from. Fallbacks: the server's origin_label wins
// ("Agent matka", the industry level's name such as "E-commerce", "Twoje źródło")
export const SOURCE_ORIGIN = { base: "Agent matka", industry: "Branżowe", user: "Twoje źródło" };
export const MEMORY_KIND = { fact: "fakt", conclusion: "wniosek", assumption: "założenie", user_data: "dane klienta" };
// Adjectives agreeing with "połączenie" (neuter), like the server's own texts ("Dostęp został cofnięty")
export const CONNECTION_STATUS = { active: "aktywne", expired: "wygasłe", revoked: "cofnięte", error: "błąd" };
export const USER_SOURCE_TYPE = { website: "strona www", rss: "RSS", csv: "CSV", json_api: "API JSON" };
// Fallback names; the server's /connections/providers names win when loaded
export const PROVIDER_NAME = { google: "Google", meta: "Meta (Facebook)" };
export const CONNECT_LABEL = { google: "Połącz z Google", meta: "Połącz z Facebook" };

// Own keys only: a value like "constructor" must not reach Object.prototype
export const label = (map, value) => (Object.hasOwn(map, value ?? "") ? map[value] : String(value ?? ""));

// ---------------------------------------------------------------- DOM

/** Sets a status line (an aria-live region) as plain text. */
export function setStatus(el, text, kind = "info") {
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("is-error", kind === "error" && Boolean(text));
  el.classList.toggle("is-success", kind === "success" && Boolean(text));
}

/** Sets a status after the region is in the DOM, so screen readers announce it. */
export function announce(el, text, kind = "info") {
  setStatus(el, "");
  setTimeout(() => setStatus(el, text, kind), 60);
}

export function errorText(err) {
  return err && typeof err.message === "string" && err.message ? err.message : "Wystąpił nieoczekiwany błąd.";
}

/** "Funkcja niedostępna" box for a module the server does not have (yet). */
export function unavailableHtml(err) {
  if (err && err.unavailable) {
    return `<p class="unavailable"><strong>Funkcja niedostępna.</strong> <span class="muted">Ten moduł nie jest jeszcze włączony na serwerze.</span></p>`;
  }
  return `<p class="status is-error">${esc(errorText(err))}</p>`;
}

/** Puts focus on an element that is not normally focusable (headings, cards). */
export function focusTarget(el) {
  if (!el) return;
  if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "-1");
  el.focus();
}

// ---------------------------------------------------------------- forms

function fieldName(el) {
  return el.dataset.label || el.name || "pole";
}

function fieldProblem(el) {
  const name = fieldName(el);
  const value = typeof el.value === "string" ? el.value.trim() : "";
  const v = el.validity;
  if (v.badInput) return `Niepoprawna wartość w polu „${name}”.`;
  if (el.required && !value) return `Uzupełnij pole „${name}”.`;
  if (!value) return null;
  if (v.typeMismatch) {
    if (el.type === "email") return "Podaj poprawny adres e-mail.";
    if (el.type === "url") return `Podaj pełny adres w polu „${name}”, zaczynający się od https://.`;
    return `Niepoprawna wartość w polu „${name}”.`;
  }
  if (el.minLength > 0 && value.length < el.minLength) {
    return `Pole „${name}” musi mieć co najmniej ${el.minLength} ${plural(el.minLength, "znak", "znaki", "znaków")}.`;
  }
  if (el.maxLength > 0 && el.value.length > el.maxLength) {
    return `Pole „${name}” może mieć najwyżej ${el.maxLength} ${plural(el.maxLength, "znak", "znaki", "znaków")}.`;
  }
  if (v.rangeUnderflow || v.rangeOverflow || v.stepMismatch || v.patternMismatch) {
    return `Niepoprawna wartość w polu „${name}”.`;
  }
  return null;
}

/** Marks a field invalid, opens a collapsed <details> around it and focuses it. */
export function flagField(el) {
  if (!el) return;
  el.setAttribute("aria-invalid", "true");
  const details = el.closest("details");
  if (details && !details.open) details.open = true;
  el.focus();
}

/** Validates a form with Polish messages; returns {el, message} for the first problem. */
export function validateForm(form) {
  const fields = [...form.elements].filter((el) => el.willValidate && !el.disabled && !el.closest("[hidden]"));
  for (const el of fields) el.removeAttribute("aria-invalid");
  for (const el of fields) {
    const message = fieldProblem(el);
    if (message) return { el, message };
  }
  return null;
}

/** Clears aria-invalid as soon as the user edits a flagged field. */
export function clearInvalidOnInput(form) {
  form.addEventListener("input", (e) => {
    if (e.target instanceof Element) e.target.removeAttribute("aria-invalid");
  });
}

/** Disables every control of a form while a request is in flight. */
export function setFormBusy(form, busy) {
  form.setAttribute("aria-busy", busy ? "true" : "false");
  for (const el of form.elements) {
    if (busy) {
      if (!el.disabled) {
        el.disabled = true;
        el.dataset.busyDisabled = "1";
      }
    } else if (el.dataset.busyDisabled) {
      el.disabled = false;
      delete el.dataset.busyDisabled;
    }
  }
}

/** True for absolute http(s) URLs (what user sources accept). */
export const isHttpUrl = (value) => safeUrl(value) !== null;
