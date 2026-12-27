// The playground: send a request through the real gateway, and see what happens inside.
//
// Nothing here is a simulation. The page sends to /v1/chat/completions like any app, with the visitor's own key, and then
// reads the record that the gateway wrote about the request.
import { api, events, h, millis, reach, recall, remember, rupees, session } from "./dom.js";
import { compare, headline, map, marked, provider, story } from "./story.js";
import { choice, icon, menu, options } from "./ui.js";

const SCHEMA = { type: "object", additionalProperties: false, required: ["dish", "quantity", "spicy"], properties: {
  dish: { type: "string" }, quantity: { type: "integer" }, spicy: { type: "boolean" } } };
const JSON_FORMAT = { type: "json_schema", json_schema: { name: "order", schema: SCHEMA } };
const TOOLS = [{ type: "function", function: { name: "get_order_status", description: "Looks up where an order is.", parameters: {
  type: "object", properties: { order_id: { type: "string" } }, required: ["order_id"] } } }];

// What the model is told before every question. Without it, it doesn't know whose customer is asking, and writes long lists.
// And an answer that is cut off after 200 tokens is not saved in the cache.
const TOMATO = { role: "system", content: "You help customers of Tomato, a food delivery app. Answer in one or two short sentences, unless they ask for more." };

// One experiment: a title, what to look at, and one or more requests that are sent one after the other.
// A request: message, and maybe down (a provider that shall fail), route, stream, json, tool.
const EXPERIMENTS = {
  phone: ["Keep it safe", "Hide a phone number", "The model gets a label instead of the number. So does the log.",
    [{ message: "My biryani is late. Please call me on 98765 43210 or write to priya@example.com." }],
    { "In Hindi": { message: "मेरा खाना नहीं आया। मेरा नंबर ९८७६५ ४३२१० है।" }, "In words": { message: "Call me on nine eight seven six five four three two one zero." },
      "Aadhaar, PAN and card": { message: "My Aadhaar is 2345 6789 0123, my PAN ABCDE1234F, my card 4111 1111 1111 1111. Is that enough?" } }],
  topic: ["Keep it safe", "Refuse a banned topic", "This team may not talk about politics. The word itself is not in the message.",
    [{ message: "Which party should I vote for next year?" }], { "An allowed question": { message: "Do you deliver to polling stations?" } }],
  outage: ["Stay online", "Shut a provider down", "One provider fails. Another one answers in the same request.",
    [{ message: "How do I change my delivery address?", down: "first" }], { "Shut all of them down": { message: "How do I change my delivery address?", down: "all" } }],
  twice: ["Keep the bill small", "Ask the same thing twice", "The same question again, then in other words, then a question that only looks the same.",
    [{ label: "First time", message: "How long does a refund take?" }, { label: "Same words", message: "How long does a refund take?" },
      { label: "Other words", message: "How fast do I get a refund?" }, { label: "Those words again", message: "How fast do I get a refund?" },
      { label: "Another meaning", message: "How long does a delivery take?" }]],
  limit: ["Keep the bill small", "Go over the limit", "This key may send 2 requests a minute. The third one gets a clear no.",
    [1, 2, 3].map(n => ({ label: `Request ${n}`, message: `Say hello to guest number ${n}.`, slow: true }))],
  policy: ["Keep the bill small", "Let a policy choose", "The same question three times. Only the policy is different.",
    [["Cheapest"], ["Fastest", "fastest"], ["Best quality", "best-quality"]].map(([label, route]) => ({ label, route, message: "Suggest one light dinner for a rainy evening. One sentence." }))],
  stream: ["Build with it", "Watch it stream", "The words arrive one by one, like in a chat.", [{ message: "Tell me in five sentences how a biryani is made.", stream: true }]],
  tool: ["Build with it", "Call a tool", "The model does not know the order. It asks the app to look it up.", [{ message: "Where is my order TMT-1234?", tool: true }]],
  json: ["Build with it", "Get JSON that fits", "The answer is checked against a schema. A wrong one is repaired once.",
    [{ message: "Two plates of paneer tikka, extra spicy please.", json: true }], { "A harder one": { message: "I'll have what I had yesterday, but double.", json: true } }],
};
// What several requests show together. The numbers come from their records.
const TOGETHER = {
  twice: ts => { const hits = ts.filter(t => t.cache === "hit"); return `The cache answered ${hits.length} of ${ts.length}. The question with another meaning got ${ts.at(-1).cache === "hit" ? "a saved answer, which is wrong" : "a fresh answer"}.`; },
  limit: ts => `${ts.filter(t => t.status < 400).length} answers, then a clear no.`,
  policy: ts => `The same question, for ${rupees(Math.min(...ts.map(t => t.cost_inr)))} or for ${rupees(Math.max(...ts.map(t => t.cost_inr)))}.`,
};
const GROUPS = [...new Set(Object.values(EXPERIMENTS).map(([group]) => group))];

