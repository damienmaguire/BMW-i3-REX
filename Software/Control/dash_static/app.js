/* reme_dash front end: draws gauges, the live graph, controls and the frame
   table. All CAN decoding and safety checks happen on the server in
   reme_bench.py; this file only displays values and sends button presses. */
"use strict";

const $ = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";

// oi-dash palette
const COL = { accent: "#36c5f0", ok: "#3ddc84", warn: "#ffb020", danger: "#ff4d5e", cold: "#5b8cff", muted: "#7d8799", text: "#e6eaf2" };
const TRACE_COLOURS = ["#36c5f0", "#ffb020", "#3ddc84", "#ff6b9a", "#b38cff", "#ffe066", "#4dd0c8", "#ff8a4d", "#9ad04d", "#e0e0e0", "#5b8cff"];

let state = null;          // latest /api/state
let frames = [];           // latest frame table
let connected = false;

/* ======================= SVG dial gauge (like oi-dash DialGauge) ======================= */
const START_DEG = 225, SWEEP_DEG = 240;

function polar(r, deg) {
  const a = deg * Math.PI / 180;
  return [r * Math.cos(a), -r * Math.sin(a)];
}
// Arc path from fraction f0 to f1 along the 240 degree sweep.
function arcPath(radius, f0, f1) {
  if (f1 - f0 < 0.0005) return "";
  const a0 = START_DEG - SWEEP_DEG * f0, a1 = START_DEG - SWEEP_DEG * f1;
  const [x0, y0] = polar(radius, a0), [x1, y1] = polar(radius, a1);
  const large = (a0 - a1) > 180 ? 1 : 0;
  return "M " + x0.toFixed(2) + " " + y0.toFixed(2) + " A " + radius + " " + radius + " 0 " + large + " 1 " + x1.toFixed(2) + " " + y1.toFixed(2);
}
function el(name, attrs, text) {
  const e = document.createElementNS(SVG_NS, name);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (text !== undefined) e.textContent = text;
  return e;
}
function scaleText(v, span) {
  if (span >= 2000) return v ? (v / 1000) + "k" : "0";
  return Math.abs(v - Math.round(v)) < 1e-6 ? String(Math.round(v)) : v.toFixed(1);
}

