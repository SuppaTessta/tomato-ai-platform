// Three small charts, drawn by hand with SVG. No library: these few lines do exactly what we need.
import { clock, day, h } from "./dom.js";

// ---------- the little box that follows the mouse ----------

const tip = document.getElementById("tip");
export const hideTip = () => { tip.hidden = true; };

// rows: [[colour, value, name], ...]
export function showTip({ clientX, clientY }, title, rows) {
  const lines = rows.map(([colour, value, name]) => {
    const dash = colour && h("i", { class: "line", style: { background: colour } });
    return h("div", { class: "key" }, dash, h("b", {}, value), name);
  });
  tip.replaceChildren(h("div", {}, title), ...lines);
  tip.hidden = false;
  const box = tip.getBoundingClientRect(); // keep it inside the window
  tip.style.left = Math.max(8, Math.min(clientX + 14, innerWidth - box.width - 8)) + "px";
  tip.style.top = Math.max(8, clientY - box.height - 12) + "px";
}

// ---------- charts over time ----------

const EDGE = { left: 52, right: 8, top: 10, bottom: 24 };
const FOR_NAMES = 36; // at the right edge, if the lines carry their names there

// The top of the scale: 50 or 100 or 250, instead of 43.7.
function roundUp(max) {
  if (!max) return 1;
  const power = 10 ** Math.floor(Math.log10(max));
  return [1, 2, 2.5, 5, 10].map(n => n * power).find(n => n >= max);
}

// Which columns get a time written below them: round hours, or the first column of a day.
function timeLabels(data, hours, width) {
  const times = data.map(d => new Date(d.t));
  const labels = [];
  times.forEach((t, i) => {
    const newDay = i > 0 && times[i - 1].getDate() !== t.getDate();
    const round = hours === 1 ? t.getMinutes() % 10 === 0 : t.getHours() % 3 === 0 && t.getMinutes() === 0;
    if (hours <= 24 ? round : newDay) labels.push({ i, text: hours <= 24 ? clock(t) : day(t) });
  });
  const step = Math.ceil(labels.length / Math.max(1, Math.floor(width / 58))); // too narrow: skip some
  return labels.filter((_, n) => n % step === 0);
}

// What both time charts share: the scale, the times, and a line that follows the mouse.
// `draw` adds the actual columns or lines, `tipRows` says what the little box shows.
function timeChart({ data, hours, max, format, label, draw, tipRows, names }) {
  const svg = h("svg", { class: "chart", role: "img", "aria-label": label, tabindex: 0 });

  const paint = () => {
    const width = svg.clientWidth, height = svg.clientHeight;
    if (!width) return;
    const top = roundUp(max);
    const right = names ? FOR_NAMES : EDGE.right, slot = (width - EDGE.left - right) / data.length;
    const x = i => EDGE.left + slot * (i + 0.5);
    const y = value => EDGE.top + (height - EDGE.top - EDGE.bottom) * (1 - value / top);

    const scale = [0, top / 2, top].map(value => [
      h("line", { x1: EDGE.left, x2: width - right, y1: y(value), y2: y(value), stroke: "var(--line)" }),
      h("text", { x: EDGE.left - 8, y: y(value) + 4, "text-anchor": "end" }, format(value)),
    ]);
    const times = timeLabels(data, hours, width).map(({ i, text }) =>
      h("text", { x: x(i), y: height - 6, "text-anchor": "middle" }, text));
    const ruler = h("line", { y1: EDGE.top, y2: height - EDGE.bottom, stroke: "var(--soft)", visibility: "hidden" });
    svg.replaceChildren(...scale.flat(), ...times, ...draw({ x, y, slot }), ruler);

    let at = data.length - 1;
    const show = (i, mouse) => {
      at = Math.max(0, Math.min(data.length - 1, i));
      ruler.setAttribute("x1", x(at));
      ruler.setAttribute("x2", x(at));
      ruler.setAttribute("visibility", "visible");
      const box = svg.getBoundingClientRect(), t = data[at].t;
      const place = mouse ?? { clientX: box.left + x(at), clientY: box.top + 50 };
      showTip(place, hours > 24 ? `${day(t)}, ${clock(t)}` : clock(t), tipRows(data[at]));
    };
    const hide = () => { hideTip(); ruler.setAttribute("visibility", "hidden"); };
    svg.onpointermove = e => show(Math.floor((e.clientX - svg.getBoundingClientRect().left - EDGE.left) / slot), e);
    svg.onpointerleave = svg.onblur = hide;
    svg.onkeydown = e => { // the same with the arrow keys
      const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (step) { e.preventDefault(); show(at + step); }
    };
  };

  new ResizeObserver(paint).observe(svg); // draws at first, and again when the size changes
  return svg;
}

