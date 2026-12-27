// The story of one request, drawn like the tracking of an order: one stop for every step of the hot path, in the
// same order as in tomato/gateway/chat.py. The start page, the playground and the list of requests all use it.
import { count, h, millis, rupees } from "./dom.js";
import { icon } from "./ui.js";

const HIDDEN = { PHONE: ["phone number", "phone numbers"], EMAIL: ["email address", "email addresses"], CARD: ["card number", "card numbers"],
  AADHAAR: ["Aadhaar number", "Aadhaar numbers"], PAN: ["PAN", "PANs"] };
const listed = words => (words.length > 1 ? `${words.slice(0, -1).join(", ")} and ${words.at(-1)}` : words[0] || "");
const details = (t, article) => listed(Object.entries(t.guardrails.hidden || {}).map(([kind, n]) =>
  `${article && n === 1 ? "the" : n} ${(HIDDEN[kind] || [kind, kind])[n > 1 ? 1 : 0]}`));
const NAMES = { anthropic: "Anthropic", gemini: "Gemini", openrouter: "OpenRouter" };
export const provider = name => NAMES[name] || name;
const short = label => (label || "").split("/").at(-1);

// ---------- one sentence ----------

// What a visitor should remember of this request. The most surprising thing wins.
export function headline(t) {
  const called = t.attempts.filter(a => !a.reason), down = [...new Set(t.attempts.filter(a => !a.ok).map(a => a.provider))];
  const tool = t.response?.tool_calls?.[0]?.function?.name;
  if (t.error_code === "blocked_topic") return `Refused: this team's app may not talk about ${t.guardrails.topic.blocked === true ? "this topic" : t.guardrails.topic.blocked}.`;
  if (t.error_code === "rate_limit_exceeded") return "Refused: this key has used up its requests for this minute.";
  if (t.error_code === "budget_exceeded") return "Refused: the team's budget for this month is used up.";
  if (t.status === 499) return "The app hung up before the answer was complete.";
  if (t.error_code === "invalid_json_output") return "The model could not write the JSON that was asked for. The app gets a clear error, never broken data.";
  if (t.status >= 500) return called.length ? "Nobody could answer. Every provider failed." : "Nobody could answer. Every provider was down.";
  if (t.status >= 400) return "Refused: the request was not well-formed.";
  if (t.cache === "hit") return t.cache_info?.how === "same words"
    ? `Answered from the cache in ${millis(t.latency_ms)}. No model was asked.`
    : "Answered from the cache: an earlier question meant the same.";
  if (t.fallback) {
    // One model of a company can be silent while its sister answers. Then we name the models.
    const gone = down.filter(name => name !== t.provider), silent = called.filter(a => !a.ok && a.provider === t.provider).map(a => short(a.model));
    const why = [gone.length && `${listed(gone.map(provider))} ${gone.length > 1 ? "were" : "was"} down`, silent.length && `${listed([...new Set(silent)])} gave no answer`].filter(Boolean).join(", and ");
    return `${why}, so ${silent.length ? short(t.model) : provider(t.provider)} answered. ${t.latency_ms < 3000 ? "The app got its answer as usual." : `The app waited ${millis(t.latency_ms)}.`}`;
  }
  if (called.some(a => !a.ok)) return `The first try failed. ${provider(t.provider)} answered at the ${called.length === 2 ? "second" : "next"} try.`;
  if (t.guardrails.hidden) return `The model never saw ${details(t, true)}.`;
  if (t.guardrails.json === "repaired") return "The first JSON was wrong. One retry repaired it.";
  if (t.guardrails.json === "ok") return "The JSON fits the schema. It was checked before it was sent to you.";
  if (tool) return `The model asks your app to run ${tool}. The gateway passes the wish on, it never runs a tool itself.`;
  if (t.stream && t.first_words_ms) return `The first words came after ${millis(t.first_words_ms)}, the last after ${millis(t.latency_ms)}.`;
  return `${short(t.model)} answered in ${millis(t.latency_ms)} for ${rupees(t.cost_inr)}.`;
}

// ---------- where the time went ----------

const tried = t => t.attempts.reduce((sum, a) => sum + (a.latency_ms || 0) + (a.then_waited_ms || 0), 0);

// Milliseconds: our own work, small helper models (topic check, judge of the cache, embedding), and the models that were asked.
function times(t) {
  const own = t.overhead_ms ?? (t.guardrails.topic?.checked_by === "model" ? 0 : t.latency_ms);
  const untilFirstWords = t.stream && t.first_words_ms ? t.first_words_ms : t.latency_ms;
  const helper = Math.max(0, untilFirstWords - own - tried(t));
  return { own, helper: helper > 5 ? helper : 0, models: Math.max(0, t.latency_ms - own - helper) };
}

