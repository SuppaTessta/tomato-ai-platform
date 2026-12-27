// Shadow tests: what if a team used another model? A candidate answers copies of the team's real requests.
import { api, count, h, millis, percent, repeat, rupees, session, when } from "./dom.js";
import { card, closePanel, form, input, menu, note, openPanel, problem, sureButton, table, topBar } from "./ui.js";

const go = address => { location.hash = address; };
const short = model => model.split("/").slice(1).join("/"); // "gemini/gemini-3.5-flash-lite" without the company

// Blue speaks for the candidate, red against it, grey and stripes say nothing about its quality.
const VERDICTS = [
  { key: "candidate", name: "candidate better", color: "var(--main)" },
  { key: "same", name: "equally good", color: "var(--main-2)" },
  { key: "live", name: "today's better", color: "var(--bad)" },
  { key: "unclear", name: "no clear verdict", color: "var(--quiet)" },
  { key: "no_answer", name: "candidate gave no answer", color: "repeating-linear-gradient(135deg, var(--quiet) 0 2px, transparent 2px 5px)" },
];
const nameOf = key => VERDICTS.find(v => v.key === key).name;

export function shadows(page, [id]) {
  return id ? oneTest(page, id) : allTests(page);
}

// ---------- the list ----------

function allTests(page) {
  const start = h("div", {}), body = h("div", {}, h("p", { class: "loading" }, "Loading…"));
  page.replaceChildren(topBar("Shadow tests"), h("div", { class: "stack" },
    h("p", {}, "A candidate model gets copies of a team's real requests, and a judge compares its answers with today's. ",
      "Customers only ever get today's answer, and they never wait for the candidate."),
    session.mayEdit && start, body));
  if (session.mayEdit) {
    Promise.all([api("/teams"), api("/models")]).then(([t, m]) => startForm(t.teams.filter(team => !team.locked), m.models), problem)
      .then(answer => start.replaceChildren(answer));
  }
  const data = repeat(10, async stillWanted => {
    const answer = await api("/shadows").then(({ tests }) => (tests.length
      ? card("Tests", h("p", { class: "soft" }, "Those that other visitors have started are not listed."), testTable(tests))
      : note("No shadow test yet.")), problem);
    if (stillWanted()) body.replaceChildren(answer);
  });
  return data.stop;
}

function startForm(teams, models) {
  // Chosen at first: a model of another company than the cheapest one, which most teams use today.
  const company = m => m.split("/")[0], other = models.find(m => company(m) !== company(models[0]));
  return card("Start a test", form("Start", {
    team_id: ["Team", menu("", teams.map(t => [t.id, t.name])), "Its fresh answers are copied, not those from the cache"],
    model: ["Candidate", menu("", models.map(m => [m, m]), null, other), "The model that might replace today's"],
    percent: ["Share of the answers, in %", input("", 100, { type: "number", min: 1, max: 100, required: true }), "For a busy team, 10 is enough"],
    pairs: ["Pairs to collect", input("", 50, { type: "number", min: 1, max: 500, required: true }), "Then the test ends by itself. Fewer than 20 prove nothing"],
  }, async f => {
    const test = await api("/shadows", "POST", { ...f, percent: Number(f.percent), pairs: Number(f.pairs) });
    go(`shadows/${test.id}`);
  }));
}

function testTable(tests) {
  const rows = tests.map(t => Object.assign([
    when(t.created_at), t.team, short(t.model), t.status === "running" ? `${t.pairs} of ${t.wanted}` : `${t.pairs}, ${t.status}`,
    h("span", { class: "long" }, t.conclusion),
  ], { id: t.id }));
  return table({ words: ["Started", "Team", "Candidate", "Pairs", "Result"] }, rows, row => go(`shadows/${row.id}`));
}

// ---------- the report of one test ----------

function oneTest(page, id) {
  let test = null, verdict = "";
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  const filter = menu("Verdict", [["", "All verdicts"], ...VERDICTS.map(v => [v.key, v.name])], chosen => { verdict = chosen; data.now(); });
  const stop = h("button", { class: "danger", type: "button", hidden: true, onclick: () => api(`/shadows/${id}/stop`, "POST").then(() => data.now()) }, "Stop");
  const remove = sureButton("Delete", "Sure?", () => api(`/shadows/${id}`, "DELETE").then(() => go("shadows")));
  remove.hidden = true;
  page.replaceChildren(topBar("Shadow test", stop, remove, h("button", { type: "button", onclick: () => go("shadows") }, "All shadow tests")), body);

  const data = repeat(3, async (stillWanted, background) => {
    if (background && test && test.status !== "running") return;
    try {
      const answer = await api(`/shadows/${id}${verdict && `?verdict=${verdict}`}`);
      const news = !test || answer.pairs !== test.pairs || answer.status !== test.status;
      if (!stillWanted() || (background && !news)) return; // nothing new: don't disturb somebody who is reading
      test = answer;
      stop.hidden = test.locked || test.status !== "running";
      remove.hidden = test.locked || test.status === "running";
      body.replaceChildren(...reportOf(test, filter));
    } catch (e) {
      if (stillWanted()) body.replaceChildren(problem(e));
      test = null;
    }
  });
  return () => { data.stop(); closePanel(); };
}

