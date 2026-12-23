// Teams: their budgets, their rules, and their keys. Admins can change things, viewers can only look.
import { api, count, h, percent, repeat, rupees, session } from "./dom.js";
import { card, closePanel, field, input, menu, note, openPanel, problem, table, tag, topBar } from "./ui.js";

const POLICIES = [["cheapest", "Cheapest"], ["fastest", "Fastest"], ["best_quality", "Best quality"]];
const policyName = id => POLICIES.find(([key]) => key === id)?.[1] ?? id;
const COLUMNS = { words: ["Team", "Models are chosen by", "Banned topics", "This month"], numbers: ["Requests", "Keys"] };

// An empty field means "no limit", which the API calls null.
const numberOrNull = text => (text.trim() === "" ? null : Number(text));
const list = text => text.split(",").map(word => word.trim()).filter(Boolean);

export function teams(page) {
  const admin = session.role === "admin";
  const body = h("div", {}, h("p", { class: "loading" }, "Loading…"));
  page.replaceChildren(
    topBar("Teams", admin && h("button", { class: "go", type: "button", onclick: () => openPanel("New team", newTeam()) }, "New team")),
    body);

  const data = repeat(15, async stillWanted => {
    const answer = await api("/teams").then(d => (d.teams.length ? overviewOf(d.teams) : note("No teams yet.")), problem);
    if (stillWanted()) body.replaceChildren(answer);
  });

  function overviewOf(all) {
    const rows = all.map(t => Object.assign([
      h("b", {}, t.name), policyName(t.routing_policy),
      t.blocked_topics.length ? t.blocked_topics.map(tag) : h("span", { class: "soft" }, "none"),
      spent(t), t.usage ? count(t.usage.requests) : "–", t.keys.filter(k => !k.revoked).length,
    ], { id: t.id, team: t }));
    return h("div", { class: "card" }, table(COLUMNS, rows, row => show(row.team)));
  }
  const show = team => openPanel(team.name, details(team));
  // After every change: refresh the list, and show the panel again with what the server has now.
  const changed = async id => { data.now(); show(await api(`/teams/${id}`)); };

  // ---------- one team ----------

  function details(t) {
    const settings = form(admin && "Save", {
      routing_policy: ["Models are chosen by", policyMenu(t.routing_policy)],
      budget_inr: ["Budget per month, in ₹", money(t.budget_inr), "Empty means no limit"],
      token_budget: ["Tokens per month", whole(t.token_budget), "Empty means no limit"],
      blocked_topics: ["Banned topics", input("", t.blocked_topics.join(", ")), "Separated by commas, e.g. politics, medical advice"],
    }, async f => {
      await api(`/teams/${t.id}`, "PATCH", settingsFrom(f));
      await changed(t.id);
    });
    return [settings, cache(t), keys(t), routes(t)];
  }

  function newTeam() {
    return form("Create team", {
      name: ["Name", input("", "", { required: true, maxlength: 80 })],
      routing_policy: ["Models are chosen by", policyMenu("cheapest")],
      budget_inr: ["Budget per month, in ₹", money(), "Empty means no limit"],
      token_budget: ["Tokens per month", whole(), "Empty means no limit"],
      rpm: ["Requests per minute with its first key", whole(), "Empty means no limit"],
      blocked_topics: ["Banned topics", input(""), "Separated by commas, e.g. politics, medical advice"],
    }, async f => {
      const made = await api("/teams", "POST", { name: f.name.trim(), rpm: numberOrNull(f.rpm), ...settingsFrom(f) });
      await changed(made.team.id);
      showKey(made.api_key);
    });
  }

  const settingsFrom = f => ({
    routing_policy: f.routing_policy,
    budget_inr: numberOrNull(f.budget_inr),
    token_budget: numberOrNull(f.token_budget),
    blocked_topics: list(f.blocked_topics),
  });

  // ---------- its cache ----------

  function cache(t) {
    const used = t.usage?.cache_lookups
      ? `${count(t.usage.cache_hits)} of ${count(t.usage.cache_lookups)} questions this month were answered from the cache (${percent(t.usage.cache_hits / t.usage.cache_lookups)}).`
      : "No question was looked up this month.";
    const settings = form(admin && "Save cache settings", {
      cache_enabled: ["Use saved answers", menu("", [["on", "Yes"], ["off", "No"]], null, t.cache_enabled ? "on" : "off")],
      cache_threshold: ["Similarity needed", input("", t.cache_threshold, { type: "number", min: 0.5, max: 1, step: 0.01, required: true }), "0.5 to 1. Higher is stricter"],
      cache_ttl_s: ["Keep answers for, in minutes", input("", t.cache_ttl_s / 60, { type: "number", min: 1, max: 10080, step: "any", required: true })],
    }, async f => {
      await api(`/teams/${t.id}`, "PATCH", {
        cache_enabled: f.cache_enabled === "on",
        cache_threshold: Number(f.cache_threshold),
        cache_ttl_s: Math.round(Number(f.cache_ttl_s) * 60),
      });
      await changed(t.id);
    });
    const clear = admin && sureButton("Forget all saved answers", "Sure?", () => api(`/teams/${t.id}/cache`, "DELETE").then(() => changed(t.id)));
    return card("Cache", h("p", { class: "soft" }, used), settings, clear && h("div", { class: "after" }, clear));
  }

  // ---------- its keys ----------

  function keys(t) {
    const rows = t.keys.map(k => [
      h("span", {}, h("code", {}, `${k.prefix}…`), " ", k.name),
      k.revoked ? h("span", { class: "chip bad" }, "revoked") : k.rpm === null ? "no speed limit" : `${k.rpm} requests per minute`,
      admin && !k.revoked && sureButton("Revoke", "Apps with this key stop. Sure?", () => api(`/keys/${k.id}`, "DELETE").then(() => changed(t.id))),
    ]);
    const add = admin && form("Add a key", {
      name: ["Name", input("", "", { placeholder: "website", maxlength: 80 })],
      rpm: ["Requests per minute", whole(), "Empty means no limit"],
    }, async f => {
      const made = await api(`/teams/${t.id}/keys`, "POST", { name: f.name.trim() || "default", rpm: numberOrNull(f.rpm) });
      await changed(t.id);
      showKey(made.api_key);
    });
    return card("API keys", table({ words: ["Key", "Speed limit"], numbers: [""] }, rows), add);
  }

  // We only store a fingerprint of a key, so this is the one moment when it can be copied.
  function showKey(key) {
    const copy = h("button", { type: "button", onclick: async () => {
      await navigator.clipboard.writeText(key);
      copy.textContent = "Copied";
    } }, "Copy");
    document.querySelector("aside .top").after(h("div", { class: "secret" },
      h("b", {}, "The new API key. Copy it now, it is never shown again."), h("code", {}, key), h("div", {}, copy)));
  }

  // ---------- its own model names ----------

  function routes(t) {
    const rows = t.routes.map(r => [
      h("code", {}, r.name), policyName(r.policy), r.providers?.join(", ") || "all providers",
      admin && sureButton("Delete", "Sure?", () => api(`/teams/${t.id}/routes/${encodeURIComponent(r.name)}`, "DELETE").then(() => changed(t.id))),
    ]);
    const add = admin && form("Save route", {
      name: ["Model name the team uses", input("", "", { required: true, placeholder: "support-chat", pattern: "[A-Za-z0-9._\\-]+" })],
      policy: ["Models are chosen by", policyMenu("cheapest")],
      providers: ["Only these providers", input("", "", { placeholder: "anthropic, gemini" }), "Empty means all"],
    }, async f => {
      const providers = list(f.providers);
      await api(`/teams/${t.id}/routes/${encodeURIComponent(f.name)}`, "PUT", { policy: f.policy, providers: providers.length ? providers : null });
      await changed(t.id);
    });
    return card("Routes", h("p", { class: "soft" }, "A route is a model name of the team's own, with its own rule. Any other unknown name follows the team's setting above."),
      rows.length > 0 && table({ words: ["Name", "Models are chosen by", "Providers"], numbers: [""] }, rows), add);
  }

  return () => { data.stop(); closePanel(); };
}

