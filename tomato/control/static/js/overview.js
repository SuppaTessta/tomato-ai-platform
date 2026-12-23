// The overview: is everything fine, how fast are we, and who spends what?
import { api, compact, count, h, millis, percent, repeat, rupees, when } from "./dom.js";
import { call } from "./agent.js";
import { bars, chartCard, columns, hideTip, lines } from "./charts.js";
import { card, choice, menu, note, options, problem, table, topBar } from "./ui.js";

const PERIODS = [[1, "1 hour"], [24, "24 hours"], [168, "7 days"], [720, "30 days"]];
const OUTCOMES = [
  { key: "answered", name: "answered", color: "var(--main)" },
  { key: "refused", name: "refused", color: "var(--quiet)" },
  { key: "errors", name: "failed", color: "var(--bad)" },
];
const SPEEDS = [
  { key: "p95_ms", name: "p95", color: "var(--main)" },
  { key: "p50_ms", name: "p50", color: "var(--main-2)" },
];

export function overview(page) {
  let hours = 24, team = "", teamsShown = "";
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  const teams = menu("Team", [["", "All teams"]], id => { team = id; data.now(); });
  const period = choice("Period", PERIODS, hours, chosen => { hours = chosen; data.now(); });
  page.replaceChildren(topBar("Overview", period, teams), askBox(), body);

  const data = repeat(10, async (stillWanted, background) => {
    if (!background) body.classList.add("busy"); // the old picture stays until the new one is ready
    const answer = await api(`/metrics?hours=${hours}${team && `&team=${team}`}`).then(m => draw(m, hours), e => [problem(e)]);
    if (!stillWanted()) return;
    hideTip();
    body.replaceChildren(...answer);
    body.classList.remove("busy");
  });

  function draw(m) {
    const names = m.teams.map(t => [t.team_id, t.name]);
    if (!team && String(names) !== teamsShown) { // don't touch the menu while somebody uses it
      teamsShown = String(names);
      teams.replaceChildren(...options([["", "All teams"], ...names]));
    }
    if (!m.totals.requests) {
      return [note("No requests in this period. As soon as a team sends one through the gateway, it shows up here.")];
    }
    const waiting = m.traces_waiting > 500 && problem(new Error(
      `${count(m.traces_waiting)} records are waiting to be filed. Is the trace worker running?`));
    return [waiting, tiles(m.totals, m.platform), h("div", { class: "two" },
      h("div", { class: "stack" }, requestsChart(m, hours), spendByTeam(m), failedCalls(m)),
      h("div", { class: "stack" }, speedChart(m, hours), models(m)))].filter(Boolean);
  }
  return data.stop;
}

// A question in plain words. A small agent answers it with the tools of our own MCP server.
function askBox() {
  const box = h("input", { class: "field", name: "question", required: true, minlength: 3, maxlength: 500, autocomplete: "off",
    placeholder: "Ask the platform: which team spent the most yesterday?", "aria-label": "Ask the platform" });
  const send = h("button", {}, "Ask"), answer = h("div", { "aria-live": "polite" });
  const ask = async e => {
    e.preventDefault();
    send.disabled = true;
    answer.replaceChildren(h("p", { class: "soft" }, "Looking it up…"));
    try {
      const a = await call("/ask", { question: box.value }).then(reply => reply.json());
      answer.replaceChildren(h("p", {}, a.answer), h("p", { class: "soft" },
        a.used.length ? `Used: ${a.used.map(u => `${u.tool}(${u.arguments})`).join(", ")}. ` : "",
        h("a", { class: "link", href: `#requests/session/${a.session}` }, "See the requests behind this")));
    } catch (error) {
      answer.replaceChildren(h("p", { class: "error" }, error.message));
    }
    send.disabled = false;
  };
  return h("section", { class: "card stack ask" }, h("form", { class: "say", onsubmit: ask }, box, send), answer);
}

function tiles(t, platform) {
  const tile = (name, value, more) => h("div", { class: "card tile" },
    h("div", { class: "name" }, name), h("div", { class: "value" }, value), h("div", { class: "more" }, more));
  const lookups = t.cache_lookups
    ? `${count(t.cache_hits)} of ${count(t.cache_lookups)} lookups, saved ${rupees(t.cache_saved_inr)}`
    : "no lookups yet";
  const month = platform.budget_inr && platform.spent_inr !== null
    ? `this month, all teams: ${rupees(platform.spent_inr)} of ${rupees(platform.budget_inr)}`
    : `${compact(t.tokens)} tokens`;
  return h("div", { class: "tiles" },
    tile("Requests", count(t.requests), `${count(t.refused)} refused by a rule`),
    tile("Error rate", percent(t.error_rate), `${count(t.errors)} failed`),
    tile("Response time, p50", millis(t.p50_ms), "half were faster than this"),
    tile("Response time, p95", millis(t.p95_ms), "95 of 100 were faster than this"),
    tile("Spent", rupees(t.cost_inr), month),
    tile("Saved by a fallback", count(t.saved_by_fallback), "another provider took over"),
    tile("Cache hit rate", percent(t.cache_hit_rate), lookups),
    tile("Gateway overhead, p95", millis(t.overhead_p95_ms), "our own share of the time"));
}

function requestsChart(m, hours) {
  const data = m.timeline.map(x => ({ ...x, answered: x.requests - x.refused - x.errors }));
  return chartCard({
    title: "Requests",
    series: OUTCOMES,
    chart: columns({ data, hours, series: OUTCOMES, format: count, label: "Requests over time" }),
    table: () => table({ words: ["Time"], numbers: ["Answered", "Refused", "Failed"] },
      data.map(x => [when(x.t), count(x.answered), count(x.refused), count(x.errors)])),
  });
}

function speedChart(m, hours) {
  return chartCard({
    title: "Response time",
    series: SPEEDS,
    style: "line",
    chart: lines({ data: m.timeline, hours, series: SPEEDS, format: millis, label: "Response time over time" }),
    table: () => table({ words: ["Time"], numbers: ["p50", "p95"] },
      m.timeline.filter(x => x.p50_ms !== null).map(x => [when(x.t), millis(x.p50_ms), millis(x.p95_ms)])),
  });
}

function spendByTeam(m) {
  const rows = m.teams.slice(0, 12).map(t => ({
    name: t.name,
    value: t.cost_inr,
    details: [[rupees(t.cost_inr), "spent"], [count(t.requests), "requests"], [compact(t.tokens), "tokens"]],
  }));
  return chartCard({
    title: "Spend by team",
    chart: bars(rows, rupees),
    table: () => table({ words: ["Team"], numbers: ["Spent", "Requests", "Tokens", "Error rate", "p95"] },
      m.teams.map(t => [t.name, rupees(t.cost_inr), count(t.requests), count(t.tokens), percent(t.error_rate), millis(t.p95_ms)])),
  });
}

function models(m) {
  const name = x => h("div", {}, x.model, h("div", { class: "soft" }, x.provider));
  return card("Models", table({ words: ["Model"], numbers: ["Requests", "p50", "p95", "Spent"] },
    m.models.map(x => [name(x), count(x.requests), millis(x.p50_ms), millis(x.p95_ms), rupees(x.cost_inr)])));
}

function failedCalls(m) {
  return m.provider_troubles.length > 0 && card("Failed calls to providers",
    table({ words: ["Provider", "What it answered"], numbers: ["Times"] },
      m.provider_troubles.map(x => [x.provider, x.status, count(x.n)])));
}
