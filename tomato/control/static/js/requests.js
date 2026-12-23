// The list of requests. Click one to read its story: who asked what, who answered, and how long it took.
import { api, count, h, millis, repeat, rupees, when } from "./dom.js";
import { closePanel, input, menu, note, openPanel, options, problem, table, tag, topBar } from "./ui.js";

const PAGE = 50;
const OUTCOMES = [["", "All outcomes"], ["ok", "Answered"], ["refused", "Refused"], ["failed", "Failed"]];
const COLUMNS = { words: ["Time", "Team", "Outcome", "Model", ""], numbers: ["Took", "Tokens", "Cost"] };

// #requests/<trace id> opens one request, #requests/session/<id> shows all requests of a session.
export function requests(page, [wanted, sessionId = ""]) {
  const filter = { team: "", outcome: "", session: wanted === "session" ? sessionId : "" };
  let rows = [], reading = false; // reading: somebody opened older pages, so the list must stand still
  const list = h("div", {}, h("p", { class: "loading" }, "Loading…"));
  const older = h("button", { type: "button", hidden: true, onclick: showOlder }, "Show older ones");

  const change = name => value => { filter[name] = value; reading = false; data.now(); };
  const teams = menu("Team", [["", "All teams"]], change("team"));
  const sessionField = input("session", filter.session, { placeholder: "Session id", "aria-label": "Session id",
    onchange: e => change("session")(e.target.value.trim()) });
  page.replaceChildren(topBar("Requests", teams, menu("Outcome", OUTCOMES, change("outcome")), sessionField), list, h("div", {}, older));
  api("/teams").then(d => teams.append(...options(d.teams.map(t => [t.id, t.name]))), () => {});

  const fetchPage = before => {
    const chosen = Object.entries({ ...filter, before, limit: PAGE }).filter(([, value]) => value);
    return api(`/traces?${new URLSearchParams(chosen)}`).then(d => d.traces);
  };
  const data = repeat(5, async (stillWanted, background) => {
    if (background && reading) return;
    try {
      const fresh = await fetchPage();
      if (!stillWanted()) return;
      rows = fresh;
      older.hidden = fresh.length < PAGE;
      draw();
    } catch (e) {
      if (stillWanted()) list.replaceChildren(problem(e));
    }
  });
  async function showOlder() {
    reading = true;
    const more = await fetchPage(rows.at(-1).created_at).catch(() => []);
    rows = [...rows, ...more];
    older.hidden = more.length < PAGE;
    draw();
  }

  function draw() {
    const focused = document.activeElement?.dataset.id; // keep the keyboard's place in the list
    const cells = rows.map(t => Object.assign([
      when(t.created_at), t.team_name, outcome(t), t.model || "–", marks(t),
      millis(t.latency_ms), count(t.prompt_tokens + t.completion_tokens), rupees(t.cost_inr),
    ], { id: t.id }));
    list.replaceChildren(rows.length ? h("div", { class: "card" }, table(COLUMNS, cells, row => open(row.id))) : note("No requests found."));
    if (focused) list.querySelector(`[data-id="${focused}"]`)?.focus();
  }

  async function open(id) {
    const trace = await api(`/traces/${id}`).catch(() => null);
    if (!trace) return;
    history.replaceState(null, "", `#requests/${id}`); // so the address can be sent to a colleague
    openPanel(`Request at ${when(trace.created_at)}`, story(trace, session => {
      closePanel();
      sessionField.value = session;
      change("session")(session);
    }), () => {
      // Only if we are still here: the panel also closes when the visitor goes to another page.
      if (location.hash === `#requests/${id}`) history.replaceState(null, "", "#requests");
    });
  }
  if (wanted && wanted !== "session") open(wanted);
  return data.stop;
}

// ---------- short marks in the list ----------

const WHAT_HAPPENED = { 401: "wrong key", 429: "over a limit", 499: "client left", 502: "broken answer", 503: "nobody answered" };
export function outcome(t) {
  const words = t.error_code === "blocked_topic" ? "banned topic" : WHAT_HAPPENED[t.status];
  const [kind, sign, text] = t.status < 400 ? ["ok", "✓", "ok"]
    : t.status < 500 ? ["warn", "!", words || "refused"]
    : ["bad", "✕", words || "failed"];
  return h("span", { class: `chip ${kind}` }, h("span", { "aria-hidden": "true" }, sign), text);
}

function marks(t) {
  const all = {
    "from cache": t.cache === "hit",
    fallback: t.fallback,
    stream: t.stream,
    "details hidden": t.guardrails.hidden,
    "JSON repaired": t.guardrails.json === "repaired",
  };
  return Object.keys(all).filter(name => all[name]).map(tag);
}

// ---------- one request in full ----------

