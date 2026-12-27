// The overview answers questions: is everything healthy, what will the month cost, who is close to a limit, and what
// did the platform do for the teams? Below that are the numbers of a period, for one team or for all of them.
import { call } from "./agent.js";
import { api, clock, compact, count, h, millis, percent, repeat, rupees, session, when } from "./dom.js";
import { bars, chartCard, columns, hideTip, lines, showTip } from "./charts.js";
import { provider } from "./story.js";
import { limitInWords, onDay } from "./teams.js";
import { badge, card, choice, icon, menu, meter, note, options, problem, redraw, strip, table, topBar } from "./ui.js";

const PERIODS = [[1, "1 hour"], [24, "24 hours"], [168, "7 days"], [720, "30 days"]];
const OUTCOMES = [
  { key: "answered", name: "answered", color: "var(--main)" },
  { key: "refused", name: "refused", color: "var(--quiet)" },
  { key: "errors", name: "failed", color: "var(--bad)" },
];
const SPEEDS = [{ key: "p95_ms", name: "p95", color: "var(--main)" }, { key: "p50_ms", name: "p50", color: "var(--main-2)" }];
const oneTeam = () => session.role === "team"; // people of a team see their own numbers only

export function overview(page) {
  let hours = 24, team = "", known = "";
  const teams = menu("Team", [["", "All teams"]], id => { team = id; data.now(); });
  const period = choice("Period", PERIODS, hours, chosen => { hours = chosen; data.now(); });

  // The parts of the page: where their numbers come from, and the function that draws them.
  const part = (path, draw) => ({ path, draw, box: h("div", {}), shows: null, at: 0 });
  const figures = part(() => `/metrics?hours=${hours}${team && `&team=${team}`}`, m => { fillMenu(m.teams); return numbers(m, hours); });
  const answers = [part(() => "/health", health), part(() => "/month", month), part(() => "/protected", helped)];
  const parts = [...answers, figures];
  figures.box.classList.add("stack");

  const trouble = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  const rest = h("div", { class: "stack", hidden: true }, h("div", { class: "two answers" }, answers.map(p => p.box)), !oneTeam() && askBox(),
    h("div", { class: "top" }, h("h2", {}, "The numbers"), period, !oneTeam() && teams), figures.box);
  page.replaceChildren(topBar("Overview"), trouble, rest);

  const data = repeat(10, async (stillWanted, background) => {
    if (!background) figures.box.classList.add("busy"); // the old charts stay until the new ones are ready
    const paths = parts.map(p => p.path());
    // allSettled waits for all of them, also if one fails. So one broken part doesn't take the others with it.
    const replies = await Promise.allSettled(paths.map(path => api(path)));
    if (!stillWanted()) return;
    hideTip();
    parts.forEach((p, i) => {
      const { value, reason } = replies[i];
      if (value) { redraw(p.box, p.draw(value)); Object.assign(p, { shows: paths[i], at: Date.now() }); }
      else if (p.shows !== paths[i]) { redraw(p.box, problem(reason)); p.shows = null; } // nothing older to show
    });
    const old = parts.filter((p, i) => p.shows && replies[i].reason).map(p => p.at);
    redraw(trouble, old.length > 0 && strip(`Could not refresh, showing numbers of ${clock(Math.min(...old))}. Trying again every 10 seconds.`));
    figures.box.classList.remove("busy");
    rest.hidden = false;
  });

  function fillMenu(all) {
    const names = all.filter(t => t.team_id).map(t => [t.team_id, t.name]);
    if (team || String(names) === known) return; // don't touch the menu while somebody uses it
    known = String(names);
    teams.replaceChildren(...options([["", "All teams"], ...names]));
  }
  return data.stop;
}

// A card that answers a question: the question small, the answer large, the details below.
const answer = (question, inShort, ...details) => h("section", { class: "card says" }, h("h2", {}, question), h("p", { class: "headline" }, inShort), details);
const key = (kind, ...text) => h("span", { class: "key" }, h("i", { class: kind }), text);

// ---------- is everything healthy? ----------

// How a provider is right now: [colour, word, sign]. The three states of its circuit: tomato/gateway/breaker.py
function stateOf(p) {
  if (p.circuit === "open") return ["bad", `shut, tries again in ${p.retry_s} s`, "cross"];
  if (p.circuit === "half_open") return ["warn", "the next request tests it", "hand"];
  const rests = p.models.map(m => m.resting_s);
  if (Math.min(...rests) > 0) return ["warn", `resting for ${Math.min(...rests)} s, too many requests`, "hand"];
  return ["good", p.calls ? "works" : "ready", "check"]; // without a call nobody knows whether it really works
}

