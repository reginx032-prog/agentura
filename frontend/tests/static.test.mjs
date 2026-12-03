// Source-level guards for the GUI: what the strict CSP and the security model
// rely on, checked over every file the server serves from frontend/.
// Run from the project root:  node --test "frontend/tests/*.test.mjs"

import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");

function files(dir = ROOT) {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "tests" ? [] : files(path);
    return /\.(js|html|css)$/.test(name) ? [path] : [];
  });
}

const sources = files().map((path) => ({ path, name: relative(ROOT, path).replaceAll("\\", "/"), text: readFileSync(path, "utf8") }));
const scripts = sources.filter((f) => f.name.endsWith(".js"));
/** Code without // and /* *\/ comments (good enough for these files: no "//" inside their strings but URLs). */
const code = (f) => f.text.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:"'`])\/\/.*$/gm, "$1");

test("index.html loads one module script and has no inline script, style or handler", () => {
  const html = sources.find((f) => f.name === "index.html").text;
  assert.match(html, /<html lang="pl">/);
  const scriptTags = html.match(/<script\b[^>]*>/g) || [];
  assert.deepEqual(scriptTags, ['<script type="module" src="app.js">']);
  assert.ok(!/<script\b[^>]*>(?!\s*<\/script>)/.test(html), "inline script");
  assert.ok(!/<style\b/i.test(html) && !/\sstyle\s*=/i.test(html), "inline style");
  assert.ok(!/\son[a-z]+\s*=/i.test(html), "inline event handler");
  assert.match(html, /<main id="main"/);
});

test("no inline styles, inline handlers or javascript: URLs in any template or script", () => {
  for (const f of scripts) {
    const c = code(f);
    // Attributes in templates are written name="value" (no spaces around "=")
    assert.ok(!/\sstyle=["'\\$]/i.test(c), `${f.name}: style attribute`);
    assert.ok(!/\.style\s*(\.|\[|=)/.test(c), `${f.name}: element.style`);
    assert.ok(!/\son[a-z]+=["'\\$]/i.test(c), `${f.name}: inline handler attribute`);
    assert.ok(!/\.on[a-z]+\s*=(?!=)/.test(c), `${f.name}: on* property handler (use addEventListener)`);
    assert.ok(!/["'`]javascript:/i.test(c), `${f.name}: javascript: URL`);
    assert.ok(!/\beval\s*\(|new\s+Function\s*\(|setTimeout\(\s*["'`]/.test(c), `${f.name}: code from strings`);
    assert.ok(!/insertAdjacentHTML|outerHTML\s*=|document\.write/.test(c), `${f.name}: other HTML sinks`);
  }
});

test("secrets and user data never go to browser storage or cookies", () => {
  for (const f of scripts) {
    const c = code(f);
    assert.ok(!/localStorage|sessionStorage|indexedDB|document\.cookie|caches\.open/.test(c), `${f.name}: browser storage`);
  }
});

test("api.js is the only place that knows URLs or calls fetch", () => {
  for (const f of scripts.filter((s) => s.name !== "api.js")) {
    const c = code(f);
    assert.ok(!/\bfetch\s*\(|XMLHttpRequest|sendBeacon/.test(c), `${f.name}: network call outside api.js`);
    assert.ok(!/["'`]\/api\//.test(c), `${f.name}: API path outside api.js`);
  }
});

test("the browser leaves the app only through safeRedirectUrl()", () => {
  for (const f of scripts) {
    const c = code(f);
    for (const m of c.matchAll(/location\.(assign|replace)\(([^)]*)\)|location\.href\s*=|window\.open\(/g)) {
      assert.equal(f.name, "views/sources.js", `${f.name}: ${m[0]}`);
      assert.match(m[0], /^location\.assign\(url\)$/, m[0]);
      assert.match(c, /const url = safeRedirectUrl\(/, "the URL comes from safeRedirectUrl()");
    }
  }
});

test("lookups keyed by server or URL values use own keys only", () => {
  for (const f of scripts) {
    const c = code(f);
    assert.ok(!/\bin\s+counts\b/.test(c), `${f.name}: "in" walks the prototype chain`);
  }
  const app = code(sources.find((f) => f.name === "app.js"));
  assert.match(app, /Object\.hasOwn\(ROUTES, name\)/, "routes: #/constructor must not reach Object.prototype");
});

test("every form control in the templates has a label", () => {
  const problems = [];
  for (const f of scripts.concat(sources.filter((s) => s.name.endsWith(".html")))) {
    for (const m of f.text.matchAll(/<(input|select|textarea)\b([^>]*)>/g)) {
      const attrs = m[2];
      if (/type="hidden"/.test(attrs)) continue;
      const id = /\sid="([^"]+)"/.exec(attrs)?.[1];
      const before = f.text.slice(Math.max(0, m.index - 200), m.index);
      const wrapped = /<label\b[^>]*>[^<]*$/.test(before); // <label><input ...> text</label>
      const labelled = id && f.text.includes(`for="${id}"`);
      const named = /\saria-label(ledby)?="/.test(attrs);
      if (!wrapped && !labelled && !named) problems.push(`${f.name}: ${m[0].slice(0, 80)}`);
    }
  }
  assert.deepEqual(problems, []);
});

test("every view module mounts and every named import exists", async () => {
  const problems = [];
  for (const f of scripts.filter((s) => s.name !== "app.js")) {
    for (const m of f.text.matchAll(/import\s*\{([^}]*)\}\s*from\s*"([^"]+)"/g)) {
      const mod = await import(pathToFileURL(resolve(dirname(f.path), m[2])).href);
      for (const raw of m[1].split(",")) {
        const name = raw.trim().split(/\s+as\s+/)[0];
        if (name && !(name in mod)) problems.push(`${f.name}: ${name} is not exported by ${m[2]}`);
      }
    }
  }
  const app = sources.find((f) => f.name === "app.js");
  for (const m of app.text.matchAll(/import\s*(?:\{([^}]*)\}|\*\s*as\s*(\w+))\s*from\s*"([^"]+)"/g)) {
    const mod = await import(pathToFileURL(resolve(ROOT, m[3])).href);
    if (m[2] && typeof mod.mount !== "function") problems.push(`app.js: ${m[3]} has no mount()`);
    for (const raw of (m[1] || "").split(",")) {
      const name = raw.trim();
      if (name && !(name in mod)) problems.push(`app.js: ${name} is not exported by ${m[3]}`);
    }
  }
  assert.deepEqual(problems, []);
});
