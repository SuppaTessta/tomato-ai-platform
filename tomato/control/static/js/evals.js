// Comparisons: which version of a prompt gives the most right answers, how sure is that, and what does it cost?
import { api, h, millis, percent, repeat, rupees, session } from "./dom.js";
import { bigText, card, choice, closePanel, form, icon, input, meter, note, openPanel, problem, redraw, strip, sureButton, table, topBar } from "./ui.js";
import { copyButton, dated, finished, inShort, inWords, isClear, liveButton, newComparison, shareOf, shortModel, titled, yours } from "./versions.js";

export function evals(page, [id]) {
  return id ? oneRun(page, id) : allRuns(page);
}
const startOne = name => newComparison(name).catch(e => openPanel("New comparison", problem(e)));

// ---------- the list, and the examples ----------

function allRuns(page) {
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…")), trouble = h("div", { class: "stack" });
  page.replaceChildren(titled("Comparisons", "Example questions, asked with every version of a prompt on every model. Then we count the right answers.",
    { controls: [session.mayEdit && h("button", { class: "go", type: "button", onclick: () => startOne() }, "New comparison")] }), trouble, body);
  let shown = false;
  const data = repeat(5, async stillWanted => {
    try {
      const [{ runs }, { datasets }] = await Promise.all([api("/evals"), api("/datasets")]);
      if (!stillWanted()) return;
      redraw(body, runs.length ? h("div", { class: "card blocks" }, runTable(runs)) : note("No comparison yet. Compare two versions of a prompt before you make the new one live."), datasetCard(datasets, data.now));
      redraw(trouble);
      shown = true;
    } catch (e) {
      if (stillWanted()) shown ? redraw(trouble, strip(`${e.message} This list is as it was before.`)) : redraw(body, problem(e));
    }
  });
  return () => { data.stop(); closePanel(); };
}

// `named`: with the name of the prompt. On the page of one prompt everybody knows it.
export const runTable = (runs, named = true) => table({ words: [...(named ? ["Prompt"] : []), "Compared", "Result", "Started"] }, runs.map(r => Object.assign([
  ...(named ? [h("span", { class: "state" }, h("b", {}, r.prompt), yours(r))] : []),
  `${inWords(r.versions)} on ${r.models.length} ${r.models.length > 1 ? "models" : "model"}`, h("span", { class: "state" }, inShort(r)), dated(r.created_at),
], { id: r.id })), row => { location.hash = `comparisons/${row.id}`; });

const START = [{ input: "My biryani arrived cold.", check: "contains", expected: ["sorry"] }];