function health({ providers }) {
  const works = providers.filter(p => stateOf(p)[0] === "good"), away = providers.filter(p => !works.includes(p));
  const names = list => list.map(p => provider(p.name)).join(" and ");
  const [kind, sign] = !away.length ? ["good", "check"] : works.length ? ["warn", "hand"] : ["bad", "cross"];
  const inShort = !away.length ? (providers.some(p => p.calls) ? "Everything works." : "Everything is ready.")
    : !works.length ? "No provider is answering. Apps get a clear error until one is back."
    : `${names(away)} ${away.length > 1 ? "are" : "is"} not answering. ${names(works)} ${works.length > 1 ? "take" : "takes"} over.`;
  return answer("Is everything healthy?", [h("span", { class: `sign ${kind}` }, icon(sign)), inShort],
    h("ul", { class: "rows" }, providers.map(p => h("li", {},
      h("div", { class: "line" }, h("span", { class: "state" }, h("b", {}, provider(p.name)), badge(...stateOf(p))),
        h("span", { class: "soft" }, p.p50_ms !== null ? `usually answers in ${millis(p.p50_ms)}` : p.models.every(m => m.spare) ? "only asked if all others fail" : "no calls in the last 24 hours")),
      smallBars(`${provider(p.name)} in the last 24 hours: ${count(p.calls)} calls, ${count(p.failed)} of them failed`, p.slots.map(halfHour))))),
    h("p", { class: "legend" }, "The last 24 hours, half an hour each:", key("fine", "fine"), key("failed", "failed"), key("quiet", "quiet")));
}

function halfHour({ t, calls, failed }) {
  const bad = calls && failed / calls;
  return {
    parts: !calls ? [["quiet", 0.12]] : [["failed", bad && Math.max(0.2, bad)], ["fine", 1 - bad]].filter(([, size]) => size),
    title: `${clock(t)} to ${clock(Date.parse(t) + 30 * 60_000)}`, tip: calls ? [[null, count(calls), "calls"], [null, count(failed), "failed"]] : [[null, "quiet", ""]],
  };
}

// A row of small bars, one for each half hour or day. The mouse and the arrow keys show what a bar stands for.
// Each bar: { parts: [[kind, height from 0 to 1], ...] from top to bottom, title, tip }
function smallBars(label, list) {
  const all = list.map(bar => h("i", {}, bar.parts.map(([kind, size]) => h("i", { class: kind, style: { height: `${size * 100}%` } }))));
  const show = i => {
    at = Math.max(0, Math.min(list.length - 1, i));
    const place = all[at].getBoundingClientRect();
    showTip({ clientX: place.left, clientY: place.top }, list[at].title, list[at].tip);
  };
  let at = list.length - 1;
  const onpointermove = e => { const { left, width } = box.getBoundingClientRect(); show(Math.floor((e.clientX - left) / width * list.length)); };
  const onkeydown = e => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (step) { e.preventDefault(); show(at + step); }
  };
  const box = h("div", { class: "smallbars", role: "img", "aria-label": label, tabindex: 0, onpointermove, onpointerleave: hideTip, onfocus: () => show(at), onblur: hideTip, onkeydown }, all);
  return box;
}

// ---------- what will this month cost, and who is close to a limit? ----------

function month(m) {
  const name = new Date(`${m.ends}T12:00`).toLocaleDateString("en-GB", { month: "long" }), limited = m.budget_inr !== null;
  if (!m.forecast_inr) return [answer("What will this month cost?", `Nothing has been spent in ${name}.`, h("p", {}, limited ? `The budget is ${rupees(m.budget_inr)}.` : "There is no budget.")), limits(m)];
  const inShort = m.share >= 1 ? `The budget for ${name} is used up. The gateway says no until next month.`
    : m.runs_out ? `At the pace of the last 7 days, the budget is used up on ${onDay(m.runs_out)}.`
    : `At the pace of the last 7 days, ${name} ends at ${rupees(Math.round(m.forecast_inr))}${limited ? ` of ${rupees(m.budget_inr)}` : ""}.`;
  const share = x => ({ width: `${Math.min(1, x / m.budget_inr) * 100}%` });
  const pace = `in the last 7 days: ${rupees(m.per_day_inr >= 10 ? Math.round(m.per_day_inr) : m.per_day_inr)} a day`, days = daysOf(m);
  return [
    answer("What will this month cost?", inShort,
      limited && h("div", { class: "fuel" }, h("i", { class: "next", style: share(m.forecast_inr) }), h("i", { class: "spent", style: share(m.spent_inr) })),
      h("p", { class: "legend" }, key("spent", "spent ", h("b", {}, rupees(m.spent_inr))), key("next", "forecast ", h("b", {}, rupees(m.forecast_inr))),
        limited ? h("span", {}, "budget ", h("b", {}, rupees(m.budget_inr))) : "There is no budget."),
      smallBars(`Cost of each day in ${name}, ${pace}`, days),
      h("div", { class: "line fine" }, h("span", {}, days[0].title), h("span", {}, pace), h("span", {}, days.at(-1).title))),
    limits(m),
  ];
}

