// The live printer view of the Printers section.
import { api, S as hub, hubError, needCode, theCode, unlockToShow, hubText } from "./setup_core.js";
import { hubCanExport } from "./setup_history.js";
import { createSlotActions } from "./setup_printer_live_slots.js";

const SW = globalThis.SW;
const POLL_MS = 2000;
const ACTIVE = ["RUNNING", "PAUSE", "PREPARE", "SLICING"];
const UP = ["connected", "unknown_model"];
const plFIX = { offline: "printers_fix_offline", wrong_code: "printers_fix_wrong_code", needs_developer_mode: "printers_fix_developer_mode",
  cert_changed: "printers_fix_cert_changed", unauthorized: "printers_fix_unauthorized", klippy_not_ready: "printers_fix_klippy" };
const JOB = { RUNNING: ["printer_state_printing", "info", "s-diamond"], PAUSE: ["printer_state_paused", "warn", "s-triangle"],
  FINISH: ["printer_state_finished", "ok", "s-filled"], FAILED: ["printer_state_failed", "bad", "s-octagon"],
  PREPARE: ["printer_state_preparing", "info", "s-diamond"], SLICING: ["printer_state_preparing", "info", "s-diamond"] };
const JOB_WORD = { RUNNING: "printer_job_printing", PAUSE: "printer_job_paused", FINISH: "printer_job_finished", FAILED: "printer_job_failed",
  PREPARE: "printer_job_preparing", SLICING: "printer_job_slicing", IDLE: "printer_job_idle" };
const DONE = { pause: "printer_result_paused", resume: "printer_resumed_line", stop: "printer_stopped_line", light_on: "printer_light_on_line",
  light_off: "printer_result_light_off" };