function story(t, showSession) {
  const fact = (name, value) => h("div", {}, h("dt", {}, name), h("dd", {}, value));
  const session = () => h("button", { class: "link", type: "button", onclick: () => showSession(t.session_id) }, t.session_id);
  const messages = [...(t.request?.messages || []), t.response && { ...t.response, role: "answer" }].filter(Boolean);
  return [
    h("dl", { class: "facts" },
      fact("Outcome", outcome(t)),
      fact("Team", t.team_name),
      fact("Asked for", `${t.requested_model} (${t.policy || "–"})`),
      t.prompt && fact("Prompt", h("a", { href: `#prompts/${t.prompt}` }, `${t.prompt}, version ${t.prompt_version}`)),
      fact("Answered by", t.model || "nobody"),
      fact("Cost", rupees(t.cost_inr)),
      fact("Tokens in / out", `${count(t.prompt_tokens)} / ${count(t.completion_tokens)}`),
      t.first_words_ms && fact("First words after", millis(t.first_words_ms)),
      fact("Gateway overhead", millis(t.overhead_ms)),
      t.session_id && fact("Session", session())),
    h("section", {}, h("h2", {}, "What happened"), h("div", { class: "steps" }, steps(t))),
    checks(t),
    messages.length > 0 && h("section", { class: "talk" }, h("h2", {}, "The conversation"), messages.map(message)),
    t.request?.left_out && h("p", { class: "soft" }, `The texts were too long to keep (${t.request.left_out}).`),
    h("p", { class: "soft" }, "Trace ", h("code", {}, t.id)),
  ];
}

// A small timeline: one bar for the gateway's own work, and one for every call to a provider.
const NOT_CALLED = { chaos: "not called: chaos test", resting: "not called: too many requests just now", circuit_open: "not called: its circuit is open", last_resort: "last resort" };
function steps(t) {
  const total = Math.max(t.latency_ms, 1);
  const place = ms => Math.min(1, ms / total) * 70 + "%"; // the last 30% are for the text behind a bar
  const step = (name, start, took, color, text) => h("div", { class: "step" }, h("span", {}, name), h("div", { class: "track" },
    h("i", { style: { left: place(start), width: place(took), background: color } }),
    h("span", { style: { left: `calc(${place(start + took)} + 8px)` } }, text)));

  let now = t.overhead_ms || 0;
  const all = t.overhead_ms ? [step("gateway", 0, t.overhead_ms, "var(--quiet)", millis(t.overhead_ms))] : [];
  for (const call of t.attempts) {
    if (call.reason) {
      all.push(step(call.provider, now, 0, "var(--quiet)", NOT_CALLED[call.reason] || call.reason));
      continue;
    }
    const queued = call.queued_ms || 0;
    if (queued > 9) all.push(step(call.provider, now, queued, "var(--quiet)", `waited ${millis(queued)} for a free place`));
    now += queued;
    const streamed = t.stream && call.ok && call === t.attempts.at(-1); // a stream lasts until the end
    const alone = (call.latency_ms || 0) - queued;
    const took = streamed ? Math.max(alone, total - now) : alone;
    const text = call.ok ? millis(took) : `${millis(took)}, failed (${call.status || "no answer"})`;
    all.push(step(call.provider, now, took, call.ok ? "var(--main)" : "var(--bad)", text));
    now += took + (call.then_waited_ms || 0);
  }
  return all;
}

const HIDDEN = { PHONE: "phone number", EMAIL: "email address", AADHAAR: "Aadhaar number", PAN: "PAN", CARD: "card number" };
const CHECKED_BY = { words: "its words", model: "a small model", remembered: "a small model, a moment ago" };
function checks(t) {
  const { hidden, topic, json, json_problems = [] } = t.guardrails;
  const why = json_problems.join("; ");
  const cache = t.cache_info || {};
  const found = Object.entries(hidden || {}).map(([kind, n]) => `${n} ${HIDDEN[kind] || kind}${n > 1 ? "s" : ""}`);
  const lines = [
    found.length > 0 && `Hidden before the request left us: ${found.join(", ")}`,
    topic?.blocked && `Banned topic: ${topic.blocked} (found by ${CHECKED_BY[topic.checked_by]})`,
    topic && !topic.blocked && (topic.checked_by === "unchecked"
      ? "The topic check didn't work, so the message was let through"
      : `No banned topic (checked by ${CHECKED_BY[topic.checked_by]})`),
    t.cache === "hit" && `Answered from the cache: an earlier question had the ${cache.how}`
      + `${cache.similarity < 1 ? ` (similarity ${cache.similarity})` : ""}. Saved ${rupees(t.saved_inr)}.`,
    t.cache === "miss" && "Not in the cache yet",
    cache.skipped && `Cache not used: ${cache.skipped}`,
    json === "ok" && "The JSON matched the schema",
    json === "repaired" && `The JSON didn't match the schema at first (${why}). One retry repaired it.`,
    json === "failed" && `The JSON didn't match the schema, even after a retry (${why}).`,
  ].filter(Boolean);
  return lines.length > 0 && h("section", {}, h("h2", {}, "Checks"), lines.map(line => h("p", {}, line)));
}

const SPEAKERS = { user: "Customer", assistant: "AI", system: "Instructions", tool: "Tool result", answer: "Answer" };
function message(m) {
  const text = Array.isArray(m.content) ? m.content.map(p => p.text ?? `[${p.type}]`).join("\n") : m.content;
  // Colour the labels that stand for hidden details, e.g. [PHONE_1]. split() puts them at 1, 3, 5...
  const pieces = (text || "").split(/(\[(?:PHONE|EMAIL|AADHAAR|PAN|CARD)_\d+\])/);
  const calls = (m.tool_calls || []).map(c =>
    h("p", {}, "Asks for the tool ", h("code", {}, `${c.function?.name}(${c.function?.arguments})`)));
  return h("div", { class: "turn" }, h("div", { class: "role" }, SPEAKERS[m.role] || m.role),
    text && h("p", {}, pieces.map((piece, i) => (i % 2 ? h("mark", {}, piece) : piece))), calls);
}