class Gauge {
  constructor(parent, opt) {
    this.opt = Object.assign({ unit: "", vmin: 0, vmax: 100, major: 5, decimals: 0, zones: [], markerLabel: "" }, opt);
    const svg = el("svg", { viewBox: "-105 -100 210 205", class: "gauge" });
    const defs = el("defs", {});
    const g = el("radialGradient", { id: "faceGrad", cx: "50%", cy: "50%", r: "50%" });
    g.appendChild(el("stop", { offset: "0%", "stop-color": "#1b2230" }));
    g.appendChild(el("stop", { offset: "100%", "stop-color": "#11151d" }));
    defs.appendChild(g); svg.appendChild(defs);
    svg.appendChild(el("circle", { cx: 0, cy: 0, r: 96, class: "face" }));
    this.track = el("path", { d: arcPath(82, 0, 1), class: "track" }); svg.appendChild(this.track);
    for (const z of this.opt.zones) {
      svg.appendChild(el("path", { d: arcPath(90, this.frac(z[0]), this.frac(z[1])), fill: "none", stroke: COL[z[2]] || z[2], "stroke-width": 3, opacity: .8 }));
    }
    this.glow = el("path", { class: "glow" }); svg.appendChild(this.glow);
    this.arc = el("path", { class: "arc" }); svg.appendChild(this.arc);
    const span = this.opt.vmax - this.opt.vmin;
    for (let i = 0; i <= this.opt.major; i++) {
      const f = i / this.opt.major, deg = START_DEG - SWEEP_DEG * f;
      const [x1, y1] = polar(70, deg), [x2, y2] = polar(76, deg), [tx, ty] = polar(59, deg);
      svg.appendChild(el("line", { x1, y1, x2, y2, class: "tick" }));
      svg.appendChild(el("text", { x: tx, y: ty + 3, class: "scale" }, scaleText(this.opt.vmin + span * f, span)));
    }
    for (let i = 0; i <= this.opt.major * 5; i++) {
      const deg = START_DEG - SWEEP_DEG * i / (this.opt.major * 5);
      const [x1, y1] = polar(73, deg), [x2, y2] = polar(76, deg);
      svg.appendChild(el("line", { x1, y1, x2, y2, class: "minor" }));
    }
    this.marker = el("polygon", { fill: COL.warn }); svg.appendChild(this.marker);
    this.needle = el("line", { class: "needle" }); svg.appendChild(this.needle);
    this.value = el("text", { x: 0, y: 8, class: "value" }, "--"); svg.appendChild(this.value);
    this.unit = el("text", { x: 0, y: 24, class: "unit" }, this.opt.unit); svg.appendChild(this.unit);
    this.markerText = el("text", { x: 0, y: 38, class: "marker-text" }, ""); svg.appendChild(this.markerText);
    this.label = el("text", { x: 0, y: 62, class: "label", fill: COL.accent }, this.opt.label.toUpperCase()); svg.appendChild(this.label);
    this.svg = svg;
    parent.appendChild(svg);
  }
  frac(v) {
    const span = this.opt.vmax - this.opt.vmin || 1;
    return Math.min(1, Math.max(0, (v - this.opt.vmin) / span));
  }
  zoneColour(v) {
    for (const z of this.opt.zones) if (v >= z[0] && v <= z[1]) return COL[z[2]] || z[2];
    return COL.accent;
  }
  set(v, stale, marker) {
    const o = this.opt;
    if (v === null || v === undefined) {
      this.value.textContent = "--";
      this.arc.setAttribute("d", ""); this.glow.setAttribute("d", "");
      this.needle.setAttribute("visibility", "hidden");
      this.svg.classList.add("stale");
    } else {
      this.value.textContent = Number(v).toFixed(o.decimals);
      const origin = (o.vmin < 0 && o.vmax > 0) ? 0 : o.vmin;
      const f = this.frac(v), f0 = this.frac(origin);
      const d = arcPath(82, Math.min(f, f0), Math.max(f, f0));
      const colour = stale ? COL.muted : this.zoneColour(v);
      this.arc.setAttribute("d", d); this.arc.setAttribute("stroke", colour);
      this.glow.setAttribute("d", d); this.glow.setAttribute("stroke", colour);
      const deg = START_DEG - SWEEP_DEG * f;
      const [x1, y1] = polar(34, deg), [x2, y2] = polar(80, deg);
      this.needle.setAttribute("x1", x1); this.needle.setAttribute("y1", y1);
      this.needle.setAttribute("x2", x2); this.needle.setAttribute("y2", y2);
      this.needle.setAttribute("visibility", "visible");
      this.label.setAttribute("fill", colour);
      this.svg.classList.toggle("stale", !!stale);
    }
    // optional second value: amber triangle outside the ring
    if (marker !== null && marker !== undefined && o.markerLabel) {
      const deg = START_DEG - SWEEP_DEG * this.frac(marker);
      const pts = [polar(86, deg), polar(96, deg + 4.5), polar(96, deg - 4.5)].map(p => p.map(n => n.toFixed(1)).join(",")).join(" ");
      this.marker.setAttribute("points", pts);
      this.markerText.textContent = o.markerLabel + " " + Number(marker).toFixed(o.decimals);
    } else {
      this.marker.setAttribute("points", "");
      this.markerText.textContent = "";
    }
  }
}

