// The frame around the pages: signing in, the menu, and which page to show.
import { agent } from "./agent.js";
import { hideTip } from "./charts.js";
import { h, session } from "./dom.js";
import { evals } from "./evals.js";
import { overview } from "./overview.js";
import { prompts } from "./prompts.js";
import { requests } from "./requests.js";
import { teams } from "./teams.js";
import { closePanel, field, input } from "./ui.js";

// The part after # in the address -> its title and the function that fills the page.
// Such a function returns another one, which cleans up when the visitor leaves the page.
const PAGES = {
  overview: ["Overview", overview],
  requests: ["Requests", requests],
  prompts: ["Prompts", prompts],
  teams: ["Teams", teams],
  agent: ["Refund agent", agent],
  evals: [null, evals], // no title: reached from a prompt, not from the menu
};
const app = document.getElementById("app");
let leave = () => {};

function show() {
  let [name, ...rest] = location.hash.slice(1).split("/");
  if (!PAGES[name]) name = "overview";
  leave();
  closePanel();
  hideTip();
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === `#${name === "evals" ? "prompts" : name}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  leave = PAGES[name][1](document.querySelector("main"), rest);
}

// Asks the server who this key belongs to: "admin", "tester", "viewer", or null if it doesn't know the key.
async function roleOf(key) {
  const reply = await fetch("/api/admin/me", { headers: { Authorization: `Bearer ${key}` } });
  if (reply.status === 401) return null;
  if (!reply.ok) throw new Error((await reply.json()).detail);
  return (await reply.json()).role;
}

async function enter(key) {
  session.role = await roleOf(key);
  if (!session.role) throw new Error("This key is not known.");
  session.key = key;
  const links = Object.entries(PAGES).filter(([, [title]]) => title).map(([id, [title]]) => h("a", { href: `#${id}` }, title));
  const signOut = () => { session.key = null; location.reload(); };
  app.replaceChildren(
    h("header", {},
      h("div", { class: "brand" }, h("img", { src: "icon.svg", alt: "" }), "Tomato AI Platform"),
      h("nav", {}, links),
      session.role !== "admin" && h("span", { class: "tag" }, session.role === "viewer" ? "read-only" : "test login"),
      h("button", { type: "button", onclick: signOut }, "Sign out")),
    h("main", {}));
  show();
}

async function login(message = "") {
  const key = input("key", "", { type: "password", autocomplete: "current-password", required: true });
  const complaint = h("p", { class: "error", role: "alert" }, message);
  const tryKey = value => enter(value).catch(error => { complaint.textContent = error.message; });
  const guest = h("button", { type: "button", hidden: true }, "Try it without a key");
  app.replaceChildren(h("form", { class: "card login", onsubmit: e => { e.preventDefault(); tryKey(key.value.trim()); } },
    h("h1", {}, "Tomato AI Platform"),
    h("p", { class: "soft" }, "The control room for every AI request that goes through the gateway."),
    field("Access key", key), complaint, h("button", { class: "go" }, "Sign in"), guest));
  key.focus();

  // The server only answers this if guests are welcome (GUEST_LOGIN). They get the test key.
  const reply = await fetch("/api/guest").catch(() => null);
  if (reply?.ok) {
    const { key: testKey } = await reply.json();
    guest.onclick = () => tryKey(testKey);
    guest.hidden = false;
  }
}

addEventListener("hashchange", () => session.role && show());
if (session.key) enter(session.key).catch(error => { session.key = null; login(error.message); });
else login();