// ---------- small parts ----------

const policyMenu = chosen => menu("", POLICIES, null, chosen);
const money = value => input("", value, { type: "number", min: 0, step: "any" });
const whole = value => input("", value, { type: "number", min: 0, step: 1 });

function spent(t) {
  if (!t.usage) return "unknown";
  if (t.budget_inr === null) return `${rupees(t.usage.spent_inr)}, no limit`;
  const share = t.budget_inr ? Math.min(1, t.usage.spent_inr / t.budget_inr) : 1;
  const bar = h("i", { class: share >= 0.9 ? "high" : "", style: { width: share * 100 + "%" } });
  return h("div", { class: "budget" }, `${rupees(t.usage.spent_inr)} of ${rupees(t.budget_inr)}`, h("div", { class: "meter" }, bar));
}

// form("Save", { name: ["Label", <input>, "hint"], ... }, async values => ...)
// Without a button text the form is only for reading.
function form(button, fields, send) {
  const complaint = h("p", { class: "error", role: "alert" });
  const parts = Object.entries(fields).map(([name, [label, control, hint]]) => {
    control.name = name;
    control.disabled = !button;
    return field(label, control, hint);
  });
  const submit = button && h("button", { class: "go" }, button);
  return h("form", { onsubmit: async e => {
    e.preventDefault();
    const values = Object.fromEntries(new FormData(e.target));
    submit.disabled = true;
    complaint.textContent = "";
    await send(values).catch(error => { complaint.textContent = error.message; });
    submit.disabled = false;
  } }, h("div", { class: "pair" }, parts), complaint, submit && h("div", {}, submit));
}

// For things that can't be undone: the first click only asks.
function sureButton(text, question, act) {
  const button = h("button", { class: "danger", type: "button", onclick: () => {
    if (button.textContent !== question) {
      button.textContent = question;
      return;
    }
    act().catch(error => { button.textContent = error.message; });
  }, onblur: () => { button.textContent = text; } }, text);
  return button;
}
