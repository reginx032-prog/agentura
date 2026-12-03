// Pure parts of the views: escaping and safe links, the report renderer, the
// sign-in error mapping, the user-source form logic and the sources page's
// origins and account groups. No DOM needed.
// Run from the project root:  node --test "frontend/tests/*.test.mjs"

import assert from "node:assert/strict";
import { test } from "node:test";

import { errorField } from "../views/auth.js";
import { renderPendingHtml, renderRunHtml } from "../views/report.js";
import {
  accountGroupsHtml,
  accountTools,
  accountUsageText,
  groupAccounts,
  originSummary,
  originTagHtml,
  toolListHtml,
  usedByText,
  userSourcePayload,
  userSourceProblem,
} from "../views/sources.js";
import * as util from "../views/util.js";

const EVIL = `<img src=x onerror=alert(1)>"'&`;

// ---------------------------------------------------------------- escaping and links

test("esc escapes markup and both quote kinds; token keeps ids and classes inert", () => {
  assert.equal(util.esc(`<a href="x" onclick='y'>&`), "&lt;a href=&quot;x&quot; onclick=&#39;y&#39;&gt;&amp;");
  assert.equal(util.esc(null), "");
  assert.equal(util.token(`a" onmouseover="x`), "a__onmouseover__x");
});

test("only absolute http(s) URLs become links", () => {
  for (const bad of ["javascript:alert(1)", " JAVASCRIPT:alert(1)", "data:text/html,x", "/relative", "//evil.example/x", "", null]) {
    assert.equal(util.safeUrl(bad), null, String(bad));
  }
  assert.equal(util.safeUrl("https://example.com/a?b=1"), "https://example.com/a?b=1");
  assert.equal(util.extLink("javascript:alert(1)", "x<y"), "x&lt;y");
  assert.match(util.extLink("https://example.com/?a=1&b=2", EVIL), /^<a href="https:\/\/example\.com\/\?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">&lt;img/);
});

test("the OAuth redirect goes only to https pages (or this app's own origin)", () => {
  const origin = "http://127.0.0.1:8000";
  const ok = "https://accounts.google.com/o/oauth2/v2/auth?client_id=x&state=y";
  assert.equal(util.safeRedirectUrl(ok, origin), ok);
  assert.equal(util.safeRedirectUrl(`${origin}/api/connections/google/callback?code=1`, origin), `${origin}/api/connections/google/callback?code=1`);
  for (const bad of [
    "http://accounts.google.com/o/oauth2/v2/auth", // plain http elsewhere
    "http://127.0.0.1:9999/x", // another port is another origin
    "javascript:alert(document.cookie)",
    "data:text/html,<script>alert(1)</script>",
    "https://user:pass@evil.example/", // credentials in the URL
    "//evil.example/",
    "/relative/path",
    "",
    null,
    42,
  ]) {
    assert.equal(util.safeRedirectUrl(bad, origin), null, String(bad));
  }
  assert.equal(util.safeRedirectUrl("http://127.0.0.1:8000/x", undefined), null, "no origin known: http refused");
});

test("label() ignores Object.prototype keys and Polish labels agree in gender", () => {
  assert.equal(util.label(util.MEMORY_KIND, "constructor"), "constructor");
  assert.equal(util.label(util.MEMORY_KIND, "__proto__"), "__proto__");
  assert.equal(util.label(util.PRIORITY, "high"), "wysoki");
  assert.equal(util.label(util.CONFIDENCE, "medium"), "średnia");
  assert.deepEqual(Object.values(util.DIRECTION), ["rosnący", "stabilny", "malejący", "wschodzący"]);
  assert.deepEqual(Object.values(util.CONNECTION_STATUS), ["aktywne", "wygasłe", "cofnięte", "błąd"]);
  assert.equal(util.PROVIDER_NAME.meta, "Meta (Facebook)", "same name as the server's provider list");
});

