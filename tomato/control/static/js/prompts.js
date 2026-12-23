// The prompt registry: which instructions do the apps use, and is there a better version?
import { api, count, day, h, millis, percent, repeat, rupees, session, when } from "./dom.js";
import { hideTip } from "./charts.js";
import { bigText, card, closePanel, form, input, menu, note, openPanel, problem, sureButton, table, tag, ticks, topBar } from "./ui.js";

const go = address => { location.hash = address; };
const NAME = { required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9._\\-]*", placeholder: "refund-agent" };
const list = text => text.split(" ").filter(Boolean);

export function prompts(page, [name]) {
  return name ? onePrompt(page, name) : allPrompts(page);
}

// ---------- the list ----------

function allPrompts(page) {
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  const add = () => openPanel("New prompt", form("Create prompt", {
    name: ["Name", input("", "", NAME), "Small letters, digits and dashes. Apps use this name"],
    description: ["What is it for?", input("", "", { maxlength: 300 })],
    template: ["The instructions", bigText("", 12, { required: true }), "Write {{city}} where a value from the app belongs"],
  }, async f => {
    await api("/prompts", "POST", f);
    go(`prompts/${f.name}`);
  }));
  page.replaceChildren(topBar("Prompts", session.mayEdit && h("button", { class: "go", type: "button", onclick: add }, "New prompt")), body);

  const data = repeat(15, async stillWanted => {
    const answer = await Promise.all([api("/prompts"), api("/datasets")])
      .then(([p, d]) => [promptTable(p.prompts), datasetCard(d.datasets, data)], e => [problem(e)]);
    if (stillWanted()) body.replaceChildren(...answer);
  });
  return () => { data.stop(); closePanel(); };
}

function promptTable(all) {
  if (!all.length) return note("No prompts yet. A prompt is a set of instructions that apps use by its name.");
  const rows = all.map(p => Object.assign([
    h("b", {}, p.name), h("span", { class: "long" }, p.description || "–"), `version ${p.live_version}`,
    p.test_version ? `version ${p.test_version} for ${p.test_percent}%` : h("span", { class: "soft" }, "no"),
    p.live_since ? when(p.live_since) : "–", p.versions,
  ], { id: p.name }));
  return h("div", { class: "card" }, table(
    { words: ["Name", "What it is for", "Live", "In a test", "Live since"], numbers: ["Versions"] }, rows, row => go(`prompts/${row.id}`)));
}

// ---------- datasets ----------

const EXAMPLE = [{ input: "My biryani arrived cold.", check: "contains", expected: ["sorry"] }];

function datasetCard(all, data) {
  const edit = async name => {
    const d = name ? await api(`/datasets/${name}`) : { description: "", examples: EXAMPLE };
    const remove = name && session.role === "admin" && h("div", {}, sureButton("Delete this dataset", "Sure?", () => api(`/datasets/${name}`, "DELETE").then(() => { closePanel(); data.now(); })));
    openPanel(name || "New dataset", [form(session.mayEdit && !d.locked && "Save dataset", {
      ...(!name && { name: ["Name", input("", "", { ...NAME, placeholder: "refund-cases" })] }),
      description: ["What does it test?", input("", d.description, { maxlength: 300 })],
      examples: ["Examples, as JSON", bigText(JSON.stringify(d.examples, null, 2), 26, { required: true, spellcheck: false, class: "field code" }),
        "check: contains (all these words), equals, json (these values), tool (the agent uses this tool) or judge (a model decides whether the answer fits the description)"],
    }, async f => {
      let examples;
      try { examples = JSON.parse(f.examples); } catch (e) { throw new Error(`This is not valid JSON. ${e.message}`); }
      await api(`/datasets/${name || f.name}`, "PUT", { description: f.description, examples });
      closePanel();
      data.now();
    }), remove]);
  };
  const rows = all.map(d => Object.assign([h("b", {}, d.name), h("span", { class: "long" }, d.description || "–"), d.size], { id: d.name }));
  return card("Datasets",
    h("p", { class: "soft" }, "Example questions with the right answers. They show whether a new version is really better."),
    rows.length > 0 && table({ words: ["Name", "What it tests"], numbers: ["Examples"] }, rows, row => edit(row.id)),
    session.mayEdit && h("div", { class: "after" }, h("button", { type: "button", onclick: () => edit() }, "New dataset")));
}

// ---------- one prompt ----------

function onePrompt(page, name) {
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  page.replaceChildren(topBar(name, h("button", { type: "button", onclick: () => go("prompts") }, "All prompts")), body);
  const load = async () => {
    try {
      const [p, users, runs, sets, models] = await Promise.all([api(`/prompts/${name}`), api(`/prompts/${name}/results`),
        api(`/evals?prompt=${name}`), api("/datasets"), api("/models")]);
      hideTip();
      body.replaceChildren(...[
        p.description && h("p", { class: "soft" }, p.description),
        h("div", { class: "two" },
          h("div", { class: "stack" }, versions(p, load)),
          h("div", { class: "stack" }, realUsers(p, users.versions), compare(p, sets.datasets, models.models, runs.runs), howToUse(p))),
      ].filter(Boolean));
    } catch (e) {
      body.replaceChildren(problem(e));
    }
  };
  load();
  return closePanel;
}

