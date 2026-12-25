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
    else if (name === "style") Object.assign(el.style, value);
    else el.setAttribute(name, value === true ? "" : value);
  }
  el.append(...children.flat(Infinity).filter(child => child !== null && child !== undefined && child !== false));
  return el;
}

// ---------- talking to our API ----------

// The key lives in sessionStorage: it survives a reload, and is gone when the tab is closed.
const STORED_AS = "tomato-access-key";
export const session = {
  role: null, // "admin", "visitor", "viewer" or "team" (see tomato/control/access.py)
  get mayEdit() {
    return this.role === "admin" || this.role === "visitor";
  },
  get key() {
    return sessionStorage.getItem(STORED_AS);
  },
  set key(value) {
    if (value) sessionStorage.setItem(STORED_AS, value);
    else sessionStorage.removeItem(STORED_AS);
  },
};

export async function api(path, method = "GET", body) {
  const headers = { Authorization: `Bearer ${session.key}` };
  if (body) headers["Content-Type"] = "application/json";
  const reply = await fetch(`/api/admin${path}`, { method, headers, body: body && JSON.stringify(body) });
  const data = await reply.json().catch(() => ({}));
  if (reply.ok) return data;
  if (reply.status === 401) {
    session.key = null; // the key stopped working: back to the login
    location.reload();
  }
  // FastAPI sends one sentence, or a list that says which field is wrong and why.
  const why = Array.isArray(data.detail)
    ? data.detail.map(d => `${d.loc?.at(-1)}: ${d.msg}`).join("; ")
    : data.detail;
  throw Object.assign(new Error(why || `The server answered ${reply.status}.`), { status: reply.status });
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
