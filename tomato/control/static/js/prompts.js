// The prompt registry: which instructions do the apps get, since when, and what did somebody change?
import { api, count, h, millis, percent, repeat, rupees, session } from "./dom.js";
import { runTable } from "./evals.js";
import { badge, bigText, card, closePanel, form, input, note, openPanel, problem, redraw, strip, sureButton, table } from "./ui.js";
import { copyButton, dated, liveButton, newComparison, titled, yours } from "./versions.js";

const go = address => { location.hash = address; };

export function prompts(page, [name, version]) {
  return name ? onePrompt(page, name, Number(version)) : allPrompts(page);
}

// ---------- the list ----------

function allPrompts(page) {
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…")), trouble = h("div", { class: "stack" });
  page.replaceChildren(titled("Prompts", "Instructions that apps use by their name. A new version goes live with one click, without a deploy.",
    { controls: [session.mayEdit && h("button", { class: "go", type: "button", onclick: newPrompt }, "New prompt")] }), trouble, body);
  let shown = false;
  const data = repeat(15, async stillWanted => {
    try {
      const all = (await api("/prompts")).prompts;
      if (!stillWanted()) return;
      redraw(body, all.length ? h("div", { class: "card blocks" }, promptTable(all)) : note("No prompts yet. A prompt is a set of instructions that apps use by its name."));
      redraw(trouble);
      shown = true;
    } catch (e) {
      if (stillWanted()) shown ? redraw(trouble, strip(`${e.message} This list is as it was before.`)) : redraw(body, problem(e));
    }
  });
  return () => { data.stop(); closePanel(); };
}

const promptTable = all => table({ words: ["Name", "What it is for", "Live", "In a test"], numbers: ["Versions"] },
  [...all.filter(yours), ...all.filter(p => !yours(p))].map(p => Object.assign([
    h("span", { class: "state" }, h("b", {}, p.name), yours(p)), h("span", { class: "long" }, p.description || "–"),
    `Version ${p.live_version} is live since ${dated(p.live_since)}`,
    p.test_version ? `Version ${p.test_version} gets ${p.test_percent}%` : "–", p.versions,
  ], { id: p.name })), row => go(`prompts/${row.id}`));