function versions(p, load) {
  const act = (path, body) => () => api(`/prompts/${p.name}/${path}`, "POST", body).then(load);
  const live = p.versions.find(v => v.version === p.live_version);

  const one = v => {
    const isLive = v.version === p.live_version, isTest = v.version === p.test_version;
    const share = input("", 10, { type: "number", min: 1, max: 100, "aria-label": "Share of the conversations in percent", class: "field small" });
    // The server refuses a version that needs a variable the apps may not send yet (409). An admin
    // who knows better can insist.
    const promote = () => act("live", { version: v.version })().catch(e => {
      if (e.status !== 409) throw e;
      const anyway = act("live", { version: v.version, force: true });
      alertIn(buttons, e, h("button", { class: "danger", type: "button", onclick: anyway }, "Make it live anyway"));
    });
    const buttons = session.mayEdit && !isLive && h("div", { class: "buttons" },
      sureButton("Make live", "Apps get this version at once. Sure?", promote, "go"),
      isTest
        ? h("button", { type: "button", onclick: act("test", { version: v.version, percent: 0 }) }, "End the test")
        : [h("button", { type: "button", onclick: () => act("test", { version: v.version, percent: Number(share.value) })().catch(e => alertIn(buttons, e)) }, "Try on"),
          share, h("span", {}, "% of the conversations")]);
    return h("section", { class: "card version" },
      h("div", { class: "card-head" }, h("h2", {}, `Version ${v.version}`),
        isLive && h("span", { class: "tag live" }, "live"), isTest && tag(`in a test: ${p.test_percent}%`), h("span", { class: "soft" }, day(v.created_at))),
      v.note && h("p", {}, v.note),
      h("pre", {}, v.template),
      buttons);
  };

  const write = () => openPanel(`New version of ${p.name}`, form("Save as a new version", {
    note: ["What is new?", input("", "", { maxlength: 300, placeholder: "Says sorry first" })],
    template: ["The instructions", bigText(live.template, 24, { required: true }), "Saving doesn't change what apps get. You make it live afterwards"],
  }, async f => {
    await api(`/prompts/${p.name}/versions`, "POST", f);
    closePanel();
    load();
  }));
  const top = p.locked && session.mayEdit
    ? h("p", { class: "soft" }, "The platform's own agent uses this prompt. With the test login you can compare its versions and switch between them. To write new versions, create a prompt of your own.")
    : session.mayEdit && h("div", {}, h("button", { type: "button", onclick: write }, "Write a new version"));
  const remove = session.role === "admin" && h("div", {}, sureButton("Delete this prompt", "Apps that use it get errors. Sure?", () => api(`/prompts/${p.name}`, "DELETE").then(() => go("prompts"))));
  return [top, p.versions.map(one), remove];
}

const alertIn = (place, error, ...more) => {
  place.parentElement.querySelector(".error")?.remove();
  place.after(h("div", { class: "error" }, h("p", {}, error.message), more));
};

function realUsers(p, rows) {
  const text = "The last 7 days. Test runs don't count.";
  if (!rows.length) return card("With real users", h("p", { class: "soft" }, "No app has used this prompt in the last 7 days."));
  const cells = rows.map(r => [
    `version ${r.version}${r.version === p.live_version ? " (live)" : ""}`, count(r.requests), percent(r.requests ? r.errors / r.requests : null),
    millis(r.p50_ms), rupees(r.cost_inr * 1000), r.thumbs_up + r.thumbs_down ? `${r.thumbs_up} of ${r.thumbs_up + r.thumbs_down}` : "–"]);
  return card("With real users", h("p", { class: "soft" }, text),
    table({ words: ["Version"], numbers: ["Requests", "Errors", "p50", "Cost of 1,000", "Thumbs up"] }, cells));
}

function compare(p, sets, models, runs) {
  // Ticked at first: the newest two versions, and the first model of two different companies.
  const company = m => m.split("/")[0];
  const twoCompanies = models.filter((m, i) => models.findIndex(x => company(x) === company(m)) === i).slice(0, 2);
  const numbers = p.versions.map(v => [String(v.version), `Version ${v.version}`]);
  const start = session.mayEdit && sets.length > 0 && form("Start the comparison", {
    dataset: ["Examples", menu("", sets.map(d => [d.name, `${d.name} (${d.size})`]))],
    versions: ["Versions", ticks(numbers, numbers.slice(0, 2).map(([n]) => n))],
    models: ["Models", ticks(models.map(m => [m, m]), twoCompanies)],
  }, async f => {
    const run = await api("/evals", "POST", { prompt: p.name, dataset: f.dataset, versions: list(f.versions).map(Number), models: list(f.models) });
    go(`evals/${run.id}`);
  });
  const rows = runs.map(r => Object.assign([when(r.created_at), r.dataset, r.versions.map(v => `v${v}`).join(", "), status(r)], { id: r.id }));
  return card("Compare on examples",
    h("p", { class: "soft" }, "Asks every example with every version on every model, and counts the right answers."),
    start || (session.mayEdit && h("p", {}, "There are no examples yet. Create a dataset on the page “Prompts” first.")),
    rows.length > 0 && h("div", { class: "after" }, table({ words: ["Started", "Examples", "Versions", "Result"] }, rows, row => go(`evals/${row.id}`))));
}

function howToUse(p) {
  const variables = Object.fromEntries((p.versions.find(v => v.version === p.live_version)?.variables || []).map(v => [v, "…"]));
  const wish = { id: p.name, ...(Object.keys(variables).length && { variables }) };
  return card("How an app uses it", h("pre", {}, JSON.stringify({ model: "auto", prompt: wish, messages: [{ role: "user", content: "…" }] }, null, 2)));
}

// ---------- shared with the page of one test run ----------

export const accuracy = s => (s.answered ? s.passed / s.answered : null);
export function status(run) {
  if (run.status === "waiting") return "waiting";
  if (run.status === "running") return `${run.done} of ${run.total}`;
  if (run.status === "stopped") return "stopped";
  const best = [...run.scores].sort((a, b) => (accuracy(b) ?? -1) - (accuracy(a) ?? -1))[0];
  return best && accuracy(best) !== null ? `best: version ${best.version}, ${percent(accuracy(best))}` : "no answers";
}
