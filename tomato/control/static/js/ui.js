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
    const onkeydown = e => {
      if (e.key !== "Enter" || e.target !== e.currentTarget) return;
      e.preventDefault(); // or the same key press would also click "Close" in the panel that has just opened
      open(row);
    };
    return h("tr", { class: "open", tabindex: 0, "data-id": row.id, onclick: () => open(row), onkeydown }, cells);
  });
  return h("div", { class: "scroll" }, h("table", {}, h("thead", {}, head), h("tbody", {}, body)));
}

// A field of a form, with its name above and an optional hint below.
export const field = (name, control, hint) =>
  h(control.tagName === "DIV" ? "div" : "label", { class: "labelled" }, name, control, hint && h("small", {}, hint));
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

// ---------- forms ----------

// form("Save", { name: ["Label", <input>, "hint"], ... }, async values => ...)
// Without a button text the form is only for reading.
export function form(button, fields, send) {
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

// A few boxes to tick. The form sends the ticked values as one text, separated by spaces.
export function ticks(list, chosen) {
  const hidden = h("input", { type: "hidden" });
  const boxes = list.map(([value, text]) => {
    const box = h("input", { type: "checkbox", value, checked: chosen.includes(value), onchange: () => collect() });
    return [box, h("label", { class: "tick" }, box, text)];
  });
  const collect = () => { hidden.value = boxes.filter(([box]) => box.checked).map(([box]) => box.value).join(" "); };
  collect();
  // form() talks to it like to any other field, so we pass name and disabled on.
  const holder = h("div", { class: "ticks" }, hidden, boxes.map(([, label]) => label));
  Object.defineProperty(holder, "name", { set: name => { hidden.name = name; } });
  Object.defineProperty(holder, "disabled", { set: off => { boxes.forEach(([box]) => { box.disabled = off; }); } });
  return holder;
}

export const bigText = (value, rows, attributes = {}) => {
  const box = h("textarea", { class: "field", rows, ...attributes });
  box.value = value ?? "";
  return box;
};

// For things with consequences: the first click only asks.
export function sureButton(text, question, act, look = "danger") {
  const button = h("button", { class: look, type: "button", onclick: () => {
    if (button.textContent !== question) {
      button.textContent = question;
      return;
    }
    act().catch(error => { button.textContent = error.message; });
  }, onblur: () => { button.textContent = text; } }, text);
  return button;
}