// One bar for every day of the month. Days that are still to come get the average of the last seven, drawn hollow.
function daysOf(m) {
  const spent = new Map(m.days.map(d => [d.day, d.cost_inr])), today = m.days.at(-1)?.day || "";
  const most = Math.max(m.per_day_inr, ...spent.values());
  return Array.from({ length: Number(m.ends.slice(-2)) }, (_, i) => {
    const date = `${m.period}-${String(i + 1).padStart(2, "0")}`, coming = date > today; // texts like 2026-12-05 can be compared
    const inr = coming ? m.per_day_inr : spent.get(date) || 0;
    return { parts: [[coming ? "next" : "spent", inr / most]], title: onDay(date), tip: [[null, rupees(inr), coming ? "expected" : "spent"]] };
  });
}

function limits({ near, teams }) {
  const over = near.filter(t => t.share >= 1).length, soon = near.filter(t => t.share < 1 && t.runs_out).length, free = teams.filter(t => t.limit === null).length;
  const inShort = oneTeam() ? (over ? "Yes, we have reached it." : soon ? "Yes, we will reach it this month." : "No, everything lasts until the end of the month.")
    : over ? `${over > 1 ? `${over} teams have reached their` : "1 team has reached its"} limit${soon ? `, ${soon} more will this month` : ""}.`
    : soon ? `${soon > 1 ? `${soon} teams will reach their` : "1 team will reach its"} limit this month.` : "No team of the company. All their budgets last until the end of the month.";
  return answer(oneTeam() ? "Are we close to a limit?" : "Who is close to a limit?", inShort,
    near.length > 0 && h("ul", { class: "rows" }, near.map(t => h("li", {},
      h("div", { class: "line" }, h("a", { href: `#teams/${t.id}` }, t.name), h("span", {}, limitInWords(t))), meter(t.share, t.share >= 1)))),
    free > 0 && !oneTeam() && h("p", { class: "fine" }, `${free} ${free > 1 ? "teams have" : "team has"} no limit. `, h("a", { href: "#teams" }, "See all teams")));
}

// ---------- what did the platform do? ----------

function helped(d) {
  const hidden = Object.values(d.hidden).reduce((sum, n) => sum + n, 0);
  const all = [ // a number, what happened, and the filter of the page "Requests" that shows such requests
    [d.rescued, "answers came from a second model, after the first one had failed", "fallback"],
    [hidden, "phone numbers, emails and other personal details were hidden", "hidden"],
    [d.from_cache, `answers came from the cache. That saved ${rupees(d.cache_saved_inr)}`, "cache"],
    [d.json_repaired, "broken JSON answers were repaired before the app saw them", "repaired"],
    [d.banned_topics, "questions about banned topics were refused", "refused"],
    [d.too_fast + d.over_budget, "requests were stopped by a speed limit or a budget", "refused"],
  ].filter(([n]) => n > 0);
  return answer(oneTeam() ? "What did the platform do for us?" : "What did the platform do for the teams?",
    all.length ? `It stepped in ${count(all.reduce((sum, [n]) => sum + n, 0))} times in the last ${d.days} days.` : `Nobody needed help in the last ${d.days} days.`,
    all.length ? h("ul", { class: "helped" }, all.map(([n, text, only]) => h("li", {}, h("b", {}, count(n)), h("a", { class: "link", href: `#requests/only/${only}` }, text, icon("go")))))
      : h("p", {}, h("a", { href: "#playground/outage" }, "Shut a provider down in the playground"), " and watch what happens."));
}

// ---------- ask the platform ----------

const EXAMPLES = ["Which team spent the most yesterday?", "Which provider failed most often this week?", "Which version of refund-agent is live?"];