test("Polish plural forms and lists", () => {
  const forms = (n) => util.plural(n, "źródło", "źródła", "źródeł");
  assert.deepEqual(
    [0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 24, 25, 101, 112, 122].map(forms),
    ["źródeł", "źródło", "źródła", "źródła", "źródeł", "źródeł", "źródeł", "źródeł", "źródeł", "źródła", "źródła", "źródeł", "źródeł", "źródeł", "źródła"],
  );
  assert.equal(util.joinList([]), "");
  assert.equal(util.joinList(null), "");
  assert.equal(util.joinList(["A"]), "A");
  assert.equal(util.joinList(["A", "B"]), "A i B");
  assert.equal(util.joinList(["A", "B", "C"]), "A, B i C");
});

// ---------------------------------------------------------------- report

const run = {
  id: "r1",
  agent_id: "ecommerce-fashion",
  agent_version: "0.2.0",
  provider: "claude",
  status: "succeeded",
  task: {
    query: `Zadanie ${EVIL}\ndruga linia`,
    context: {
      brand: EVIL,
      market: "PL",
      horizon: null,
      horizon_months: 3,
      horizon_start: null,
      horizon_end: null,
      budget: "10 000",
      goals: ["cel 1", EVIL],
      notes: EVIL,
      data: { series: [{ period: "2026-01", value: 1 }], x: EVIL },
    },
    user_id: "u",
  },
  reference_date: "2026-12-02",
  report: {
    summary: `Linia 1 ${EVIL}\nLinia 2`,
    horizon_start: "2026-12-02",
    horizon_end: "2027-03-01",
    trends: [
      { name: EVIL, direction: "rising", evidence: EVIL, evidence_type: "vendor", confidence: "high" },
      { name: "Nowy", direction: "emerging", evidence: "e", evidence_type: "interest_data", confidence: "low" },
      { name: "Hack", direction: "__proto__", evidence: "e", evidence_type: "constructor", confidence: "toString" },
    ],
    insights: [{ title: EVIL, detail: EVIL }],
    recommendations: [
      { title: "Druga?", rationale: EVIL, actions: [EVIL], priority: "low", confidence: "medium", kpis: [EVIL], timeframe: EVIL, start_date: "2026-12-02", end_date: "2026-12-30" },
      { title: "Pierwsza", rationale: "r", actions: [], priority: "high", confidence: "low", kpis: [], timeframe: "", start_date: "2026-12-02", end_date: "2026-12-30" },
    ],
    risks: [{ risk: EVIL, mitigation: EVIL }],
    sources: [
      { title: EVIL, url: "javascript:alert(1)", kind: "web", verified: false, page_age: EVIL },
      { title: "OK", url: "https://example.com/x?a=1&b=2", kind: "statistics", verified: true, page_age: null },
      { title: "Dane", url: "", kind: "user_data", verified: null, page_age: null },
    ],
    assumptions: [EVIL],
    data_gaps: [EVIL],
  },
  error: null,
  events: [
    { type: "run_started", message: EVIL, data: {}, at: "2026-12-02T10:00:00Z" },
    { type: "model_turn", message: `Krok 1: ${EVIL}`, data: { stop_reason: "tool_use", seconds: 12.34, model: EVIL, fell_back: true }, at: "2026-12-02T10:00:12Z" },
    { type: "progress", message: `Notatka ${EVIL}`, data: {}, at: "2026-12-02T10:00:13Z" },
    { type: "server_tool", message: `Wyszukiwanie: ${EVIL}`, data: { tool: "web_search", results: 5 }, at: "2026-12-02T10:00:14Z" },
    { type: "server_tool", message: "Analiza wyników (kod)", data: { tool: "code", code: EVIL, stdout: EVIL, stderr: EVIL, return_code: 0 }, at: "2026-12-02T10:00:15Z" },
    { type: "server_tool", message: "Pobranie strony: x", data: { tool: "web_fetch", error: EVIL }, at: "2026-12-02T10:00:15Z" },
    { type: "tool_call", message: EVIL, data: { input: { q: EVIL } }, at: "2026-12-02T10:00:16Z" },
    { type: "tool_result", message: EVIL, data: { output: `{"a": "<b>"}`, is_error: false }, at: "2026-12-02T10:00:17Z" },
    { type: "tool_result", message: "x", data: { output: EVIL, is_error: true }, at: "2026-12-02T10:00:17Z" },
    { type: "report_rejected", message: EVIL, data: { problems: [EVIL] }, at: "2026-12-02T10:00:18Z" },
    { type: "report_submitted", message: "Raport przyjęty", data: { accepted_with_problems: [EVIL] }, at: "2026-12-02T10:00:19Z" },
    { type: "run_finished", message: "Raport gotowy", data: {}, at: "2026-12-02T10:00:20Z" },
    { type: "weird_new_type", message: EVIL, data: {}, at: `nonsense" onmouseover="x` },
  ],
  usage: { input_tokens: 123456, output_tokens: 789, cache_creation_input_tokens: 10, cache_read_input_tokens: 20, web_search_requests: 3, model_turns: 4 },
  served_models: ["claude-opus-5-5", EVIL],
  started_at: "2026-12-02T10:00:00Z",
  finished_at: "2026-12-02T10:02:31Z",
};

