// The building blocks of our pages: cards, tables, menus, and the panel at the side.
import { h } from "./dom.js";

export const topBar = (title, ...controls) => h("div", { class: "top" }, h("h1", {}, title), controls);
export const card = (title, ...content) =>
  h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, title)), content);
export const note = (...content) => h("p", { class: "card note" }, content);
export const problem = error => h("p", { class: "card error" }, error.message);
// Small drawings, 16 x 16. They take the colour of the text around them.
const ICONS = {
  check: "M3.5 8.5l3 3 6-7", cross: "M4.5 4.5l7 7m0-7l-7 7", dash: "M4.5 8h7", dot: "M8 8h.01", hand: "M8 4v5m0 3h.01",
  play: "M5.5 3.8v8.4l6.8-4.2z", copy: "M5.5 5.5V3.2h7.3v7.3h-2.3M3.2 5.5h7.3v7.3H3.2z", go: "M6 3.5l4.5 4.5L6 12.5",
};
export const icon = name => h("svg", { class: "icon", viewBox: "0 0 16 16", width: 16, height: 16, "aria-hidden": "true", fill: name === "play" ? "currentColor" : "none",
  stroke: "currentColor", "stroke-width": name === "dot" ? 3.4 : 1.9, "stroke-linecap": "round", "stroke-linejoin": "round" }, h("path", { d: ICONS[name] }));

// Above numbers that are old, because the server did not answer the last time.
export const strip = text => h("p", { class: "strip", role: "status" }, text);
// badge("good", "live", "check"): a word on a tint, with a sign if one helps. Kinds: good, warn, bad, info, or "" for plain.
export const badge = (kind, text, sign) => h("span", { class: `badge ${kind}` }, sign && icon(sign), text);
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
// data-name: on a phone a row becomes a block, and every value needs its name next to it (.blocks in app.css).
export function table({ words = [], numbers = [] }, rows, open) {
  const names = [...words, ...numbers];
  const side = i => (i >= words.length ? "num" : "");
  const head = h("tr", {}, names.map((name, i) => h("th", { class: side(i) }, name)));
  const body = rows.map(row => {
    const cells = row.map((cell, i) => h("td", { class: side(i), "data-name": names[i] }, cell));
    if (!open) return h("tr", {}, cells);
    const onkeydown = e => {
      if (e.key !== "Enter" || e.target !== e.currentTarget) return;
      e.preventDefault(); // or the same key press would also press the button that gets the focus in the new panel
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

// A <dialog> does the difficult things by itself: the keyboard stays inside, Escape closes it, and afterwards the
// focus is where it was before. It tells us a moment late that it was closed. If another panel has taken its place by
// then, it is no longer in the page (isConnected), and the news must not close the new one.
let shut = () => {};
export const closePanel = () => shut();

export function openPanel(title, content, onclose = () => {}) {
  shut();
  const row = document.activeElement?.dataset?.id; // the list behind may be drawn again while the panel is open
  const button = h("button", { type: "button", onclick: () => shut() }, "Close");
  const panel = h("dialog", { class: "panel", "aria-label": title, onclose: () => { if (panel.isConnected) shut(); }, onclick: e => { if (e.target === panel) shut(); } },
    h("div", { class: "inner" }, h("div", { class: "top" }, h("h1", {}, title), button), content));
  shut = () => {
    shut = () => {};
    panel.close();
    panel.remove();
    if (row && !document.activeElement?.dataset?.id) document.querySelector(`[data-id="${CSS.escape(row)}"]`)?.focus();
    onclose();
  };
  document.body.append(panel);
  panel.showModal();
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

// ---------- used by pages that refresh themselves ----------

// How full is something? The number itself always stands next to it as a text.
export const meter = (share, high) => h("div", { class: "meter" }, h("i", { class: high ? "high" : "", style: { width: `${Math.min(1, share) * 100}%` } }));

// Puts new content in the place of the old one. Was the keyboard on the third button in there? Then it is on the third
// button afterwards, too. Otherwise people without a mouse would lose their place every few seconds.
export function redraw(place, ...content) {
  const stops = () => [...place.querySelectorAll("a, button, input, select, summary, [tabindex]")];
  const at = stops().indexOf(document.activeElement);
  place.replaceChildren(...content.flat(Infinity).filter(Boolean));
  if (at >= 0) stops()[at]?.focus({ preventScroll: true });
}