function reportOf(t, filter) {
  const facts = [`Team “${t.team}”`, `candidate ${short(t.model)}`, `${t.percent}% of the fresh answers`, `started ${when(t.created_at)}`, t.ended_at && `ended ${when(t.ended_at)}`];
  return [
    h("p", {}, facts.filter(Boolean).join(", ")),
    t.status === "running" && h("div", { class: "card" }, `${t.pairs} of ${t.wanted} pairs`,
      h("div", { class: "meter" }, h("i", { style: { width: `${t.pairs / t.wanted * 100}%` } }))),
    t.why && problem(new Error(`The platform stopped this test: ${t.why}`)),
    t.pairs > 0 && h("div", { class: "two" }, card("Result", h("p", {}, t.conclusion), verdictBar(t.verdicts)), sideBySide(t)),
    t.by_model.length > 1 && whoAnswered(t.by_model),
    pairs(t, filter),
  ].filter(Boolean);
}

// The numbers stand in the legend, so the bar itself needs none.
function verdictBar(verdicts) {
  return h("div", {},
    h("div", { class: "split", "aria-hidden": "true" }, VERDICTS.filter(v => verdicts[v.key]).map(v =>
      h("i", { title: `${v.name}: ${verdicts[v.key]}`, style: { background: v.color, flexGrow: verdicts[v.key] } }))),
    h("div", { class: "legend" }, VERDICTS.map(v =>
      h("span", { class: "key" }, h("i", { style: { background: v.color } }), h("b", {}, count(verdicts[v.key])), v.name))));
}

function sideBySide(t) {
  const column = (name, models) => h("span", {}, name, h("br"), h("span", { class: "soft" }, models.length > 1 ? `${models.length} models` : models.map(short).join("")));
  const row = (name, write, field) => [name, write(t.live[field]), write(t.candidate[field])];
  return card("Side by side",
    h("div", { class: "sides" }, table({ words: ["Measured"], numbers: [column("Today", t.live.models), column("Candidate", t.candidate.models)] }, [
      row("Response time, p50", millis, "p50_ms"), row("Response time, p95", millis, "p95_ms"),
      row("Cost of 1,000 answers", rupees, "cost_of_1000_inr"), row("No answer", percent, "no_answer_share")])),
    h("p", { class: "soft" }, "Both sides are measured with the same questions. Requests that today's model could not answer are not copied, so that share is not known here."));
}

// "43% less" can be true, and still mislead: here one sees whether a few expensive answers have made up most of today's bill.
function whoAnswered(models) {
  return card("Who gave today's answers",
    h("p", { class: "soft" }, "The team's rule chooses the model, and another one steps in when it fails. A few answers of an expensive model can make up most of the bill."),
    table({ words: ["Model"], numbers: ["Answers", "Response time, p50", "Cost of 1,000 answers", "Share of the cost"] },
      models.map(m => [short(m.model), count(m.answers), millis(m.p50_ms), rupees(m.cost_of_1000_inr), percent(m.share_of_cost)])));
}

function pairs(t, filter) {
  const answer = (p, side) => h("div", {}, h("span", { class: "long" }, p[`${side}_answer`] || "–"),
    h("span", { class: "soft" }, `${millis(p[`${side}_latency_ms`])}, ${rupees(p[`${side}_cost_inr`])}`));
  const reason = p => h("div", {}, nameOf(p.verdict), h("span", { class: "long soft" }, (p.why || "").replace(/ \(Judge: .*\)$/, "")));
  const rows = t.results.map(p => Object.assign(
    [h("span", { class: "long" }, p.question || "–"), answer(p, "live"), answer(p, "candidate"), reason(p)], { id: p.trace_id, pair: p }));
  const empty = t.pairs ? "No pair with this verdict." : "No pairs yet. From now on, every request that another model than the candidate answers can become one.";
  return card("Pairs",
    t.texts_hidden && h("p", { class: "soft" }, "What was said is only shown to the team itself."),
    t.pairs > 0 && h("div", {}, filter),
    rows.length ? table({ words: ["Question", "Today's answer", "Candidate's answer", "Verdict"] }, rows, row => openPanel("One pair", details(row.pair, t.model)))
      : h("p", { class: "soft" }, empty));
}

function details(p, candidate) {
  const turn = (role, text, ...more) => h("div", { class: "turn" }, h("div", { class: "role" }, role), h("p", {}, text || "–"), more);
  const answer = (name, model, side, trace) => turn(`${name}: ${short(model)}, ${millis(p[`${side}_latency_ms`])}, ${rupees(p[`${side}_cost_inr`])}`,
    p[`${side}_answer`], trace && h("a", { class: "link", href: `#requests/${trace}` }, "See the whole request"));
  return h("div", { class: "talk" },
    turn("Question", p.question),
    answer("Today", p.live_model, "live", p.trace_id),
    // The candidate was asked by our own team "Shadow tests", and people of a team can't open other teams' requests.
    answer("Candidate", candidate, "candidate", session.role !== "team" && p.candidate_trace_id),
    turn("Verdict", nameOf(p.verdict), p.why && h("p", { class: "soft" }, p.why)));
}