/** Every tag in the output comes from our templates: none may carry a handler, a style or a script. */
function assertInert(html) {
  assert.ok(!html.includes("<img"), "raw <img> leaked");
  assert.ok(!/href="(?!https?:)/i.test(html), "a link that is not http(s)");
  const tags = html.match(/<[a-z][^>]*>/gi) || [];
  assert.ok(tags.length > 0);
  for (const t of tags) {
    // Attribute values are double-quoted and esc() turns " into &quot;: whatever
    // is left outside the quotes is real markup
    const bare = t.replace(/"[^"]*"/g, '""');
    assert.ok(!/\son[a-z]+\s*=/i.test(bare), `inline handler in ${t}`);
    assert.ok(!/\sstyle\s*=/i.test(bare), `inline style in ${t}`);
    assert.ok(!/^<(script|img|iframe|object|embed|svg|math|base|meta|link|form)\b/i.test(t), `dangerous tag ${t}`);
  }
}

test("the report escapes hostile strings everywhere", () => {
  const html = renderRunHtml(run, EVIL);
  assertInert(html);
  assert.ok(html.includes('href="https://example.com/x?a=1&amp;b=2"'), "the safe link is kept");
  assert.ok(html.includes("&lt;img src=x onerror=alert(1)&gt;&quot;&#39;&amp;"), "hostile text shown as text");
});

test("the report has the agreed sections, labels and order", () => {
  const html = renderRunHtml(run, "Strateg");
  for (const text of [
    "potwierdzone w wynikach",
    "niepotwierdzone",
    "priorytet: wysoki",
    "priorytet: niski",
    "pewność: średnia",
    "pewność: niska",
    "trend rosnący",
    "trend wschodzący",
    "dowody: firmy usługowe",
    "dowody: zainteresowanie",
    "Czego brakuje w danych",
    "Dane wejściowe",
    "3 miesiące od daty odniesienia",
    "Notatka agenta",
    "2 min 31 s",
    "claude-opus-5-5",
  ]) {
    assert.ok(html.includes(text), `missing: ${text}`);
  }
  assert.ok(!html.includes("kierunek: rośnie"), "old mixed verb/adjective label");
  assert.ok(html.indexOf("Druga?") < html.indexOf("Pierwsza"), "recommendations keep the model's order");
  const at = (h) => html.indexOf(`<h3>${h}</h3>`);
  assert.ok(at("Rekomendacje") < at("Założenia") && at("Założenia") < at("Czego brakuje w danych"), "Założenia right after Rekomendacje");
  assert.ok(html.includes("<details"), "tool events are collapsible");
});

test("a failed run shows the error, the timeline and the usage", () => {
  const failed = { ...run, status: "failed", report: null, error: `Błąd ${EVIL}`, finished_at: null };
  const html = renderRunHtml(failed, "Agent");
  assertInert(html);
  for (const text of ["Analiza nieudana", "Co poszło nie tak", "Zużycie i czas", "Przebieg pracy agenta"]) {
    assert.ok(html.includes(text), text);
  }
});

test("the pending card escapes the task", () => {
  const html = renderPendingHtml({ agentName: EVIL, task: { query: EVIL } }, true);
  assertInert(html);
  assert.ok(html.includes("2–4 minuty"));
});

// ---------------------------------------------------------------- sign-in errors

test("registration errors point at the right field", () => {
  const err = (status, message) => ({ status, message });
  // The password rule mentions the e-mail address: it is still about the password
  assert.equal(errorField(err(400, "Hasło nie może zawierać nazwy z adresu e-mail."), "register"), "password");
  assert.equal(errorField(err(400, "Hasło musi mieć co najmniej 12 znaków. Hasło jest zbyt proste."), "register"), "password");
  assert.equal(errorField(err(400, "Niepoprawny adres e-mail."), "register"), "email");
  assert.equal(errorField(err(409, "Konto z tym adresem już istnieje."), "register"), "email");
  assert.equal(errorField(err(429, "Zbyt wiele rejestracji z tego adresu. Spróbuj później."), "register"), null);
  assert.equal(errorField(err(401, "Nieprawidłowy e-mail lub hasło."), "login"), "password");
  assert.equal(errorField(err(429, "Zbyt wiele nieudanych prób logowania. Spróbuj ponownie za 5 min."), "login"), null);
});

// ---------------------------------------------------------------- user sources

const form = (over = {}) => ({
  name: "API",
  type: "json_api",
  url: "https://api.example.com/data.json",
  description: "",
  enabled: true,
  header: "",
  secret: "",
  removeSecret: false,
  ...over,
});
const stored = {
  id: "s1",
  name: "API",
  type: "json_api",
  url: "https://api.example.com/data.json",
  description: null,
  auth_header: "Authorization", // the server fills it in whenever a key is stored
  has_secret: true,
  enabled: true,
};

test("a stored key can be removed while the header field stays filled", () => {
  const values = form({ header: "Authorization", removeSecret: true });
  assert.equal(userSourceProblem(values, stored), null);
  assert.deepEqual(userSourcePayload(values, stored), { secret: "" });
});

test("user source form problems", () => {
  assert.deepEqual(userSourceProblem(form({ url: "ftp://x.example/a" }), null)?.[0], "url");
  assert.deepEqual(userSourceProblem(form({ header: "Bad Header!" , secret: "k" }), null)?.[0], "auth_header");
  assert.deepEqual(userSourceProblem(form({ header: "X-API-Key" }), null)?.[0], "secret", "a header without a key");
  assert.deepEqual(userSourceProblem(form({ secret: "k", url: "http://api.example.com/a" }), null)?.[0], "url", "keys only over https");
  assert.equal(userSourceProblem(form({ header: "X-API-Key", secret: "k" }), null), null);
  assert.equal(userSourceProblem(form({ header: "X-API-Key" }), stored), null, "the stored key is kept");
  assert.deepEqual(userSourceProblem(form({ url: "http://api.example.com/a" }), stored)?.[0], "url", "the stored key would go over http");
  assert.equal(userSourceProblem(form({ type: "rss", url: "http://blog.example.com/feed" }), null), null);
});

test("user source payloads: POST with what was given, PATCH with what changed", () => {
  assert.deepEqual(userSourcePayload(form({ type: "rss", url: "https://b.example/feed", header: "", secret: "" }), null), {
    name: "API",
    type: "rss",
    url: "https://b.example/feed",
    enabled: true,
  });
  assert.deepEqual(userSourcePayload(form({ header: "X-API-Key", secret: "k", description: "opis" }), null), {
    name: "API",
    type: "json_api",
    url: "https://api.example.com/data.json",
    enabled: true,
    description: "opis",
    auth_header: "X-API-Key",
    secret: "k",
  });
  assert.deepEqual(userSourcePayload(form({ header: "Authorization" }), stored), {}, "nothing changed");
  assert.deepEqual(userSourcePayload(form({ header: "Authorization", secret: "new", removeSecret: true }), stored), { secret: "new" });
  assert.deepEqual(userSourcePayload(form({ header: "Authorization", enabled: false, description: "x" }), stored), {
    enabled: false,
    description: "x",
  });
  // Another type: header and key are not sent (the server drops them for non-API sources)
  assert.deepEqual(userSourcePayload(form({ type: "website", url: stored.url }), stored), { type: "website" });
});

test("own data is sent only when ticked on a CSV or JSON API source", () => {
  const csv = (over = {}) => form({ type: "csv", url: "https://example.com/sprzedaz.csv", ...over });
  assert.equal("own_data" in userSourcePayload(csv(), null), false, "never assumed");
  assert.equal(userSourcePayload(csv({ ownData: true }), null).own_data, true);
  assert.equal(userSourcePayload(form({ ownData: true }), null).own_data, true, "json_api too");
  for (const type of ["website", "rss"]) {
    assert.equal("own_data" in userSourcePayload(form({ type, ownData: true }), null), false, `${type}: cannot be marked`);
  }
  const sheet = { ...stored, id: "s2", type: "csv", url: "https://example.com/sprzedaz.csv", auth_header: null, has_secret: false, own_data: false };
  assert.deepEqual(userSourcePayload(csv(), sheet), {}, "nothing changed");
  assert.deepEqual(userSourcePayload(csv({ ownData: true }), sheet), { own_data: true });
  const mine = { ...sheet, own_data: true };
  assert.deepEqual(userSourcePayload(csv({ ownData: true }), mine), {});
  assert.deepEqual(userSourcePayload(csv({ ownData: false }), mine), { own_data: false });
  // Turned into a website the mark goes away, as on the server
  assert.deepEqual(userSourcePayload(csv({ type: "website", ownData: true }), mine), { type: "website", own_data: false });
});

// ---------------------------------------------------------------- sources page: origins and account groups
// Shaped like GET /api/agents/{id}/sources and GET /api/accounts

const src = (id, origin, originLabel) => ({ id, name: id, kind: "web", status: "ready", origin, origin_label: originLabel });
const MOTHER = ["web", "wikipedia", "eurostat", "gus_bdl", "ga4", "google_ads", "search_console", "meta_ads"].map((id) =>
  src(id, "base", "Agent matka"),
);
const SHOPS = ["shopify", "woocommerce", "prestashop"].map((id) => src(id, "industry", "E-commerce"));
const ownSources = (n) => Array.from({ length: n }, (_, i) => src(`user_${i}`, "user", "Twoje źródło"));

test("the agent's summary counts the mother's, each industry level's and the user's sources", () => {
  assert.equal(
    originSummary([...MOTHER, ...SHOPS]),
    "8 źródeł od agenta matki · 3 źródła branżowe (E-commerce) · brak Twoich źródeł",
  );
  // An agent with two industry levels (e.g. car parts shop: Motoryzacja + E-commerce), in the server's order
  assert.equal(
    originSummary([...MOTHER.slice(1), src("otomoto", "industry", "Motoryzacja"), ...SHOPS, ...ownSources(1)]),
    "7 źródeł od agenta matki · 1 źródło branżowe (Motoryzacja) · 3 źródła branżowe (E-commerce) · 1 Twoje źródło",
  );
  assert.equal(originSummary([...MOTHER.slice(0, 2), ...ownSources(3)]), "2 źródła od agenta matki · 3 Twoje źródła");
  assert.equal(originSummary([MOTHER[0], ...ownSources(5)]), "1 źródło od agenta matki · 5 Twoich źródeł");
  assert.equal(originSummary([...MOTHER, ...ownSources(22)]), "8 źródeł od agenta matki · 22 Twoje źródła");
  assert.equal(originSummary([...MOTHER, ...ownSources(12)]), "8 źródeł od agenta matki · 12 Twoich źródeł");
  const fiveShops = [...SHOPS, ...SHOPS.slice(0, 2)];
  assert.equal(originSummary(fiveShops), "5 źródeł branżowych (E-commerce) · brak Twoich źródeł");
  assert.equal(originSummary([src("x", "industry", ""), src("y", "industry")]), "2 źródła branżowe · brak Twoich źródeł");
  // An older server without origins: no line at all; unknown origins are not counted
  assert.equal(originSummary(MOTHER.map(({ origin, origin_label, ...rest }) => rest)), "");
  assert.equal(originSummary([src("x", "partner", "Partner")]), "");
  assert.equal(originSummary(null), "");
  // Plain text (set with textContent): a hostile label stays as typed
  assert.equal(originSummary([src("x", "industry", EVIL)]), `1 źródło branżowe (${EVIL}) · brak Twoich źródeł`);
});

test("origin tags name the mother, the industry level or the user, escaped", () => {
  assert.equal(
    originTagHtml("base", "Agent matka"),
    '<span class="tag origin-tag origin-base"><span class="visually-hidden">Pochodzenie: </span>Agent matka<span class="visually-hidden">,</span></span>',
  );
  assert.match(originTagHtml("industry", "E-commerce"), /class="tag origin-tag origin-industry">.*E-commerce</);
  assert.match(originTagHtml("user", "Twoje źródło"), /origin-user.*Twoje źródło/);
  // Built-in labels when the server sent none
  assert.match(originTagHtml("user", null), /<\/span>Twoje źródło</);
  assert.match(originTagHtml("industry", "  "), /<\/span>Branżowe</);
  assert.equal(originTagHtml(undefined, "Agent matka"), "", "an older server: no tag");
  const hostile = originTagHtml(`x" onmouseover="y`, EVIL);
  assertInert(hostile);
  assert.ok(hostile.includes("origin-x__onmouseover__y") && hostile.includes("&lt;img"));
  assert.equal(originTagHtml("constructor"), originTagHtml("constructor", "constructor"), "own keys only");
});

const account = (id, origin, over = {}) => ({
  id,
  name: id,
  origin,
  origin_label: origin === "industry" ? "E-commerce" : "Agent matka",
  used_by: ["Strateg e-commerce: moda"],
  ...over,
});

test("platform accounts: the mother's for every agent first, then the industry ones; empty groups left out", () => {
  const accounts = ["ga4", "shopify", "google_ads", "otomoto", "meta_ads"].map((id) =>
    account(id, ["shopify", "otomoto"].includes(id) ? "industry" : "base"),
  );
  assert.deepEqual(
    groupAccounts(accounts).map((g) => [g.origin, g.title, g.items.map((a) => a.id)]),
    [
      ["base", "Wspólne dla wszystkich agentów", ["ga4", "google_ads", "meta_ads"]],
      ["industry", "Branżowe", ["shopify", "otomoto"]],
    ],
  );
  assert.deepEqual(groupAccounts([account("ga4", "base")]).map((g) => g.title), ["Wspólne dla wszystkich agentów"]);
  assert.deepEqual(groupAccounts([account("shopify", "industry")]).map((g) => g.title), ["Branżowe"]);
  assert.deepEqual(groupAccounts([]), []);
  assert.deepEqual(groupAccounts(undefined), []);
  // One account the server could not place counts as the mother's, like the server's own default
  assert.deepEqual(
    groupAccounts([account("ga4", "base"), { id: "x" }]).map((g) => [g.origin, g.items.map((a) => a.id)]),
    [["base", ["ga4", "x"]]],
  );
  // An older server sends no origins at all: one untitled list, never the shops "for every agent"
  assert.deepEqual(
    groupAccounts([{ id: "ga4" }, { id: "shopify" }]).map((g) => [g.title, g.items.map((a) => a.id)]),
    [["", ["ga4", "shopify"]]],
  );
});

test("account groups render as labelled sections around the cards", () => {
  const card = (a, level) => `<article data-account-card="${util.esc(a.id)}" data-level="${level}">${util.esc(a.name)}</article>`;
  const html = accountGroupsHtml([account("shopify", "industry", { name: EVIL }), account("ga4", "base")], card);
  assertInert(html);
  const at = (s) => html.indexOf(s);
  assert.ok(at("Wspólne dla wszystkich agentów") < at('"ga4"') && at('"ga4"') < at("Branżowe") && at("Branżowe") < at('"shopify"'));
  assert.match(html, /<section class="account-group" aria-labelledby="acc-group-base-h">\s*<h3 id="acc-group-base-h" class="subheading">/);
  assert.match(html, /<h3 id="acc-group-industry-h" class="subheading">Branżowe<\/h3>/);
  assert.equal((html.match(/data-level="4"/g) || []).length, 2, "cards under a group's <h3> get an <h4>");
  // Without origins: the cards alone, their headings one level up
  assert.equal(
    accountGroupsHtml([{ id: "ga4", name: "GA4" }], card),
    '<div class="account-list"><article data-account-card="ga4" data-level="3">GA4</article></div>',
  );
  assert.equal(accountGroupsHtml([], card), "");
});

test("an implemented account lists the agent's tools, a skeleton its planned ones", () => {
  const otomoto = { implemented: true, tools: ["otomoto_listings: Ogłoszenia dealera."], planned_tools: [] };
  assert.deepEqual(accountTools(otomoto), {
    heading: "Narzędzia agenta",
    items: ["otomoto_listings: Ogłoszenia dealera."],
    summary: "Opis i narzędzia agenta",
  });
  // Implemented with its planned list left in place: only what works is shown
  const ga4 = { implemented: true, tools: ["ga4_metric_series: Szereg metryki."], planned_tools: ["ga4_breakdown: plan"] };
  assert.deepEqual(accountTools(ga4).items, ["ga4_metric_series: Szereg metryki."]);
  const shopify = { implemented: false, tools: [], planned_tools: ["shopify_sales_series: zamówienia w czasie"] };
  assert.deepEqual(accountTools(shopify), {
    heading: "Planowane narzędzia",
    items: ["shopify_sales_series: zamówienia w czasie"],
    summary: "Opis i planowane narzędzia",
  });
  assert.deepEqual(accountTools({ implemented: true, tools: [], planned_tools: ["x_y: plan"] }), { heading: "", items: [], summary: "Opis" });
  assert.equal(accountTools({}).summary, "Opis");
});

test("tool lines show the tool's name as code, escaped", () => {
  assert.equal(
    toolListHtml(["ga4_breakdown: metryka w podziale <top N>"]),
    '<ul class="bullets tool-list"><li><code>ga4_breakdown</code> – metryka w podziale &lt;top N&gt;</li></ul>',
  );
  const html = toolListHtml([EVIL, `meta_ads_breakdown: ${EVIL}`, `Not-A-Tool: ${EVIL}`]);
  assertInert(html);
  assert.ok(html.includes("<code>meta_ads_breakdown</code>") && !html.includes("<code>Not-A-Tool"));
});

test("industry accounts name the agents that use them", () => {
  assert.equal(usedByText(["Strateg e-commerce: moda"]), "Używa: „Strateg e-commerce: moda”");
  assert.equal(usedByText(["Strateg e-commerce: moda", "Strateg motoryzacji"]), "Używają: „Strateg e-commerce: moda” i „Strateg motoryzacji”");
  assert.equal(usedByText(["A", "B", "C"]), "Używają: „A”, „B” i „C”");
  for (const nobody of [[], undefined, ["", "  ", null, 5]]) assert.equal(usedByText(nobody), "");
});

test("a mother's account names its agents only when some agent left it out", () => {
  const everyone = { origin: "base", used_by: ["A", "B"], used_by_all: true };
  assert.equal(accountUsageText(everyone), ""); // the group already says: every agent
  assert.equal(accountUsageText({ ...everyone, used_by: ["A"], used_by_all: false }), "Używa: „A”");
  assert.equal(accountUsageText({ ...everyone, used_by: [], used_by_all: false }), "Nie korzysta z niego żaden agent.");
  assert.equal(accountUsageText({ origin: "base", used_by: ["A"] }), ""); // an older server: no claim either way
  assert.equal(accountUsageText({ origin: "industry", used_by: ["A", "B"], used_by_all: false }), "Używają: „A” i „B”");
  assert.equal(accountUsageText(undefined), "");
});
