// The frame around the pages: who is there, the menu, and which page to show.
//
// The address decides. "/" is the public start page (its text is in index.html). An address with a page behind the "#"
// needs a key. Whoever has none gets a small team of their own from the server, with a key and a little money.
import { agent } from "./agent.js";
import { hideTip } from "./charts.js";
import { h, reach, session } from "./dom.js";
import { evals } from "./evals.js";
import { overview } from "./overview.js";
import { playground } from "./playground.js";
import { prompts } from "./prompts.js";
import { requests } from "./requests.js";
import { shadows } from "./shadows.js";
import { start } from "./start.js";
import { teams } from "./teams.js";
import { closePanel, field, input, openPanel, problem } from "./ui.js";

// The part after # in the address -> its title and the function that fills the page.
// Such a function returns another one, which cleans up when the visitor leaves the page.
const PAGES = {
  playground: ["Playground", playground],
  overview: ["Overview", overview],
  requests: ["Requests", requests],
  prompts: ["Prompts", prompts],
  comparisons: ["Comparisons", evals],
  shadows: ["Shadow tests", shadows],
  teams: ["Teams", teams],
  agent: ["Refund agent", agent],
};
const NOT_FOR_TEAMS = ["agent"]; // people of a team see their own numbers, not our demo
const app = document.getElementById("app");
const startPage = [...app.childNodes];
let leave = () => {};
let framed = null; // for which key the menu was drawn

// ---------- who is there? ----------

async function ask(path, options) {
  const reply = await reach(path, options);
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw Object.assign(new Error(data.detail || `The server answered ${reply.status}.`), { status: reply.status });
  return data;
}

// Asks the server who this key belongs to, and signs in with it. An unknown key is an error with the status 401.
async function signIn(key) {
  session.open(key, await ask("/api/admin/me", { headers: { Authorization: `Bearer ${key}` } }));
}

let comingIn = null; // two clicks at once must not make two visitors
function letIn() {
  comingIn ??= (async () => {
    if (session.role) return;
    if (session.key) {
      const known = await signIn(session.key).then(() => true, e => { if (e.status !== 401) throw e; });
      if (known) return;
      session.close();
      if (session.key) return signIn(session.key); // the visitor behind an admin whose key has changed
    }
    const own = await ask("/api/guest", { method: "POST" });
    session.open(own.key, { role: "visitor", ...own });
  })().finally(() => { comingIn = null; });
  return comingIn;
}

function signInPanel(message = "") {
  const key = input("key", "", { type: "password", autocomplete: "current-password", required: true, autofocus: true });
  const complaint = h("p", { class: "error", role: "alert" }, message);
  const send = async e => {
    e.preventDefault();
    try {
      await signIn(key.value.trim());
    } catch (error) {
      complaint.textContent = error.message;
      return;
    }
    closePanel();
    if (PAGES[pageName()]) show();
    else location.hash = "overview";
  };
  openPanel("Sign in", h("form", { onsubmit: send },
    field("Key", key, "The key of an admin, or the API key of your team. With a team's key you see only this team."), complaint,
    h("div", {}, h("button", { class: "go" }, "Sign in"))));
}

function signOut() {
  session.close();
  location.hash = "";
  location.reload();
}

// ---------- which page? ----------

const pageName = () => location.hash.slice(1).split("/")[0];

async function show() {
  const [name, ...rest] = location.hash.slice(1).split("/");
  if (!PAGES[name]) return showStart(name);
  try {
    await letIn();
  } catch (error) {
    if (!framed) showStart("");
    // No visitors here (GUEST_LOGIN is off): only people with a key can go on.
    if (error.status === 404) return signInPanel("To see this page, sign in first.");
    return openPanel("This did not work", [h("p", { class: "error", role: "alert" }, error.message), h("div", {}, h("button", { class: "go", type: "button", onclick: show }, "Try again"))]);
  }
  if (framed !== session.key) drawFrame();
  tidyUp();
  document.title = `${PAGES[name][0]}, Tomato AI Platform`;
  for (const link of app.querySelectorAll("header nav a")) {
    if (link.hash !== `#${name}`) link.removeAttribute("aria-current");
    else {
      link.setAttribute("aria-current", "page");
      link.parentElement.scrollLeft = link.offsetLeft - link.parentElement.offsetLeft - 60; // on a phone, the menu is wider than the screen
    }
  }
  const page = document.getElementById("main");
  scrollTo(0, 0);
  try {
    leave = PAGES[name][1](page, rest) || (() => {});
  } catch (error) { // a mistake in one page must not take the others with it
    console.error(error);
    page.replaceChildren(problem(new Error("This page has a problem. Please reload it, or choose another one.")));
  }
}

function tidyUp() {
  leave();
  leave = () => {};
  closePanel();
  hideTip();
}

function showStart(place) {
  tidyUp();
  document.title = "Tomato AI Platform";
  if (framed) app.replaceChildren(...startPage);
  framed = null;
  document.getElementById(place || "main")?.scrollIntoView();
}

function drawFrame() {
  framed = session.key;
  const links = Object.entries(PAGES).filter(([id]) => session.role !== "team" || !NOT_FOR_TEAMS.includes(id))
    .map(([id, [title]]) => h("a", { href: `#${id}` }, title));
  const who = { admin: "Admin", viewer: "Read-only", visitor: "Visitor", team: session.team }[session.role];
  app.replaceChildren(
    h("header", {},
      h("a", { class: "brand", href: "#start" }, h("img", { src: "icon.svg", alt: "" }), "Tomato AI Platform"),
      h("nav", { "aria-label": "Pages" }, links),
      h("span", { class: "tag", title: session.team }, who),
      session.role === "visitor"
        ? h("button", { type: "button", onclick: () => signInPanel() }, "Sign in")
        : h("button", { type: "button", onclick: signOut }, "Sign out")),
    h("main", { id: "main", tabindex: -1 }));
}

// "Skip to the content", for people who use the keyboard. Without this, show() would take #main for a page.
document.querySelector(".jump").onclick = e => { e.preventDefault(); document.getElementById("main").focus(); };
document.getElementById("sign-in").onclick = () => signInPanel();
start(letIn);
addEventListener("hashchange", show);
if (PAGES[pageName()]) show();
