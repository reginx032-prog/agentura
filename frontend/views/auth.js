// Sign-in and registration screens (shown instead of the app when there is no session).

import { announce, clearInvalidOnInput, errorText, flagField, setFormBusy, setStatus, validateForm } from "./util.js";

const SCREENS = {
  login: {
    title: "Zaloguj się",
    submit: "Zaloguj się",
    switchText: "Nie masz konta?",
    switchButton: "Załóż konto",
  },
  register: {
    title: "Załóż konto",
    submit: "Załóż konto",
    switchText: "Masz już konto?",
    switchButton: "Zaloguj się",
  },
};

function markup(mode) {
  const s = SCREENS[mode];
  const register = mode === "register";
  return `
  <div class="auth-wrap">
    <section class="card auth-card" aria-labelledby="auth-title">
      <p class="eyebrow">Agent Platform</p>
      <h1 id="auth-title" tabindex="-1">${s.title}</h1>
      <p class="muted">Analiza trendów i strategia marketingowa z agentami AI.</p>
      <p id="auth-notice" class="notice-inline" role="status" aria-live="polite"></p>
      <form id="auth-form" class="form" novalidate>
        <div class="field">
          <label for="auth-email">E-mail</label>
          <input id="auth-email" name="email" type="email" required maxlength="254" autocomplete="username"
            autocapitalize="off" spellcheck="false" data-label="E-mail">
        </div>
        <div class="field">
          <label for="auth-password">Hasło</label>
          <input id="auth-password" name="password" type="password" required
            ${register ? 'minlength="12" maxlength="128" autocomplete="new-password" aria-describedby="auth-password-help"' : 'maxlength="256" autocomplete="current-password"'}
            data-label="Hasło">
          ${register ? '<p id="auth-password-help" class="help">Co najmniej 12 znaków. Nie używaj fragmentu adresu e-mail ani prostych ciągów znaków.</p>' : ""}
          <label class="check small"><input type="checkbox" id="auth-show"> Pokaż hasło</label>
        </div>
        ${
          register
            ? `<div class="field">
          <label for="auth-name">Imię lub nazwa <span class="optional">(opcjonalnie)</span></label>
          <input id="auth-name" name="display_name" maxlength="100" autocomplete="name" data-label="Imię lub nazwa">
        </div>`
            : ""
        }
        <div class="actions">
          <button type="submit" class="btn btn-primary">${s.submit}</button>
        </div>
        <p id="auth-status" class="status" role="status" aria-live="polite"></p>
      </form>
      <p class="auth-switch">${s.switchText} <button type="button" id="auth-switch" class="btn-link">${s.switchButton}</button></p>
    </section>
  </div>`;
}

/**
 * Which field a server error is about ("email", "password" or null). Password
 * rules may mention the e-mail ("Hasło nie może zawierać nazwy z adresu
 * e-mail."), so they are recognised first.
 */
export function errorField(err, mode) {
  const status = err?.status;
  const message = String(err?.message || "");
  if (mode === "login") return status === 401 ? "password" : null; // generic: never says which one
  if (status === 409) return "email";
  if (/hasło/i.test(message)) return "password";
  if (/e-mail/i.test(message)) return "email";
  return null;
}

/**
 * Renders the sign-in (or registration) screen into container.
 * onSignedIn(user) is called with the user after a successful login/registration.
 */
export function mountAuth(container, { api, notice = "", onSignedIn, mode = "login" }) {
  let current = mode;

  function render(focusTitle) {
    container.innerHTML = markup(current);
    const form = container.querySelector("#auth-form");
    const status = container.querySelector("#auth-status");
    const password = container.querySelector("#auth-password");
    clearInvalidOnInput(form);

    container.querySelector("#auth-show").addEventListener("change", (e) => {
      password.type = e.target.checked ? "text" : "password";
    });

    container.querySelector("#auth-switch").addEventListener("click", () => {
      const email = form.elements.namedItem("email").value;
      current = current === "login" ? "register" : "login";
      render(true);
      container.querySelector("#auth-email").value = email;
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const problem = validateForm(form);
      if (problem) {
        setStatus(status, problem.message, "error");
        flagField(problem.el);
        return;
      }
      const email = form.elements.namedItem("email").value.trim();
      const secret = password.value;
      setStatus(status, current === "login" ? "Logowanie…" : "Zakładanie konta…");
      setFormBusy(form, true);
      try {
        const me =
          current === "login"
            ? await api.login(email, secret)
            : await api.register(email, secret, form.elements.namedItem("display_name").value.trim());
        password.value = "";
        onSignedIn(me.user);
      } catch (err) {
        setFormBusy(form, false);
        setStatus(status, errorText(err), "error");
        const which = errorField(err, current);
        if (current === "login" && which === "password") {
          password.value = "";
          password.focus();
        } else if (which === "email") {
          flagField(form.elements.namedItem("email"));
        } else if (which === "password") {
          flagField(password);
        }
      }
    });

    if (focusTitle) container.querySelector("#auth-title").focus();
    else container.querySelector("#auth-email").focus();
  }

  render(false);
  if (notice) announce(container.querySelector("#auth-notice"), notice);
}
