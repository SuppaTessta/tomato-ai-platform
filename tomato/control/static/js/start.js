// The public start page. Its text is plain HTML in index.html, so it is there at once, also for search engines and for
// people without JavaScript. This file only adds what must be alive: the numbers, the example and the buttons.
import { count, day, h, millis, rupees } from "./dom.js";
import { player } from "./playground.js";
import { compare, story } from "./story.js";
import { icon } from "./ui.js";

// A real request, recorded once (see the date on the page). To replace it: copy a new record from the log.
const SENT = "My biryani is late. Please call me on 98765 43210 or write to priya@example.com.";
const GOT = "My biryani is late. Please call me on [PHONE_1] or write to [EMAIL_1].";
const EXAMPLE = {"status": 200, "error_code": null, "team_name": "guest-6ca30b", "policy": "cheapest", "requested_model": "auto", "provider": "anthropic", "model": "claude-haiku-5-5", "stream": false, "prompt_tokens": 35, "completion_tokens": 22, "cost_inr": 0.00134, "latency_ms": 523.2999877929688, "overhead_ms": 4.71999979019165, "cache": "off", "cache_info": {"skipped": "personal details"}, "fallback": false, "attempts": [{"ok": true, "model": "claude-haiku-5-5", "provider": "anthropic", "latency_ms": 518}], "guardrails": {"topic": {"blocked": null, "checked_by": "remembered"}, "hidden": {"EMAIL": 1, "PHONE": 1}}};

// `letIn` makes a visitor of somebody who has no key yet (main.js).
export function start(letIn) {
  const at = id => document.getElementById(id);
  const both = compare(SENT, GOT), turn = (who, text) => h("div", { class: "turn" }, h("div", { class: "role" }, who), h("p", {}, text));
  at("example").replaceChildren(turn("The customer wrote", both.before), turn("The model got", both.after), story(EXAMPLE, { compact: true }));

  // We take hold of the elements now: when the numbers arrive, the visitor may already be on another page.
  const now = at("now"), places = document.querySelectorAll("[data-live]");
  // Every element with data-live gets its text from the answer of /api/live. Without an answer the page shows no numbers.
  fetch("/api/live").then(r => (r.ok ? r.json() : null), () => null).then(d => {
    if (!d) return;
    const up = d.providers.filter(p => p.circuit !== "open").length, saved = d.last_30_days;
    const words = {
      providers: `${up} of ${d.providers.length}`, requests: count(d.day.requests), rescued: count(saved.rescued), hidden: count(saved.hidden),
      overhead: d.day.overhead_p95_ms === null ? "–" : millis(d.day.overhead_p95_ms),
      bill: `This month: ${rupees(d.month.spent_inr)}${d.month.budget_inr ? ` of ${rupees(d.month.budget_inr)}` : ""}.`,
      outage: `In the last 30 days, ${count(saved.rescued)} answers came from the second choice.`,
      prompt: d.prompt ? `Live now: ${d.prompt.name}, version ${d.prompt.live_version}, since ${day(d.prompt.live_since)}.` : "",
      details: `In the last 30 days, ${count(saved.hidden)} details were hidden.`,
      at: `Measured on this server at ${new Date(d.at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Kolkata" })} Indian time.`,
    };
    for (const el of places) el.textContent = words[el.dataset.live];
    now.hidden = false;
  });

  // The code: with a real key inside, if the visitor wants one.
  const code = at("code"), plain = code.textContent.replaceAll("https://<this address>", location.origin), getKey = at("get-key"), copy = at("copy");
  code.textContent = plain;
  getKey.onclick = async () => {
    getKey.disabled = true;
    const key = await letIn().then(player).then(p => p.key, () => null); // never the key of an admin
    code.textContent = key ? plain.replace("your key", key) : plain;
    getKey.textContent = key ? "This key works now" : "No key at the moment";
  };
  copy.onclick = async () => { await navigator.clipboard.writeText(code.textContent); copy.replaceChildren(icon("check"), "Copied"); };
}