const t = (key, vars) => SW.t(key, vars);
const hx = (...args) => SW.h(...args);
const plE = (tag, cls, ...kids) => hx(tag, { class: cls }, ...kids);
const enc = encodeURIComponent;
const plnum = (v) => (v == null || v === "" || Number.isNaN(Number(v)) ? "–" : String(Math.round(Number(v))));
const timeLeft = (min) => (!min || min < 1 ? "" : min >= 60 ? t("printer_time_hours", { hours: Math.floor(min / 60), minutes: min % 60 }) : t("printer_time_minutes", { minutes: min }));
const clockOf = (iso) => { const d = new Date(iso); return Number.isNaN(d.getTime()) ? "" : `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; };
const plsentence = (kind, shape, text) => plE("span", "status status--" + kind, SW.shape(shape), text);

// A row drawn while the page is locked has a stand-in serial, which no route knows: its panel asks for nothing and says to unlock.
// The list the unlock reads draws the printer's own panel; a phone's open sheet stays, so the panel in it gives way to that one there.
const standIn = (serial) => /^locked-\d+$/.test(serial || "");
function lockedPanel(p) {
  const root = hx("section", { class: "plive", "aria-label": t("live_head") },
    plE("div", "plive__locked", plE("p", "muted", t("live_locked"), " ", unlockToShow())));
  let own = null;                                        // the panel that took this one's place in a sheet
  const stopWaiting = () => document.removeEventListener("sw:state-printers", onList);
  function onList() {
    const known = ((hub.printers && hub.printers.list) || []).find((x) => x.serial_hash === p.serial_hash && !standIn(x.serial));
    if (!root.isConnected) stopWaiting();
    if (!known || !root.closest("dialog[open]")) return; // the redrawn list has its own panel
    stopWaiting(); own = printerLive(known); root.replaceWith(own);
  }
  document.addEventListener("sw:state-printers", onList);
  root.standIn = true;                                   // the list neither moves nor stops it: it may be in a sheet, and runs nothing
  root.stop = () => { stopWaiting(); if (own) own.stop(); };
  return root;
}

export function printerLive(p, ctx = {}) {
  if (standIn(p.serial)) return lockedPanel(p);
  const extension = !!p.family && !["bambu", "klipper"].includes(p.family);
  const path = (what) => (ctx.path ? ctx.path(what) : `printers/${enc(p.serial)}/${what}`);
  const call = ctx.api || api;
  const S = { live: null, usage: null, sig: {}, ctl: "", camOn: false, camOpen: false, hls: null, busy: false, pollErr: false, timer: 0, tries: 0, seen: false, wasActive: false,
    noLight: false, results: new Map(), undone: new Map() };
  const head = plE("div", "plive__state"), job = plE("div", "plive__job"), bar = SW.progress({ value: 0, name: t("printer_progress_name") });
  const pct = plE("span", "plive__pct mono"), prog = plE("div", "plive__prog", bar, pct), detail = plE("p", "plive__detail muted"), temps = plE("p", "plive__temps mono");
  const alerts = plE("div", "plive__alerts"), notes = plE("div", "plive__notes"), msg = hx("p", { class: "result plive__msg", role: "status" });
  const locked = plE("div", "plive__locked"), controls = plE("div", "plive__controls actions");
  const camBtn = SW.btn(t("printer_camera_show"), { icon: "camera", action: "camera", run: () => cameraToggle() });
  const loadAnyBtn = SW.btn(t("live_load_any"), { action: "load-any", run: () => slots.runLoadAny(loadAnyBtn) });
  const camBox = hx("div", { class: "plive__cam", hidden: true });
  const autoNotice = hx("div", { class: "result result--block plive__autonotice", role: "status" });
  const units = plE("div", "plive__units"), usageBox = plE("div", "plive__log"), usageMsg = hx("p", { class: "result", role: "status" });

  async function downloadUsage(days) {
    const sent = SW.heldGrant();
    const r = await fetch(`/setup/api/export/usage.csv?printer=${enc(p.serial)}&days=${days}`, { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
    if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
    const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
    const url = URL.createObjectURL(await r.blob()), a = hx("a", { href: url, download: m ? m[1] : "usage.csv" });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  function usageMenu() {
    if (!hubCanExport("usage")) return null;
    const more = SW.iconBtn("more", t("live_usage_more"), { cls: "plive__usagemore" });
    SW.menu(more, () => [{ heading: t("live_download_csv") }, ...[7, 30, 365].map((days) => ({
      label: t("activity_csv_" + days), icon: "download", action: "download-csv-" + days,
      run: () => needCode(async () => { try { await downloadUsage(days); } catch (e) { if (e.locked) throw e; SW.toast(t("live_csv_failed", { reason: hubText(e.message) }), "bad"); } }),
    }))], { label: t("live_usage_more") });
    return plE("div", "actions plive__usagebar", more);
  }
  const titled = (key, ...kids) => { const id = SW.uid("pl"); return hx("section", { class: "plive__group", "aria-labelledby": id }, hx("h3", { class: "plive__title", id }, t(key)), ...kids); };
  const slotGroup = titled("live_slots", autoNotice, units);
  slotGroup.hidden = extension;
  const root = hx("section", { class: "plive", "aria-label": t("live_head"), data: { printer: p.serial != null ? "live" : null } },
    locked, plE("div", "plive__camrow", head, loadAnyBtn), job, prog, detail, temps, alerts, notes, controls, msg, plE("div", "plive__camrow", camBtn), camBox,
    slotGroup,
    extension ? null : titled("printer_usage_title", usageMenu(), usageBox, usageMsg));
  prog.hidden = detail.hidden = temps.hidden = true; camBtn.hidden = true; loadAnyBtn.hidden = true;

  const up = () => !!S.live && UP.includes(S.live.state);
  const gcode = () => (S.live && S.live.status && S.live.status.gcode_state) || "";
  const active = () => up() && ACTIVE.includes(gcode());
  const printerName = () => p.name || (S.live && S.live.name) || p.serial || "";
  const autoState = () => (S.live && ((S.live.status && S.live.status.auto) || S.live.auto)) || null;
  const canAuto = () => !!(S.live && ((S.live.status && S.live.status.auto_possible) || S.live.auto_possible));
  const post = (what, body) => call(path(what), { ...body, code: theCode() });
  const unlocked = (run) => needCode(run);

  function paintState() {
    const L = S.live, s = (L && L.status) || {}, st = L ? L.state : "";
    if (!L) { head.replaceChildren(plE("span", "muted", t("printer_waiting"))); return; }
    const word = st === "offline" ? SW.status("offline") : up() ? SW.status("connected") : SW.status("needs_look");
    head.replaceChildren(word, ...(!up() ? [plE("span", "muted", plFIX[st] ? t(plFIX[st]) : String(st).replace(/_/g, " "))] : []));
    const g = gcode(), jt = up() && g ? JOB[g] : null;
    job.replaceChildren(...(up() && g ? [jt ? plsentence(jt[1], jt[2], s.job ? t(jt[0], { job: s.job }) : t(JOB_WORD[g])) : plE("span", "muted", t(JOB_WORD[g] || "printer_job_idle"))] : []));
    const live = active(); prog.hidden = !live;
    if (live) { const pc = Math.max(0, Math.min(100, Number(s.percent) || 0)); SW.setProgress(bar, pc / 100, t("printer_percent", { percent: pc })); pct.textContent = t("printer_percent", { percent: pc }); }
    const left = timeLeft(s.remaining_min), clock = s.eta ? clockOf(s.eta) : "", layer = s.total_layers ? t("printer_progress_layer", { layer: s.layer ?? "?", layers: s.total_layers }) : "";
    detail.textContent = live ? [layer, left ? t("printer_progress_left", { time: left }) : "", clock ? t("printer_progress_done", { clock }) : "", s.stage].filter(Boolean).join(" · ") : "";
    detail.hidden = !detail.textContent;
    const tp = s.temps || {}, lines = [];
    (tp.nozzle || []).forEach((n, i) => lines.push(t(tp.nozzle.length > 1 ? "printer_temp_nozzle_n" : "printer_temp_nozzle", { n: i + 1, now: plnum(n.current), target: plnum(n.target) })));
    if (tp.bed) lines.push(t("printer_temp_bed", { now: plnum(tp.bed.current), target: plnum(tp.bed.target) }));
    if (tp.chamber) lines.push(t("printer_temp_chamber", { now: plnum(tp.chamber.current) }));
    temps.textContent = up() ? lines.join(" · ") : ""; temps.hidden = !temps.textContent;
    const hms = s.hms || [], err = s.print_error;
    alerts.replaceChildren(...(up() ? [...hms.map((x) => plsentence("bad", "s-octagon", x.text || t("printer_alert_code", { code: x.code }))),
      ...(err && !hms.length ? [plsentence("bad", "s-octagon", t("printer_alert_code", { code: err }))] : [])] : []));
    alerts.setAttribute("aria-label", t("live_alerts"));
    notes.replaceChildren(...[...(s.notes || []), s.spoolman_warning].filter((n) => typeof n === "string" && n).map((n) => plE("p", "muted", n)));
    if (extension) {
      const inputs = up() && Array.isArray(s.slots) ? s.slots : [];
      units.replaceChildren(...inputs.map(input => plE("p", "", plE("strong", "", input.label), " · ",
        input.present === false ? t("common_empty") : input.material || t(input.present === true ? "printer_slot_unknown" : "slot_unknown"))));
      slotGroup.hidden = inputs.length === 0;
    }
    loadAnyBtn.hidden = extension || L.read_only || !up(); camBtn.hidden = extension || (!S.camOn && !S.camOpen && !(L.camera && L.camera.kind));
  }

  function paintControls() {
    const L = S.live, s = (L && L.status) || {}, g = gcode(), light = (L && L.controls && L.controls.light) && !S.noLight;
    const supported = extension ? ((L && L.controls && L.controls.actions) || []) : null;
    const can = (action) => supported === null || supported.includes(action);
    const sig = [up(), g, s.light, light, SW.lock.state === "locked", supported?.join(",")].join("|");
    if (sig === S.ctl) return;
    S.ctl = sig;
    locked.replaceChildren(...(SW.lock.state === "locked" ? [plE("p", "muted", t("live_locked"), " ", unlockToShow())] : []));
    const ctl = (action, key, cls) => SW.btn(t(key), { cls, action, run: () => command(action, b => b) });
    const row = [];
    if (up() && g === "RUNNING" && can("pause")) { const b = SW.btn(t("printer_pause"), { action: "pause", run: () => command("pause", b) }); row.push(b); }
    if (up() && g === "PAUSE" && can("resume")) { const b = SW.btn(t("printer_resume"), { cls: "btn--primary", action: "resume", run: () => command("resume", b) }); row.push(b); }
    if (up() && light) {
      if (s.light === "on" || s.light === "off") {
        const a = s.light === "on" ? "light_off" : "light_on";
        const b = SW.btn(t(s.light === "on" ? "printer_light_off" : "printer_light_on"), { cls: "btn--ghost", action: a, run: () => command(a, b) });
        if (can(a)) row.push(b);
      } else {
        const b1 = SW.btn(t("printer_light_on"), { cls: "btn--ghost", action: "light_on", run: () => command("light_on", b1) });
        const b2 = SW.btn(t("printer_light_off"), { cls: "btn--ghost", action: "light_off", run: () => command("light_off", b2) });
        if (can("light_on")) row.push(b1);
        if (can("light_off")) row.push(b2);
      }
    }
    if (active() && can("stop")) { const b = SW.btn(t("printer_stop"), { cls: "btn--danger", action: "stop", run: () => stop(b) }); row.push(b); }
    controls.replaceChildren(...row);
    void ctl;
  }

  async function command(action, button, confirm) {
    await unlocked(async () => {
      if (S.busy) return;
      S.busy = true; SW.busy(button, t("common_working")); SW.result(msg, "run", t("common_working"));
      try {
        await post("command", confirm ? { action, confirm: true } : { action });
        SW.result(msg, "ok", t(DONE[action])); S.ctl = ""; refresh();
      } catch (e) {
        if (e.locked) throw e;
        if (e.data && e.data.code === "not_supported") { S.noLight = S.noLight || action.startsWith("light"); S.ctl = ""; SW.result(msg, "warn", t("live_not_supported")); paintControls(); }
        else SW.result(msg, "bad", e.data && e.data.code === "refused" && typeof e.message === "string" ? t("printer_said_no", { error: e.message }) : e.message);
      } finally { S.busy = false; SW.idle(button); }
    });
  }
  const stop = (button) => unlocked(async () => {
    const job_ = ((S.live || {}).status || {}).job, printer = p.name || (S.live && S.live.name) || "";
    const go = await SW.ask({ kind: "destructive", title: t("printer_stop_dialog_title"), opener: button, cancel: t("printer_stop_keep"), confirm: t("printer_stop"),
      text: job_ ? t("printer_stop_dialog_body", { job: job_, printer }) : t("printer_stop_dialog_body_nojob", { printer }) });
    if (go) await command("stop", button, true);
  });

  async function firstAddress(file) {
    const base = "/setup/api/" + path(file);
    if (SW.lock.state === "trusted") return base;
    const r = await post("camera/ticket", {}); S.session = true;
    return `${base}?ticket=${enc(r.ticket)}`;
  }
  function closeSession() {
    if (!S.session) return;
    S.session = false;
    fetch("/setup/api/" + path("camera/close"), { method: "POST", credentials: "same-origin", keepalive: true, headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => {});
  }
  const destroyHls = () => { if (S.hls) { S.hls.destroy(); S.hls = null; } };
  function cameraStop() {
    S.camSeq = (S.camSeq || 0) + 1; destroyHls();
    for (const m of camBox.querySelectorAll("img, video")) { m.removeAttribute("src"); if (m.load) m.load(); }
    camBox.replaceChildren(); camBox.hidden = true; S.camOn = false; S.camOpen = false;
    camBtn.replaceChildren(SW.icon("camera", "icon--s"), t("printer_camera_show")); closeSession();
  }
  function cameraFail(text) {
    destroyHls();
    for (const m of camBox.querySelectorAll("img, video")) { m.removeAttribute("src"); if (m.load) m.load(); }
    S.camOn = false; S.camOpen = true; closeSession(); camBox.hidden = false;
    camBox.replaceChildren(plE("div", "plive__camtext", plE("p", "", text), SW.btn(t("common_try_again"), { action: "try-again", run: () => cameraStart() })));
  }
  async function cameraStart() {
    const seq = S.camSeq = (S.camSeq || 0) + 1, kind = S.live && S.live.camera && S.live.camera.kind, name = printerName();
    destroyHls(); closeSession(); S.camOn = true; S.camOpen = true;
    camBtn.replaceChildren(SW.icon("camera", "icon--s"), t("printer_camera_hide")); camBox.hidden = false;
    camBox.replaceChildren(plE("div", "plive__camtext", SW.spinner(), t("printer_camera_starting")));
    try {
      if (kind === "hls") {
        const v = hx("video", { class: "plive__video", playsInline: true, muted: true, autoplay: true, controls: true, "aria-label": t("printer_camera_alt", { printer: name }) });
        const hlsJs = !!(globalThis.Hls && globalThis.Hls.isSupported()), nativeHls = !hlsJs && !!v.canPlayType("application/vnd.apple.mpegurl");
        if (!hlsJs && !nativeHls) { cameraFail(t("printer_camera_no_hls")); return; }
        const src = await firstAddress("camera/index.m3u8");
        if (!S.camOn || seq !== S.camSeq) return;
        v.addEventListener("error", () => { if (S.camOn) cameraFail(t("printer_camera_failed")); });
        if (nativeHls) { v.src = src; camBox.replaceChildren(v); } else {
          destroyHls();
          const hls = new globalThis.Hls({ enableWorker: false, lowLatencyMode: false, xhrSetup: (xhr) => { xhr.withCredentials = true; } });
          S.hls = hls;
          hls.on(globalThis.Hls.Events.ERROR, (_ev, data) => { if (data && data.fatal && S.camOn) { destroyHls(); cameraFail(t("printer_camera_failed")); } });
          camBox.replaceChildren(v); hls.loadSource(src); hls.attachMedia(v); v.play().catch(() => {});
        }
        return;
      }
      const src = await firstAddress("camera.mjpeg");
      if (!S.camOn || seq !== S.camSeq) return;
      const img = hx("img", { class: "plive__img", alt: t("printer_camera_alt", { printer: name }) });
      img.addEventListener("load", () => camBox.querySelector(".plive__camtext")?.remove(), { once: true });
      img.addEventListener("error", () => { if (S.camOn) cameraFail(t("printer_camera_failed")); });
      camBox.append(img); img.src = src;
    } catch (e) {
      if (e.locked) { cameraStop(); throw e; }
      if (!S.camOn || seq !== S.camSeq) return;
      cameraFail(e.data && e.data.code === "too_many_views" ? t("live_too_many") : e.message);
    }
  }
  const cameraToggle = () => (S.camOn || S.camOpen ? cameraStop() : unlocked(() => cameraStart()));

  async function refresh() {
    const seq = S.liveSeq = (S.liveSeq || 0) + 1;     // the newest read owns the panel: an older answer arriving later is dropped
    let fresh;
    try { fresh = await call(path("live")); } catch (e) { if (seq !== S.liveSeq) return; S.pollErr = true; SW.result(msg, "bad", e.message); return; }
    if (seq !== S.liveSeq) return;
    S.live = fresh;
    if (S.pollErr) { S.pollErr = false; SW.result(msg, null); }
    const was = S.wasActive; S.wasActive = active();
    paintState(); paintControls();
    if (!extension && !S.live.read_only) {
      slots.paintAuto(); slots.paintSlots();
      if (!S.usage || (was && !S.wasActive)) slots.loadUsage();
    }
  }
  const slots = createSlotActions({ S, ctx, call, path, post, unlocked, up, printerName, autoState, canAuto, units, autoNotice, msg, usageBox, usageMsg, refresh });
  const schedule = (ms) => { clearTimeout(S.timer); S.timer = setTimeout(tick, ms); };
  async function tick() {
    if (!root.isConnected) { if (S.seen || ++S.tries > 40) { teardown(); return; } schedule(50); return; }
    S.seen = true;
    if (!root.getClientRects().length) { if (S.camOn || S.camOpen) cameraStop(); schedule(POLL_MS / 5); return; }
    if (!document.hidden) await refresh();
    schedule(POLL_MS);
  }
  function teardown() {
    clearTimeout(S.timer); cameraStop();
    document.removeEventListener("visibilitychange", onVisible);
    document.removeEventListener("sw:lock", onLock);
    globalThis.removeEventListener("pagehide", closeSession);
  }
  const onVisible = () => { if (!document.hidden && root.isConnected) { clearTimeout(S.timer); tick(); } else if (document.hidden) cameraStop(); };
  const onLock = () => { S.ctl = ""; if (S.live) paintControls(); };
  document.addEventListener("visibilitychange", onVisible);
  document.addEventListener("sw:lock", onLock);
  globalThis.addEventListener("pagehide", closeSession);
  paintState(); if (!extension) { slots.paintAuto(); slots.paintSlots(); } paintControls();
  schedule(0);
  root.stop = teardown;
  return root;
}

globalThis.printerLive = printerLive;