/* ======================= panel definitions ======================= */
const gauges = {};
function buildGauges() {
  const rg = $("remeGauges"), dg = $("rdmeGauges");
  gauges.speed = new Gauge(rg, { label: "Motor speed", unit: "rpm", vmin: -6000, vmax: 6000, major: 6, zones: [[-6000, -4500, "warn"], [4500, 6000, "warn"]] });
  gauges.torque = new Gauge(rg, { label: "Actual torque", unit: "Nm", vmin: -90, vmax: 90, major: 6, decimals: 1, markerLabel: "FOC", zones: [[-90, -80, "warn"], [84, 90, "warn"]] });
  gauges.hv = new Gauge(rg, { label: "HV DC-link", unit: "V", vmin: 0, vmax: 500, major: 5, zones: [[0, 42, "ok"], [400, 500, "danger"]] });
  gauges.power = new Gauge(rg, { label: "HV power", unit: "kW", vmin: -100, vmax: 100, major: 4, decimals: 1 });
  gauges.erpm = new Gauge(dg, { label: "Engine speed", unit: "rpm", vmin: 0, vmax: 5000, major: 5, zones: [[4500, 5000, "warn"]] });
  gauges.etorque = new Gauge(dg, { label: "Engine torque", unit: "Nm", vmin: -60, vmax: 80, major: 7, decimals: 1 });
  gauges.coolant = new Gauge(dg, { label: "Coolant", unit: "°C", vmin: -20, vmax: 130, major: 5, zones: [[-20, 0, "cold"], [110, 130, "danger"]] });
}

