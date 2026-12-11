const COLORS = { green: "#2fb36d", amber: "#e0a43a", red: "#e0524a", open: "#9b59d0", not_measurable: "#5c636a", no_data: "#5c636a" };
const RANK = { green: 0, amber: 1, red: 2, open: 3 };
const $ = (id) => document.getElementById(id);
let layout = null;
let diagram = null;

function fmt(v, digits = 1) {
  return v === null || v === undefined ? "-" : v.toFixed(digits);
}

function fmtElectrode(e) {
  if (e.status === "not_measurable") return "not measurable";
  if (e.status === "open") return "open";
  if (e.kohm === null || e.kohm === undefined) return "-";
  if (e.kohm >= 1000) return `${(e.kohm / 1000).toFixed(2)} MOhm`;
  return e.kohm >= 10 ? `${e.kohm.toFixed(1)} kOhm` : `${e.kohm.toFixed(2)} kOhm`;
}

function svgEl(name, attrs, text) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (text !== undefined) el.textContent = text;
  return el;
}

const ZOOM = { cx: 38, cy: 43, scale: 3 };

function zoomed(slot) {
  return { x: 50 + (slot.x - ZOOM.cx) * ZOOM.scale, y: 50 + (slot.y - ZOOM.cy) * ZOOM.scale };
}

function buildDiagram(electrodes) {
  const host = $("imp-diagram");
  host.replaceChildren();
  diagram = {};
  for (const side of ["left", "right"]) {
    const mirror = side === "right";
    const svg = svgEl("svg", { viewBox: "0 0 100 100", role: "img", "aria-label": `${side} ear electrodes` });
    const head = svgEl("g", { transform: `${mirror ? "translate(100,0) scale(-1,1) " : ""}translate(50,50) scale(${ZOOM.scale}) translate(${-ZOOM.cx},${-ZOOM.cy})` });
    head.append(svgEl("path", { d: "M62 8 C40 8 24 22 22 42 C21 56 28 66 36 72 C42 78 44 90 46 96 L78 96 L78 8 Z", fill: "#15191c", stroke: "#2a2f34", "stroke-width": 0.3 }));
    head.append(svgEl("ellipse", { cx: 40, cy: 43, rx: 8, ry: 13, fill: "none", stroke: "#3a4046", "stroke-width": 0.3 }));
    svg.append(head);
    svg.append(svgEl("text", { x: 50, y: 5, "text-anchor": "middle", class: "caption" }, `${side === "left" ? "Left" : "Right"} ear`));
    const mine = electrodes.filter((e) => e.side === side && e.kind === "channel");
    const extras = electrodes.filter((e) => e.side === side && e.kind !== "channel");
    const placed = [...mine.map((e, i) => [e, layout.slots[String(i + 1)]]), ...extras.map((e) => [e, layout.slots.earlobe])];
    for (const [e, slot] of placed) {
      const p = zoomed(slot);
      const x = mirror ? 100 - p.x : p.x;
      const circle = svgEl("circle", { cx: x, cy: p.y, r: 3.2, "data-electrode": e.id, fill: COLORS.no_data });
      circle.append(svgEl("title", {}, e.reason || slot.label));
      const left = x < 50;
      const label = svgEl("text", { x: left ? x - 4.6 : x + 4.6, y: p.y + 1.2, "text-anchor": left ? "end" : "start" }, "");
      svg.append(circle, label);
      diagram[e.id] = { circle, label, caption: e.id === "ref" ? "REF" : e.id === "bias" ? "BIAS" : e.id };
    }
    host.append(svg);
  }
}

function renderElectrodes(imp) {
  if (layout === null) return false;
  if (diagram === null) buildDiagram(imp.electrodes);
  imp.electrodes.forEach((e) => {
    diagram[e.id].circle.setAttribute("fill", COLORS[e.status] || COLORS.no_data);
    diagram[e.id].label.textContent = `${diagram[e.id].caption} ${fmtElectrode(e)}`;
  });
  const t = imp.thresholds;
  $("imp-legend").innerHTML = `<span>green up to <b>${t.green_max_kohm}</b> kOhm</span><span>amber up to <b>${t.amber_max_kohm}</b> kOhm</span><span>red above</span><span>open = railed</span><span>passes at <b>${t.pass_max}</b> or better</span>`;
  $("imp-table").querySelector("tbody").replaceChildren(...imp.electrodes.map((e) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${e.id}</td><td>${e.side}</td><td>${fmtElectrode(e)}</td><td><span class="chip ${e.status}">${e.status.replace("_", " ")}</span></td>`;
    return tr;
  }));
  return true;
}

fetch("electrode_layout.json", { cache: "no-store" }).then((r) => r.json()).then((j) => { layout = j; });
