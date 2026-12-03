// Keeps the tabs of one browser on the same signed-in user.
//
// The tabs share the session cookie. A tab that signs in, signs out, renews the
// session (password change) or finds it ended tells the others, and each of
// them asks the server who is signed in now. So no tab keeps showing, or acting
// on, the previous user's data. Only a fixed reason code travels on the
// channel, and nothing received from it is ever rendered.

export const CHANNEL_NAME = "agent-platform-session";

const REASONS = new Set(["login", "logout", "expired", "password"]);

export const SIGNED_OUT_NOTICE = {
  logout: "Wylogowano w innej karcie.",
  expired: "Sesja wygasła lub została zakończona. Zaloguj się ponownie.",
};

/**
 * me()                 GET /auth/me: resolves {user, csrf_token}, rejects with status 401 when signed out
 * currentUserId()      id of the user this tab shows, or null on the sign-in screen
 * onSameUser(user)     the same person is still signed in (fresh details)
 * onOtherUser(user)    someone else is signed in now, or someone signed in while this tab showed the sign-in screen
 * onSignedOut(notice)  nobody is signed in any more
 * channel              a BroadcastChannel, or null when the browser has none
 */
export function createSessionSync({ me, currentUserId, onSameUser, onOtherUser, onSignedOut, channel = null }) {
  let pending = null;

  /** Asks the server who is signed in now and follows it. Resolves with what happened. */
  function resync(reason = "expired") {
    if (pending) return pending;
    pending = Promise.resolve()
      .then(me)
      .then(
        (data) => {
          const user = data?.user;
          if (!user || typeof user.id !== "string") return "ignored";
          if (currentUserId() === user.id) {
            onSameUser(user);
            return "same-user";
          }
          onOtherUser(user);
          return "other-user";
        },
        (err) => {
          // Network trouble says nothing about the session: leave the screen as it is
          if (err?.status !== 401 || currentUserId() === null) return "unchanged";
          onSignedOut(reason === "logout" ? SIGNED_OUT_NOTICE.logout : SIGNED_OUT_NOTICE.expired);
          return "signed-out";
        },
      )
      .finally(() => {
        pending = null;
      });
    return pending;
  }

  /** Tells the other tabs that the session changed here (reason: a fixed code). */
  function tell(reason) {
    if (!REASONS.has(reason)) return;
    try {
      channel?.postMessage({ type: "session", reason });
    } catch {
      /* a closed channel only means that no other tab listens */
    }
  }

  channel?.addEventListener("message", (event) => {
    const msg = event?.data;
    if (!msg || typeof msg !== "object" || msg.type !== "session") return;
    resync(msg.reason === "logout" ? "logout" : "expired");
  });

  return { resync, tell };
}
