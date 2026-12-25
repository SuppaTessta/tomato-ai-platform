// One test run: which version on which model gives the most right answers, and at what price?
import { api, h, millis, percent, repeat, rupees, session, when } from "./dom.js";
import { accuracy, status } from "./prompts.js";
import { card, closePanel, note, openPanel, problem, table, topBar } from "./ui.js";

export function evals(page, [id]) {
  return id ? oneRun(page, id) : allRuns(page);
}

function allRuns(page) {
  const body = h("div", {}, h("p", { class: "loading" }, "Loading…"));
  page.replaceChildren(topBar("Comparisons"), body);
  const data = repeat(10, async stillWanted => {
    const answer = await api("/evals").then(({ runs }) => (runs.length ? h("div", { class: "card" }, table({ words: ["Started", "Prompt", "Examples", "Versions", "Result"] },
      runs.map(r => Object.assign([when(r.created_at), r.prompt, r.dataset, r.versions.map(v => `v${v}`).join(", "), status(r)], { id: r.id })),
      row => { location.hash = `comparisons/${row.id}`; })) : note("No comparison yet. Open a prompt and start one.")), problem);
    if (stillWanted()) body.replaceChildren(answer);
  });
  return data.stop;
}

function oneRun(page, id) {
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  const back = h("button", { type: "button", onclick: () => { location.hash = run ? `prompts/${run.prompt}` : "prompts"; } }, "Back to the prompt");
  const stop = h("button", { class: "danger", type: "button", hidden: true, onclick: () => api(`/evals/${id}/stop`, "POST").then(() => data.now()) }, "Stop");
  let run = null;
  page.replaceChildren(topBar("Comparison", stop, back), body);

  const data = repeat(2, async (stillWanted, background) => {
    if (background && run && ["done", "stopped"].includes(run.status)) return;
    try {
      const answer = await api(`/evals/${id}`);
      if (!stillWanted()) return;
      run = answer;
      stop.hidden = !session.mayEdit || ["done", "stopped"].includes(run.status);
      draw();
    } catch (e) {
      if (stillWanted()) body.replaceChildren(problem(e));
    }
  });

  function draw() {
    const progress = { waiting: "Waiting for the eval runner…", running: `${run.done} of ${run.total} questions answered`, stopped: "Stopped" }[run.status];
    body.replaceChildren(...[
      h("p", {}, `“${run.prompt}”, tested with ${run.examples.length} examples from “${run.dataset}”. `, run.status === "done" && verdict(run)),
      progress && h("div", { class: "card" }, progress, h("div", { class: "meter" }, h("i", { style: { width: `${run.total ? run.done / run.total * 100 : 0}%` } }))),
      run.scores.length > 0 && scores(run),
      run.results.length > 0 && everyAnswer(run),
    ].filter(Boolean));
  }
  return () => { data.stop(); closePanel(); };
}

// The result in one sentence. With few examples, a small difference is luck, so we say so.
function verdict(run) {
  if (run.versions.length < 2) return "";
  const totals = run.versions.map(version => {
    const mine = run.scores.filter(s => s.version === version);
    const answered = mine.reduce((n, s) => n + s.answered, 0), passed = mine.reduce((n, s) => n + s.passed, 0);
    return { version, answered, passed, share: answered ? passed / answered : 0 };
  }).sort((a, b) => b.share - a.share);
  const [best, second] = totals;
  if (!best.answered) return "";
  if (best.passed - second.passed < 2) return `Versions ${best.version} and ${second.version} are about equally good here. More examples would tell more.`;
  return `Version ${best.version} is right more often: ${percent(best.share)}, version ${second.version} only ${percent(second.share)}.`;
}

function scores(run) {
  const most = Math.max(...run.scores.map(s => accuracy(s) ?? 0));
  const rows = run.scores.map(s => {
    const share = accuracy(s), bar = h("div", { class: "meter wide" }, h("i", { class: share < 0.5 ? "high" : "", style: { width: `${(share ?? 0) * 100}%` } }));
    const missing = s.asked - s.answered;
    return [`Version ${s.version}`, s.model, h("div", { class: "budget" }, share === most ? h("b", {}, percent(share)) : percent(share), ` (${s.passed} of ${s.answered})`, bar),
      missing ? `${missing} without an answer` : "", millis(s.p50_ms), rupees(s.cost_inr === null ? null : s.cost_inr * 1000)];
  });
  return card("Result", table({ words: ["Version", "Model", "Right answers", ""], numbers: ["Response time, p50", "Cost of 1,000 answers"] }, rows));
}

function everyAnswer(run) {
  const columns = run.versions.flatMap(version => run.models.map(model => ({ version, model })));
  const find = (example, c) => run.results.find(r => r.example === example && r.version === c.version && r.model === c.model);
  const sign = r => {
    if (!r) return "";
    const [kind, mark, words] = r.passed === null ? ["", "–", "no answer"] : r.passed ? ["ok", "✓", "right"] : ["bad", "✕", "wrong"];
    return h("span", { class: `chip ${kind}`, title: words, "aria-label": words }, mark);
  };
  const rows = run.examples.map((e, i) => Object.assign([h("span", { class: "long" }, e.input), ...columns.map(c => sign(find(i, c)))], { id: String(i) }));
  const names = columns.map(c => h("span", {}, `v${c.version}`, h("br"), h("span", { class: "soft" }, c.model.split("/")[1])));
  return card("Every example", h("p", { class: "soft" }, "Click a row to read the answers."),
    table({ words: ["Question", ...names] }, rows, row => openPanel(`Example ${Number(row.id) + 1}`, answers(run, Number(row.id), columns, find))));
}

function answers(run, i, columns, find) {
  const e = run.examples[i];
  const expected = typeof e.expected === "string" ? e.expected : Array.isArray(e.expected) ? e.expected.join(", ") : JSON.stringify(e.expected);
  return h("div", { class: "talk" },
    h("div", { class: "turn" }, h("div", { class: "role" }, "Question"), h("p", {}, e.input), h("div", { class: "role" }, `Expected (${e.check || "contains"})`), h("p", {}, expected)),
    columns.map(c => {
      const r = find(i, c);
      return r && h("div", { class: "turn" }, h("div", { class: "role" }, `Version ${c.version}, ${c.model}: ${r.passed ? "right" : r.passed === null ? "no answer" : "wrong"}`),
        h("p", {}, r.answer || "–"), r.why && h("p", { class: "soft" }, r.why),
        r.trace_id && h("a", { class: "link", href: `#requests/${r.trace_id}` }, "See the whole request"));
    }));
}
