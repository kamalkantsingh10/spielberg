// Spielberg monitor: polls /api/monitor every 500 ms, one tile per camera. Read-only except
// confirming or cancelling a keypad stop (the stop modal).
"use strict";

const POLL_MS = 500;
const STALE_S = 3;
const tiles = new Map(); // node_id -> {el, img, shownSeq, loading}
let screenTile = null; // the screen pseudo-device: no preview, keypad-only
const TOTAL_STATES = new Set(["armed", "recording", "paused"]); // tiles show "session MM:SS total"

const $ = (id) => document.getElementById(id);

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function mmss(s) {
  if (s === null || s === undefined) return "";
  s = Math.floor(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(sec)}` : `${pad(m)}:${pad(sec)}`;
}

function bytes(n) {
  if (n === null || n === undefined) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return `${n.toFixed(i >= 3 ? 1 : 0)} ${units[i]}`;
}

function formatText(f) {
  if (!f) return "format —";
  return `${f.width}×${f.height} · ${Number(f.fps).toFixed(f.fps % 1 ? 2 : 0)} fps · ${String(f.codec).toUpperCase()}`;
}

function zoomText(z) {
  if (z === null || z === undefined) return "zoom —";
  return `${Number(z).toFixed(z % 1 ? 1 : 0)}×`;
}

function makeTile(d) {
  const t = {};
  t.el = el("section", "tile");
  const head = el("div", "tile-head");
  t.label = el("span", "label");
  t.model = el("span", "model");
  t.conn = el("span", "conn");
  head.append(t.label, t.model, t.conn);

  const view = el("div", "view");
  t.noframe = el("span", "noframe", "no preview yet");
  t.img = el("img");
  t.img.alt = `${d.label} preview`;
  t.img.hidden = true;
  t.rec = el("div", "rec");
  t.rec.hidden = true;
  t.age = el("div", "age");
  view.append(t.noframe, t.img, t.rec, t.age);
  t.img.addEventListener("load", () => { t.loading = false; t.img.hidden = false; t.noframe.hidden = true; });
  // A failed load is retried on the next poll (even if the seq hasn't moved).
  t.img.addEventListener("error", () => { t.loading = false; t.shownSeq = 0; });

  const body = el("div", "body");
  const r1 = el("div", "row");
  t.clip = el("span", "clip");
  r1.append(el("span", "k", "clip"), t.clip);
  const r2 = el("div", "row");
  t.format = el("span", "mono");
  t.zoom = el("span", "mono");
  t.locks = el("span", "row");
  r2.append(el("span", "k", "camera"), t.format, t.zoom, t.locks);
  t.uploadRow = el("div", "row");
  t.uploadText = el("span", "mono");
  t.bar = el("div", "bar");
  t.barFill = el("div");
  t.bar.append(t.barFill);
  t.uploadRow.append(el("span", "k", "upload"), t.bar, t.uploadText);
  const r4 = el("div", "row health");
  t.health = el("span", "mono");
  r4.append(el("span", "k", "health"), t.health);
  t.total = el("div", "session-total mono");
  body.append(r1, t.total, r2, t.uploadRow, r4);

  t.el.append(head, view, body);
  t.shownSeq = 0;
  t.loading = false;
  return t;
}

function stem(file) {
  return String(file || "").replace(/\.[^.]+$/, "");
}

function updateTotal(t, session) {
  const show = session && TOTAL_STATES.has(session.state);
  t.total.hidden = !show;
  t.total.textContent = show ? `session ${mmss(session.elapsed_s)} total` : "";
}

function updateTile(t, d, session) {
  t.el.classList.toggle("offline", !d.connected);
  t.el.classList.toggle("recording", !!d.recording);
  t.label.textContent = d.label;
  t.img.alt = `${d.label} preview`;
  t.model.textContent = d.model || "";
  t.conn.textContent = d.connected ? "connected" : "offline";
  t.conn.className = "conn " + (d.connected ? "on" : "off");

  // Preview: load a newer frame only when the previous load finished.
  const f = d.frame;
  if (f && f.seq !== t.shownSeq && !t.loading) {
    t.loading = true;
    t.shownSeq = f.seq;
    t.img.src = `/frame/${encodeURIComponent(d.node_id)}.jpg?seq=${f.seq}`;
  }
  if (d.preview_error) {
    t.age.hidden = false;
    t.age.className = "age stale";
    t.age.textContent = `preview unavailable: ${d.preview_error}`;
  } else if (f) {
    const stale = f.age_s >= STALE_S;
    t.age.hidden = false;
    t.age.className = "age" + (stale ? " stale" : "");
    t.age.textContent = stale ? `frame ${Math.round(f.age_s)} s old` : (d.previewing ? "live" : `${f.age_s.toFixed(1)} s`);
  } else {
    t.age.hidden = !d.connected;
    t.age.className = "age";
    t.age.textContent = "waiting for preview";
  }

  if (d.recording) {
    t.rec.hidden = false;
    t.rec.replaceChildren(document.createTextNode("● REC"),
      el("span", "mono", `${stem(d.recording.file)} · ${mmss(d.recording.elapsed_s)}`));
    t.clip.className = "clip live";
    t.clip.textContent = `● ${d.recording.file}  ${mmss(d.recording.elapsed_s)}`;
  } else {
    t.rec.hidden = true;
    t.clip.className = "clip idle";
    t.clip.textContent = "idle";
  }

  const s = d.settings || {};
  t.format.textContent = formatText(s.format);
  t.zoom.textContent = zoomText(s.zoom);
  const locks = s.locks || {};
  const badges = [["focus", "AF-L"], ["exposure", "AE-L"], ["white_balance", "AWB-L"]]
    .filter(([k]) => locks[k]).map(([, text]) => el("span", "badge", text));
  t.locks.replaceChildren(...badges);

  const u = d.upload;
  t.uploadRow.hidden = !u;
  if (u) {
    const pct = u.bytes_total > 0 ? Math.min(100, (100 * u.bytes_done) / u.bytes_total) : (u.files_total ? 100 * u.files_done / u.files_total : 0);
    t.barFill.style.width = `${pct.toFixed(1)}%`;
    t.uploadText.textContent = `${u.files_done}/${u.files_total} files · ${pct.toFixed(0)}%`;
  }

  updateTotal(t, session);
  updateHealth(t, d.health || {});
}

const HOT = new Set(["serious", "critical"]);
const WARN_TEXT = { STORAGE_LOW: "storage low", BATTERY_LOW: "battery low", SIGNING_EXPIRING: "app expiring" };

// Health line: battery % (⚡ charging), free GB, heat state (nominal shown as normal); a badge per warning.
function updateHealth(t, h) {
  const parts = [];
  if (h.battery_pct != null) parts.push(`battery ${Math.round(h.battery_pct)} %${h.charging ? " ⚡" : ""}`);
  if (h.free_bytes != null) parts.push(`${bytes(h.free_bytes)} free`);
  if (h.thermal_state) parts.push(`heat ${h.thermal_state === "nominal" ? "normal" : h.thermal_state}`);
  const text = el("span", "mono", parts.length ? parts.join(" · ") : "—");
  if (h.age_s != null) text.title = `reported ${Math.round(h.age_s)} s ago` + (h.audio_route ? ` · mic ${h.audio_route}` : "");
  const badges = (h.warnings || []).map((c) => el("span", "badge", WARN_TEXT[c] || c));
  t.health.replaceChildren(text, ...badges);
  t.el.classList.toggle("warning", badges.length > 0 || HOT.has(h.thermal_state));
}

function makeScreenTile() {
  const t = {};
  t.el = el("section", "tile screen");
  const head = el("div", "tile-head");
  t.label = el("span", "label", "screen");
  t.model = el("span", "model", "keypad key 2");
  t.conn = el("span", "conn");
  head.append(t.label, t.model, t.conn);
  const view = el("div", "view screen-view");
  t.note = el("span", "noframe", "no preview");
  t.rec = el("div", "rec");
  t.rec.hidden = true;
  view.append(t.note, t.rec);
  const body = el("div", "body");
  const r1 = el("div", "row");
  t.clip = el("span", "clip");
  r1.append(el("span", "k", "clip"), t.clip);
  const r2 = el("div", "row");
  t.format = el("span", "mono");
  r2.append(el("span", "k", "screen"), t.format);
  t.total = el("div", "session-total mono");
  body.append(r1, t.total, r2);
  t.el.append(head, view, body);
  return t;
}

function updateScreenTile(t, sc, session) {
  const available = sc.state !== "unavailable";
  t.el.classList.toggle("offline", !available);
  t.el.classList.toggle("recording", !!sc.recording);
  t.conn.textContent = !available ? "unavailable" : (sc.screen_on ? "screen on" : "screen off");
  t.conn.className = "conn " + (available && sc.screen_on ? "on" : "off");
  if (!available) t.note.textContent = `unavailable: ${sc.reason || "no recorder"}`;
  else if (sc.error) t.note.textContent = `error: ${sc.error}`;
  else t.note.textContent = "no preview";
  if (sc.recording) {
    t.rec.hidden = false;
    t.rec.replaceChildren(document.createTextNode("● REC"),
      el("span", "mono", `${stem(sc.recording.file) || sc.recording.clip} · ${mmss(sc.recording.elapsed_s)}`));
    t.clip.className = "clip live";
    t.clip.textContent = `● ${sc.recording.file || sc.recording.clip}  ${mmss(sc.recording.elapsed_s)}`;
  } else {
    t.rec.hidden = true;
    t.clip.className = "clip idle";
    t.clip.textContent = sc.screen_on ? "idle (records while the session records)" : "idle";
  }
  const codec = sc.codec ? String(sc.codec).toUpperCase() : "—";
  updateTotal(t, session);
  t.format.textContent = `${sc.fps || "—"} fps · ${codec}${sc.container ? " · " + sc.container : ""}`;
}

function renderHeader(data) {
  const s = data.session;
  const state = $("session-state");
  if (s) {
    state.textContent = s.state;
    state.className = `state state-${s.state}`;
    $("session-id").textContent = s.session_id;
    $("session-elapsed").textContent = mmss(s.elapsed_s);
    $("markers").replaceChildren(...s.markers.map((m) => {
      const li = el("li");
      li.title = m.text;
      li.append(el("span", "mono", mmss(m.at_s)), document.createTextNode(m.text));
      return li;
    }));
  } else {
    state.textContent = "no session";
    state.className = "state state-none";
    $("session-id").textContent = "";
    $("session-elapsed").textContent = "";
    $("markers").replaceChildren();
  }
  const kp = data.hub.keypad;
  $("keypad").textContent = kp && kp.connected ? "keypad connected" : "keypad disconnected";
  $("keypad").className = "conn " + (kp && kp.connected ? "on" : "off");
  $("keypad").title = kp ? kp.detail || "" : "";
  const disk = data.hub.disk;
  const low = (data.hub.disk_warnings || []).length > 0;
  $("disk").textContent = (disk ? `hub disk ${bytes(disk.free_bytes)} free` : "hub disk —") + (low ? " · LOW" : "");
  $("disk").className = "mono" + (low ? " warn-text" : "");
  $("disk").title = disk ? disk.path : "";
}

function render(data) {
  renderHeader(data);
  const grid = $("grid");
  const seen = new Set();
  for (const d of data.devices) {
    seen.add(d.node_id);
    let t = tiles.get(d.node_id);
    if (!t) {
      t = makeTile(d);
      tiles.set(d.node_id, t);
      grid.append(t.el);
    }
    updateTile(t, d, data.session);
  }
  for (const [id, t] of tiles) {
    if (!seen.has(id)) { t.el.remove(); tiles.delete(id); }
  }
  if (data.screen) {
    if (!screenTile) screenTile = makeScreenTile();
    if (grid.lastElementChild !== screenTile.el) grid.append(screenTile.el); // last, after the cameras
    updateScreenTile(screenTile, data.screen, data.session);
  }
  $("empty").hidden = data.devices.length > 0 || !!data.screen;
  renderLog(data);
  renderStop(data.stop_pending);
}

// A keypad stop waiting for its confirmation: the big modal with a countdown. Confirm / Cancel
// are the page's only control actions.
function renderStop(p) {
  $("stop-modal").hidden = !p;
  if (p) $("stop-left").textContent = String(Math.ceil(p.seconds_left));
  else $("stop-error").textContent = "";
}

async function stopAction(path) {
  $("stop-error").textContent = "";
  try {
    const resp = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json", "X-Spielberg": "1" },
                                     body: "{}", signal: AbortSignal.timeout(15000) });
    if (resp.status === 409) { $("stop-modal").hidden = true; return; } // lapsed or already handled
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    $("stop-modal").hidden = true;
  } catch (e) {
    $("stop-error").textContent = `failed: ${e.message || e.name}`;
  }
}

$("stop-confirm").addEventListener("click", () => stopAction("/api/confirm-stop"));
$("stop-cancel").addEventListener("click", () => stopAction("/api/cancel-stop"));

// Session log: the latest timeline.txt lines, newest at the bottom. Follows new lines unless
// the reader scrolled up.
function renderLog(data) {
  const lines = data.timeline || [];
  $("log-panel").hidden = !data.session;
  $("log-session").textContent = data.session ? `${data.session.session_id} · timeline.txt` : "";
  const log = $("log");
  const text = lines.join("\n");
  if (log.textContent === text) return;
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  log.textContent = text;
  if (atBottom) log.scrollTop = log.scrollHeight;
}

// A failed or slow poll: everything on screen is stale. Tiles dim and the REC timers visibly
// freeze (greyed) until the hub answers again.
function setStale(stale, why) {
  document.body.classList.toggle("stale", stale);
  $("stale").hidden = !stale;
  $("stale").textContent = stale ? `stale: hub not answering (${why}); timers frozen` : "";
}

async function poll() {
  try {
    const resp = await fetch("/api/monitor", { cache: "no-store", signal: AbortSignal.timeout(2000) });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    render(await resp.json());
    setStale(false);
  } catch (e) {
    setStale(true, e.name === "TimeoutError" ? "timeout" : e.message || "error");
  } finally {
    setTimeout(poll, POLL_MS);
  }
}

poll();
