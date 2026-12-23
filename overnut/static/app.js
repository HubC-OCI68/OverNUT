"use strict";

const dateTime = new Intl.DateTimeFormat("fr-FR", { dateStyle: "short", timeStyle: "medium" });

function localTimes(root) {
  for (const time of root.querySelectorAll("time[datetime]")) {
    time.textContent = dateTime.format(new Date(time.dateTime));
  }
}
localTimes(document);

// Tableau de bord et état d'un onduleur : relus toutes les 5 secondes.
const live = document.querySelector("[data-refresh]");
if (live) {
  const offline = document.getElementById("offline");
  let shown = null;
  // Remplace le contenu sans refermer les listes ouvertes ni perdre l'élément actif au clavier.
  const replace = (html) => {
    const opened = new Map([...live.querySelectorAll("details[id]")].map((node) => [node.id, node.open]));
    const active = live.contains(document.activeElement) ? document.activeElement.id : "";
    live.innerHTML = html; // HTML échappé par le serveur
    localTimes(live);
    for (const node of live.querySelectorAll("details[id]")) {
      if (opened.has(node.id)) node.open = opened.get(node.id);
    }
    if (active) document.getElementById(active)?.focus({ preventScroll: true });
  };
  setInterval(async () => {
    if (document.hidden) return;
    try {
      const response = await fetch(live.dataset.refresh, { signal: AbortSignal.timeout(4000) });
      if (response.redirected) return location.reload();
      if (!response.ok) throw new Error(response.status);
      const html = await response.text();
      if (html !== shown) replace(html);
      shown = html;
      offline.hidden = true;
    } catch {
      offline.hidden = false;
    }
  }, 5000);
}

for (const form of document.querySelectorAll("form[data-confirm]")) {
  form.addEventListener("submit", (event) => {
    if (!confirm(form.dataset.confirm)) event.preventDefault();
  });
}

// Affiche les champs utiles au choix fait dans une liste : data-snmp="v1 v2c" suit #snmp_version.
function follow(select, key) {
  if (!select) return;
  const update = () => {
    for (const part of document.querySelectorAll(`[data-${key}]`)) {
      part.hidden = !part.dataset[key].split(" ").includes(select.value);
    }
  };
  select.addEventListener("change", update);
  update();
}
follow(document.getElementById("snmp_version"), "snmp");
follow(document.getElementById("datacore"), "datacore");
follow(document.getElementById("scope"), "scope");

// Courbes d'historique.
const W = 560, H = 200, LEFT = 40, RIGHT = 12, TOP = 10, BOTTOM = 24;

function svg(name, attributes = {}, parent) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  parent?.append(node);
  return node;
}

function niceMax(value) {
  if (value <= 0) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 4, 5, 10].map((n) => n * power).find((n) => n >= value);
}