function tile(name, value, unit) {
  return '<div class="tile"><div class="n">' + name + '</div><div class="v">' + value + (unit ? '<small>' + unit + '</small>' : '') + '</div></div>';
}
function fmt(v, d, unit) {
  if (v === null || v === undefined) return "--";
  return Number(v).toFixed(d === undefined ? 0 : d);
}
function esc(s) { return String(s === null || s === undefined ? "" : s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function staleAge(a) { return a === null || a === undefined || a > 3; }

function renderPanels(s) {
  const r = s.reme, d = s.rdme;
  gauges.speed.set(r.speed_rpm, staleAge(r.age["0A8"]));
  gauges.torque.set(r.actual_torque_nm, staleAge(r.age["0CD"]), r.foc_torque_ref_nm);
  gauges.hv.set(r.hv_v !== null ? r.hv_v : r.hv_v_0a8, staleAge(r.age["29C"]) && staleAge(r.age["0A8"]));
  gauges.power.set(r.hv_power_kw, staleAge(r.age["0A8"]));
  $("remeTiles").innerHTML =
    tile("FOC torque ref", fmt(r.foc_torque_ref_nm, 1), "Nm") +
    tile("HV current", fmt(r.hv_current_a, 1), "A") +
    tile("HV 0x29C (1 V)", fmt(r.hv_v), "V") +
    tile("HV 0x0A8 (2 V)", fmt(r.hv_v_0a8), "V") +
    tile("Stator temp", fmt(r.stator_temp_c), "°C") +
    tile("IGBT Tj1", fmt(r.igbt_tj1_c), "°C");
  const inv = $("invState");
  inv.textContent = r.inv_state === null ? "state --" : "0x" + r.inv_state.toString(16).toUpperCase() + " " + (r.inv_state_text || "");
  inv.className = "state-badge" + (r.inv_state === 5 ? " active" : (r.inv_state === 0xA || r.inv_state === 0xD ? " fault" : ""));
  const badges = [];
  badges.push('<span class="badge ' + (r.status_nibble === 0 ? "ok" : (r.status_nibble === null ? "" : "bad")) + '">0x29D status: ' +
    (r.status_nibble === null ? "--" : r.status_nibble + " " + esc(r.status_nibble_text)) + '</span>');
  for (const [n, v] of [["0x29B fault/inhibit 1", r.fault_inhibit_1], ["0x29B derating", r.derating_bits], ["0x29B fault/warn 2", r.fault_warn_2]]) {
    const bad = v && /SET|invalid/.test(v);
    badges.push('<span class="badge ' + (v ? (bad ? "bad" : "ok") : "") + '">' + n + ": " + esc(v || "--") + '</span>');
  }
  badges.push('<span class="badge ' + (r.crc_29d === "OK" ? "ok" : (r.crc_29d ? "bad" : "")) + '">0x29D CRC ' + esc(r.crc_29d || "--") + '</span>');
  $("remeBadges").innerHTML = badges.join("");

  gauges.erpm.set(d.rpm, staleAge(d.age["0A9"]));
  gauges.etorque.set(d.torque_nm, staleAge(d.age["0A9"]));
  gauges.coolant.set(d.coolant_c, staleAge(d.age["2C0"]));
  $("rdmeTiles").innerHTML =
    tile("Torque max", fmt(d.torque_max_nm, 1), "Nm") +
    tile("Torque min", fmt(d.torque_min_nm, 1), "Nm") +
    tile("Speed limit", fmt(d.speed_limit_rpm), "rpm") +
    tile("0x2EC status", esc(d.status_2ec || "--")) +
    tile("0x2B0 engine temp", esc(d.engine_temp_2b0 || "--"));
  const es = $("engState");
  es.textContent = d.engine_state === null ? "state --" : d.engine_state + " " + (d.engine_state_text || "");
  es.className = "state-badge" + (d.engine_state === 3 ? " active" : (d.engine_state === 5 ? " fault" : ""));
  const crashBad = d.crash_value === 10;
  $("rdmeBadges").innerHTML = '<span class="badge ' + (d.crash ? (crashBad ? "bad" : "ok") : "") + '">ACSM crash 0x19B: ' + esc(d.crash || "--") + '</span>';
}

/* ======================= top bar ======================= */
function renderTop(s) {
  const mp = $("modePill");
  let text = s.mode_label, cls = "pill big ";
  if (s.armed) { text = (s.source === "demo" ? "DEMO · " : "") + "TX ARMED"; cls += "armed"; }
  else if (s.source === "demo") cls += "demo";
  else if (s.source === "replay") cls += "replay";
  else cls += "listen";
  if (!s.armed && s.source !== "can") text += " · LISTEN-ONLY";
  if (s.stopping) { text += " · SAFE STOP"; }
  if (!connected) { text = "DISCONNECTED"; cls = "pill big armed"; }
  mp.textContent = text; mp.className = cls;

  for (const b of $("targetSeg").querySelectorAll("button")) b.classList.toggle("on", b.dataset.target === s.target);
  let bus = s.source === "can" ? s.channel + (s.ptcan_channel && s.target !== "reme" ? " + " + s.ptcan_channel + " (PT-CAN)" : "") : s.source.toUpperCase();
  if (s.replay_file) bus += " " + s.replay_file;
  $("busChip").textContent = "bus " + bus;
  $("kl30Chip").title = (s.bench_window || []).join("\n");

  const hp = $("hvPill"), hv = s.hv;
  const v = hv.volts === null || hv.volts === undefined ? "--" : hv.volts + " V";
  const names = { live: ">60 V LIVE", discharged: "<=42 V DISCHARGE DONE", low: "<60 V, not discharged", unknown: "HV --" };
  hp.textContent = "HV " + v + " · " + (names[hv.state] || hv.state);
  hp.className = "pill hv " + hv.state;

  $("recBtn").classList.toggle("recording", s.recording);
  $("recBtn").innerHTML = s.recording ? "&#9632; Stop rec (" + s.recorded_frames + ")" : "&#9679; Record";

  const banner = $("banner");
  if (s.bus_error) { banner.hidden = false; banner.textContent = s.bus_error + "  (the dashboard keeps retrying; demo mode works without hardware)"; }
  else banner.hidden = true;

  // show only the panels for the chosen target
  const showR = s.target !== "rdme", showD = s.target !== "reme";
  $("remePanel").classList.toggle("hidden", !showR);
  $("rdmePanel").classList.toggle("hidden", !showD);
  $("remeCtl").classList.toggle("hidden", !showR);
  $("rdmeCtl").classList.toggle("hidden", !showD);
  document.querySelector("main").classList.toggle("single", !(showR && showD));
  document.querySelector(".ctl-grid").classList.toggle("single", !(showR && showD));
}

/* ======================= controls ======================= */
const FRAME_LABELS = { "100": "0x100", "1A1": "0x1A1", "112": "0x112", "2E3": "0x2E3 (REME)", "1D0": "0x1D0", "192": "0x192", "nm": "NM", "2CA": "0x2CA", "0D9": "0x0D9" };

function renderControls(s) {
  const arm = $("armBtn");
  arm.textContent = s.armed ? "DISARM TX" : "ARM TX";
  arm.classList.toggle("armed", s.armed);
  arm.disabled = s.source === "replay";
  const as = $("armState");
  as.textContent = s.stopping ? "SAFE STOP…" : s.tx_state;
  as.className = "pill " + (s.armed ? "armed" : "listen");
  $("ctrlHint").textContent = s.armed ? "TX armed: commands are sent on the next periodic frame." :
    (s.source === "replay" ? "Replay plays a log back - transmit is disabled." : "Listen-only: press ARM TX to enable the controls.");
  $("minimalChk").checked = s.minimal;

  // frame toggles
  const keys = [];
  if (s.target !== "rdme") keys.push("100", "1A1", "112", "2E3", "1D0", "192", "nm");
  if (s.target !== "reme") { if (!keys.includes("100")) keys.push("100"); keys.push("2CA"); if (!keys.includes("1A1")) keys.push("1A1"); keys.push("0D9"); }
  const core = [];
  if (s.target !== "rdme") core.push("0AA", "1FA", "12F");
  if (s.target !== "reme") { for (const c of ["0AA", "12F", "2E3", "19B"]) if (!core.includes(c)) core.push(c); }
  let html = core.map(c => '<button class="core" title="required frame, always sent">0x' + c + ' ✓</button>').join("");
  html += keys.map(k => '<button data-frame="' + k + '" class="' + (s.frames[k] ? "on" : "") + '">' + FRAME_LABELS[k] + (s.frames[k] ? " on" : "") + '</button>').join("");
  const ft = $("frameToggles");
  if (ft.dataset.html !== html) { ft.innerHTML = html; ft.dataset.html = html; }

  const c = s.cmd, L = s.limits;
  for (const b of $("kl15Seg").querySelectorAll("button")) b.classList.toggle("on", (b.dataset.kl15 === "1") === c.kl15);
  for (const b of $("modeSeg").querySelectorAll("button")) b.classList.toggle("on", Number(b.dataset.mode) === c.mode);
  for (const b of $("engModeBtns").querySelectorAll("button")) b.classList.toggle("on", Number(b.dataset.eng) === c.eng_mode);
  for (const b of $("crashSeg").querySelectorAll("button")) b.classList.toggle("on", (b.dataset.crash === "cut") === (c.crash === 10));
  $("curEngMode").textContent = "now " + c.eng_mode;

  setLimits("poslim", 0, L.max_poslim); setLimits("neglim", -L.max_neglim, 0);
  setLimits("speed", -L.max_speed, L.max_speed); setLimits("torque", -L.max_torque, L.max_torque);
  setLimits("engspeed", 0, L.max_eng_speed); setLimits("engtorque", 0, L.max_eng_torque);
  syncSlider("poslim", c.poslim_nm); syncSlider("neglim", c.neglim_nm);
  syncSlider("speed", c.speed_rpm); syncSlider("torque", c.torque_nm);
  syncSlider("engspeed", c.eng_speed_rpm); syncSlider("engtorque", c.eng_torque_nm);
  $("curPoslim").textContent = "now " + c.poslim_nm.toFixed(1);
  $("curNeglim").textContent = "now " + c.neglim_nm.toFixed(1);
  $("curSpeed").textContent = "now " + c.speed_rpm;
  $("curTorque").textContent = "now " + c.torque_nm.toFixed(1);
  $("curEngSpeed").textContent = "now " + c.eng_speed_rpm;
  $("curEngTorque").textContent = "now " + c.eng_torque_nm.toFixed(0) + " (0x" + c.eng_torque_raw.toString(16).toUpperCase() + ")";

  const locked = !s.armed;
  for (const blk of [$("remeCtl"), $("rdmeCtl")]) blk.classList.toggle("disabled", locked);

  const w = $("speedWarn");
  w.hidden = !s.speed_warning;
  w.textContent = s.speed_warning ? "⚠ " + s.speed_warning : "";
  $("events").textContent = (s.events || []).slice().reverse().join("\n");
}
// Put the slider and number box back in step with what the server is sending
// (for example after E-STOP), unless the user is editing that row right now.
const lastSeen = {};
function syncSlider(cmd, value) {
  const row = document.querySelector('.slider-row[data-cmd="' + cmd + '"]');
  if (!row || lastSeen[cmd] === value) return;
  lastSeen[cmd] = value;
  if (row.contains(document.activeElement) && document.activeElement !== document.body && row.dataset.editing === "1") return;
  row.querySelector("input[type=range]").value = value;
  row.querySelector("input[type=number]").value = value;
}

function setLimits(cmd, lo, hi) {
  const row = document.querySelector('.slider-row[data-cmd="' + cmd + '"]');
  const rg = row.querySelector("input[type=range]"), nb = row.querySelector("input[type=number]");
  rg.min = lo; rg.max = hi; nb.min = lo; nb.max = hi;
}

/* ======================= server calls ======================= */
let toastTimer = null;
function toast(msg, ok) {
  const t = $("toast");
  t.textContent = msg; t.hidden = false; t.className = "toast" + (ok ? " ok" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, ok ? 1800 : 4500);
}
async function post(url, body) {
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    const j = await res.json();
    if (j.state) { state = j.state; renderAll(); }
    if (!j.ok) toast(j.error || "Request refused");
    return j.ok;
  } catch (e) {
    toast("Dashboard server not reachable");
    return false;
  }
}
const control = (body) => post("/api/control", body);

function wireControls() {
  $("estopBtn").onclick = () => post("/api/estop", {});
  $("armBtn").onclick = () => {
    if (!state) return;
    if (state.armed) { control({ action: "arm", on: false }); return; }
    const what = state.source === "demo" ? "SIMULATED demo bench (no hardware)" : "the CAN bus " + state.channel;
    if (confirm("Arm transmit?\n\nThe dashboard will start sending the periodic frames to " + what +
                " with safe idle values (mode 0, 0 Nm, 0 rpm).\n\nMake sure the bench is safe and HV is treated as live.")) {
      control({ action: "arm", on: true, confirm: true });
    }
  };
  for (const b of $("targetSeg").querySelectorAll("button")) b.onclick = () => control({ action: "target", value: b.dataset.target });
  $("minimalChk").onchange = (e) => control({ action: "minimal", on: e.target.checked });
  $("frameToggles").onclick = (e) => {
    const b = e.target.closest("button[data-frame]");
    if (b && state) control({ action: "frame", id: b.dataset.frame, on: !state.frames[b.dataset.frame] });
  };
  for (const b of $("kl15Seg").querySelectorAll("button")) b.onclick = () => control({ action: "kl15", on: b.dataset.kl15 === "1" });
  for (const b of $("modeSeg").querySelectorAll("button")) b.onclick = () => control({ action: "mode", value: Number(b.dataset.mode), unlock: $("modeUnlock").checked });
  for (const b of $("engModeBtns").querySelectorAll("button")) b.onclick = () => control({ action: "engmode", value: Number(b.dataset.eng), unlock: $("engUnlock").checked });
  for (const b of $("crashSeg").querySelectorAll("button")) b.onclick = () => control({ action: "crash", value: b.dataset.crash });

  for (const row of document.querySelectorAll(".slider-row")) {
    const rg = row.querySelector("input[type=range]"), nb = row.querySelector("input[type=number]");
    rg.oninput = () => { nb.value = rg.value; row.dataset.editing = "1"; };
    nb.oninput = () => { rg.value = nb.value; row.dataset.editing = "1"; };
    row.querySelector(".set").addEventListener("click", () => { row.dataset.editing = "0"; });
    row.querySelector(".set").onclick = () => control({ action: row.dataset.cmd, value: Number(nb.value) });
    nb.onkeydown = (e) => { if (e.key === "Enter") control({ action: row.dataset.cmd, value: Number(nb.value) }); };
  }
  $("recBtn").onclick = () => post("/api/record", { on: !(state && state.recording) });
  $("exportBtn").onclick = () => { window.location.href = "/api/export.csv"; };
  // keyboard shortcut: Escape = E-STOP
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") post("/api/estop", {}); });
}

/* ======================= live graph ======================= */
const TRACES = [
  // minSpan: smallest vertical range used for auto-scaling, so small noise
  // (e.g. +/-0.1 Nm) is not stretched into a full-height square wave.
  { key: "speed", name: "Motor speed (rpm)", on: true, minSpan: 500 },
  { key: "torque", name: "Actual torque (Nm)", on: true, minSpan: 10 },
  { key: "foc_torque", name: "FOC ref torque (Nm)", on: false, minSpan: 10 },
  { key: "hv_v", name: "HV voltage (V)", on: true, minSpan: 100 },
  { key: "hv_a", name: "HV current (A)", on: false, minSpan: 10 },
  { key: "hv_kw", name: "HV power (kW)", on: false, minSpan: 5 },
  { key: "stator_c", name: "Stator temp (°C)", on: false, minSpan: 20 },
  { key: "igbt_c", name: "IGBT Tj1 (°C)", on: false, minSpan: 20 },
  { key: "eng_rpm", name: "Engine RPM", on: true, minSpan: 1000 },
  { key: "eng_torque", name: "Engine torque (Nm)", on: false, minSpan: 10 },
  { key: "coolant_c", name: "Coolant (°C)", on: false, minSpan: 20 },
];
TRACES.forEach((t, i) => { t.colour = TRACE_COLOURS[i % TRACE_COLOURS.length]; });
let histKeys = [], histRows = [], paused = false, frozenRows = null, windowS = 30;

function buildTracePicker() {
  $("tracePicker").innerHTML = TRACES.map((t, i) =>
    '<label class="' + (t.on ? "on" : "") + '" data-i="' + i + '"><input type="checkbox" ' + (t.on ? "checked" : "") + '>' +
    '<span style="color:' + t.colour + '">&#9632;</span> ' + t.name + '</label>').join("");
  $("tracePicker").onclick = (e) => {
    const lab = e.target.closest("label");
    if (!lab) return;
    e.preventDefault();
    const t = TRACES[Number(lab.dataset.i)];
    t.on = !t.on; lab.classList.toggle("on", t.on);
    drawGraph();
  };
  $("winSel").onchange = async (e) => { windowS = Number(e.target.value); await loadHistory(); drawGraph(); };
  $("pauseBtn").onclick = () => {
    paused = !paused;
    frozenRows = paused ? histRows.slice() : null;
    $("pauseBtn").textContent = paused ? "Resume" : "Pause";
    drawGraph();
  };
}
async function loadHistory() {
  try {
    const j = await (await fetch("/api/history?seconds=" + Math.max(windowS, 30))).json();
    histKeys = j.keys; histRows = j.rows;
  } catch (e) { /* server gone; keep old data */ }
}

function drawGraph() {
  const cv = $("graph"), ctx = cv.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== W * dpr || cv.height !== H * dpr) { cv.width = W * dpr; cv.height = H * dpr; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  const rows = paused && frozenRows ? frozenRows : histRows;
  const left = 8, right = 8, top = 10, bottom = 20;
  const pw = W - left - right, ph = H - top - bottom;
  const tEnd = rows.length ? rows[rows.length - 1][0] : 0;
  const tStart = tEnd - windowS;

  // grid: vertical lines every window/6 s, horizontal quarters
  ctx.strokeStyle = "rgba(125,135,153,0.15)"; ctx.lineWidth = 1;
  ctx.fillStyle = COL.muted; ctx.font = "10px sans-serif"; ctx.textAlign = "center";
  for (let i = 0; i <= 6; i++) {
    const x = left + pw * i / 6;
    ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, top + ph); ctx.stroke();
    ctx.fillText("-" + Math.round(windowS * (6 - i) / 6) + " s", x, H - 6);
  }
  for (let i = 0; i <= 4; i++) {
    const y = top + ph * i / 4;
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(left + pw, y); ctx.stroke();
  }

  const legend = [];
  for (const t of TRACES) {
    if (!t.on) continue;
    const idx = histKeys.indexOf(t.key);
    if (idx < 0) continue;
    // each trace is scaled to its own min/max inside the window (with padding)
    let lo = Infinity, hi = -Infinity;
    for (const r of rows) {
      if (r[0] < tStart || r[idx] === null) continue;
      lo = Math.min(lo, r[idx]); hi = Math.max(hi, r[idx]);
    }
    if (lo === Infinity) { legend.push('<span><i style="background:' + t.colour + '"></i>' + t.name + ': --</span>'); continue; }
    // widen very small ranges around their middle
    if (hi - lo < t.minSpan) { const mid = (hi + lo) / 2; lo = mid - t.minSpan / 2; hi = mid + t.minSpan / 2; }
    const pad = (hi - lo) * 0.1; lo -= pad; hi += pad;
    ctx.strokeStyle = t.colour; ctx.lineWidth = 1.6; ctx.beginPath();
    let pen = false, last = null;
    for (const r of rows) {
      if (r[0] < tStart) continue;
      const v = r[idx];
      if (v === null) { pen = false; continue; }
      const x = left + pw * (r[0] - tStart) / windowS;
      const y = top + ph * (1 - (v - lo) / (hi - lo));
      if (!pen) { ctx.moveTo(x, y); pen = true; } else ctx.lineTo(x, y);
      last = v;
    }
    ctx.stroke();
    legend.push('<span><i style="background:' + t.colour + '"></i>' + t.name + ': <b style="color:' + COL.text + '">' +
      (last === null ? "--" : Number(last).toFixed(Math.abs(last) < 100 ? 1 : 0)) + '</b></span>');
  }
  $("legend").innerHTML = legend.join("") + (paused ? ' <span style="color:' + COL.warn + '">PAUSED</span>' : "");
}