function timeBar(t) {
  const { own, helper, models } = times(t);
  const lost = Math.min(models, t.model ? t.attempts.filter(a => !a.ok).reduce((sum, a) => sum + (a.latency_ms || 0) + (a.then_waited_ms || 0), 0) : 0);
  const parts = [["own", "Gateway", own], ["helper", "Checks by a small model", helper], ["lost", "Tries that failed", lost], ["model", t.model ? short(t.model) : "Models", models - lost]]
    .filter(([, , ms]) => ms > 0.05);
  const bar = parts.map(([kind, , ms]) => h("i", { class: kind, style: { flexGrow: ms } }));
  return h("div", { class: "where" },
    h("div", { class: "timebar", role: "img", "aria-label": parts.map(([, name, ms]) => `${name} ${millis(ms)}`).join(", ") }, bar),
    h("div", { class: "legend" }, parts.map(([kind, name, ms]) => h("span", { class: "key" }, h("i", { class: kind }), name, " ", h("b", {}, millis(ms))))));
}

// ---------- the stops ----------

const NOT_CACHED = { "switched off": "Switched off for this team", "the app asked for a fresh answer": "Not used: the app asked for a fresh answer",
  "chaos test": "Not used during a test like this", "personal details": "Not used: the answer is only for this person", "uses tools": "Not used: tools look up live data",
  "not a plain text question": "Not used: not a plain question", "asks for several answers": "Not used: several answers were asked for", "too long": "Not used: the text is too long" };
const POLICY = { cheapest: "Cheapest", fastest: "Fastest", best_quality: "Best quality" };

// Each stop: [kind, name, what happened, milliseconds]. The kinds: ok (nothing special), did (the platform did something for the
// app), stop (a rule said no), fail, skip (not needed).
function stops(t, limits) {
  const { helper } = times(t), g = t.guardrails, out = [], add = (...stop) => out.push(stop);
  const ended = () => out.some(([kind]) => kind === "stop") || (t.status >= 500 && !t.attempts.length);
  add("ok", "Key", `Belongs to ${{ "A visitor": "a visitor", "A deleted team": "a deleted team" }[t.team_name] || `the team ${t.team_name}`}`);

  if (t.error_code === "rate_limit_exceeded") add("stop", "Limits", limits ? `More than ${limits.limit} requests in one minute. The answer says when to try again` : "Too many requests in one minute for this key");
  else if (t.error_code === "budget_exceeded") add("stop", "Limits", "The team's money for this month is used up");
  else add("ok", "Limits", limits ? `Request ${limits.limit - limits.remaining} of ${limits.limit} in this minute, and money left` : "Within the speed limit and the budget");
  if (ended()) return out;

  if (t.status >= 400 && t.status < 499 && t.error_code !== "blocked_topic" && !t.attempts.length) add("stop", "Request", "Not well-formed. The answer says what is wrong");
  if (ended()) return out;
  if (t.prompt) add("did", "Instructions", `Version ${t.prompt_version} of the prompt “${t.prompt}” put in front`);

  add(g.hidden ? "did" : "ok", "Personal details", g.hidden ? `Replaced ${details(t)} by labels` : "None found");

  const topic = g.topic, by = { words: "", model: "A small model checked", remembered: "Checked a moment ago", unchecked: "" }[topic?.checked_by];
  if (!topic) add("skip", "Banned topics", "This team has none");
  else if (topic.blocked) add("stop", "Banned topics", `${topic.blocked === true ? "The topic" : `“${topic.blocked}”`} is banned for this team.${by ? ` ${by}` : ""}`, helper || null);
  else if (topic.checked_by === "unchecked") add("ok", "Banned topics", "The check did not work, so the message was let through");
  else add("ok", "Banned topics", by ? `None. ${by}` : "None", topic.checked_by === "model" && t.cache_info?.how !== "same meaning" ? helper : null);
  if (ended()) return out;

  const first = t.attempts[0]?.model, pinned = /\//.test(t.requested_model || "");
  add("ok", "Model choice", pinned ? `The app asked for ${short(t.requested_model)}` : `${POLICY[t.policy] || "By the team's rule"}${first ? ` first: ${short(first)}` : ""}`);

  const c = t.cache_info || {};
  if (t.cache === "hit") add("did", "Cache", c.how === "same words" ? "The same words were asked before. That answer is used again"
    : `An earlier question is ${Math.round(c.similarity * 100)}% similar, and a small model agrees that it means the same`, helper || null);
  else if (t.cache === "miss") add("ok", "Cache", "Not asked before");
  else add("skip", "Cache", NOT_CACHED[c.skipped] || "Not used");

  for (const a of t.attempts) add(...oneCall(a, t));

  if (g.json) add({ ok: "ok", repaired: "did", failed: "fail" }[g.json], "JSON check", { ok: "Fits the schema",
    repaired: `Did not fit at first (${(g.json_problems || []).join("; ")}). One retry repaired it`, failed: "Did not fit, even after one retry" }[g.json]);
  if (t.status < 400 || t.cost_inr) add("ok", "Cost", t.cache === "hit" ? `${rupees(t.cost_inr)} instead of ${rupees(t.saved_inr)}`
    : `${count(t.prompt_tokens)} tokens in, ${count(t.completion_tokens)} out: ${rupees(t.cost_inr)}`);
  return out;
}

