// The smallest helpers, used by every page: build elements, call our API, write numbers for people.

const SVG_TAGS = new Set(["svg", "g", "path", "line", "rect", "circle", "text"]);

// h("p", { class: "soft" }, "Hello ", h("b", {}, name)) builds <p class="soft">Hello <b>...</b></p>.
//
// Texts always become TEXT, never HTML. Traces show what strangers typed. If one of them types
// "<script>", the admin must see those eight letters, and the browser must not run anything.
export function h(tag, attributes = {}, ...children) {
  const el = SVG_TAGS.has(tag)
    ? document.createElementNS("http://www.w3.org/2000/svg", tag)
    : document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === undefined || value === null || value === false) continue;
    if (name.startsWith("on")) el.addEventListener(name.slice(2), value);
    else if (name === "style") {
      for (const [key, v] of Object.entries(value)) key.startsWith("--") ? el.style.setProperty(key, v) : (el.style[key] = v);
    }
    else el.setAttribute(name, value === true ? "" : value);
  }
  el.append(...children.flat(Infinity).filter(child => child !== null && child !== undefined && child !== false));
  return el;
}

// ---------- who is there ----------

// Small notes in the browser. "tab": gone when the tab is closed. "browser": still there tomorrow.
// Some private windows forbid this. Then nothing is remembered, and everything else still works.
const places = { tab: () => sessionStorage, browser: () => localStorage };
export function recall(place, name) {
  try { return places[place]().getItem(name); } catch { return null; }
}
export function remember(place, name, value) {
  try { value === null ? places[place]().removeItem(name) : places[place]().setItem(name, value); } catch { /* forbidden */ }
}

// A visitor's key stays in this browser, so that they find their own things again tomorrow. All other keys are gone
// when the tab is closed. An admin who signs out is the visitor again that they were before.
const KEY = "tomato-access-key";
const placeOf = role => (role === "visitor" ? "browser" : "tab");
export const session = {
  key: recall("tab", KEY) || recall("browser", KEY),
  role: null, // "admin", "visitor", "viewer" or "team" (see tomato/control/access.py)
  team: null, // name and id of the team whose key it is; an admin and a viewer have none
  teamId: null,
  get mayEdit() {
    return this.role === "admin" || this.role === "visitor";
  },
  open(key, { role, team, team_id }) {
    Object.assign(this, { key, role, team, teamId: team_id });
    remember(placeOf(role), KEY, key);
  },
  close() {
    remember(recall("tab", KEY) ? "tab" : "browser", KEY, null);
    Object.assign(this, { key: recall("browser", KEY), role: null, team: null, teamId: null });
  },
};

// ---------- talking to our API ----------

// fetch(), with words that people understand if nobody answers.
export const reach = (address, options) => fetch(address, options).catch(() => {
  throw new Error("The server does not answer. Please try again in a moment.");
});

// `key`: whose request is it? Normally that of whoever is signed in.
export async function api(path, method = "GET", body, key = session.key) {
  const headers = { Authorization: `Bearer ${key}` };
  if (body) headers["Content-Type"] = "application/json";
  const reply = await reach(`/api/admin${path}`, { method, headers, body: body && JSON.stringify(body) });
  const data = await reply.json().catch(() => ({}));
  if (reply.ok) return data;
  if (reply.status === 401 && key === session.key) {
    session.close(); // the key stopped working
    location.reload();
  }
  // FastAPI sends one sentence, or a list that says which field is wrong and why.
  const why = Array.isArray(data.detail)
    ? data.detail.map(d => `${d.loc?.at(-1)}: ${d.msg}`).join("; ")
    : data.detail;
  throw Object.assign(new Error(why || `The server answered ${reply.status}.`), { status: reply.status });
}

// An answer that arrives as Server-Sent Events: lines like  data: {...}  with an empty line in between.
export async function* events(reply) {
  const reader = reply.body.pipeThrough(new TextDecoderStream()).getReader();
  let waiting = ""; // a piece may end in the middle of an event
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    const parts = (waiting + value).split("\n\n");
    waiting = parts.pop();
    for (const part of parts) if (part !== "data: [DONE]") yield JSON.parse(part.replace(/^data: /, ""));
  }
}

// Runs load() now and then every few seconds, but rests while the browser tab is hidden.
//
// Two clicks in a row start two loads, and the FIRST answer may arrive LAST. Without care, the
// page would then show the wrong numbers. So each load gets a number, and asks stillWanted()
// before it draws.
export function repeat(seconds, load) {
  let newest = 0;
  let timer = 0;
  const run = async background => {
    clearTimeout(timer);
    const mine = ++newest;
    const stillWanted = () => mine === newest;
    if (!(background && document.hidden)) await load(stillWanted, background);
    if (stillWanted()) timer = setTimeout(run, seconds * 1000, true);
  };
  run(false);
  return {
    now: () => run(false),
    stop: () => { newest++; clearTimeout(timer); },
  };
}

// ---------- writing numbers for people ----------

const digits = (n, most, least = 0) =>
  n.toLocaleString("en-IN", { maximumFractionDigits: most, minimumFractionDigits: least });
const missing = x => x === null || x === undefined;

export const count = n => digits(n ?? 0, 0);
export const compact = n => (n ?? 0).toLocaleString("en", { notation: "compact", maximumFractionDigits: 1 });
export const percent = x => (missing(x) ? "–" : digits(x * 100, x > 0 && x < 0.1 ? 1 : 0) + "%");

// ₹1,250 or ₹3.40 or ₹0.00034, but never a puzzling ₹0.00
export function rupees(x) {
  if (missing(x)) return "–";
  if (x >= 100 || Number.isInteger(x)) return "₹" + digits(x, 0);
  if (x >= 1) return "₹" + digits(x, 2, 2);
  return "₹" + digits(Number(x.toPrecision(2)), 8);
}

export function millis(ms) {
  if (missing(ms)) return "–";
  if (ms < 10) return digits(ms, 1) + " ms";
  if (ms < 1000) return digits(ms, 0) + " ms";
  return digits(ms / 1000, ms < 10_000 ? 2 : 1) + " s";
}

export function clock(t, seconds = false) {
  const parts = { hour: "2-digit", minute: "2-digit", ...(seconds && { second: "2-digit" }) };
  return new Date(t).toLocaleTimeString("en-GB", parts);
}
export const day = t => new Date(t).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
export function when(t) {
  const today = new Date(t).toDateString() === new Date().toDateString();
  return today ? clock(t, true) : `${day(t)}, ${clock(t)}`;
}