// A question in plain words. A small agent answers it with the tools of our own MCP server.
function askBox() {
  const box = h("input", { class: "field", required: true, minlength: 3, maxlength: 500, autocomplete: "off", placeholder: "Your question", "aria-label": "Your question" });
  const send = h("button", { class: "go" }, "Ask"), reply = h("div", { class: "stack", "aria-live": "polite" });
  const ask = async question => {
    if (send.disabled) return;
    box.value = question;
    send.disabled = true;
    reply.replaceChildren(h("p", { class: "soft" }, "Looking it up…"));
    try {
      const a = await call("/ask", { question }).then(r => r.json());
      reply.replaceChildren(h("p", { class: "headline" }, a.answer), h("p", { class: "fine" },
        a.used.length ? `Looked up with: ${a.used.map(u => `${u.tool}(${u.arguments})`).join(", ")}. ` : "", h("a", { href: `#requests/session/${a.session}` }, "See the requests behind this")));
    } catch (error) {
      reply.replaceChildren(problem(error));
    }
    send.disabled = false;
  };
  return h("section", { class: "card stack asking" }, h("h2", {}, "Ask the platform"),
    h("form", { class: "say", onsubmit: e => { e.preventDefault(); ask(box.value.trim()); } }, box, send),
    h("div", { class: "chips" }, EXAMPLES.map(text => h("button", { type: "button", onclick: () => ask(text) }, text)), h("p", { class: "fine" }, "Everybody who visits this demo can read your question.")), reply,
    h("p", { class: "fine" }, "Your own assistant can ask the same things. The address of the MCP server: ", h("code", {}, `${location.origin}/mcp`), ". ",
      h("a", { href: "https://github.com/SuppaTessta/tomato-ai-platform/blob/main/docs/API.md#mcp-server", target: "_blank", rel: "noopener" }, "How to connect")));
}

// ---------- the numbers of a period ----------

function numbers(m, hours) {
  if (!m.totals.requests) return note("No requests in this period. ", h("a", { href: "#playground" }, "Send one in the playground"));
  const timeline = m.timeline.map(x => ({ ...x, answered: x.requests - x.refused - x.errors }));
  return [
    m.traces_waiting > 500 && strip(`${count(m.traces_waiting)} records are waiting to be filed. Is the trace worker running?`),
    figuresOf(m.totals),
    h("div", { class: "two" },
      chartCard({ title: "Requests", series: OUTCOMES, chart: columns({ data: timeline, hours, series: OUTCOMES, format: count, label: "Requests over time" }),
        table: () => table({ words: ["Time"], numbers: ["Answered", "Refused", "Failed"] }, timeline.map(x => [when(x.t), count(x.answered), count(x.refused), count(x.errors)])) }),
      chartCard({ title: "Response time", series: SPEEDS, style: "line", chart: lines({ data: m.timeline, hours, series: SPEEDS, format: millis, label: "Response time over time" }),
        table: () => table({ words: ["Time"], numbers: ["p50", "p95"] }, m.timeline.filter(x => x.p50_ms !== null).map(x => [when(x.t), millis(x.p50_ms), millis(x.p95_ms)])) })),
    h("div", { class: "two" }, h("div", { class: "stack" }, !oneTeam() && spendByTeam(m.teams), failedCalls(m.provider_troubles)), h("div", { class: "stack" }, models(m.models))),
  ];
}

function figuresOf(t) {
  const figure = (name, value, more) => h("div", {}, h("dt", {}, name), h("dd", {}, value), h("dd", { class: "fine" }, more));
  return h("dl", { class: "card figures" },
    figure("Requests", count(t.requests), `${count(t.refused)} refused by a rule`),
    figure("Error rate", percent(t.error_rate), `${count(t.errors)} failed`),
    figure("Response time, p50", millis(t.p50_ms), "half were faster"),
    figure("Response time, p95", millis(t.p95_ms), "95 of 100 were faster"),
    figure("Gateway overhead, p95", millis(t.overhead_p95_ms), "without the models"),
    figure("Cache hit rate", percent(t.cache_hit_rate), `${count(t.cache_hits)} of ${count(t.cache_lookups)} questions`),
    figure("Spent", rupees(t.cost_inr), `${compact(t.tokens)} tokens`));
}

function spendByTeam(teams) {
  const rows = teams.slice(0, 12).map(t => ({ name: t.name, value: t.cost_inr,
    details: [[rupees(t.cost_inr), "spent"], [count(t.requests), "requests"], [compact(t.tokens), "tokens"]] }));
  return chartCard({ title: "Spend by team", chart: bars(rows, rupees),
    table: () => table({ words: ["Team"], numbers: ["Spent", "Requests", "Tokens", "Error rate", "p95"] },
      teams.map(t => [t.name, rupees(t.cost_inr), count(t.requests), count(t.tokens), percent(t.error_rate), millis(t.p95_ms)])) });
}

const models = list => card("Models", h("div", { class: "blocks" }, table({ words: ["Model"], numbers: ["Requests", "p50", "p95", "Spent"] },
  list.map(x => [h("div", {}, x.model.split("/").at(-1), h("div", { class: "fine" }, x.provider === "cache" ? "from the cache" : provider(x.provider))), count(x.requests), millis(x.p50_ms), millis(x.p95_ms), rupees(x.cost_inr)]))));

const failedCalls = list => list.length > 0 && card("Failed calls to providers", table({ words: ["Provider", "What it answered"], numbers: ["Times"] },
  list.map(x => [provider(x.provider), x.status === "timeout" ? "nothing, in time" : x.status, count(x.n)])));
