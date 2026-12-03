// API client (frontend/api.js) with a mocked fetch: no server, no DOM.
// Run from the project root:  node --test "frontend/tests/*.test.mjs"

import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

let calls = [];
let responder = () => json(500, {});
globalThis.fetch = async (url, init) => {
  calls.push({ url, init });
  return responder(url, init);
};

function json(status, body, headers = {}) {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

const CSRF_403 = { detail: "Brak lub niepoprawny token CSRF. Odśwież stronę." };
const me = (id, token) => ({ user: { id, email: `${id}@example.com` }, csrf_token: token });

let instance = 0;
/** A fresh module instance: the CSRF token, its user and the handlers are module state. */
async function freshClient() {
  return import(new URL(`../api.js?instance=${++instance}`, import.meta.url).href);
}

async function signedInClient(userId = "u1", token = "tok-1") {
  const mod = await freshClient();
  responder = () => json(200, me(userId, token));
  await mod.api.login(`${userId}@example.com`, "x");
  calls = [];
  return mod;
}

beforeEach(() => {
  calls = [];
  responder = () => json(500, {});
});

test("the CSRF token is sent on POST/PUT/PATCH/DELETE only, with same-origin credentials", async () => {
  const { api } = await signedInClient();
  responder = () => json(200, []);
  await api.runs();
  responder = () => json(200, { id: "r" });
  await api.startRun("ecommerce-fashion", { query: "abc" });
  responder = () => json(200, { id: "s" });
  await api.updateUserSource("s", { enabled: false });
  responder = () => json(200, { id: "ga4" });
  await api.saveAccountCredentials("ga4", { property_id: "1" });
  responder = () => json(204);
  await api.deleteMemory("m");

  const [get, post, patch, put, del] = calls;
  assert.equal(get.init.headers["X-CSRF-Token"], undefined);
  for (const call of [post, patch, put, del]) {
    assert.equal(call.init.headers["X-CSRF-Token"], "tok-1", call.init.method);
    assert.equal(call.init.credentials, "same-origin");
  }
  assert.deepEqual(
    calls.map((c) => `${c.init.method} ${c.url}`),
    [
      "GET /api/runs",
      "POST /api/agents/ecommerce-fashion/runs",
      "PATCH /api/user-sources/s",
      "PUT /api/accounts/ga4/credentials",
      "DELETE /api/memory/m",
    ],
  );
});

test("a 401 calls the session-ended handler, except for sign-in requests", async () => {
  const { api, onUnauthorized, ApiError } = await signedInClient();
  let ended = 0;
  onUnauthorized(() => ended++);
  responder = () => json(401, { detail: "Zaloguj się." });
  await assert.rejects(api.runs(), (e) => e instanceof ApiError && e.status === 401);
  assert.equal(ended, 1);
  responder = () => json(401, { detail: "Nieprawidłowy e-mail lub hasło." });
  await assert.rejects(api.login("a@example.com", "x"), (e) => e.message === "Nieprawidłowy e-mail lub hasło.");
  await assert.rejects(api.me());
  assert.equal(ended, 1);
});

test("a stale CSRF token is refreshed once and the request replayed for the same user", async () => {
  const { api } = await signedInClient("u1", "tok-1");
  responder = (url, init) => {
    if (url.endsWith("/auth/me")) return json(200, me("u1", "tok-2"));
    return init.headers["X-CSRF-Token"] === "tok-2" ? json(204) : json(403, CSRF_403);
  };
  await api.deleteMemory("m1");
  assert.deepEqual(
    calls.map((c) => `${c.init.method} ${c.url} ${c.init.headers["X-CSRF-Token"] ?? "-"}`),
    ["DELETE /api/memory/m1 tok-1", "GET /api/auth/me -", "DELETE /api/memory/m1 tok-2"],
  );
});

test("a request is never replayed when the session now belongs to another user", async () => {
  const { api, onSessionChanged } = await signedInClient("u1", "tok-1");
  let changed = 0;
  onSessionChanged(() => changed++);
  // Another tab signed in as u2: the cookie (and so /auth/me) is u2's now
  responder = (url) => (url.endsWith("/auth/me") ? json(200, me("u2", "tok-u2")) : json(403, CSRF_403));
  await assert.rejects(api.saveAccountCredentials("ga4", { property_id: "123" }), (e) => {
    assert.equal(e.sessionChanged, true);
    assert.match(e.message, /W innej karcie zalogowano się na inne konto/);
    return true;
  });
  assert.equal(calls.filter((c) => c.init.method === "PUT").length, 1, "the PUT was sent once, never as u2");
  assert.equal(changed, 1, "the app was told to resynchronise");
  // The other user's token was not adopted by this request path
  responder = () => json(204);
  await api.deleteMemory("m");
  assert.equal(calls.at(-1).init.headers["X-CSRF-Token"], "tok-1");
});

test("a CSRF refresh that ends in 401 gives up and reports the ended session", async () => {
  const { api, onUnauthorized } = await signedInClient();
  let ended = 0;
  onUnauthorized(() => ended++);
  responder = (url) => (url.endsWith("/auth/me") ? json(401, { detail: "Zaloguj się." }) : json(403, CSRF_403));
  await assert.rejects(api.deleteMemory("m"), (e) => e.status === 403);
  assert.equal(ended, 1);
  assert.equal(calls.filter((c) => c.init.method === "DELETE").length, 1);
});

test("429 uses Retry-After in Polish", async () => {
  const { api } = await freshClient();
  responder = () =>
    json(429, { detail: "Zbyt wiele nieudanych prób logowania. Spróbuj ponownie za chwilę." }, { "Retry-After": "299" });
  await assert.rejects(api.login("a@example.com", "x"), (e) => {
    assert.equal(e.message, "Zbyt wiele nieudanych prób logowania. Spróbuj ponownie za 5 min.");
    assert.equal(e.retryAfter, 299);
    return true;
  });
  responder = () => json(429, { detail: "Masz już trwającą analizę. Poczekaj na jej wynik." });
  await assert.rejects(api.startRun("a", { query: "abc" }), (e) => e.message === "Masz już trwającą analizę. Poczekaj na jej wynik.");
});

test("422 becomes a readable Polish message", async () => {
  const { api } = await freshClient();
  responder = () =>
    json(422, {
      detail: [
        { type: "string_too_short", loc: ["body", "query"], msg: "x", ctx: { min_length: 3 } },
        { type: "less_than_equal", loc: ["body", "context", "horizon_months"], msg: "x", ctx: { le: 36 } },
        { type: "value_error", loc: ["body", "context"], msg: "Value error, horizon_start and horizon_end must be given together" },
        { type: "string_too_long", loc: ["body", "context", "goals", 2], msg: "x", ctx: { max_length: 300 } },
      ],
    });
  await assert.rejects(
    api.startRun("a", { query: "ab" }),
    (e) =>
      e.message ===
      "Popraw dane: Zadanie – za mało znaków (minimum 3); Horyzont – wartość może wynosić najwyżej 36; " +
        "podaj obie daty horyzontu (początek i koniec); Cele (pozycja 3) – za dużo znaków (maksimum 300).",
  );
});

test("422 field names are looked up as own keys only", async () => {
  const { api } = await freshClient();
  responder = () => json(422, { detail: [{ type: "missing", loc: ["body", "constructor"], msg: "Field required" }] });
  await assert.rejects(api.createUserSource({}), (e) => e.message === "Popraw dane: constructor – pole jest wymagane.");
});

test("a missing optional module reads 'Funkcja niedostępna'; a real 404 keeps its Polish detail", async () => {
  const { api } = await freshClient();
  responder = () => json(404, { detail: "Not Found" });
  await assert.rejects(api.connections(), (e) => e.unavailable && e.message === "Funkcja niedostępna");
  responder = () => json(405, { detail: "Method Not Allowed" });
  await assert.rejects(api.createUserSource({}), (e) => e.unavailable && e.message === "Funkcja niedostępna");
  responder = () => json(404, { detail: "Nie ma takiego źródła." });
  await assert.rejects(api.deleteUserSource("x"), (e) => !e.unavailable && e.message === "Nie ma takiego źródła.");
  responder = () => json(404, { detail: "Not Found" });
  await assert.rejects(api.run("x"), (e) => !e.unavailable && e.message === "Nie znaleziono.");
});

test("path parameters are encoded; network errors and bad gateways are Polish", async () => {
  const { api } = await signedInClient();
  responder = () => json(204);
  await api.deleteConnection("a/../b?c");
  assert.equal(calls.at(-1).url, "/api/connections/a%2F..%2Fb%3Fc");
  responder = () => Promise.reject(new TypeError("Failed to fetch"));
  await assert.rejects(api.runs(), (e) => e.status === 0 && e.message.startsWith("Brak połączenia"));
  responder = () => new Response("<html>bad gateway</html>", { status: 502 });
  await assert.rejects(api.runs(), (e) => e.message.startsWith("Serwer jest chwilowo niedostępny"));
});

test("logout forgets the CSRF token", async () => {
  const { api } = await signedInClient();
  responder = () => json(204);
  await api.logout();
  await api.deleteMemory("m");
  assert.equal(calls.at(-1).init.headers["X-CSRF-Token"], undefined);
});
