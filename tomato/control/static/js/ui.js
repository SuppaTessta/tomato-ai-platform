// The building blocks of our pages: cards, tables, menus, and the panel at the side.
import { h } from "./dom.js";

export const topBar = (title, ...controls) => h("div", { class: "top" }, h("h1", {}, title), controls);
export const card = (title, ...content) =>
  h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, title)), content);
export const note = text => h("p", { class: "card note" }, text);
export const problem = error => h("p", { class: "card error" }, error.message);
export const tag = text => h("span", { class: "tag" }, text);

// menu("Team", [["", "All teams"], ["id1", "Support"]], value => ..., "id1")
export const options = (list, chosen) =>
  list.map(([value, text]) => h("option", { value, selected: value === chosen }, text));
export const menu = (label, list, onchange, chosen) =>
  h("select", { "aria-label": label || null, onchange: e => onchange?.(e.target.value) }, options(list, chosen));

// A few buttons in a row, one of them pressed.
export function choice(label, list, chosen, onchange) {
  const buttons = list.map(([value, text]) => {
    const pick = () => {
      buttons.forEach(b => b.setAttribute("aria-pressed", b === button));
      onchange(value);
    };
    const button = h("button", { type: "button", "aria-pressed": String(value === chosen), onclick: pick }, text);
    return button;
  });
  return h("div", { class: "group", role: "group", "aria-label": label }, buttons);
}

// Words are easier to read from the left, numbers from the right. So a table gets its column
// names in two lists: words first, then numbers.
//
// Each row is a list of cells. With `open`, a click (or Enter) on a row calls open(row).
export function table({ words = [], numbers = [] }, rows, open) {
  const names = [...words, ...numbers];
  const side = i => (i >= words.length ? "num" : "");
  const head = h("tr", {}, names.map((name, i) => h("th", { class: side(i) }, name)));
  const body = rows.map(row => {
    const cells = row.map((cell, i) => h("td", { class: side(i) }, cell));
    if (!open) return h("tr", {}, cells);
    const onkeydown = e => { if (e.key === "Enter" && e.target === e.currentTarget) open(row); };
    return h("tr", { class: "open", tabindex: 0, "data-id": row.id, onclick: () => open(row), onkeydown }, cells);
  });
  return h("div", { class: "scroll" }, h("table", {}, h("thead", {}, head), h("tbody", {}, body)));
}

// A field of a form, with its name above and an optional hint below.
export const field = (name, input, hint) => h("label", {}, name, input, hint && h("small", {}, hint));
export const input = (name, value, attributes = {}) =>
  h("input", { class: "field", name, value: value ?? "", ...attributes });

// ---------- the panel at the side (one at a time) ----------

let close = () => {};
export const closePanel = () => close();

export function openPanel(title, content, onclose = () => {}) {
  close();
  const button = h("button", { type: "button", onclick: closePanel }, "Close");
  const panel = h("aside", { "aria-label": title }, h("div", { class: "top" }, h("h1", {}, title), button), content);
  const onkeydown = e => { if (e.key === "Escape") close(); };
  addEventListener("keydown", onkeydown);
  close = () => {
    close = () => {};
    removeEventListener("keydown", onkeydown);
    panel.remove();
    onclose();
  };
  document.querySelector("main").append(panel);
  button.focus();
  return panel;
}