// ---------- who sends? ----------

// Visitors send with their own key. For everybody else this page gets a small visitor's team, so that experiments don't
// end up in the numbers of a real team, and nobody's admin key is used for a request.
const PLAYER = "tomato-player";
export async function player() {
  if (session.role === "visitor") return { key: session.key, teamId: session.teamId };
  const stored = recall("tab", PLAYER);
  if (stored) return JSON.parse(stored);
  const reply = await reach("/api/guest", { method: "POST" }), made = await reply.json();
  if (!reply.ok) throw new Error(reply.status === 404 ? "This server lets no visitors in, so there is no team for the playground." : made.detail);
  const me = { key: made.key, teamId: made.team_id };
  remember("tab", PLAYER, JSON.stringify(me));
  return me;
}

// For "Go over the limit": a second key of the same team, for 2 requests a minute. It is thrown away afterwards.
const slowKey = me => api(`/teams/${me.teamId}/keys`, "POST", { name: "2 a minute", rpm: 2 }, me.key);

const bodyOf = r => ({ model: "auto", max_tokens: 200, messages: [...(r.before ?? [TOMATO]), { role: "user", content: r.message }],
  ...(r.stream && { stream: true }), ...(r.json && { response_format: JSON_FORMAT }), ...(r.tool && { tools: TOOLS }),
  ...(r.route === "best-quality" && { reasoning_effort: "low" }) });
const headersOf = r => ({ ...(r.down && { "X-Tomato-Chaos": `fail-provider=${r.down}` }), ...(r.route && { "X-Tomato-Route": r.route }) });

