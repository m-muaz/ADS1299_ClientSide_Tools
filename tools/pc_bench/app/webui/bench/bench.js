const BUTTON_LABELS = {
  impedance: "Impedance", monitor: "Monitor", sweep_stop: "Stop sweep",
  back: "Back to PREPARE", record: "Record", stop: "Stop", detach: "Detach",
};
const GROUPS = [
  ["Measure", ["impedance", "monitor", "sweep_stop"]],
  ["Recording", ["record", "stop", "detach", "back"]],
];
const BUTTON_KEYS = GROUPS.flatMap(([, keys]) => keys);
const ACTIONS = {
  impedance: () => post("api/sweep/start", { repeat: false, until_stopped: false }),
  monitor: () => post("api/sweep/start", { repeat: true, until_stopped: true }),
  sweep_stop: () => post("api/sweep/stop"),
  back: () => post("api/session/prepare"),
  record: () => $("dlg-record").showModal(),
  stop: () => post("api/session/stop"),
  detach: () => post("api/session/detach"),
};
const LINK_PHASES = ["disconnected", "scanning", "connecting", "connected", "streaming", "lost"];
const LINK_STEP = 128, LINK_BOX = { w: 96, h: 34 }, LINK_Y = 40, LINK_X0 = 60;
const BOARD_POS = { PREPARE: [200, 60], RECORDING: [560, 60], FAULT: [560, 150] };
const BOARD_BOX = { w: 120, h: 40 };
const ELECTRODE_VIEW = "-16 0 132 100";
let state = null, diagrams = null, lastSeq = 0, paused = false, logLimit = 1000, busyLocal = false;
const disabledReason = {};
let hoveredKey = null;
const WINDOW_TICK_SEC = { 1: 0.2, 5: 1, 10: 2, 20: 5, 30: 5 };
const AXIS_LEFT = 58, AXIS_BOTTOM = 16, AXIS_TOP = 4, AXIS_RIGHT = 6;
const AUTO_MIN_UV = 5, AUTO_SHRINK_RATIO = 0.6, AUTO_SHRINK_HOLD_MS = 1000;
const MUTED = "#8a9399";
let benchRows = null, verticalChoice = "auto", autoScale = [];

async function post(path, body = {}) {
  const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const json = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(json.error || `HTTP ${res.status}`);
  return json;
}

async function run(fn) {
  if (busyLocal) return;
  busyLocal = true;
  $("msg").textContent = "";
  try { await fn(); } catch (e) { $("msg").textContent = e.message; } finally { busyLocal = false; }
}

function buildButtons() {
  const host = $("buttons");
  for (const [title, keys] of GROUPS) {
    const group = document.createElement("div");
    group.className = "group";
    const heading = document.createElement("div");
    heading.className = "group-title";
    heading.textContent = title;
    const row = document.createElement("div");
    row.className = "group-buttons";
    for (const key of keys) {
      const cell = document.createElement("div");
      cell.className = "cell";
      const btn = document.createElement("button");
      btn.id = `b-${key}`;
      btn.textContent = BUTTON_LABELS[key];
      if (key === "record") btn.className = "record";
      btn.addEventListener("click", () => run(ACTIONS[key]));
      cell.append(btn);
      cell.addEventListener("mouseenter", () => { hoveredKey = key; renderActionReason(); });
      cell.addEventListener("mouseleave", () => { hoveredKey = null; renderActionReason(); });
      row.append(cell);
    }
    group.append(heading, row);
    host.append(group);
  }
}

function renderActionReason() {
  const key = hoveredKey !== null && disabledReason[hoveredKey] ? hoveredKey : BUTTON_KEYS.find((k) => disabledReason[k]);
  $("action-reason").textContent = key ? `${BUTTON_LABELS[key]}: ${disabledReason[key]}` : "";
}

function svgNode(svg, name, x, y, w, h) {
  const g = svgEl("g", { class: "node", "data-node": name });
  g.append(svgEl("rect", { x: x - w / 2, y: y - h / 2, width: w, height: h, rx: 6 }), svgEl("text", { x, y: y + 4, "text-anchor": "middle" }, name));
  svg.append(g);
  return g;
}