// series: [{ key: "errors", name: "failed", color: "var(--bad)" }, ...], stacked on each other
export function columns({ data, series, ...rest }) {
  const total = d => series.reduce((sum, s) => sum + d[s.key], 0);
  const draw = ({ x, y, slot }) => data.flatMap((d, i) => {
    const width = Math.max(1, Math.min(24, slot - 2)), left = x(i) - width / 2;
    const shown = series.filter(s => d[s.key]);
    let below = 0;
    return shown.map((s, n) => {
      const bottom = y(below) - (n ? 2 : 0); // a small gap between two colours
      below += d[s.key];
      const height = Math.max(1, bottom - y(below));
      const round = n === shown.length - 1 ? Math.min(4, width / 2, height) : 0; // only the top is round
      return h("path", { fill: s.color, d: `M${left} ${bottom}v${round - height}q0 ${-round} ${round} ${-round}`
        + `h${width - 2 * round}q${round} 0 ${round} ${round}v${height - round}Z` });
    });
  });
  const tipRows = d => series.map(s => [s.color, rest.format(d[s.key]), s.name]);
  return timeChart({ data, max: Math.max(...data.map(total)), draw, tipRows, ...rest });
}

// Lines. `names: true` writes the name of each line at its end (then the chart needs no legend). A series with
// `dash: true` is drawn dashed, for example a forecast.
export function lines({ data, series, ...rest }) {
  const known = (s, i) => data[i] !== undefined && data[i][s.key] !== null;
  const drawNames = ({ x, y }) => {
    const ends = series.map(s => [s.name, data.findLastIndex((_, i) => known(s, i)), s]).filter(([, i]) => i >= 0)
      .map(([name, i, s]) => ({ name, x: x(i) + 7, y: y(data[i][s.key]) + 4 })).sort((a, b) => a.y - b.y);
    ends.forEach((end, n) => { if (n) end.y = Math.max(end.y, ends[n - 1].y + 14); }); // two ends close together: move the names apart
    return ends.map(({ name, ...place }) => h("text", place, name));
  };
  const drawLines = ({ x, y }) => series.flatMap(s => {
    // No requests at some time means NO line there, instead of a line that falls to zero.
    let path = "";
    const dots = [];
    data.forEach((d, i) => {
      if (!known(s, i)) return;
      const before = known(s, i - 1);
      path += `${before ? "L" : "M"}${x(i)} ${y(d[s.key])}`;
      if (!before && !known(s, i + 1)) dots.push(h("circle", { cx: x(i), cy: y(d[s.key]), r: 3, fill: s.color }));
    });
    return [h("path", { d: path, fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-dasharray": s.dash && "6 4" }), ...dots];
  });
  const draw = place => [...drawLines(place), ...(rest.names ? drawNames(place) : [])];
  const max = Math.max(...data.flatMap(d => series.map(s => d[s.key] ?? 0)));
  const tipRows = d => series.map(s => [s.color, rest.format(d[s.key]), s.name]);
  return timeChart({ data, max, draw, tipRows, ...rest });
}

// ---------- one bar for each name ----------

// rows: [{ name, value, details: [[value, name], ...] }, ...]
export function bars(rows, format) {
  const max = Math.max(...rows.map(r => r.value), 0);
  return h("div", { class: "bars" }, rows.map(row => {
    const show = place => showTip(place, row.name, row.details.map(([value, name]) => [null, value, name]));
    const onfocus = e => {
      const box = e.target.getBoundingClientRect();
      show({ clientX: box.left + 170, clientY: box.top });
    };
    const length = max ? `calc((100% - 90px) * ${row.value / max})` : "0";
    return h("div", { class: "row", tabindex: 0, onpointermove: show, onpointerleave: hideTip, onfocus, onblur: hideTip },
      h("span", { class: "who" }, row.name),
      h("div", { class: "rail" }, h("div", { class: "fill", style: { width: length } }), h("span", {}, format(row.value))));
  }));
}

// ---------- a card around a chart ----------

const asTable = new Set(); // titles of the charts that are switched to numbers right now

// Title, legend, chart, and a button that shows the same numbers as a table.
export function chartCard({ title, series = [], style = "", chart, table }) {
  const holder = h("div", {});
  const button = h("button", { class: "link", type: "button", onclick: () => {
    if (!asTable.delete(title)) asTable.add(title);
    fill();
  } });
  const fill = () => {
    const numbers = asTable.has(title);
    button.textContent = numbers ? "Show as chart" : "Show as table";
    holder.replaceChildren(numbers ? h("div", { class: "short" }, table()) : chart);
  };
  fill();
  const legend = series.map(s =>
    h("span", { class: "key" }, h("i", { class: style, style: { background: s.color } }), s.name));
  return h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, title), legend, button), holder);
}