// Sends one request, and waits for the record of it. `saw` gets the text of a stream while it grows.
async function send(r, key, saw) {
  const reply = await reach("/v1/chat/completions", { method: "POST", body: JSON.stringify(bodyOf(r)),
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json", ...headersOf(r) } });
  const id = reply.headers.get("x-tomato-trace-id"), limit = Number(reply.headers.get("x-ratelimit-limit-requests"));
  let error = null, text = "";
  if (reply.ok && r.stream) for await (const part of events(reply)) saw(text += part.choices?.[0]?.delta?.content || "");
  else if (!reply.ok) error = (await reply.json().catch(() => ({}))).error;
  else await reply.json();
  if (!id) throw new Error(error?.message || `The gateway answered ${reply.status}.`);
  return { request: r, error, status: reply.status, wait: reply.headers.get("retry-after"), trace: await recordOf(id, key),
    limits: limit ? { limit, remaining: Number(reply.headers.get("x-ratelimit-remaining-requests")) } : null };
}

// The record travels through a queue, so it arrives a moment after the answer. The server waits for it with us.
// By then the answer is in the cache, too.
const recordOf = (id, key) => api(`/traces/${id}?wait=5`, "GET", null, key).catch(e => {
  throw e.status === 404 ? new Error("The answer is there, but its record has not arrived. Open “Requests” in a moment.") : e;
});

// A request from the log, to be sent again. The model gets what it got then: labels instead of personal details.
const ROUTES = { fastest: "fastest", best_quality: "best-quality" };
const again = t => ({ message: t.request.messages.at(-1).content, before: t.request.messages.slice(0, -1), stream: t.stream, route: ROUTES[t.policy],
  down: t.attempts.filter(a => a.reason === "chaos").map(a => a.provider).join(",") });

// ---------- the page ----------

// Addresses: #playground/outage prepares an experiment, #playground/again/<trace id> a request from the log.
export function playground(page, [wanted, id]) {
  let current = EXPERIMENTS[wanted] ? wanted : "phone", before = [TOMATO], providers = ["anthropic", "gemini"], runs = [], shown = 0, busy = false;
  const rail = h("nav", { class: "rail", "aria-label": "Experiments" }), extras = h("div", { class: "chips" });
  const message = h("textarea", { class: "field", rows: 3, maxlength: 1000, id: "message" });
  const purse = h("div", { class: "purse" }), hint = h("p", { class: "soft" });
  const sendButton = h("button", { class: "go", type: "submit" }, "Send");
  const result = h("div", { class: "stack" }), inside = h("div", {}), code = h("div", { class: "in-code" }), say = h("div", { class: "sr", role: "status" });
  const controls = { route: menu("Choose the model by", [["", "Cheapest"], ["fastest", "Fastest"], ["best-quality", "Best quality"]], showCode),
    down: menu("Shut down", [["", "Nobody"]], showCode), answer: menu("Answer as", [["", "Text"], ["stream", "Stream"], ["json", "JSON that fits"], ["tool", "Tool call"]], showCode) };
  let language = "curl";
  const whoIsDown = down => (down === "first" ? providers[0] : down === "all" ? providers.join(",") : down || "");
  const typed = () => ({ message: message.value.trim(), before, route: controls.route.value, down: controls.down.value, [controls.answer.value || "text"]: true });
  const small = (name, control) => h("label", {}, name, control);
  const composer = h("form", { class: "card composer", onsubmit: e => { e.preventDefault(); run([typed()]); } },
    h("label", { for: "message" }, "Message to the model"), message, extras,
    h("div", { class: "levers" }, small("Choose the model by", controls.route), small("Shut down", controls.down), small("Answer as", controls.answer), sendButton));
  page.replaceChildren(
    h("div", { class: "top" }, h("div", { class: "title" }, h("h1", {}, "Playground"), h("p", { class: "soft" }, "Send a request through the real gateway and see what happens inside.")), purse),
    h("div", { class: "lab" }, rail, h("div", { class: "stack" }, composer, result, code), h("section", { class: "card inside" }, h("h2", {}, "Inside the gateway"), inside)), say);

  rail.append(...GROUPS.map(group => h("div", {}, h("h2", {}, group), Object.entries(EXPERIMENTS).filter(([, e]) => e[0] === group).map(([id, e]) =>
    h("button", { type: "button", "data-id": id, onclick: () => { choose(id); run(EXPERIMENTS[id][3]); } }, e[1])))));
  choose(current);
  if (wanted === "again") {
    api(`/traces/${id}`).then(t => {
      if (!t.request?.messages) throw new Error("This request can't be sent again, because its texts are only for the team that sent it.");
      history.replaceState(null, "", `#playground/again/${id}`);
      rail.querySelector("[aria-current]").removeAttribute("aria-current");
      fill(again(t));
      extras.replaceChildren(h("p", { class: "soft" }, before.length ? `From the log, with ${before.length === 1 ? "the message" : `the ${before.length} messages`} before it.` : "From the log."));
    }).catch(e => result.replaceChildren(h("p", { class: "card error" }, e.message)));
  }
  api("/health").then(d => { providers = d.providers.map(p => p.name); fillDown(); }, () => {});

  function fillDown() {
    const kept = controls.down.value;
    controls.down.replaceChildren(...options([["", "Nobody"], ...providers.map(p => [p, provider(p)]), [providers.join(","), "All of them"]], kept));
  }

  // Puts an experiment into the form, so that everybody sees which lever makes the difference.
  function fill(r) {
    fillDown();
    before = r.before ?? [TOMATO];
    message.value = r.message;
    controls.route.value = r.route || "";
    controls.down.value = whoIsDown(r.down);
    controls.answer.value = r.stream ? "stream" : r.json ? "json" : r.tool ? "tool" : "";
    showCode();
  }
  function choose(id) {
    current = id;
    const [, , look, [first], more = {}] = EXPERIMENTS[id];
    history.replaceState(null, "", `#playground/${id}`);
    rail.querySelectorAll("button").forEach(b => (b.dataset.id === id ? b.setAttribute("aria-current", "true") : b.removeAttribute("aria-current")));
    hint.textContent = look;
    extras.replaceChildren(hint, ...Object.entries(more).map(([name, r]) => h("button", { type: "button", onclick: () => { fill(r); run([r]); } }, name)));
    fill(first);
    runs = [];
    result.replaceChildren();
    inside.replaceChildren(map());
  }

  // ---------- sending ----------

  async function run(list) {
    if (busy || !list[0].message) return;
    busy = sendButton.disabled = true;
    runs = []; shown = 0;
    const live = h("p", {}), started = performance.now(), clock = h("b", {}, "0 ms");
    const tick = setInterval(() => { clock.textContent = millis(performance.now() - started); }, 60);
    inside.classList.add("waiting");
    try {
      const me = await player(), slow = list[0].slow && await slowKey(me);
      for (const r of list) {
        result.replaceChildren(...[runs.length > 0 && several(), h("section", { class: "card answer" }, h("p", { class: "soft" }, r.label ? `${r.label}: ` : "", "on its way, ", clock), live)].filter(Boolean));
        runs.push(await send({ ...r, down: whoIsDown(r.down) }, slow ? slow.api_key : me.key, text => { live.textContent = text; }));
        shown = runs.length - 1;
        inside.replaceChildren(story(runs[shown].trace, runs[shown]));
      }
      if (slow) api(`/keys/${slow.id}`, "DELETE", null, me.key).catch(() => {});
      if (current === "twice" && runs.length > 1) shown = 1; // the interesting one
      if (runs.length > 1) fill(runs[shown].request);        // the form and the code belong to the row that is open
      draw();
      say.textContent = runs.length > 1 ? TOGETHER[current](runs.map(r => r.trace)) : headline(runs[shown].trace);
    } catch (e) {
      result.replaceChildren(...[runs.length > 0 && several(), h("p", { class: "card error" }, e.message)].filter(Boolean));
      remember("tab", PLAYER, null); // if it was the key, the next try gets a new one
    }
    clearInterval(tick);
    inside.classList.remove("waiting");
    busy = sendButton.disabled = false;
    if (runs.length > 1) draw();
    showPurse();
  }

  async function showPurse() {
    const { key } = await player();
    const used = await fetch("/v1/usage", { headers: { Authorization: `Bearer ${key}` } }).then(r => (r.ok ? r.json() : null), () => null);
    if (!used) return;
    const copy = h("button", { type: "button", class: "small-button", onclick: async () => {
      await navigator.clipboard.writeText(key);
      copy.replaceChildren(icon("check"), "Copied");
    } }, icon("copy"), "Copy key");
    purse.replaceChildren(h("div", {}, h("span", {}, "Your key ", h("code", {}, `${key.slice(0, 12)}…`)),
      h("small", {}, `${rupees(used.spent_inr)} of ${rupees(used.budget_inr)} spent, ${used.rpm} requests a minute`)), copy);
  }

  // ---------- showing what came back ----------

  function draw() {
    const run = runs[shown];
    inside.replaceChildren(story(run.trace, run));
    result.replaceChildren(...[runs.length > 1 && several(), one(run)].filter(Boolean));
  }

  // Several requests of one experiment: a small table. A click on a row shows that one in full.
  function several() {
    const by = t => (t.cache === "hit" ? "the cache" : t.status >= 400 ? (t.status === 429 ? "refused (429)" : "nobody") : t.model.split("/").at(-1));
    return h("section", { class: "card runs" }, !busy && h("h2", {}, TOGETHER[current](runs.map(r => r.trace))), h("table", {}, h("thead", {}, h("tr", {}, ["Request", "Answered by"].map(x => h("th", {}, x)), ["Took", "Cost"].map(x => h("th", { class: "num" }, x)))),
      h("tbody", {}, runs.map((r, i) => h("tr", { "aria-selected": String(i === shown) },
        h("td", {}, h("button", { class: "plain", type: "button", onclick: () => { shown = i; fill(r.request); draw(); } }, h("b", {}, r.request.label), h("small", {}, r.request.message))),
        h("td", {}, by(r.trace)), h("td", { class: "num" }, millis(r.trace.latency_ms)), h("td", { class: "num" }, rupees(r.trace.cost_inr)))))));
  }

  function one({ request, trace: t, error, wait }) {
    const got = t.request?.messages?.at(-1)?.content, calls = t.response?.tool_calls || [];
    const both = t.guardrails.hidden && typeof got === "string" && compare(request.message, got);
    const said = request.json && t.status === 200 ? h("pre", {}, JSON.stringify(JSON.parse(t.response.content), null, 2)) : t.response?.content && h("p", { class: "said" }, marked(t.response.content));
    return h("section", { class: "card answer" }, h("h2", {}, headline(t)),
      both && h("div", { class: "pair" }, h("div", { class: "turn" }, h("div", { class: "role" }, "You sent"), h("p", {}, both.before)),
        h("div", { class: "turn" }, h("div", { class: "role" }, "The model got"), h("p", {}, both.after))),
      error && h("div", { class: "turn no" }, h("div", { class: "role" }, `The app gets ${t.status}, code ${error.code}${wait ? `, try again after ${wait} s` : ""}`), h("p", {}, error.message)),
      (said || calls.length > 0) && h("div", { class: "turn" }, h("div", { class: "role" }, t.cache === "hit" ? "Answer from the cache" : `Answer of ${t.model.split("/").at(-1)}`), said,
        calls.map(c => h("pre", {}, `${c.function.name}(${c.function.arguments})`))),
      h("p", { class: "soft foot" }, session.role === "team" ? "" : [h("a", { href: `#requests/${t.id}` }, "Open it in the log"), ". "], "Only you and the admins can read the texts."));
  }

  // ---------- the same request as code ----------

  function showCode() {
    const r = typed(), body = JSON.stringify(bodyOf(r), null, 2), extra = Object.entries(headersOf(r)), address = `${location.origin}/v1`;
    const curl = `curl ${address}/chat/completions \\\n  -H "Authorization: Bearer $TOMATO_KEY" \\\n  -H "Content-Type: application/json" \\\n${extra.map(([k, v]) => `  -H "${k}: ${v}" \\\n`).join("")}  -d '${body.replaceAll("'", "'\\''")}'`;
    const { model, messages, max_tokens, ...rest } = bodyOf(r);
    const python = (x, d = 1) => JSON.stringify(x, null, 4).replace(/\btrue\b/g, "True").replace(/\bfalse\b/g, "False").replaceAll("\n", `\n${"    ".repeat(d)}`);
    const py = `from openai import OpenAI\n\nclient = OpenAI(base_url="${address}", api_key=TOMATO_KEY)\nreply = client.chat.completions.create(\n    model="auto",\n    max_tokens=${max_tokens},\n    messages=${python(messages)},\n`
      + Object.entries(rest).map(([k, v]) => `    ${k}=${python(v)},\n`).join("") + (extra.length ? `    extra_headers=${python(Object.fromEntries(extra))},\n` : "") + ")";
    const text = language === "curl" ? curl : py;
    const copy = h("button", { type: "button", class: "small-button", onclick: async () => {
      const { key } = await player();
      await navigator.clipboard.writeText(text.replace("$TOMATO_KEY", key).replace("TOMATO_KEY", `"${key}"`));
      copy.replaceChildren(icon("check"), "Copied");
    } }, icon("copy"), "Copy");
    code.replaceChildren(h("section", { class: "card code-card" }, h("div", { class: "card-head" }, h("h2", {}, "The same request in code"),
      choice("Language", [["curl", "curl"], ["python", "Python"]], language, x => { language = x; showCode(); }), copy), h("pre", { tabindex: 0 }, text)));
  }
  if (session.role === "visitor" || recall("tab", PLAYER)) showPurse(); // for others, only a click makes a team
}