function oneCall(a, t) {
  const model = short(a.model);
  if (a.reason === "chaos") return ["fail", provider(a.provider), "Down for this test, so it was not called"];
  if (a.reason === "circuit_open") return ["fail", provider(a.provider), "On a break after several failures, so it was not called"];
  if (a.reason === "resting") return ["skip", provider(a.provider), `${model} rests: its requests for this minute are used up`];
  if (a.reason === "last_resort") return ["ok", provider(a.provider), "Nobody else is left, so it is asked anyway"];
  const queued = a.queued_ms > 9 ? `, after ${millis(a.queued_ms)} in the queue` : "";
  if (!a.ok) return ["fail", provider(a.provider), `${model} failed (${a.status || "no answer in time"})${a.then_waited_ms ? `. Next try after ${millis(a.then_waited_ms)}` : ""}`, a.latency_ms];
  return [t.fallback ? "did" : "ok", provider(a.provider), `${model} ${t.fallback ? "answered instead" : "answered"}${queued}`, t.stream ? times(t).models : a.latency_ms];
}

// ---------- all of it ----------

const SIGNS = { ok: "check", did: "check", stop: "hand", fail: "cross", skip: "dash", end: "check", later: "dot" };
const SAY = { did: "Done for you: ", stop: "Stopped here: ", fail: "Failed: ", skip: "Skipped: " };

// `more`: something below the text, for example details to open.
export function stop([kind, name, text, ms, more], i) {
  return h("li", { class: kind, style: { "--i": i } }, h("span", { class: "sign" }, icon(SIGNS[kind])),
    h("div", {}, h("b", {}, SAY[kind] && h("span", { class: "sr" }, SAY[kind]), name), h("p", {}, text), more), h("span", { class: "ms" }, ms ? millis(ms) : ""));
}

export function story(t, { limits, compact, title = "Inside the gateway" } = {}) {
  const all = stops(t, limits), last = t.status < 400 ? "Answer delivered" : t.status === 499 ? "The app hung up" : "Clear error sent";
  const paid = t.status >= 400 && !t.attempts.some(a => !a.reason) ? " No answer was paid for." : "";
  return h("section", { class: compact ? "story compact" : "story", "aria-label": title },
    timeBar(t),
    h("ol", { class: "stops" }, all.map(stop),
      h("li", { class: `end ${t.status < 400 ? "" : "no"}`, style: { "--i": all.length } }, h("span", { class: "sign" }, icon(t.status < 400 ? "check" : "dash")),
        h("div", {}, h("b", {}, `${last} after ${millis(t.latency_ms)}`), h("p", {}, `The hot path ends here.${paid}`))),
      h("li", { class: "later", style: { "--i": all.length + 1 } }, h("span", { class: "sign" }, icon("dot")),
        h("div", {}, h("b", {}, "Record written"), h("p", {}, "After the answer. Nobody waited for it")))));
}

// The same picture before anything was sent: what each stop is for.
const MAP = [["Key", "Whose request is this?"], ["Limits", "Not too fast, and money left?"], ["Personal details", "Replaced by labels like [PHONE_1]"],
  ["Banned topics", "May this team's app talk about this?"], ["Model choice", "Cheapest, fastest or best quality first"], ["Cache", "Has this team asked the same before?"],
  ["Provider", "Ask the model. If it fails, ask the next one"], ["Cost", "Added to the team's month"]];
export const map = () => h("section", { class: "story", "aria-label": "What happens to a request" }, h("ol", { class: "stops plan" },
  MAP.map(([name, text]) => h("li", {}, h("span", { class: "sign" }), h("div", {}, h("b", {}, name), h("p", {}, text)))),
  h("li", { class: "end" }, h("span", { class: "sign" }, icon("check")), h("div", {}, h("b", {}, "Answer delivered"), h("p", {}, "Everything else happens afterwards")))));

// ---------- before and after ----------

const LABEL = /(\[(?:PHONE|EMAIL|AADHAAR|PAN|CARD)_\d+\])/;
// The same text twice: as it was sent, and as the model got it. The hidden parts are marked in both.
export function compare(sent, got) {
  const pieces = got.split(LABEL), before = [];                             // text, label, text, label, text
  let at = 0;
  for (let i = 0; i < pieces.length; i += 2) {
    const last = i > 0 && i === pieces.length - 1 && sent.endsWith(pieces[i]);
    const start = last ? sent.length - pieces[i].length : sent.indexOf(pieces[i], at);
    if (start < 0) return { before: [sent], after: marked(got) };
    if (i) before.push(h("mark", {}, sent.slice(at, start)));
    before.push(pieces[i]);
    at = start + pieces[i].length;
  }
  return { before, after: marked(got) };
}
export const marked = text => (text || "").split(LABEL).map((piece, i) => (i % 2 ? h("mark", {}, piece) : piece));