const newPrompt = () => openPanel("New prompt", form("Create prompt", {
  name: ["Name", input("", "", { required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9._\\-]*", placeholder: "refund-agent" }), "Small letters, digits and dashes. Apps use this name"],
  description: ["What is it for?", input("", "", { maxlength: 300 })],
  template: ["The instructions", bigText("", 12, { required: true }), "Write {{city}} where a value from the app belongs"],
}, async f => {
  await api("/prompts", "POST", f);
  go(`prompts/${f.name}`);
}));

// ---------- one prompt ----------

// `wanted`: the number of the version to show, from the address. Without one: the live version.
function onePrompt(page, name, wanted) {
  const head = h("div", {}), body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…"));
  let p = null, results = [], runs = [];
  page.replaceChildren(head, body);

  async function load() {
    try {
      const [prompt, online, evals] = await Promise.all([api(`/prompts/${name}`), api(`/prompts/${name}/results`), api(`/evals?prompt=${name}`)]);
      [p, results, runs] = [prompt, online.versions, evals.runs];
      draw();
    } catch (e) {
      redraw(body, problem(e));
    }
  }
  const choose = version => {
    wanted = version;
    history.replaceState(null, "", `#prompts/${name}/${version}`); // so the address can be sent to a colleague
    draw();
  };

  const remove = () => api(`/prompts/${name}`, "DELETE").then(() => go("prompts"));

  function draw() {
    const chosen = p.versions.find(v => v.version === wanted) || p.versions.find(v => v.version === p.live_version);
    redraw(head, titled(p.name, [`Version ${p.live_version} is live since ${dated(p.history[0].live_at)}. `, p.description], { back: ["#prompts", "All prompts"], controls: [
      session.mayEdit && h("button", { type: "button", onclick: () => newComparison(p.name) }, "Compare versions"),
      session.mayEdit && !p.locked && h("button", { type: "button", onclick: () => writeVersion(p, chosen, load) }, "Write a new version")] }));
    redraw(body, h("div", { class: "two" },
      h("div", { class: "stack" }, oneVersion(p, chosen, load), howToUse(p), !p.locked && session.mayEdit && h("div", {}, sureButton("Delete this prompt", "Apps that use it get errors. Sure?", remove))),
      h("div", { class: "stack" }, versionList(p, chosen, choose), realUsers(p, results, load),
        runs.length > 0 && card("Comparisons", h("div", { class: "blocks" }, runTable(runs.slice(0, 4), false))), historyOf(p))));
  }
  load();
  return closePanel;
}

const writeVersion = (p, chosen, done) => openPanel(`New version of ${p.name}`, form("Save as a new version", {
  note: ["What is new?", input("", "", { maxlength: 300, placeholder: "Says sorry first" })],
  template: ["The instructions", bigText(chosen.template, 24, { required: true }), "Saving does not change what apps get. You make it live afterwards"],
}, async f => {
  const { version } = await api(`/prompts/${p.name}/versions`, "POST", f);
  closePanel();
  await done();
  go(`prompts/${p.name}/${version}`);
}));

// All versions, the newest first. A click shows one of them at the left.
function versionList(p, chosen, choose) {
  return card("Versions", h("div", { class: "versions" }, p.versions.map(v =>
    h("button", { type: "button", "aria-current": v === chosen ? "true" : null, onclick: () => choose(v.version) },
      h("span", { class: "state" }, h("b", {}, `Version ${v.version}`), v.version === p.live_version && badge("good", "live", "check"),
        v.version === p.test_version && badge("info", `in a test: ${p.test_percent}%`)),
      h("span", { class: "fine" }, `Written ${dated(v.created_at)}${v.note ? `: ${v.note}` : ""}`)))));
}

// The text of one version. If it is not the live one: what is different, and what one can do with it.
function oneVersion(p, v, load) {
  const live = p.versions.find(x => x.version === p.live_version);
  if (v === live) {
    return card(`Version ${v.version}: this is what apps get`, h("pre", { tabindex: 0 }, v.template),
      p.locked && session.mayEdit && h("div", { class: "next after" }, copyButton(p.name), h("p", { class: "soft" }, "This prompt is not yours. In a copy you can change everything.")));
  }
  const lines = changes(live.template, v.template), changed = lines.filter(([sign]) => sign !== " ").length;
  return card(`Version ${v.version}, compared with the live version ${live.version}`,
    h("p", { class: "soft" }, changed ? "Lines with + are new, lines with − are gone." : "Both have the same text."),
    h("pre", { class: "diff", tabindex: 0 }, lines.map(([sign, line]) => h("span", { class: { "+": "new", "−": "gone" }[sign] }, `${sign} ${line}\n`))),
    p.locked ? session.mayEdit && h("div", { class: "next after" }, copyButton(p.name), h("p", { class: "soft" }, "This prompt is not yours. In a copy you can make this version live."))
      : session.mayEdit && h("div", { class: "next after" }, liveButton(p.name, v.version, load), tryOut(p, v, load)));
}

// Gives this version to some of the conversations, to see how it does with real users.
function tryOut(p, v, load) {
  const share = input("", v.version === p.test_version ? p.test_percent : 10, { type: "number", min: 1, max: 100, "aria-label": "Share of the conversations in percent", class: "field small" });
  const complaint = h("p", { class: "error", role: "alert" });
  const start = () => api(`/prompts/${p.name}/test`, "POST", { version: v.version, percent: Number(share.value) }).then(load, e => { complaint.textContent = e.message; });
  return h("div", { class: "buttons" }, h("button", { type: "button", onclick: start }, "Try it on"), share, "% of the conversations", complaint);
}

// ---------- what is different? ----------

// Compares two texts line by line: [" ", line] is in both, ["−", line] only in the old one, ["+", line] only in the new one.
// same[i][j] = how many lines old[i...] and fresh[j...] have in common, in the same order. We fill it from the end to the
// start, and then walk through it from the start: always in the direction where more common lines are left.
function changes(before, after) {
  const old = before.split("\n"), fresh = after.split("\n"), out = [];
  const same = Array.from({ length: old.length + 1 }, () => Array(fresh.length + 1).fill(0));
  for (let i = old.length - 1; i >= 0; i--) {
    for (let j = fresh.length - 1; j >= 0; j--) same[i][j] = old[i] === fresh[j] ? same[i + 1][j + 1] + 1 : Math.max(same[i + 1][j], same[i][j + 1]);
  }
  let i = 0, j = 0;
  while (i < old.length || j < fresh.length) {
    if (i < old.length && old[i] === fresh[j]) { out.push([" ", old[i]]); i++; j++; }
    else if (j === fresh.length || (i < old.length && same[i + 1][j] >= same[i][j + 1])) out.push(["−", old[i++]]);
    else out.push(["+", fresh[j++]]);
  }
  return out;
}

// ---------- how it does, and what happened ----------

function realUsers(p, rows, load) {
  const end = () => api(`/prompts/${p.name}/test`, "POST", { version: p.test_version, percent: 0 }).then(load);
  const test = p.test_version && [
    h("div", { class: "split", "aria-hidden": "true" }, h("i", { style: { flexGrow: 100 - p.test_percent } }), h("i", { class: "test", style: { flexGrow: p.test_percent } })),
    h("div", { class: "line" }, h("span", {}, `Version ${p.live_version}: ${100 - p.test_percent}% of the conversations`), h("span", {}, `Version ${p.test_version}: ${p.test_percent}%`))];
  const thumbs = r => (r.thumbs_up + r.thumbs_down ? `${r.thumbs_up} of ${r.thumbs_up + r.thumbs_down}` : "–");
  return card("With real users", test, h("p", { class: test ? "soft after" : "soft" }, rows.length ? "The last 7 days, without comparisons." : "No app has used this prompt in the last 7 days."),
    rows.length > 0 && h("div", { class: "blocks" }, table({ words: ["Version"], numbers: ["Requests", "Errors", "p50", "Cost of 1,000", "Thumbs up"] }, rows.map(r => [
      `Version ${r.version}`, count(r.requests), percent(r.requests ? r.errors / r.requests : null), millis(r.p50_ms), rupees(r.cost_inr * 1000), thumbs(r)]))),
    test && !p.locked && session.mayEdit && h("div", { class: "after" }, sureButton("End the test", "All apps get the live version again. Sure?", end, "")));
}

const WHO = { admin: "by an admin", platform: "by the platform, at its first start" };
const by = who => (who ? `, ${who === session.team ? "by you" : WHO[who] || "by a visitor"}` : ""); // nobody: from before we wrote it down
const historyOf = p => card("What was live when?",
  h("ul", { class: "rows history" }, p.history.map(x => h("li", {}, h("b", {}, dated(x.live_at)), ` version ${x.version} went live${by(x.who)}`))),
  p.copied_from && h("p", { class: "fine after" }, "A copy of ", h("a", { href: `#prompts/${p.copied_from}` }, p.copied_from)));

function howToUse(p) {
  const names = p.versions.find(v => v.version === p.live_version).variables;
  const wish = { id: p.name, ...(names.length && { variables: Object.fromEntries(names.map(name => [name, "…"])) }) };
  return h("details", { class: "card more" }, h("summary", {}, "How an app uses it"),
    h("pre", { class: "after", tabindex: 0 }, JSON.stringify({ model: "auto", prompt: wish, messages: [{ role: "user", content: "…" }] }, null, 2)));
}