/* ======================= frame table ======================= */
function renderFrames() {
  const tb = $("frameTable").querySelector("tbody");
  tb.innerHTML = frames.map(f => {
    const crcCls = f.crc === "OK" ? "crc-ok" : (String(f.crc).startsWith("BAD") ? "crc-bad" : "");
    return '<tr class="' + (f.age > 3 ? "stale" : "") + '"><td class="mono">0x' + f.id + '</td><td class="dir-' + f.dir.toLowerCase() + '">' + f.dir +
      '</td><td>' + f.hz.toFixed(1) + '</td><td>' + f.count + '</td><td>' + f.age.toFixed(1) + '</td><td>' + f.dlc + '</td><td class="data">' + esc(f.data) +
      '</td><td class="' + crcCls + '">' + esc(f.crc) + (f.crc_bad ? " (" + f.crc_bad + " bad)" : "") + '</td><td>' + (f.alive_err === null ? "-" : f.alive_err) +
      '</td><td>' + esc(f.name) + '</td><td>' + esc(f.decoded) + '</td></tr>';
  }).join("");
  $("frameCount").textContent = frames.length + " ID/direction rows";
}

/* ======================= main loop ======================= */
function renderAll() {
  if (!state) return;
  renderTop(state); renderPanels(state); renderControls(state);
}

function connect() {
  // Polling (plain HTTP requests a few times a second). The server also offers
  // a Server-Sent Events stream at /api/stream, but polling keeps the page
  // simple and works in every browser.
  const pollState = async () => {
    try { state = await (await fetch("/api/state")).json(); connected = true; }
    catch (e) { connected = false; }
    renderAll();
  };
  const pollFrames = async () => {
    try { frames = (await (await fetch("/api/frames")).json()).frames; renderFrames(); } catch (e) { /* ignore */ }
  };
  pollState(); pollFrames();
  setInterval(pollState, 200);
  setInterval(pollFrames, 1000);
}

buildGauges();
buildTracePicker();
wireControls();
connect();
loadHistory();
setInterval(async () => { if (!paused) { await loadHistory(); drawGraph(); } }, 250);
window.addEventListener("resize", drawGraph);