function addMarkers(svg) {
  const defs = svgEl("defs", {});
  for (const [id, color] of [["arrow", "#4a5258"], ["arrow-bench", "#7da4c9"]]) {
    const marker = svgEl("marker", { id: `${svg.id}-${id}`, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse" });
    marker.append(svgEl("path", { d: "M0 0 L10 5 L0 10 z", fill: color }));
    defs.append(marker);
  }
  svg.append(defs);
}

function drawLine(svg, [x1, y1], [x2, y2], cls, marker) {
  svg.append(svgEl("line", { x1, y1, x2, y2, class: cls, "marker-end": `url(#${svg.id}-${marker})` }));
}

function drawPath(svg, d, cls, marker) {
  svg.append(svgEl("path", { d, class: cls, "marker-end": `url(#${svg.id}-${marker})` }));
}

function edgeLabel(svg, x, y, text) {
  svg.append(svgEl("text", { x, y, "text-anchor": "middle", class: "elabel" }, text));
}

function boardLabel(edges, from, to) {
  const edge = edges.find((e) => e.from === from && e.to === to);
  return edge && edge.label ? edge.label : "";
}

function buildDiagrams(d) {
  const link = $("link-diagram"), board = $("board-diagram");
  link.replaceChildren(); board.replaceChildren();
  addMarkers(link); addMarkers(board);
  const linkX = (p) => LINK_X0 + LINK_PHASES.indexOf(p) * LINK_STEP;
  LINK_PHASES.slice(1).forEach((p, i) => {
    const x1 = linkX(LINK_PHASES[i]) + LINK_BOX.w / 2 + 4, x2 = linkX(p) - LINK_BOX.w / 2 - 4;
    drawLine(link, [x1, LINK_Y], [x2, LINK_Y], "edge bench", "arrow-bench");
  });
  const nodes = { link: {}, board: {} };
  for (const p of LINK_PHASES) nodes.link[p] = svgNode(link, p, linkX(p), LINK_Y, LINK_BOX.w, LINK_BOX.h);

  const [px, py] = BOARD_POS.PREPARE, [rx, ry] = BOARD_POS.RECORDING, [fx, fy] = BOARD_POS.FAULT;
  const pr = px + BOARD_BOX.w / 2 + 4, rl = rx - BOARD_BOX.w / 2 - 4;
  drawLine(board, [pr, py - 8], [rl, ry - 8], "edge bench", "arrow-bench");
  edgeLabel(board, (px + rx) / 2, py - 16, boardLabel(d.board_edges, "PREPARE", "RECORDING"));
  drawLine(board, [rl, ry + 8], [pr, py + 8], "edge bench back", "arrow-bench");
  edgeLabel(board, (px + rx) / 2, py + 24, boardLabel(d.board_edges, "RECORDING", "PREPARE"));
  drawPath(board, `M${fx - BOARD_BOX.w / 2 - 2} ${fy} H${px} V${py + BOARD_BOX.h / 2 + 4}`, "edge bench back", "arrow-bench");
  edgeLabel(board, (px + fx) / 2, fy - 6, boardLabel(d.board_edges, "FAULT", "PREPARE"));
  for (const name of Object.keys(BOARD_POS)) {
    const [x, y] = BOARD_POS[name];
    nodes.board[name] = svgNode(board, name, x, y, BOARD_BOX.w, BOARD_BOX.h);
  }
  board.append(svgEl("text", { x: BOARD_POS.FAULT[0], y: BOARD_POS.FAULT[1] + 36, "text-anchor": "middle", class: "caption" }, "reachable from any state"));
  diagrams = nodes;
}

function renderDiagrams(s) {
  if (diagrams === null) buildDiagrams(s.diagram);
  for (const [p, g] of Object.entries(diagrams.link)) g.classList.toggle("on", p === s.link.phase);
  for (const [name, g] of Object.entries(diagrams.board)) {
    g.classList.toggle("on", name === s.board.state);
    g.classList.toggle("pending", s.board.pending_start && name === s.board.state);
  }
}

function renderScan(s) {
  const a = s.actions, scan = s.scan;
  $("b-rescan").disabled = !a.scan.enabled;
  $("scan-info").textContent = scan.state === "scanning" ? "scanning..." : scan.scanned_host_utc ? `scanned ${new Date(scan.scanned_host_utc * 1000).toLocaleTimeString()}` : "not scanned yet";
  $("entries").replaceChildren(...scan.entries.map((e) => {
    const li = document.createElement("li");
    li.className = e.address === scan.selected ? "selected" : "";
    li.innerHTML = `<span class="target">${e.target ? "*" : ""}</span><span class="name"></span><span class="address muted"></span><span class="rssi">${e.rssi === null ? "-" : e.rssi + " dBm"}</span>`;
    li.querySelector(".name").textContent = e.name;
    li.querySelector(".address").textContent = e.address;
    li.addEventListener("click", () => run(() => post("api/select", { address: e.address })));
    return li;
  }));
  $("b-connect").disabled = !a.connect.enabled;
  $("b-disconnect").disabled = !a.disconnect.enabled;
  const reasons = [a.scan.enabled ? scan.error : a.scan.reason, a.connect.enabled ? "" : a.connect.reason, a.disconnect.enabled ? "" : a.disconnect.reason];
  $("connect-reason").textContent = [...new Set(reasons.filter(Boolean))].join("; ");
  $("flag-hint").textContent = s.flags_hint ? `run flag for the selected device: ${s.flags_hint}` : `* = name starts with ${scan.target_prefix}`;
}

function renderButtons(s) {
  for (const key of BUTTON_KEYS) {
    const a = s.actions[key], btn = $(`b-${key}`);
    const reason = a.enabled ? "" : a.reason;
    btn.disabled = !a.enabled;
    btn.title = reason;
    btn.parentElement.title = reason;
    disabledReason[key] = reason;
  }
  renderActionReason();
}

function fillRaw(s) {
  const latest = s.latest;
  document.querySelectorAll("#channels .row").forEach((row, i) => {
    let cell = row.querySelector(".raw");
    if (cell === null) {
      cell = document.createElement("div");
      cell.className = "raw";
      cell.innerHTML = '<span class="raw-count"></span><span class="raw-uv"></span>';
      row.append(cell);
    }
    cell.querySelector(".raw-count").textContent = latest ? `${latest.raw[i]} counts` : "-";
    cell.querySelector(".raw-uv").textContent = latest ? `${fmt(latest.uv[i], 2)} uV` : "-";
  });
}

function niceCeil(x) {
  if (!(x > AUTO_MIN_UV)) return AUTO_MIN_UV;
  const base = 10 ** Math.floor(Math.log10(x));
  for (const m of [1, 2, 5, 10]) if (m * base >= x) return Number((m * base).toPrecision(6));
  return Number((10 * base).toPrecision(6));
}

function percentile98Abs(values) {
  if (values.length === 0) return 0;
  const abs = values.map(Math.abs).sort((a, b) => a - b);
  return abs[Math.min(abs.length - 1, Math.floor(0.98 * abs.length))];
}

function autoRangeUv(ch, values, now) {
  const target = niceCeil(percentile98Abs(values));
  const st = autoScale[ch] || (autoScale[ch] = { uv: target, belowSince: null });
  if (target > st.uv) {
    st.uv = target;
    st.belowSince = null;
  } else if (target < st.uv * AUTO_SHRINK_RATIO) {
    if (st.belowSince === null) st.belowSince = now;
    else if (now - st.belowSince >= AUTO_SHRINK_HOLD_MS) { st.uv = target; st.belowSince = null; }
  } else {
    st.belowSince = null;
  }
  return st.uv;
}

function buildBenchRows(n) {
  const host = $("channels");
  host.replaceChildren();
  benchRows = Array.from({ length: n }, () => {
    const row = document.createElement("div");
    row.className = "row";
    row.innerHTML = '<div class="name"></div><div><span class="chip"></span></div><div><div class="metrics"></div><div class="reasons"></div></div><canvas></canvas>';
    host.append(row);
    return { name: row.querySelector(".name"), chip: row.querySelector(".chip"), metrics: row.querySelector(".metrics"), reasons: row.querySelector(".reasons"), canvas: row.querySelector("canvas") };
  });
}

function drawBenchTrace(canvas, values, rangeUv, color, windowSec, stride, fs, pairs, clipped) {
  const dpr = window.devicePixelRatio || 1;
  const w = Math.round(canvas.clientWidth * dpr), h = Math.round(canvas.clientHeight * dpr);
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  const g = canvas.getContext("2d");
  g.clearRect(0, 0, w, h);
  const left = AXIS_LEFT * dpr, top = AXIS_TOP * dpr, right = w - AXIS_RIGHT * dpr, bottom = h - AXIS_BOTTOM * dpr;
  const plotW = right - left, plotH = bottom - top, mid = top + plotH / 2;
  const xAgo = (sec) => right - (sec / windowSec) * plotW;
  const yOf = (v) => mid - Math.max(-1, Math.min(1, v / rangeUv)) * (plotH / 2);
  g.font = `${10 * dpr}px ui-monospace, Consolas, monospace`;
  g.lineWidth = dpr;
  g.strokeStyle = "#252b30";
  for (const frac of [0.5, -0.5]) { const y = mid - frac * plotH; g.beginPath(); g.moveTo(left, y); g.lineTo(right, y); g.stroke(); }
  g.strokeStyle = "#3a4046";
  g.beginPath(); g.moveTo(left, mid); g.lineTo(right, mid); g.stroke();
  g.strokeStyle = "#252b30";
  g.beginPath(); g.moveTo(left, top); g.lineTo(right, top); g.lineTo(right, bottom); g.lineTo(left, bottom); g.stroke();
  g.fillStyle = MUTED;
  g.textBaseline = "middle";
  g.textAlign = "right";
  g.fillText(`+${rangeUv} uV`, left - 4 * dpr, top + 6 * dpr);
  g.fillText("0", left - 4 * dpr, mid);
  g.fillText(`-${rangeUv} uV`, left - 4 * dpr, bottom - 6 * dpr);
  if (clipped) g.fillText("fixed, clipped", right - 4 * dpr, top + 8 * dpr);
  g.textAlign = "center";
  g.textBaseline = "top";
  const step = WINDOW_TICK_SEC[windowSec];
  let edge = Infinity;
  for (let k = 0; k * step <= windowSec + 1e-9; k++) {
    const sec = k * step, x = xAgo(sec);
    g.beginPath(); g.moveTo(x, bottom); g.lineTo(x, bottom + 3 * dpr); g.stroke();
    const text = sec === 0 ? "0 s" : `-${Number(sec.toFixed(1))} s`;
    const half = g.measureText(text).width / 2;
    if (x + half <= edge - 6 * dpr) { g.fillText(text, x, bottom + 4 * dpr); edge = x - half; }
  }
  const buckets = pairs ? values.length / 2 : values.length;
  if (buckets < 2) return;
  const xOfBucket = (j) => xAgo(((buckets - 1 - j) * stride) / fs);
  g.strokeStyle = color;
  g.lineWidth = 1.2 * dpr;
  g.beginPath();
  if (pairs) {
    for (let j = 0; j < buckets; j++) {
      const x = xOfBucket(j);
      g.moveTo(x, yOf(values[2 * j]));
      g.lineTo(x, yOf(values[2 * j + 1]));
    }
  } else {
    values.forEach((v, i) => {
      const x = xOfBucket(i);
      if (i === 0) g.moveTo(x, yOf(v)); else g.lineTo(x, yOf(v));
    });
  }
  g.stroke();
}

function fillChannels(s) {
  const d = s.display, channels = s.signal.channels;
  if (benchRows === null || benchRows.length !== channels.length) buildBenchRows(channels.length);
  const now = performance.now();
  const fixed = verticalChoice === "auto" ? null : Number(verticalChoice);
  channels.forEach((c, i) => {
    const r = benchRows[i];
    const values = d.traces[i] || [];
    const rangeUv = fixed !== null ? fixed : autoRangeUv(i, values, now);
    r.name.innerHTML = `ch ${c.ch}${c.required ? "" : " <small>(not required)</small>"}<small>±${rangeUv} uV${fixed === null ? "" : " fixed"}</small>`;
    r.chip.textContent = c.status.replace("_", " ");
    r.chip.className = `chip ${c.status}`;
    r.metrics.textContent = `RMS ${fmt(c.rms_uv)} uV\nP-P ${fmt(c.ptp_uv, 0)} uV\nline ${fmt(c.line_ratio, 2)}  sat ${fmt(c.saturated_fraction === null ? null : c.saturated_fraction * 100, 1)}%`;
    r.reasons.textContent = c.reasons.join(", ");
    drawBenchTrace(r.canvas, values, rangeUv, COLORS[c.status], d.settings.window_sec, d.stride, d.settings.sample_rate_hz, d.pairs, fixed !== null);
  });
}

function filterCaption(settings) {
  const parts = [];
  if (settings.notch_hz) parts.push(`notch ${settings.notch_hz} Hz`);
  if (settings.band !== "off") parts.push(`band ${settings.band} Hz`);
  return parts.length ? `filtered: ${parts.join(", ")}` : "raw (no filter)";
}

function syncSelect(id, value) {
  const el = $(id);
  if (document.activeElement !== el && el.value !== String(value)) el.value = String(value);
}

const RELAY_PAUSE = { sweep: "paused during sweep", "lead-off": "paused: lead-off on" };

function renderRelay(r) {
  const box = $("relay-on");
  if (document.activeElement !== box) box.checked = r.enabled;
  const parts = [`${r.host}:${r.port}`];
  if (r.enabled && r.suspended_reason) parts.push(RELAY_PAUSE[r.suspended_reason] || `paused: ${r.suspended_reason}`);
  parts.push(`sent ${r.sent}`);
  if (r.errors) parts.push(`errors ${r.errors}`);
  $("relay-caption").textContent = r.enabled ? parts.join(" · ") : `off · ${parts[0]}`;
}

function renderDisplayBar(s) {
  const st = s.display.settings;
  syncSelect("d-notch", st.notch_hz);
  syncSelect("d-band", st.band);
  syncSelect("d-window", st.window_sec);
  const streaming = s.link.phase === "streaming" || s.link.phase === "lost";
  $("filter-caption").textContent = streaming && s.signal ? filterCaption(st) : "";
}

function displayBody() {
  return { notch_hz: Number($("d-notch").value), band: $("d-band").value, window_sec: Number($("d-window").value) };
}

function renderLive(s) {
  const l = s.link, streaming = l.phase === "streaming" || l.phase === "lost";
  $("stats").innerHTML = `<span>packets <b>${l.packets}</b></span><span>rate <b>${fmt(l.rate_pps)}/s</b></span><span>CRC <b>${l.crc_fail}</b></span><span>gaps <b>${l.gaps}</b></span><span>dropped <b>${l.blocks_dropped}</b></span><span>block# <b>${l.last_counter === null ? "-" : l.last_counter}</b></span><span>last <b>${fmt(l.since_last_packet_sec, 2)} s</b> ago</span>${l.error ? `<span class="error">${l.error}</span>` : ""}`;
  $("live-off").hidden = streaming && s.signal !== null;
  $("channels").hidden = !(streaming && s.signal);
  if (!streaming || !s.signal) return;
  fillChannels(s);
  fillRaw(s);
  const recording = s.board.state === "RECORDING";
  $("imp-off").hidden = !recording;
  $("impedance").hidden = recording;
  if (recording) return;
  const imp = s.signal.impedance;
  if (!renderElectrodes(imp)) return;
  for (const svg of $("imp-diagram").querySelectorAll("svg")) svg.setAttribute("viewBox", ELECTRODE_VIEW);
  const running = imp.sweep.state === "running", total = imp.sweep.total || 1;
  $("imp-banner").hidden = !running;
  $("imp-progress").max = total;
  $("imp-progress").value = imp.sweep.done;
  const idle = imp.sweep.state === "error" ? `error: ${imp.sweep.error}` : imp.sweep.state === "aborted" ? "stopped" : "";
  $("imp-progress-text").textContent = running ? `pass ${Math.min(imp.sweep.done + 1, total)} of ${total}` : idle;
  const pc = s.precheck;
  $("imp-precheck-caption").textContent = pc ? `Saved as study pre-check at ${new Date(pc.saved_host_utc * 1000).toLocaleTimeString()}, ${pc.passed ? "passed" : "not passed"}` : "";
}

let participantShown = false;
function renderParticipant(s) {
  if (participantShown || s.participant_id === undefined) return;
  participantShown = true;
  $("b-participant").value = s.participant_id || "";
}

function render(s) {
  state = s;
  renderParticipant(s);
  renderDisplayBar(s);
  renderRelay(s.relay);
  $("sim").hidden = !s.simulated;
  document.title = s.simulated ? "Device bench [SIMULATED]" : "Device bench";
  $("h-link").textContent = s.link.phase;
  $("h-board").textContent = s.board.state + (s.board.pending_start ? " (start scheduled)" : "")
    + (s.board.leadoff_active ? " | lead-off ACTIVE" : "");
  $("h-ads").hidden = !s.board.ads_file_error;
  $("h-busy").textContent = s.busy || "-";
  $("log-file").textContent = s.log_file;
  renderDiagrams(s);
  renderScan(s);
  renderButtons(s);
  renderLive(s);
}

function appendLog(rows) {
  const host = $("log-body");
  const stick = host.scrollHeight - host.scrollTop - host.clientHeight < 30;
  for (const r of rows) {
    const div = document.createElement("div");
    div.className = r.level;
    div.dataset.source = r.source;
    div.hidden = $("log-filter").value !== "all" && $("log-filter").value !== r.source;
    const t = new Date(r.host_utc * 1000);
    const stamp = `${t.toLocaleTimeString([], { hour12: false })}.${String(t.getMilliseconds()).padStart(3, "0")}`;
    div.innerHTML = `${stamp} <span class="src"></span><span class="msg"></span>`;
    div.querySelector(".src").textContent = r.source;
    div.querySelector(".msg").textContent = `${r.event} ${r.message}`;
    host.append(div);
    lastSeq = r.seq;
  }
  while (host.children.length > logLimit) host.firstChild.remove();
  if (stick) host.scrollTop = host.scrollHeight;
}

async function pollLog() {
  if (!paused) {
    try {
      const body = await (await fetch(`api/log?after=${lastSeq}`, { cache: "no-store" })).json();
      appendLog(body.rows);
    } catch (e) { /* the state poll reports a lost app */ }
  }
  setTimeout(pollLog, 500);
}

async function pollState() {
  try {
    render(await (await fetch("api/state", { cache: "no-store" })).json());
  } catch (e) {
    $("msg").textContent = "Cannot reach the bench (is it still running?)";
  }
  setTimeout(pollState, 250);
}

$("b-rescan").addEventListener("click", () => run(() => post("api/scan")));
$("b-connect").addEventListener("click", () => run(() => post("api/connect")));
$("b-disconnect").addEventListener("click", () => {
  if (state && state.actions.disconnect.needs_choice) $("dlg-disconnect").showModal();
  else run(() => post("api/disconnect", {}));
});
$("dlg-record-yes").addEventListener("click", () => { $("dlg-record").close(); run(() => post("api/session/record", { confirm: true })); });
$("dlg-record-no").addEventListener("click", () => $("dlg-record").close());
$("dlg-stop").addEventListener("click", () => { $("dlg-disconnect").close(); run(() => post("api/disconnect", { recording_action: "stop" })); });
$("dlg-detach").addEventListener("click", () => { $("dlg-disconnect").close(); run(() => post("api/disconnect", { recording_action: "detach" })); });
$("dlg-cancel").addEventListener("click", () => $("dlg-disconnect").close());
$("log-pause").addEventListener("click", () => { paused = !paused; $("log-pause").textContent = paused ? "Resume" : "Pause"; });
$("log-filter").addEventListener("change", () => {
  const f = $("log-filter").value;
  for (const div of $("log-body").children) div.hidden = f !== "all" && f !== div.dataset.source;
});
for (const id of ["d-notch", "d-band", "d-window"]) {
  $(id).addEventListener("change", () => {
    $("msg").textContent = "";
    post("api/display", displayBody()).catch((e) => {
      $("msg").textContent = e.message;
      if (state) renderDisplayBar(state);
    });
  });
}
$("d-scale").addEventListener("change", () => { verticalChoice = $("d-scale").value; autoScale = []; });
$("b-participant-save").addEventListener("click", () => {
  $("b-participant-msg").textContent = "";
  post("api/participant", { participant_id: $("b-participant").value }).then(() => { $("b-participant-msg").textContent = "saved"; }).catch((e) => {
    $("b-participant-msg").textContent = e.message;
  });
});
$("relay-on").addEventListener("change", () => {
  $("msg").textContent = "";
  post("api/relay", { enabled: $("relay-on").checked }).catch((e) => {
    $("msg").textContent = e.message;
    if (state) renderRelay(state.relay);
  });
});
buildButtons();
pollState();
pollLog();