function draw(figure, data) {
  const { field, unit } = figure.dataset;
  const scale = Number(figure.dataset.scale || 1);
  figure.querySelectorAll("svg, .tooltip, .none").forEach((node) => node.remove());
  const points = data.points.map((p) => ({ t: p.t, battery: p.battery, v: p[field] === null ? null : p[field] / scale }));
  const known = points.filter((p) => p.v !== null);
  if (!known.length) {
    const none = document.createElement("p");
    none.className = "muted none";
    none.textContent = "Aucune mesure sur cette période.";
    figure.append(none);
    return;
  }
  const top = Math.max(Number(figure.dataset.max || 0), niceMax(Math.max(...known.map((p) => p.v))));
  const x = (t) => LEFT + ((t - data.debut) / (data.fin - data.debut)) * (W - LEFT - RIGHT);
  const y = (v) => H - BOTTOM - (v / top) * (H - TOP - BOTTOM);
  const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": figure.querySelector("figcaption").textContent });

  for (const part of [0, 0.5, 1]) {
    const value = top * part;
    svg("line", { class: part ? "grid" : "base", x1: LEFT, x2: W - RIGHT, y1: y(value), y2: y(value) }, chart);
    svg("text", { x: LEFT - 6, y: y(value) + 4, "text-anchor": "end" }, chart).textContent = value.toLocaleString("fr-FR");
  }
  const long = data.fin - data.debut > 90000;
  const tick = new Intl.DateTimeFormat("fr-FR", long ? { day: "2-digit", month: "2-digit" } : { hour: "2-digit", minute: "2-digit" });
  for (const [part, anchor] of [[0, "start"], [0.5, "middle"], [1, "end"]]) {
    const t = data.debut + (data.fin - data.debut) * part;
    svg("text", { x: x(t), y: H - 6, "text-anchor": anchor }, chart).textContent = tick.format(t * 1000);
  }

  // Deux points trop éloignés ne sont pas reliés : la mesure manquait.
  const gap = Math.max(180, ((data.fin - data.debut) / 300) * 3);
  let segment = [];
  const flush = () => {
    if (segment.length === 1) svg("circle", { class: "single", cx: x(segment[0].t), cy: y(segment[0].v), r: 4 }, chart);
    if (segment.length > 1) svg("polyline", { class: "series", points: segment.map((p) => `${x(p.t)},${y(p.v)}`).join(" ") }, chart);
    segment = [];
  };
  points.forEach((p, i) => {
    const next = points[i + 1];
    if (p.battery) {
      const end = next && next.t - p.t <= gap ? next.t : p.t;
      const band = svg("rect", { class: "outage", x: x(p.t), y: TOP, width: Math.max(1, x(end) - x(p.t)), height: H - TOP - BOTTOM });
      chart.prepend(band);
    }
    if (p.v === null || (segment.length && p.t - segment.at(-1).t > gap)) flush();
    if (p.v !== null) segment.push(p);
  });
  flush();

  const cross = svg("line", { class: "cross", y1: TOP, y2: H - BOTTOM, visibility: "hidden" }, chart);
  const marker = svg("circle", { class: "marker", r: 5, visibility: "hidden" }, chart);
  const tooltip = document.createElement("div");
  tooltip.className = "tooltip";
  tooltip.hidden = true;
  const hide = () => {
    cross.setAttribute("visibility", "hidden");
    marker.setAttribute("visibility", "hidden");
    tooltip.hidden = true;
  };
  chart.addEventListener("pointermove", (event) => {
    const box = chart.getBoundingClientRect();
    const at = ((event.clientX - box.left) / box.width) * W;
    const p = known.reduce((a, b) => (Math.abs(x(b.t) - at) < Math.abs(x(a.t) - at) ? b : a));
    for (const name of ["x1", "x2"]) cross.setAttribute(name, x(p.t));
    marker.setAttribute("cx", x(p.t));
    marker.setAttribute("cy", y(p.v));
    cross.setAttribute("visibility", "visible");
    marker.setAttribute("visibility", "visible");
    tooltip.textContent = `${dateTime.format(p.t * 1000)} : ${p.v.toLocaleString("fr-FR", { maximumFractionDigits: 1 })} ${unit}`;
    tooltip.hidden = false;
    const left = (x(p.t) / W) * box.width + 16;
    tooltip.style.left = `${Math.min(left + 10, box.width + 16 - tooltip.offsetWidth)}px`;
  });
  chart.addEventListener("pointerleave", hide);
  figure.append(chart, tooltip);
}

const charts = document.getElementById("charts");
if (charts) {
  const buttons = document.querySelectorAll("[data-period]");
  const show = async (period) => {
    for (const button of buttons) button.setAttribute("aria-pressed", button.dataset.period === period);
    const response = await fetch(`/api/onduleurs/${charts.dataset.ups}/historique?periode=${period}`);
    if (!response.ok) return;
    const data = await response.json();
    for (const figure of charts.querySelectorAll("figure")) draw(figure, data);
    const format = (value, scale = 1) => (value === null ? "–" : (value / scale).toLocaleString("fr-FR", { maximumFractionDigits: 1 }));
    document.querySelector("#values tbody").replaceChildren(...data.points.toReversed().map((p) => {
      const row = document.createElement("tr");
      for (const text of [dateTime.format(p.t * 1000), format(p.charge), format(p.runtime_s, 60), format(p.load), p.battery ? "oui" : "non"]) {
        row.insertCell().textContent = text;
      }
      return row;
    }));
  };
  for (const button of buttons) button.addEventListener("click", () => show(button.dataset.period));
  show("24h");
}
