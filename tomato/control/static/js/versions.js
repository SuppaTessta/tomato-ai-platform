// What the pages "Prompts" and "Comparisons" share: the result of a comparison in a few words, the form that starts one,
// and the buttons that make a copy or make a version live.
import { api, clock, day, h, percent, session } from "./dom.js";
import { badge, form, menu, meter, openPanel, redraw, sureButton, ticks } from "./ui.js";

export const finished = run => ["done", "stopped"].includes(run.status);
export const shortModel = name => name.split("/").at(-1);
export const inWords = numbers => (numbers.length > 1 ? `versions ${numbers.slice(0, -1).join(", ")} and ${numbers.at(-1)}` : `version ${numbers[0]}`);

// "today, 14:10" or "24 Dec, 14:10"
export const dated = t => `${new Date(t).toDateString() === new Date().toDateString() ? "today" : day(t)}, ${clock(t)}`;

// Visitors see at once which things belong to them. For an admin this would stand everywhere.
export const yours = thing => session.role === "visitor" && !thing.locked && badge("info", "yours");

// The top of both pages: maybe a way back, the title, one line below it, and buttons at the right.
export const titled = (title, below, { back, controls = [] } = {}) => h("div", { class: "top" },
  h("div", { class: "title" }, back && h("p", { class: "fine" }, h("a", { href: back[0] }, back[1])), h("h1", {}, title), h("p", { class: "soft" }, below)), controls);

// ---------- the result of a comparison ----------

// verdict.luck: how often would two EQUALLY good versions show such a difference by pure luck? See luck() in tomato/evals.py.
// We call somebody the winner if that happens in fewer than 5 of 100 comparisons.
export const isClear = verdict => verdict !== null && verdict.luck < 0.05;

export function shareOf(scores) {
  const answered = scores.reduce((n, s) => n + s.answered, 0), passed = scores.reduce((n, s) => n + s.passed, 0);
  return { answered, passed, share: answered ? passed / answered : null };
}

// For a list: the result as a coloured word, and the numbers behind it.
export function inShort(run) {
  if (run.status === "waiting") return badge("", "waiting to start");
  if (run.status === "running") return h("div", { class: "budget" }, `${run.done} of ${run.total} answers`, meter(run.done / run.total));
  const v = run.verdict, all = shareOf(run.scores);
  if (run.status === "stopped") return badge("", `stopped after ${run.done} of ${run.total}`);
  if (!all.answered) return badge("warn", "no answers", "hand");
  if (!v) return [badge("", "one version"), ` ${percent(all.share)} right`];
  return isClear(v) ? [badge("good", `Version ${v.best} wins`, "check"), ` ${percent(v.best_share)} against ${percent(v.second_share)}`]
    : [badge("", "no clear winner"), ` ${percent(v.best_share)} against ${percent(v.second_share)}`];
}

// ---------- starting one ----------

const ticked = text => text.split(" ").filter(Boolean);

// Opens the form at the side. `name`: the prompt that is chosen at first.
export async function newComparison(name) {
  const [{ prompts }, { datasets }, { models }] = await Promise.all([api("/prompts"), api("/datasets"), api("/models")]);
  // Ticked at first: the newest two versions, and the first model of two different companies.
  const company = m => m.split("/")[0], first = models.filter((m, i) => models.findIndex(x => company(x) === company(m)) === i).slice(0, 2);
  const place = h("div", {});
  const fill = chosen => {
    const p = prompts.find(x => x.name === chosen) || prompts[0];
    const versions = Array.from({ length: p.versions }, (_, i) => String(p.versions - i)); // the newest first
    redraw(place, form("Start the comparison", {
      prompt: ["Prompt", menu("", prompts.map(x => [x.name, x.name]), fill, p.name)],
      dataset: ["Examples", menu("", datasets.map(d => [d.name, `${d.name} (${d.size})`])), "Each one is asked with every version on every model"],
      versions: ["Versions", ticks(versions.map(v => [v, `Version ${v}${Number(v) === p.live_version ? " (live)" : ""}`]), versions.slice(0, 2))],
      models: ["Models", ticks(models.map(m => [m, shortModel(m)]), first)],
    }, async f => {
      const run = await api("/evals", "POST", { prompt: p.name, dataset: f.dataset, versions: ticked(f.versions).map(Number), models: ticked(f.models) });
      location.hash = `comparisons/${run.id}`;
    }));
  };
  fill(name);
  openPanel("New comparison", place);
}

// ---------- copy, and make live ----------

// A copy of one's own, with all versions. In a copy everything may be changed.
export function copyButton(name, look = "go") {
  const complaint = h("span", { class: "error", role: "alert" });
  const copy = async () => {
    const own = `${name.slice(0, 50)}-${Math.random().toString(36).slice(2, 6)}`;
    await api(`/prompts/${name}/copy`, "POST", { name: own });
    location.hash = `prompts/${own}`;
  };
  return h("div", { class: "buttons" }, h("button", { class: look, type: "button", onclick: () => copy().catch(e => { complaint.textContent = e.message; }) }, "Make a copy of this prompt"), complaint);
}

export function liveButton(name, version, done) {
  const live = force => api(`/prompts/${name}/live`, "POST", { version, force }).then(done);
  // 409: this version needs a value that the apps may not send yet. Somebody who knows better can insist.
  const careful = () => live(false).catch(e => {
    if (e.status !== 409) throw e;
    place.replaceChildren(h("p", { class: "error" }, e.message), sureButton("Make it live all the same", "Sure?", () => live(true)));
  });
  const place = h("div", { class: "buttons" }, sureButton(`Make version ${version} live`, "Apps get it at once. Sure?", careful, "go"));
  return place;
}
