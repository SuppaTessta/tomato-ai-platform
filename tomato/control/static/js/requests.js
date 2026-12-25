// The list of requests. Click one to read its story: who asked what, who answered, how long it took and what it cost.
import { api, count, h, millis, repeat, rupees, session, when } from "./dom.js";
import { headline, marked, provider, story } from "./story.js";
import { badge, choice, icon, menu, note, openPanel, options, problem, strip, table } from "./ui.js";

const PAGE = 50;
const COLUMNS = { words: ["Time", "Question", "Team", "Model", "What happened"], numbers: ["Took", "Cost"] };
// Whose requests? At first those of the teams and one's own. Tests and other visitors would bury them.
const SOURCES = [["main", "The teams and you"], ["mine", "Only yours"], ["strangers", "Visitors and tests"], ["evals", "Comparisons"], ["", "Everybody"]];
// "Only those where this happened": what the server is asked for, and the words on the button.
const ONLY = [["", "All"], ["fallback", "Fallback"], ["cache", "From the cache"], ["hidden", "Details hidden"], ["repaired", "JSON repaired"],
  ["refused", "Refused"], ["failed", "Failed"]];

// Addresses:
//   #requests/<trace id>        opens one request
//   #requests/session/<id>      all requests of one session, for example of one chat
//   #requests/only/hidden       those where personal details were hidden, whoever asked. Or any other word of ONLY
export function requests(page, [kind, value = ""]) {
  const visitor = session.role === "visitor", named = kind === "session" || kind === "only";
  const filter = { source: named ? "" : "main", team: "", only: kind === "only" ? value : "", session: kind === "session" ? decodeURIComponent(value) : "" };
  let rows = [], reading = false; // reading: somebody opened older pages, so the list must stand still
  const list = h("div", {}, h("p", { class: "loading" }, "Loading…")), trouble = h("div", { class: "stack" });
  const older = h("button", { type: "button", hidden: true, onclick: showOlder }, "Show older ones");

  const change = name => chosen => { filter[name] = chosen; reading = false; data.now(); };
  const sources = SOURCES.filter(([id]) => visitor || id !== "mine").map(([id, text]) => [id, id === "main" && !visitor ? "The teams" : text]);
  const source = menu("Whose requests", sources, change("source"), filter.source), teams = menu("Team", [["", "All teams"]], change("team"));
  const endSession = filter.session && h("button", { type: "button", class: "small-button", onclick: () => { location.hash = "requests"; } },
    "One session", icon("cross"), h("span", { class: "sr" }, ", show all again"));
  page.replaceChildren(
    h("div", { class: "top" }, h("h1", {}, "Requests"), ...[endSession, ...(session.role === "team" ? [] : [source, teams])].filter(Boolean)),
    choice("Only those where this happened", ONLY, filter.only, chosen => {
      history.replaceState(null, "", chosen ? `#requests/only/${chosen}` : "#requests");
      change("only")(chosen);
    }), trouble, list, h("div", {}, older));
  if (session.role !== "team") api("/teams").then(d => teams.append(...options(d.teams.map(t => [t.id, t.name]))), () => {});

  const fetchPage = before => {
    const { only, ...rest } = filter;
    const query = { ...rest, before, limit: PAGE, [["refused", "failed"].includes(only) ? "outcome" : "did"]: only };
    return api(`/traces?${new URLSearchParams(Object.entries(query).filter(([, v]) => v))}`).then(d => d.traces);
  };
  const data = repeat(5, async (stillWanted, background) => {
    if (background && reading) return;
    try {
      const fresh = await fetchPage();
      if (!stillWanted()) return;
      if (!fresh.length && filter.source === "main" && !filter.team && !filter.only && !background) { // a young platform: then show everybody
        filter.source = source.value = "";
        return data.now();
      }
      rows = fresh;
      older.hidden = fresh.length < PAGE;
      trouble.replaceChildren();
      draw();
    } catch (e) {
      if (!stillWanted()) return;
      if (rows.length && background) trouble.replaceChildren(strip(`${e.message} This list is as it was before.`));
      else list.replaceChildren(problem(e));
    }
  });
  async function showOlder() {
    reading = true;
    try {
      const more = await fetchPage(rows.at(-1).created_at);
      rows = [...rows, ...more];
      older.hidden = more.length < PAGE;
      draw();
    } catch (e) {
      trouble.replaceChildren(strip(e.message));
    }
  }

  function draw() {
    const focused = document.activeElement?.dataset.id; // keep the keyboard's place in the list
    const cells = rows.map(t => Object.assign([
      when(t.created_at), question(t), h("span", { title: t.team_name }, t.mine && t.team_name === session.team ? "You" : t.team_name), t.model || "–", marks(t),
      millis(t.latency_ms), rupees(t.cost_inr),
    ], { id: t.id }));
    list.replaceChildren(rows.length ? h("div", { class: "card requests" }, table(COLUMNS, cells, row => open(row.id))) : nothing());
    if (focused) list.querySelector(`[data-id="${focused}"]`)?.focus();
  }
  function nothing() {
    if (filter.source === "mine" && !filter.only) return note("You have not sent a request yet. ", h("a", { href: "#playground" }, "Send one in the playground"));
    return note("No request fits these filters. ", h("button", { type: "button", onclick: () => { data.stop(); history.replaceState(null, "", "#requests"); requests(page, []); } }, "Clear filters"));
  }

  async function open(id) {
    const before = location.hash === `#requests/${id}` ? "#requests" : location.hash;
    let trace;
    try {
      trace = await api(`/traces/${id}?wait=3`); // a link can be quicker than the record
    } catch (e) {
      openPanel("Request", problem(e));
      return;
    }
    history.replaceState(null, "", `#requests/${id}`); // so the address can be sent to a colleague
    openPanel(`Request at ${when(trace.created_at)}`, oneRequest(trace), () => {
      // Only if we are still here: the panel also closes when the visitor goes to another page.
      if (location.hash === `#requests/${id}`) history.replaceState(null, "", before);
    });
  }
  if (kind && !named) open(kind);
  return () => data.stop();
}

