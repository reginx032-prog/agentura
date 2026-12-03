// Renders an AgentRun (report, inputs, timeline, usage) as an HTML string.
// Pure functions: every value from the server goes through esc() or extLink().

import {
  CONFIDENCE,
  DIRECTION,
  EVIDENCE,
  PRIORITY,
  REPORT_SOURCE_KIND,
  esc,
  extLink,
  fmtDate,
  fmtDateTime,
  fmtDuration,
  fmtNumber,
  fmtRange,
  fmtSeconds,
  fmtTime,
  label,
  plural,
  safeUrl,
  shorten,
  token,
} from "./util.js";

const card = (title, inner, cls = "") =>
  `<section class="card report-card ${cls}"><h3>${esc(title)}</h3>${inner}</section>`;

const emptyNote = (text) => `<p class="muted">${esc(text)}</p>`;

const bullets = (items) => `<ul class="bullets">${items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;

const tag = (text, cls = "") => `<span class="tag ${cls}">${esc(text)}</span>`;

const levelTag = (name, labels, value) => tag(`${name}: ${label(labels, value)}`, `level-${token(value)}`);

// ---------------------------------------------------------------- pending

export function renderPendingHtml(job, paid) {
  const note = paid
    ? "Z prawdziwym modelem analiza trwa zwykle 2–4 minuty."
    : "W trybie demo wynik pojawi się za kilka sekund.";
  return `<section class="card pending-card">
    <h2 id="an-result-title" tabindex="-1">Analiza w toku</h2>
    <p class="pending-line"><span class="spinner" aria-hidden="true"></span>
      <span>Agent ${esc(job.agentName)} pracuje nad zadaniem: <q>${esc(shorten(job.task.query, 240))}</q></span></p>
    <p class="muted">${esc(note)} W tym czasie możesz przeglądać historię i inne zakładki:
      gdy wynik będzie gotowy, pokażemy go tutaj albo podamy do niego link.</p>
  </section>`;
}

// ---------------------------------------------------------------- run

export function renderRunHtml(run, agentName) {
  const r = run.report;
  const ok = run.status === "succeeded" && r;
  const meta = [agentName, fmtDateTime(run.started_at)];
  if (r) meta.push(`horyzont: ${fmtRange(r.horizon_start, r.horizon_end)}`);
  const head = `<header class="result-head">
    <h2 id="an-result-title" tabindex="-1">${ok ? "Wynik analizy" : "Analiza nieudana"}</h2>
    <p class="muted">${meta.map(esc).join(" · ")}</p>
  </header>`;
  const body = r ? reportSections(r, run) : failure(run);
  return head + body + inputCard(run, agentName) + timelineCard(run);
}

function failure(run) {
  return card(
    "Co poszło nie tak",
    `<p class="error">${esc(run.error || "Analiza zakończyła się błędem.")}</p>
     <p class="muted">Przebieg pracy agenta poniżej pokazuje, na którym etapie wystąpił problem.</p>`,
    "card-error",
  );
}

function reportSections(r, run) {
  // Written only by the platform's own checks (the model cannot produce this field)
  const warnings = Array.isArray(run?.platform_warnings) ? run.platform_warnings : [];
  return [
    card("Podsumowanie", `<p class="summary">${esc(r.summary)}</p>`, "card-summary"),
    warnings.length
      ? card(
          "Uwagi kontroli platformy",
          `<p class="muted small">Raport przyjęto mimo tych uwag automatycznej kontroli. Uwzględnij je przy decyzjach.</p>${problemList(warnings)}`,
        )
      : "",
    card("Rekomendacje", recommendations(r.recommendations)),
    card("Założenia", r.assumptions?.length ? bullets(r.assumptions) : emptyNote("Agent nie zapisał założeń.")),
    card(
      "Czego brakuje w danych",
      r.data_gaps?.length
        ? `<p class="muted small">Te dane poprawiłyby trafność kolejnej analizy:</p>${bullets(r.data_gaps)}`
        : emptyNote("Agent nie zgłosił braków w danych."),
    ),
    card("Trendy", trends(r.trends)),
    card("Wnioski", insights(r.insights)),
    card("Ryzyka", risks(r.risks)),
    card("Źródła", sources(r.sources)),
  ].join("");
}

function recommendations(items) {
  if (!items?.length) return emptyNote("Agent nie przedstawił rekomendacji.");
  // The model's order is its ranking: keep it.
  return `<ol class="items recs">${items
    .map(
      (x) => `<li class="item">
        <h4>${esc(x.title)}</h4>
        <div class="meta">
          ${levelTag("priorytet", PRIORITY, x.priority)}
          ${levelTag("pewność", CONFIDENCE, x.confidence)}
          ${x.start_date || x.end_date ? tag(fmtRange(x.start_date, x.end_date), "tag-date") : ""}
          ${x.timeframe ? tag(x.timeframe) : ""}
        </div>
        <p>${esc(x.rationale)}</p>
        ${x.actions?.length ? `<p class="sublabel">Działania</p>${bullets(x.actions)}` : ""}
        ${x.kpis?.length ? `<p class="sublabel">KPI</p>${bullets(x.kpis)}` : ""}
      </li>`,
    )
    .join("")}</ol>`;
}

function trends(items) {
  if (!items?.length) return emptyNote("Agent nie wskazał trendów.");
  return `<ul class="items">${items
    .map(
      (t) => `<li class="item">
        <h4>${esc(t.name)}</h4>
        <div class="meta">
          ${tag(`trend ${label(DIRECTION, t.direction)}`, `dir-${token(t.direction)}`)}
          ${tag(`dowody: ${label(EVIDENCE, t.evidence_type)}`)}
          ${levelTag("pewność", CONFIDENCE, t.confidence)}
        </div>
        <p>${esc(t.evidence)}</p>
      </li>`,
    )
    .join("")}</ul>`;
}

function insights(items) {
  if (!items?.length) return emptyNote("Brak wniosków.");
  return `<ul class="items">${items
    .map((i) => `<li class="item"><h4>${esc(i.title)}</h4><p>${esc(i.detail)}</p></li>`)
    .join("")}</ul>`;
}

function risks(items) {
  if (!items?.length) return emptyNote("Agent nie wskazał ryzyk.");
  return `<ul class="items">${items
    .map(
      (x) => `<li class="item"><h4>${esc(x.risk)}</h4>
        <p><span class="sublabel-inline">Jak ograniczyć:</span> ${esc(x.mitigation)}</p></li>`,
    )
    .join("")}</ul>`;
}

function sources(items) {
  if (!items?.length) return emptyNote("Raport nie podaje źródeł.");
  const anyChecked = items.some((s) => s.verified === true || s.verified === false);
  const list = items
    .map((s) => {
      const title = s.title || s.url || "Źródło bez nazwy";
      const main = safeUrl(s.url)
        ? extLink(s.url, title)
        : `${esc(title)}${s.url ? ` <span class="muted small break">${esc(s.url)}</span>` : ""}`;
      const badges = [
        tag(label(REPORT_SOURCE_KIND, s.kind)),
        s.verified === true ? tag("potwierdzone w wynikach", "tag-ok") : "",
        s.verified === false ? tag("niepotwierdzone", "tag-warn") : "",
        s.page_age ? tag(`data strony: ${s.page_age}`) : "",
      ].join("");
      return `<li><span class="source-title">${main}</span><div class="meta">${badges}</div></li>`;
    })
    .join("");
  const legend = anyChecked
    ? `<p class="muted small">„Potwierdzone w wynikach”: agent naprawdę otrzymał ten adres z wyszukiwania lub narzędzi.
       „Niepotwierdzone”: adresu nie było w otrzymanych wynikach, więc sprawdź go przed użyciem.</p>`
    : "";
  return `<ul class="sources">${list}</ul>${legend}`;
}

// ---------------------------------------------------------------- inputs

function requestedHorizon(c) {
  if (c.horizon_start && c.horizon_end) return `własny zakres: ${fmtRange(c.horizon_start, c.horizon_end)}`;
  if (c.horizon_months) {
    return `${c.horizon_months} ${plural(c.horizon_months, "miesiąc", "miesiące", "miesięcy")} od daty odniesienia`;
  }
  if (c.horizon) return `opisowo: ${c.horizon}`;
  return "nie określono (agent dobrał sam)";
}

function inputCard(run, agentName) {
  const t = run.task || {};
  const c = t.context || {};
  const rows = [];
  const row = (k, v) => rows.push(`<div class="kv-row"><dt>${esc(k)}</dt><dd>${v}</dd></div>`);
  row("Zadanie", `<span class="pre-line">${esc(t.query)}</span>`);
  if (c.brand) row("Marka", esc(c.brand));
  if (c.market) row("Rynek", esc(c.market));
  row("Horyzont (zadany)", esc(requestedHorizon(c)));
  if (run.report) row("Horyzont raportu", esc(fmtRange(run.report.horizon_start, run.report.horizon_end)));
  if (run.reference_date) row("Data odniesienia", esc(fmtDate(run.reference_date)));
  if (c.budget) row("Budżet", esc(c.budget));
  if (c.goals?.length) row("Cele", bullets(c.goals));
  if (c.notes) row("Uwagi", `<span class="pre-line">${esc(c.notes)}</span>`);
  if (c.data && typeof c.data === "object" && Object.keys(c.data).length) {
    const json = JSON.stringify(c.data, null, 2);
    row(
      "Dane",
      `<details><summary>Dołączone dane (${esc(fmtNumber(json.length))} ${plural(json.length, "znak", "znaki", "znaków")})</summary>
       <pre class="code">${esc(json)}</pre></details>`,
    );
  }
  row("Agent", esc(`${agentName}, wersja ${run.agent_version}`));
  row("Tryb", esc(run.provider === "demo" ? "demo (bez modelu AI)" : `model AI (${run.provider})`));
  row("Uruchomiono", esc(fmtDateTime(run.started_at)));
  return card("Dane wejściowe", `<dl class="kv">${rows.join("")}</dl>`);
}

// ---------------------------------------------------------------- timeline

function prettyJson(value) {
  try {
    return JSON.stringify(value ?? {}, null, 2);
  } catch {
    return String(value);
  }
}

function prettyText(value) {
  if (typeof value !== "string") return prettyJson(value);
  const s = value.trim();
  if (s.startsWith("{") || s.startsWith("[")) {
    try {
      return JSON.stringify(JSON.parse(s), null, 2);
    } catch {
      return value; // truncated or not JSON: show as is
    }
  }
  return value;
}

const time = (ev) => `<time class="ev-time" datetime="${esc(ev.at)}">${esc(fmtTime(ev.at))}</time>`;

function plainEvent(ev, cls, html) {
  return `<li class="ev ${cls}">${time(ev)}<div class="ev-body">${html}</div></li>`;
}

function detailsEvent(ev, cls, summary, content) {
  return `<li class="ev ${cls}">${time(ev)}<details class="ev-body"><summary>${esc(summary)}</summary>
    <pre class="code">${esc(content)}</pre></details></li>`;
}

function problemList(problems) {
  return Array.isArray(problems) && problems.length ? bullets(problems.map(String)) : "";
}

function modelTurn(ev) {
  const d = ev.data || {};
  const bits = [];
  if (typeof d.seconds === "number") bits.push(fmtSeconds(d.seconds));
  if (d.model) bits.push(`model: ${d.model}`);
  if (d.fell_back) bits.push("użyto modelu zapasowego");
  if (d.stop_reason && !["tool_use", "end_turn"].includes(d.stop_reason)) bits.push(`zakończenie: ${d.stop_reason}`);
  const meta = bits.length ? ` <span class="muted small">(${esc(bits.join(", "))})</span>` : "";
  return plainEvent(ev, "ev-turn", `<p class="pre-line">${esc(ev.message)}${meta}</p>`);
}

function serverTool(ev) {
  const d = ev.data || {};
  let summary = ev.message || "Narzędzie po stronie modelu";
  if (typeof d.results === "number") summary += ` (${d.results} ${plural(d.results, "wynik", "wyniki", "wyników")})`;
  if (d.error) summary += ` – błąd: ${d.error}`;
  const parts = [];
  if (d.code) parts.push(`<p class="sublabel">Kod</p><pre class="code">${esc(d.code)}</pre>`);
  if (d.stdout) parts.push(`<p class="sublabel">Wynik</p><pre class="code">${esc(d.stdout)}</pre>`);
  if (d.stderr) parts.push(`<p class="sublabel">Komunikaty błędów</p><pre class="code">${esc(d.stderr)}</pre>`);
  if (d.return_code !== undefined && d.return_code !== null) {
    parts.push(`<p class="muted small">Kod wyjścia: ${esc(d.return_code)}</p>`);
  }
  const cls = d.error ? "ev-server ev-error" : "ev-server";
  if (!parts.length) return plainEvent(ev, cls, `<p>${esc(summary)}</p>`);
  return `<li class="ev ${cls}">${time(ev)}<details class="ev-body"><summary>${esc(summary)}</summary>${parts.join("")}</details></li>`;
}

function eventItem(ev) {
  const d = ev.data || {};
  switch (ev.type) {
    case "progress":
      return plainEvent(
        ev,
        "ev-progress",
        `<p class="ev-label">Notatka agenta</p><p class="pre-line">${esc(ev.message)}</p>`,
      );
    case "model_turn":
      return modelTurn(ev);
    case "server_tool":
      return serverTool(ev);
    case "tool_call":
      return detailsEvent(ev, "ev-tool", `Wywołanie narzędzia: ${ev.message}`, prettyJson(d.input));
    case "tool_result":
      return detailsEvent(
        ev,
        d.is_error ? "ev-tool ev-error" : "ev-tool",
        `Wynik narzędzia: ${ev.message}${d.is_error ? " (błąd)" : ""}`,
        prettyText(d.output ?? ""),
      );
    case "report_rejected":
      return plainEvent(
        ev,
        "ev-rejected",
        `<p><strong>${esc(ev.message)}</strong></p>${
          Array.isArray(d.problems) && d.problems.length ? `<p class="small">Uwagi platformy:</p>${problemList(d.problems)}` : ""
        }`,
      );
    case "report_submitted":
      return plainEvent(
        ev,
        "ev-ok",
        `<p><strong>${esc(ev.message)}</strong></p>${
          Array.isArray(d.accepted_with_problems) && d.accepted_with_problems.length
            ? `<p class="small">Przyjęty z uwagami:</p>${problemList(d.accepted_with_problems)}`
            : ""
        }`,
      );
    case "notice":
      return plainEvent(ev, "ev-rejected", `<p class="ev-label">Komunikat platformy</p><p>${esc(ev.message)}</p>`);
    case "run_failed":
      return plainEvent(ev, "ev-error", `<p class="error">${esc(ev.message)}</p>`);
    case "run_finished":
      return plainEvent(ev, "ev-ok", `<p><strong>${esc(ev.message)}</strong></p>`);
    default:
      return plainEvent(ev, "", `<p>${esc(ev.message)}</p>`);
  }
}

function usageFooter(run) {
  const u = run.usage || {};
  const started = Date.parse(run.started_at);
  const finished = Date.parse(run.finished_at);
  const seconds = Number.isFinite(started) && Number.isFinite(finished) ? (finished - started) / 1000 : null;
  const items = [
    ["Tokeny wejściowe", fmtNumber(u.input_tokens)],
    ["Z pamięci podręcznej (odczyt / zapis)", `${fmtNumber(u.cache_read_input_tokens)} / ${fmtNumber(u.cache_creation_input_tokens)}`],
    ["Tokeny wyjściowe", fmtNumber(u.output_tokens)],
    ["Wyszukiwania w sieci", fmtNumber(u.web_search_requests)],
    ["Kroki modelu", fmtNumber(u.model_turns)],
    ["Czas", seconds !== null ? fmtDuration(seconds) : "–"],
    ["Modele", run.served_models?.length ? run.served_models.join(", ") : "–"],
  ];
  return `<footer class="usage">
    <h4>Zużycie i czas</h4>
    <dl class="usage-list">${items.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>
  </footer>`;
}

function timelineCard(run) {
  const events = Array.isArray(run.events) ? run.events : [];
  const list = events.length
    ? `<ol class="timeline">${events.map(eventItem).join("")}</ol>`
    : emptyNote("Brak zapisanych zdarzeń.");
  return card("Przebieg pracy agenta", list + usageFooter(run), "timeline-card");
}
