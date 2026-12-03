// Tabs of one browser follow one signed-in user (frontend/session-sync.js).
// Uses Node's own BroadcastChannel, like two tabs of a browser.
// Run from the project root:  node --test "frontend/tests/*.test.mjs"

import assert from "node:assert/strict";
import { after, test } from "node:test";

import { CHANNEL_NAME, SIGNED_OUT_NOTICE, createSessionSync } from "../session-sync.js";

const channels = [];
after(() => channels.forEach((c) => c.close()));

function channel(name) {
  const c = new BroadcastChannel(name);
  channels.push(c);
  return c;
}

/** A tab showing `userId` (null: the sign-in screen); `answer` is what GET /auth/me does. */
function tab(name, userId, answer) {
  const seen = [];
  let currentUser = userId;
  let meCalls = 0;
  let resolveCalled;
  const called = new Promise((resolve) => (resolveCalled = resolve));
  const sync = createSessionSync({
    me: () => {
      meCalls++;
      resolveCalled();
      return answer();
    },
    currentUserId: () => currentUser,
    onSameUser: (user) => seen.push(["same", user.id]),
    onOtherUser: (user) => {
      seen.push(["other", user.id]);
      currentUser = user.id;
    },
    onSignedOut: (notice) => {
      seen.push(["signed-out", notice]);
      currentUser = null;
    },
    channel: channel(name),
  });
  return { sync, seen, called, meCalls: () => meCalls };
}

const signedOut = () => Promise.reject(Object.assign(new Error("Zaloguj się."), { status: 401 }));
const user = (id) => () => Promise.resolve({ user: { id, email: `${id}@example.com` }, csrf_token: "t" });
const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

test("a logout in one tab signs the other tabs out", async () => {
  const name = `${CHANNEL_NAME}-1`;
  const other = tab(name, "u1", signedOut);
  const here = createSessionSync({ me: user("u1"), currentUserId: () => null, channel: channel(name) });
  here.tell("logout");
  await other.called;
  await settle();
  assert.deepEqual(other.seen, [["signed-out", SIGNED_OUT_NOTICE.logout]]);
});

test("a sign-in as someone else replaces the other tabs' user", async () => {
  const name = `${CHANNEL_NAME}-2`;
  const showsA = tab(name, "a", user("b"));
  const signInScreen = tab(name, null, user("b"));
  const showsB = tab(name, "b", user("b"));
  createSessionSync({ me: user("b"), currentUserId: () => "b", channel: channel(name) }).tell("login");
  await Promise.all([showsA.called, signInScreen.called, showsB.called]);
  await settle();
  assert.deepEqual(showsA.seen, [["other", "b"]]);
  assert.deepEqual(signInScreen.seen, [["other", "b"]], "a tab on the sign-in screen follows the new session");
  assert.deepEqual(showsB.seen, [["same", "b"]]);
});

test("an ended session or a network error", async () => {
  const ended = tab(`${CHANNEL_NAME}-3`, "u1", signedOut);
  assert.equal(await ended.sync.resync("expired"), "signed-out");
  assert.deepEqual(ended.seen, [["signed-out", SIGNED_OUT_NOTICE.expired]]);

  const onSignIn = tab(`${CHANNEL_NAME}-4`, null, signedOut);
  assert.equal(await onSignIn.sync.resync(), "unchanged", "nothing to sign out");

  const offline = tab(`${CHANNEL_NAME}-5`, "u1", () => Promise.reject(new Error("Brak połączenia z serwerem.")));
  assert.equal(await offline.sync.resync(), "unchanged");
  assert.deepEqual(offline.seen, [], "network trouble does not sign anyone out");
});

test("unknown messages are ignored and only fixed codes are sent", async () => {
  const name = `${CHANNEL_NAME}-6`;
  const listener = tab(name, "u1", user("u1"));
  const raw = channel(name);
  for (const msg of [null, "logout", 42, { type: "other" }, { reason: "logout" }]) raw.postMessage(msg);
  await settle();
  assert.equal(listener.meCalls(), 0);

  const received = [];
  const spy = channel(name);
  spy.onmessage = (e) => received.push(e.data);
  const sender = createSessionSync({ me: user("u1"), currentUserId: () => "u1", channel: channel(name) });
  sender.tell("<img src=x onerror=alert(1)>");
  sender.tell("password");
  await settle();
  assert.deepEqual(received, [{ type: "session", reason: "password" }]);
});

test("concurrent resyncs share one request", async () => {
  let release;
  let calls = 0;
  const sync = createSessionSync({
    me: () => {
      calls++;
      return new Promise((resolve) => (release = () => resolve({ user: { id: "u1" } })));
    },
    currentUserId: () => "u1",
    onSameUser: () => {},
  });
  const first = sync.resync();
  const second = sync.resync();
  await settle();
  release();
  assert.deepEqual(await Promise.all([first, second]), ["same-user", "same-user"]);
  assert.equal(calls, 1);
});