// ---------- the cells of the list ----------

function question(t) {
  if (t.question) return h("span", {}, marked(t.question));
  // Limits are checked before the request is read, because saying no should cost nothing.
  return h("span", { class: "soft" }, t.texts_hidden ? "Only this team can read it" : t.status === 429 ? "Refused before it was read" : "–");
}

const REFUSED = { blocked_topic: "banned topic", rate_limit_exceeded: "too fast", budget_exceeded: "budget used up" };
// A request without any surprise gets only a small check.
function marks(t) {
  if (t.status === 499) return badge("", "app hung up");
  if (t.status >= 500) return badge("bad", t.error_code === "invalid_json_output" ? "broken JSON" : "failed", "cross");
  if (t.status >= 400) return badge("warn", REFUSED[t.error_code] || "refused", "hand");
  const all = { "from the cache": t.cache === "hit", fallback: t.fallback, "details hidden": t.guardrails.hidden, "JSON repaired": t.guardrails.json === "repaired" };
  return h("span", { class: "marks" }, h("span", { class: "chip ok" }, icon("check"), h("span", { class: "sr" }, "answered")),
    Object.keys(all).filter(name => all[name]).map(name => badge("info", name)));
}

// ---------- one request in full ----------

function oneRequest(t) {
  const from = { "A visitor": "From a visitor", "A deleted team": "From a team that was deleted" }[t.team_name] || `From ${t.team_name}`;
  return [
    h("div", {}, h("h2", { class: "headline" }, headline(t)), h("p", { class: "soft" }, from, t.prompt && [", with the prompt ", h("a", { href: `#prompts/${t.prompt}` }, t.prompt)])),
    story(t, { title: "What happened" }),
    conversation(t),
    h("div", { class: "buttons" },
      canGoAgain(t) && h("a", { class: "button quiet", href: `#playground/again/${t.id}` }, "Send it again in the playground"),
      t.session_id && h("a", { href: `#requests/session/${encodeURIComponent(t.session_id)}` }, "All requests of this session")),
    technical(t),
  ];
}

function conversation(t) {
  if (t.texts_hidden) return h("div", { class: "turn no" }, h("p", {}, "What was said is only for the team itself. To read it, sign in with this team's key."));
  if (t.request?.left_out) return h("p", { class: "soft" }, `The texts were too long to keep (${t.request.left_out}).`);
  const messages = [...(t.request?.messages || []), t.response && { ...t.response, role: "answer" }].filter(Boolean);
  return messages.length > 0 && h("section", { class: "talk" }, h("h2", {}, "What was said"), messages.map(message));
}

const SPEAKERS = { user: "Question", assistant: "Model", system: "Instructions", tool: "Result of the tool", answer: "Answer" };
function message(m) {
  const text = Array.isArray(m.content) ? m.content.map(p => p.text ?? `[${p.type}]`).join("\n") : m.content;
  const calls = (m.tool_calls || []).map(c => h("pre", { tabindex: 0 }, `${c.function?.name}(${c.function?.arguments})`));
  const said = text && (m.role === "tool" ? h("pre", { tabindex: 0 }, pretty(text)) : h("p", {}, marked(text)));
  if (m.role === "system") return h("details", { class: "turn" }, h("summary", { class: "role" }, SPEAKERS.system), said);
  return h("div", { class: "turn" }, h("div", { class: "role" }, calls.length ? "The model wants to use a tool" : SPEAKERS[m.role] || m.role), said, calls);
}
function pretty(text) {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

// The record keeps the texts, but only the names of tools and no JSON schema. So only plain questions can be sent again.
const canGoAgain = t => Array.isArray(t.request?.messages) && !t.request.tools && !t.guardrails.json
  && t.request.messages.every(m => typeof m.content === "string" && m.content.length < 4000) && t.request.messages.at(-1)?.role === "user";

function technical(t) {
  const fact = (name, value) => h("div", {}, h("dt", {}, name), h("dd", {}, value));
  const errors = t.attempts.filter(a => a.error).map(a => h("p", { class: "fine" }, `${provider(a.provider)}, ${a.model}: ${a.error}`)); // only admins get these
  return h("details", { class: "more" }, h("summary", {}, "Technical details"),
    h("dl", { class: "facts" },
      fact("Status", t.error_code ? `${t.status} ${t.error_code}` : t.status),
      t.requested_model && fact("Asked for", t.requested_model),
      t.route && fact("Route", `${t.route} (${t.policy || "–"})`),
      fact("Tokens in and out", `${count(t.prompt_tokens)} and ${count(t.completion_tokens)}`),
      fact("Gateway's own time", millis(t.overhead_ms)),
      t.first_words_ms && fact("First words after", millis(t.first_words_ms)),
      t.session_id && fact("Session", t.session_id),
      fact("Trace", h("code", {}, t.id))), errors);
}