function datasetCard(all, reload) {
  const saved = () => { closePanel(); reload(); };
  // `d`: a dataset from the server, or only { examples } for a new one.
  const edit = d => openPanel(d.name || "New dataset", [
    d.locked && session.mayEdit && h("p", {}, "This dataset is not yours. ", h("button", { type: "button", onclick: () => edit({ examples: d.examples }) }, "Use it for a new one")),
    form(session.mayEdit && !d.locked && "Save dataset", {
      ...(!d.name && { name: ["Name", input("", "", { required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9._\\-]*", placeholder: "refund-cases" }), "Small letters, digits and dashes"] }),
      description: ["What does it test?", input("", d.description, { maxlength: 300 })],
      examples: ["Examples, as JSON", bigText(JSON.stringify(d.examples, null, 2), 24, { required: true, spellcheck: false, class: "field code" }),
        "check: contains (all these words), equals, json (these values), tool (the agent uses this tool) or judge (a model decides whether the answer fits the description)"],
    }, async f => {
      let examples;
      try { examples = JSON.parse(f.examples); } catch (e) { throw new Error(`This is not valid JSON. ${e.message}`); }
      await api(`/datasets/${d.name || f.name}`, "PUT", { description: f.description, examples });
      saved();
    }),
    d.name && !d.locked && h("div", {}, sureButton("Delete this dataset", "Sure?", () => api(`/datasets/${d.name}`, "DELETE").then(saved)))]);
  const open = name => api(`/datasets/${name}`).then(edit, e => openPanel(name, problem(e)));
  return card("Datasets", h("p", { class: "soft" }, "The example questions, and how to tell a right answer from a wrong one."),
    all.length > 0 && h("div", { class: "blocks" }, table({ words: ["Name", "What it tests"], numbers: ["Examples"] },
      all.map(d => Object.assign([h("span", { class: "state" }, h("b", {}, d.name), yours(d)), h("span", { class: "long" }, d.description || "–"), d.size], { id: d.name })), row => open(row.id))),
    session.mayEdit && h("div", { class: "after" }, h("button", { type: "button", onclick: () => edit({ examples: START }) }, "New dataset")));
}

// ---------- one comparison ----------

function oneRun(page, id) {
  let run = null, prompt = null, only = false; // only: show only the examples where the versions differ
  const head = h("div", {}), trouble = h("div", { class: "stack" }), body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  page.replaceChildren(head, trouble, body);

  const heading = () => titled(`${run.prompt}: ${inWords(run.versions)}`,
    [`${run.examples.length} examples from “${run.dataset}”, each on ${run.models.map(shortModel).join(" and ")}. Started ${dated(run.created_at)}`,
      run.status === "stopped" && `, stopped after ${run.done} of ${run.total} answers`, "."],
    { back: ["#comparisons", "All comparisons"], controls: [!run.locked && (finished(run) ? sureButton("Delete", "Sure?", remove) : h("button", { class: "danger", type: "button", onclick: stop }, "Stop"))] });
  const stop = () => api(`/evals/${id}/stop`, "POST").then(data.now, e => redraw(trouble, strip(e.message)));
  const remove = () => api(`/evals/${id}`, "DELETE").then(() => { location.hash = "#comparisons"; });

  const data = repeat(2, async (stillWanted, background) => {
    if (background && run && finished(run)) return;
    try {
      const fresh = await api(`/evals/${id}`);
      const its = finished(fresh) ? await api(`/prompts/${fresh.prompt}`).catch(() => null) : null; // null: deleted since then
      if (!stillWanted()) return;
      [run, prompt] = [fresh, its];
      redraw(trouble);
      draw();
    } catch (e) {
      if (stillWanted()) run ? redraw(trouble, strip(`${e.message} These numbers are as they were before.`)) : redraw(body, problem(e));
    }
  });

  function draw() {
    redraw(head, heading());
    const progress = () => h("section", { class: "card verdict" },
      h("h2", { class: "headline" }, run.status === "waiting" ? "Waiting to start" : `${run.done} of ${run.total} answers are here`), meter(run.done / run.total));
    redraw(body, finished(run) ? verdictCard(run, prompt, data.now) : progress(),
      run.scores.length > 0 && scoreCard(run),
      run.results.length > 0 && exampleCard(run, only, chosen => { only = chosen; draw(); }));
  }
  return () => { data.stop(); closePanel(); };
}

// ---------- the verdict: who is better, how sure is that, what does it cost, and what to do next? ----------

function verdictCard(run, prompt, reload) {
  const v = run.verdict;
  if (!v) return noVerdict(run, prompt);
  const headline = isClear(v) ? [h("span", { class: "sign good" }, icon("check")), `Version ${v.best} is better.`]
    : v.only_best + v.only_second ? "No clear winner." : "No difference.";
  const of = version => { const { passed, answered } = shareOf(run.scores.filter(s => s.version === version)); return `Version ${version}: ${passed} of ${answered}.`; };
  const figure = (name, value, more) => h("div", {}, h("dt", {}, name), h("dd", {}, value), h("dd", { class: "fine" }, more));
  return h("section", { class: "card verdict" }, h("h2", { class: "headline" }, headline),
    h("dl", { class: "figures" },
      figure("Right answers", `${percent(v.best_share)} against ${percent(v.second_share)}`, `${of(v.best)} ${of(v.second)}`),
      figure("How sure is that?", ...howSure(v)),
      figure("1,000 answers cost", ...prices(run, v))),
    nextStep(run, prompt, reload));
}

// The answer, and the reason for it. (v.luck: see luck() in tomato/evals.py)
function howSure(v) {
  if (v.only_best + v.only_second === 0) return ["Not sure", "On every question both were right, or both were wrong."];
  const times = n => (n === 1 ? "once" : n ? `${n} times` : "never"), often = v.luck < 0.01 ? "less than 1" : Math.round(v.luck * 100);
  return [v.luck < 0.01 ? "Very sure" : isClear(v) ? "Quite sure" : "Not sure",
    `Version ${v.best} alone was right ${times(v.only_best)}, version ${v.second} alone ${times(v.only_second)}. By luck, that happens in ${often} of 100 comparisons.`];
}

function prices(run, v) {
  // Every model had the same questions, so the plain average of the models is right.
  const price = version => {
    const all = run.scores.filter(s => s.version === version && s.cost_inr !== null).map(s => s.cost_inr * 1000);
    return all.length ? all.reduce((sum, x) => sum + x, 0) / all.length : null;
  };
  const best = price(v.best), second = price(v.second), more = second ? best / second - 1 : 0;
  return [`${rupees(best)} against ${rupees(second)}`,
    Math.abs(more) < 0.005 ? "No difference." : `Version ${v.best} costs ${percent(Math.abs(more))} ${more > 0 ? "more" : "less"}.`];
}

// Only one version was tested, or only one of them got answers.
function noVerdict(run, prompt) {
  const { answered, passed, share } = shareOf(run.scores), version = run.scores.find(s => s.answered)?.version;
  return h("section", { class: "card verdict" },
    h("h2", { class: "headline" }, answered ? `Version ${version} was right in ${percent(share)} of its answers.` : "No model gave an answer."),
    h("p", {}, answered ? `${passed} of ${answered}. To know whether that is good, compare it with another version.` : run.results[0]?.why || "It was stopped before the first answer."),
    session.mayEdit && prompt && h("div", {}, h("button", { type: "button", onclick: () => startOne(run.prompt) }, "New comparison")));
}

function nextStep(run, prompt, reload) {
  if (!prompt) return h("p", { class: "soft" }, "This prompt has been deleted since then.");
  const v = run.verdict, wins = isClear(v), done = wins && prompt.live_version === v.best, see = h("a", { href: `#prompts/${run.prompt}` }, "See the prompt");
  const now = `Version ${prompt.live_version} is live${done ? " already" : ""} (since ${dated(prompt.history[0].live_at)}). `;
  if (session.mayEdit && prompt.locked) return h("div", { class: "next" }, copyButton(run.prompt), h("p", { class: "soft" }, now, "This prompt is not yours, but in a copy you can change everything."));
  if (session.mayEdit && wins && !done) return h("div", { class: "next" }, liveButton(run.prompt, v.best, reload), h("p", { class: "soft" }, now, see));
  return h("p", {}, now, v && !wins && "More examples would tell more, or a version that differs more. ", see);
}

function scoreCard(run) {
  const shares = run.scores.map(s => shareOf([s]).share), most = Math.max(...shares);
  return card("Scores", h("div", { class: "blocks" }, table({ words: ["Version", "Model", "Right answers"], numbers: ["Response time, p50", "Cost of 1,000 answers"] }, run.scores.map((s, i) => [
    `Version ${s.version}`, shortModel(s.model),
    h("div", { class: "score" }, meter(shares[i] ?? 0), shares[i] === most ? h("b", {}, percent(shares[i])) : percent(shares[i]), h("span", { class: "soft" }, `${s.passed} of ${s.answered}${s.asked > s.answered ? `, ${s.asked - s.answered} without an answer` : ""}`)),
    millis(s.p50_ms), rupees(s.cost_inr === null ? null : s.cost_inr * 1000)]))));
}

// ---------- every example ----------

const RESULT = r => (!r ? ["", "dot", "not asked yet"] : r.passed === null ? ["", "dash", "no answer"] : r.passed ? ["ok", "check", "right"] : ["bad", "cross", "wrong"]);

function exampleCard(run, only, onchange) {
  const columns = run.versions.flatMap(version => run.models.map(model => ({ version, model })));
  const find = (i, c) => run.results.find(r => r.example === i && r.version === c.version && r.model === c.model);
  // The interesting examples: on the same model, one version was right and another one wrong.
  const passed = (i, model) => run.versions.map(version => find(i, { version, model })?.passed);
  const differs = i => run.models.some(model => passed(i, model).includes(true) && passed(i, model).includes(false));
  const all = run.examples.map((_, i) => i), different = all.filter(differs), sorted = finished(run) && different.length > 0; // while it runs, nothing jumps
  const shown = only ? different : sorted ? [...different, ...all.filter(i => !different.includes(i))] : all;
  const rows = shown.map(i => Object.assign([h("span", { class: "long" }, run.examples[i].input), ...columns.map(c => {
    const [kind, sign, words] = RESULT(find(i, c));
    return h("span", { class: `chip ${kind}`, title: words }, icon(sign), h("span", { class: "sr" }, words));
  })], { id: String(i) }));
  return h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "The examples"),
    different.length > 0 && choice("Which examples", [[false, `All ${all.length}`], [true, `Only differences (${different.length})`]], only, onchange)),
    h("p", { class: "soft" }, sorted && !only ? "Those where the versions differ come first. " : "", "Click one to read the answers."),
    h("div", { class: "blocks marks-table" }, table({ words: ["Question", ...columns.map(c => `v${c.version} ${shortModel(c.model)}`)] }, rows, row => openPanel(`Example ${Number(row.id) + 1}`, answers(run, Number(row.id), find)))));
}

const pairs = values => Object.entries(values).map(([name, value]) => `${name} = ${JSON.stringify(value)}`).join(", ");
const EXPECTED = { // the five checks of tomato/evals.py, in words
  contains: x => `The answer contains ${[x].flat().map(word => `“${word}”`).join(" and ")}.`,
  equals: x => `The answer is “${x}”.`,
  json: x => `The answer is JSON with ${pairs(x)}.`,
  tool: x => (x.name === "none" ? "The model answers in words and uses no tool." : `The model uses the tool ${x.name}${x.arguments ? ` with ${pairs(x.arguments)}` : ""}.`),
  judge: x => `A model agrees with this: ${x}`,
};

function answers(run, i, find) {
  const e = run.examples[i], turn = (role, ...content) => h("div", { class: "turn" }, h("div", { class: "role state" }, role), content);
  return h("div", { class: "stack" },
    h("div", { class: "pair" }, turn("Question", h("p", {}, e.input)), turn("Right if", h("p", {}, EXPECTED[e.check || "contains"](e.expected)))),
    run.models.map(model => h("section", {}, h("h2", {}, shortModel(model)), h("div", { class: "pair after" }, run.versions.map(version => {
      const r = find(i, { version, model }), [kind, sign, words] = RESULT(r);
      return turn([`Version ${version}`, h("span", { class: `chip ${kind}` }, icon(sign), words)], r?.answer && h("p", {}, r.answer), r?.why && h("p", { class: "fine" }, r.why),
        r?.trace_id && h("a", { class: "fine", href: `#requests/${r.trace_id}` }, "See the whole request"));
    })))));
}
