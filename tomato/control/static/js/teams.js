// Teams: how much of their budget is used, where the month will end, their rules, and their keys.
import { api, compact, count, day, h, percent, repeat, rupees, session } from "./dom.js";
import { badge, card, closePanel, form, input, menu, meter, note, openPanel, problem, redraw, strip, sureButton, table, tag } from "./ui.js";
import { titled, yours } from "./versions.js";

const POLICIES = [["cheapest", "Cheapest"], ["fastest", "Fastest"], ["best_quality", "Best quality"]];
const policyName = id => POLICIES.find(([key]) => key === id)?.[1] ?? id;

// An empty field means "no limit", which the API calls null.
const numberOrNull = text => (text.trim() === "" ? null : Number(text));
const list = text => text.split(",").map(word => word.trim()).filter(Boolean);

// Addresses: #teams, and #teams/<id> with one team open at the side.
export function teams(page, [wanted]) {
  let strangers = false, month = { teams: [] }, shown = false;
  const body = h("div", { class: "stack" }, h("p", { class: "loading" }, "Loading…")), trouble = h("div", { class: "stack" });
  const more = h("button", { type: "button", hidden: session.role === "team", onclick: () => { strangers = !strangers; data.now(); } });
  page.replaceChildren(titled("Teams", "Who may spend how much, by which rules, and with which keys.",
    { controls: [session.mayEdit && h("button", { class: "go", type: "button", onclick: () => openPanel("New team", newTeam()) }, "New team")] }), trouble, body, h("div", {}, more));

  // Without the counters of this month (Redis is away) there is no forecast, but the rest of the page still works.
  const outlook = () => api("/month").catch(() => ({ teams: [] }));
  const data = repeat(15, async stillWanted => {
    try {
      const [answer, ahead] = await Promise.all([api(`/teams${strangers ? "?strangers=true" : ""}`), outlook()]);
      if (!stillWanted()) return;
      month = ahead;
      redraw(body, tables(answer.teams.map(t => withForecast(t, month))));
      redraw(trouble);
      more.textContent = strangers ? "Hide the teams of visitors and tests" : "Show the teams of visitors and tests, too";
      shown = true;
    } catch (e) {
      if (stillWanted()) shown ? redraw(trouble, strip(`${e.message} This list is as it was before.`)) : redraw(body, problem(e));
    }
  });

  function tables(all) {
    if (!all.length) return note("No teams yet.");
    const mine = all.filter(yours), others = all.filter(t => !yours(t));
    const [real, programs, foreign] = [others.filter(t => t.owner === "admin"), others.filter(t => t.owner === "platform"), others.filter(t => !["admin", "platform"].includes(t.owner))];
    const fullest = (a, b) => (b.share ?? -1) - (a.share ?? -1);
    const part = (title, some) => some.length > 0 && card(title, h("div", { class: "blocks" }, teamTable(some)));
    return [part("Product teams", [...mine.sort(fullest), ...real.sort(fullest)]), part("Our own programs, and the example teams", programs.sort(fullest)), part("Visitors and tests", foreign.sort(fullest))];
  }
  const teamTable = some => table({ words: ["Team", "This month", "Expected at the end", "Models are chosen by", "Banned topics"], numbers: ["Requests"] }, some.map(t => Object.assign([
    h("span", { class: "state" }, h("b", {}, t.name), yours(t)), used(t), expected(t), policyName(t.routing_policy),
    t.blocked_topics.length ? h("span", {}, t.blocked_topics.map(tag)) : h("span", { class: "soft" }, "none"), t.usage ? count(t.usage.requests) : "–",
  ], { id: t.id, team: t })), row => show(row.team));

  function show(t) {
    openPanel(t.name, details(withForecast(t, month)), () => { if (location.hash === `#teams/${t.id}`) history.replaceState(null, "", "#teams"); });
    history.replaceState(null, "", `#teams/${t.id}`); // so the address can be sent to a colleague
  }
  const open = async id => { const [t, ahead] = await Promise.all([api(`/teams/${id}`), outlook()]); month = ahead; show(t); };
  // After every change: refresh the list, and show the panel again with what the server has now.
  const changed = async id => { data.now(); await open(id); };
  if (wanted) open(wanted).catch(e => openPanel("Team", problem(e)));

  // ---------- one team ----------

  function details(t) {
    const editable = session.mayEdit && !t.locked;
    const settings = form(editable && "Save", {
      budget_inr: ["Budget per month, in ₹", money(t.budget_inr), budgetHint()],
      token_budget: ["Tokens per month", whole(t.token_budget), "Empty means no limit"],
      routing_policy: ["Models are chosen by", menu("", POLICIES, null, t.routing_policy)],
      blocked_topics: ["Banned topics", input("", t.blocked_topics.join(", ")), "Separated by commas, e.g. politics, medical advice"],
      cache_enabled: ["Use saved answers", menu("", [["on", "Yes"], ["off", "No"]], null, t.cache_enabled ? "on" : "off")],
      cache_threshold: ["Similarity needed for a saved answer", input("", t.cache_threshold, { type: "number", min: 0.5, max: 1, step: 0.01, required: true }), "0.5 to 1. Higher is stricter"],
      cache_ttl_s: ["Keep answers for, in minutes", input("", t.cache_ttl_s / 60, { type: "number", min: 1, max: 10080, step: "any", required: true })],
    }, async f => {
      await api(`/teams/${t.id}`, "PATCH", { ...settingsFrom(f), cache_enabled: f.cache_enabled === "on", cache_threshold: Number(f.cache_threshold), cache_ttl_s: Math.round(Number(f.cache_ttl_s) * 60) });
      await changed(t.id);
    });
    // Whoever deletes the team of the key they came in with would lock themselves out.
    const remove = editable && t.id !== session.teamId && h("div", {}, sureButton("Delete this team", "Its apps stop working at once. Sure?",
      () => api(`/teams/${t.id}`, "DELETE").then(() => { closePanel(); data.now(); })));
    return [t.locked && session.mayEdit && h("p", { class: "soft" }, "This team is not yours, so you can't change it. Create a team of your own to try things."),
      h("div", {}, used(t), h("p", { class: "fine" }, expected(t), " expected at the end of the month")), settings, keys(t, editable), routes(t, editable), cache(t, editable), remove];
  }

  const settingsFrom = f => ({ routing_policy: f.routing_policy, budget_inr: numberOrNull(f.budget_inr), token_budget: numberOrNull(f.token_budget), blocked_topics: list(f.blocked_topics) });

  const newTeam = () => form("Create team", {
    name: ["Name", input("", "", { required: true, maxlength: 80 })],
    routing_policy: ["Models are chosen by", menu("", POLICIES, null, "cheapest")],
    budget_inr: ["Budget per month, in ₹", money(session.role === "visitor" ? 5 : ""), budgetHint()],
    token_budget: ["Tokens per month", whole(), "Empty means no limit"],
    rpm: ["Requests per minute with its first key", whole(), "Empty means no limit"],
    blocked_topics: ["Banned topics", input(""), "Separated by commas, e.g. politics, medical advice"],
  }, async f => {
    const made = await api("/teams", "POST", { name: f.name.trim(), rpm: numberOrNull(f.rpm), ...settingsFrom(f) });
    await changed(made.team.id);
    showKey(made.api_key);
  });

  // ---------- its keys ----------

  function keys(t, editable) {
    const rows = t.keys.map(k => [
      h("span", {}, h("code", {}, `${k.prefix}…`), " ", k.name),
      k.revoked ? badge("bad", "revoked", "cross") : k.rpm === null ? "no speed limit" : `${k.rpm} requests per minute`,
      session.key.startsWith(k.prefix) ? h("span", { class: "soft" }, "you use this one")
        : editable && !k.revoked && sureButton("Revoke", "Apps with this key stop. Sure?", () => api(`/keys/${k.id}`, "DELETE").then(() => changed(t.id)))]);
    const add = editable && form("Add a key", {
      name: ["Name", input("", "", { placeholder: "website", maxlength: 80 })], rpm: ["Requests per minute", whole(), "Empty means no limit"],
    }, async f => {
      const made = await api(`/teams/${t.id}/keys`, "POST", { name: f.name.trim() || "default", rpm: numberOrNull(f.rpm) });
      await changed(t.id);
      showKey(made.api_key);
    });
    return card("API keys", h("div", { class: "blocks" }, table({ words: ["Key", "Speed limit"], numbers: ["Change"] }, rows)), add);
  }

  // We only store a fingerprint of a key, so this is the one moment when it can be copied.
  function showKey(key) {
    const copy = h("button", { type: "button", onclick: async () => {
      await navigator.clipboard.writeText(key);
      copy.textContent = "Copied";
    } }, "Copy");
    document.querySelector(".panel .top").after(h("div", { class: "secret" }, h("b", {}, "The new API key. Copy it now, it is never shown again."), h("code", {}, key), h("div", {}, copy)));
  }

  // ---------- its routes, and its cache ----------

  function routes(t, editable) {
    const rows = t.routes.map(r => [h("code", {}, r.name), policyName(r.policy), r.providers?.join(", ") || "all providers",
      editable && sureButton("Delete", "Sure?", () => api(`/teams/${t.id}/routes/${encodeURIComponent(r.name)}`, "DELETE").then(() => changed(t.id)))]);
    const add = editable && form("Save route", {
      name: ["Name of the route", input("", "", { required: true, placeholder: "support-chat", pattern: "[A-Za-z0-9._\\-]+" })],
      policy: ["Models are chosen by", menu("", POLICIES, null, "cheapest")],
      providers: ["Only these providers", input("", "", { placeholder: "anthropic, gemini" }), "Empty means all"],
    }, async f => {
      const providers = list(f.providers);
      await api(`/teams/${t.id}/routes/${encodeURIComponent(f.name)}`, "PUT", { policy: f.policy, providers: providers.length ? providers : null });
      await changed(t.id);
    });
    return card("Routes", h("p", { class: "soft" }, "A route is a rule of its own for one part of an app. The app picks it with the header X-Tomato-Route. Without the header, the setting above counts."),
      rows.length > 0 && h("div", { class: "blocks" }, table({ words: ["Name", "Models are chosen by", "Providers"], numbers: ["Change"] }, rows)), add);
  }

  function cache(t, editable) {
    const { cache_hits: hits, cache_lookups: lookups } = t.usage || {};
    return card("Saved answers", h("p", { class: "soft" }, lookups ? `${count(hits)} of ${count(lookups)} questions this month were answered from the cache (${percent(hits / lookups)}).` : "No question was looked up this month."),
      editable && h("div", { class: "after" }, sureButton("Forget all saved answers", "Sure?", () => api(`/teams/${t.id}/cache`, "DELETE").then(() => changed(t.id)))));
  }

  return () => { data.stop(); closePanel(); };
}

// ---------- small parts ----------

const money = value => input("", value, { type: "number", min: 0, step: "any" });
const whole = value => input("", value, { type: "number", min: 0, step: 1 });
const budgetHint = () => (session.role === "visitor" ? "Visitors spend real money, so this can't be empty" : "Empty means no limit");

// The forecast comes from /month (summary.py). It has none for the teams of other visitors.
const withForecast = (t, month) => ({ ...t, limit: t.budget_inr === null ? null : "money", share: t.usage && t.budget_inr ? t.usage.spent_inr / t.budget_inr : null,
  ...month.teams.find(x => x.id === t.id) });

// What is used of the limit that the team reaches first. No limit at all is worth a sign.
function used(t) {
  if (!t.usage) return "unknown at the moment";
  if (t.limit === null) return h("span", { class: "state" }, rupees(t.usage.spent_inr), badge("warn", "no limit", "hand"));
  const text = t.limit === "tokens" ? `${compact(t.usage.tokens)} of ${compact(t.token_budget)} tokens` : `${rupees(t.usage.spent_inr)} of ${rupees(t.budget_inr)}`;
  return h("div", { class: "budget" }, h("div", { class: "line" }, h("span", {}, text), h("span", { class: "soft" }, percent(t.share))), meter(t.share ?? 0, t.share >= 1));
}
const expected = t => (t.forecast_inr === undefined ? "–" : `${rupees(t.forecast_inr >= 10 ? Math.round(t.forecast_inr) : t.forecast_inr)}${t.share >= 1 ? ", nothing left" : t.runs_out ? `, used up on ${onDay(t.runs_out)}` : ""}`);

// "2026-12-27" -> "27 Dec". Noon, so that it is the same day in every time zone.
export const onDay = date => day(`${date}T12:00`);
// A team can have two limits, for money and for tokens. This is about the one that it reaches first (summary.py).
export function limitInWords(t) {
  const what = `${percent(t.share)} of its ${t.limit}`;
  return t.share >= 1 ? `${what}, nothing left` : t.runs_out ? `${what}, used up on ${onDay(t.runs_out)}` : `${what}, enough for this month`;
}
