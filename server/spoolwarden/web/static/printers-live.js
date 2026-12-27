// One printer page construction, live SSE stream, auto-slot status, controls, and camera.
import { SW, act, clear, h, hubGroup, needsHub, put, resultLine } from "./app-core.js";
import { API, connection, enc, group, isLive, isUp, jobKind, jobText, modelText, pj, sentence, sheetAsk, slotSay, t, timeLeft } from "./printers-helpers.js";

const COMMANDS = {
  pause: ["printer_pause", "printer_result_paused"],
  resume: ["printer_resume", "printer_resumed_line"],
  stop: ["printer_stop", "printer_stopped_line"],
  light_on: ["printer_light_on", "printer_light_on_line"],
  light_off: ["printer_light_off", "printer_result_light_off"],
};

export function buildPage(ctx) {
  const g = {}, id = ctx.getCurrent();
  ctx.setPage(g);
  g.id = id; g.lastSnap = null; g.camOn = false; g.slotBusy = false; g.es = null; g.mapTimer = 0; g.mapAt = null; g.reportUrl = null; g.manual = null;
  g.slotLines = new Map(); g.undone = new Map(); g.paused = false; g.calibrated = true; g.reportWanted = false; g.sig = "";
  g.back = h("a", { class: "printer__back", href: "#printers" }, SW.icon("chevron", "icon--s printer__back-icon"), t("nav_printers"));
  g.facts = h("p", { class: "printer__facts muted" });
  g.conn = h("div", { class: "printer__conn" });
  g.job = h("div"); g.progBar = SW.progress({ value: 0, name: t("printer_progress_name") });
  g.pct = h("span", { class: "printer__pct mono" });
  g.progRow = h("div", { class: "printer__prog", hidden: true }, g.progBar, g.pct);
  g.detail = h("p", { class: "muted" }); g.temps = h("p", { class: "mono printer__temps" });
  g.alerts = h("div"); g.notes = h("div"); g.stream = h("p", { class: "result", role: "status" });
  g.autoBox = h("div", { class: "pauto" }); g.autoSig = "";
  g.statusBox = h("div", { class: "printer__live" });
  g.controls = h("div", { class: "printer__controls" });
  g.msg = resultLine();
  g.camBtn = needsHub(SW.btn(t("printer_camera_show"), { icon: "camera", action: "camera", run: () => camera(ctx, !g.camOn) }));
  g.loadAny = needsHub(SW.btn(t("auto_load_any"), { action: "load-any", run: () => ctx.openLoad(null, g.loadAny) })); g.loadAny.hidden = true;
  g.camBox = h("div", { class: "pcam", hidden: true });
  g.units = h("div"); g.slotsBox = h("div");
  g.usageBox = h("div"); g.usageLine = resultLine();
  g.mapBox = h("div"); g.mapLine = resultLine(); g.repLine = resultLine(); g.reportBox = h("div");
  g.manualLine = resultLine();
  g.setLine = resultLine(); g.setBox = h("div");
  const top = h("div", { class: "group" },
    h("div", { class: "group__body" }, g.facts, g.conn, g.statusBox, g.stream, g.controls, g.autoBox, g.msg, h("div", { class: "printer__buttons" }, g.camBtn, g.loadAny), g.camBox));
  g.slots = group("printers_col_slots", g.slotsBox);
  g.used = group("printer_group_used", g.usageBox, g.usageLine);
  g.days = h("span", { class: "muted printer__days" }, t("printer_used_last_days"));
  g.used.head.append(g.days);
  g.map = group("printer_map_title_bambu", g.mapBox, g.mapLine, g.reportBox, g.repLine, g.manualLine);
  g.set = group("printer_settings_title", g.setBox, g.setLine);
  for (const x of [g.slots, g.used, g.set]) hubGroup(x.el);
  ctx.pageView.replaceChildren(g.back, top, g.slots.el, g.used.el, g.map.el, g.set.el);
  g.statusLoad = SW.loading(g.statusBox, { thing: ctx.nameOf(id), items: 2 });
  g.slotsLoad = SW.loading(g.slotsBox, { thing: t("printers_col_slots"), items: 2 });
  g.statusNodes = [g.job, g.progRow, g.detail, g.temps, g.alerts, g.notes];
  g.camKind = () => { const k = (ctx.known(id) || {}).camera; return k && (k.kind === "mjpeg" || k.kind === "hls") ? k.kind : null; };
  g.isKlipper = () => (ctx.known(id) || ctx.meta(id)).family === "klipper";
  g.camBtn.hidden = !g.camKind();
  return g;
}

export function stopStream(ctx) {
  const g = ctx.getPage();
  if (g && g.es) { g.es.close(); g.es = null; }
}

export function stream(ctx) {
  const g = ctx.getPage();
  stopStream(ctx);
  g.es = new EventSource(`${API}/${enc(g.id)}/events`);
  g.es.onmessage = (ev) => {
    if (ctx.getPage() !== g) return;
    let d; try { d = JSON.parse(ev.data); } catch (e) { return; }
    if (d.error) {
      g.tooMany = /^too many open views/.test(d.error);
      put(g.stream, "warn", g.tooMany ? t("printer_too_many_views") : d.error);
      return;
    }
    g.tooMany = false;
    const was = g.lastSnap && isLive(g.lastSnap.status);
    clear(g.stream); g.lastSnap = d; render(ctx, d);
    if (was && !isLive(d.status)) ctx.loadUsage();
  };
  g.es.onopen = () => { if (!g.tooMany) clear(g.stream); };
  g.es.onerror = () => { if (ctx.getPage() === g && !g.tooMany) put(g.stream, "run", t("printer_reconnecting")); };
}

export function render(ctx, d) {
  const g = ctx.getPage(), p = { ...(ctx.known(g.id) || {}), ...(d.printer || {}) }, s = d.status || {};
  if (g.statusLoad) { g.statusLoad.done(...g.statusNodes); g.slotsLoad.done(g.units); g.statusLoad = g.slotsLoad = null; }
  paintHead(ctx, p); paintStatus(p, s, g); paintControls(ctx, p, s); ctx.paintSlots(p, s); paintAuto(ctx, p, d.auto); ctx.paintFilled();
}

export function paintHead(ctx, state) {
  const g = ctx.getPage(), p = { ...(ctx.known(g.id) || {}), ...(state || {}), id: g.id }, m = ctx.meta(g.id);
  const addr = (p.family || m.family) === "klipper" ? m.host : m.ip;
  g.facts.replaceChildren(modelText(p, ctx.meta), ...(addr ? [" · ", h("span", { class: "mono" }, addr)] : []));
  const info = connection(p), addedId = ctx.getAddedId();
  g.conn.replaceChildren(info.badge, ...(info.fix ? [sentence("warn", info.fix)] : []), ...(info.note ? [sentence("info", info.note)] : []),
    ...(addedId === g.id && !isUp(p) ? [sentence("ok", t("printers_added_connecting"))] : []));
  if (addedId === g.id && isUp(p)) ctx.setAddedId(null);
  g.up = isUp(p);
  g.loadAny.hidden = !g.up;
  if (!g.camOn) g.camBtn.hidden = !g.camKind();
}

const autoSpool = (a) => {
  const s = (a && a.spool) || {}, sid = (a && a.spool_id) ?? s.id;
  return `${s.vendor || ""} ${s.name || ""}`.trim() || (sid != null ? t("spool_title", { id: sid }) : t("auto_the_spool"));
};

function paintAuto(ctx, p, auto) {
  const g = ctx.getPage();
  const sig = JSON.stringify([auto || null, g.up]);
  if (sig === g.autoSig) return;
  g.autoSig = sig;
  if (!auto || typeof auto !== "object") { g.autoBox.replaceChildren(); return; }
  const spool = autoSpool(auto), choose = auto.state === "choose";
  const text = choose ? t("auto_choose", { spool }) : t("auto_waiting", { spool, printer: ctx.nameOf(g.id) });
  const line = resultLine();
  const kids = [sentence("info", auto.text && !choose ? String(auto.text) : text)];
  if (choose) {
    kids.push(h("div", { class: "pauto__choices" }, ...(auto.slots || []).map((label) =>
      needsHub(SW.btn(label, { action: "auto-choose", name: t("auto_chosen", { spool, slot: label }), run: () => autoChoose(ctx, label, line) })))));
  }
  kids.push(h("div", { class: "pauto__buttons" }, needsHub(SW.btn(t("auto_stop"), { cls: "btn--ghost", action: "auto-stop", run: () => autoStop(ctx, spool, line) }))), line);
  g.autoBox.replaceChildren(...kids);
}

async function autoStop(ctx, spool, line) {
  const g = ctx.getPage();
  await act(line, t("common_working"), async () => {
    await pj(`${enc(g.id)}/auto/cancel`, {});
    g.autoSig = ""; g.autoBox.replaceChildren();
    SW.toast(t("auto_stopped", { spool }));
    return null;
  }, { again: () => autoStop(ctx, spool, line) });
}

async function autoChoose(ctx, label, line) {
  const g = ctx.getPage();
  await act(line, t("common_load_wait"), async () => {
    const r = await pj(`${enc(g.id)}/auto/choose`, { slot: label });
    g.autoSig = ""; g.autoBox.replaceChildren();
    SW.toast(t(r && r.confirmed ? "spool_load_loaded_toast" : "spool_load_sent_toast", { slot: label }));
    slotSay(ctx, label, [t(r && r.confirmed ? "spool_load_loaded_toast" : "spool_load_sent_line", { slot: label }), ...((r && r.problems) || [])], "ok");
    return null;
  }, { again: () => autoChoose(ctx, label, line) });
}

// The Hub's `temps`: {nozzle: [{current, target}], bed: {current, target} | null, chamber: {current} | null}.
const degrees = (v) => (v == null || v === "" || Number.isNaN(Number(v)) ? "–" : String(Math.round(Number(v))));
function temperatures(tp) {
  const many = (tp.nozzle || []).length > 1;
  const lines = (tp.nozzle || []).map((n, i) => t(many ? "printer_temp_nozzle_n" : "printer_temp_nozzle", { n: i + 1, now: degrees(n.current), target: degrees(n.target) }));
  if (tp.bed) lines.push(t("printer_temp_bed", { now: degrees(tp.bed.current), target: degrees(tp.bed.target) }));
  if (tp.chamber) lines.push(t("printer_temp_chamber", { now: degrees(tp.chamber.current) }));
  return lines;
}

function paintStatus(p, s, g) {
  const up = isUp(p), live = up && isLive(s);
  g.job.replaceChildren(...(up && s.gcode_state ? [sentence(jobKind(s), jobText(s))] : []));
  g.progRow.hidden = !live;
  if (live) {
    const pc = Math.max(0, Math.min(100, Number(s.percent) || 0));
    SW.setProgress(g.progBar, pc / 100, t("printer_percent", { percent: pc })); g.pct.textContent = t("printer_percent", { percent: pc });
  }
  const left = timeLeft(s.remaining_min);
  const layer = s.total_layers ? t(left ? "printer_progress" : "printer_layer", { layer: s.layer ?? "?", total: s.total_layers, time: left }) : left ? t("printer_progress_left", { time: left }) : "";
  g.detail.textContent = live ? [layer, s.stage].filter(Boolean).join(" · ") : "";
  g.detail.hidden = !g.detail.textContent;
  g.temps.textContent = up ? temperatures(s.temps || {}).join(" · ") : "";
  g.temps.hidden = !g.temps.textContent;
  g.alerts.replaceChildren(...(up ? (s.hms || []).map((x) => sentence("bad", x.text || t("printer_alert_code", { code: x.code }))) : []));
  g.notes.replaceChildren(...(s.notes || []).map((n) => h("p", { class: "muted" }, n)));
}

function paintControls(ctx, p, s) {
  const g = ctx.getPage(), up = isUp(p), live = up && isLive(s), st = s.gcode_state;
  g.paused = up && st === "PAUSE";
  const sig = [up, st, s.light].join("|");
  if (sig === g.sig) return;
  g.sig = sig;
  const ctl = (action, key, cls) => { const b = needsHub(SW.btn(t(key), { cls, action, run: () => cmd(ctx, action, false, b) })); return b; };
  const row = [];
  if (up && st === "RUNNING") row.push(ctl("pause", "printer_pause", ""));
  if (g.paused) row.push(ctl("resume", "printer_resume", "btn--primary"));
  if (up && s.light) row.push(ctl(s.light === "on" ? "light_off" : "light_on", s.light === "on" ? "printer_light_off" : "printer_light_on", "btn--ghost"));
  if (live) { const b = needsHub(SW.btn(t("printer_stop"), { cls: "btn--danger", action: "stop", run: () => stopCmd(ctx, b) })); row.push(h("div", { class: "printer__stop" }, b)); }
  g.controls.replaceChildren(...row);
}

async function cmd(ctx, action, confirm, button) {
  const g = ctx.getPage(), [name, done] = COMMANDS[action];
  await act(g.msg, t("common_working"), async () => {
    const r = await pj(`${enc(g.id)}/command`, confirm ? { action, confirm: true } : { action });
    const inner = r.reply || {}, why = (inner.reply || {}).reason;
    if (inner.ok === false) {
      return { kind: "bad", text: typeof why === "string" && why ? t("printer_said_no", { error: why }) : t("common_result_refused", { name: ctx.nameOf(g.id), action: t(name) }) };
    }
    SW.toast(t(done));
    return t(done);
  }, { alert: action === "stop", button });
}

async function stopCmd(ctx, button) {
  const g = ctx.getPage(), job = ((g.lastSnap || {}).status || {}).job, printer = ctx.nameOf(g.id);
  const go = await sheetAsk({ kind: "destructive", title: t("printer_stop_dialog_title"), opener: button,
    text: job ? t("printer_stop_dialog_body", { job, printer }) : t("printer_stop_dialog_body_nojob", { printer }), cancel: t("printer_stop_keep"), confirm: t("printer_stop") });
  if (go && ctx.getPage() === g) cmd(ctx, "stop", true, button);
}

export function destroyHls(g) {
  if (g && g.hls) { g.hls.destroy(); g.hls = null; }
}

function attachHlsStream(ctx, g, base, start, up) {
  const v = h("video", { class: "cam", playsInline: true, muted: true, autoplay: true, controls: true, "aria-label": t("printer_camera_alt", { printer: ctx.nameOf(g.id) }) });
  v.muted = true;
  const HlsCtor = globalThis.Hls;
  const hlsJs = !!(HlsCtor && HlsCtor.isSupported()), nativeHls = !hlsJs && !!v.canPlayType("application/vnd.apple.mpegurl");
  if (!hlsJs && !nativeHls) { g.camBox.replaceChildren(h("p", { class: "pcam__text" }, t("printer_camera_no_hls"))); return; }
  v.addEventListener("playing", up); v.addEventListener("loadeddata", up);
  v.addEventListener("error", () => camFail(ctx, `${base}/camera/index.m3u8`));
  g.camBox.append(v);
  const src = `${base}/camera/index.m3u8`;
  if (nativeHls) v.src = src;
  else {
    const hls = new HlsCtor({ enableWorker: false, lowLatencyMode: false, xhrSetup: (xhr) => { xhr.withCredentials = true; } });
    g.hls = hls;
    hls.on(HlsCtor.Events.ERROR, (_ev, data) => { if (data && data.fatal) { destroyHls(g); camFail(ctx, src); } });
    hls.loadSource(src); hls.attachMedia(v);
  }
  v.play().catch(() => {
    up();
    if (!g.camBox.querySelector(".pcam__play")) {
      const playBtn = SW.btn(t("printer_camera_show"), { cls: "pcam__play", action: "play-cam", run: () => { playBtn.remove(); v.play().catch(() => {}); } });
      g.camBox.append(playBtn);
    }
  });
}

export function camera(ctx, on) {
  const g = ctx.getPage();
  if (!g) return;
  const kind = g.camKind();
  destroyHls(g);
  for (const m of g.camBox.querySelectorAll("img, video")) { m.removeAttribute("src"); if (m.load) m.load(); }
  g.camBox.replaceChildren();
  if (!kind) on = false;
  g.camOn = on;
  g.camBtn.replaceChildren(SW.icon("camera", "icon--s"), t(on ? "printer_camera_hide" : "printer_camera_show"));
  g.camBtn.hidden = !kind; g.camBox.hidden = !on;
  if (!on) return;
  const base = `${API}/${enc(g.id)}`;
  const start = h("div", { class: "pcam__wait" }, SW.spinner(), t("printer_camera_starting"));
  const up = () => { if (start.isConnected) start.remove(); };
  g.camBox.append(start);
  if (kind === "mjpeg") {
    g.camBox.append(h("img", { class: "cam", alt: t("printer_camera_alt", { printer: ctx.nameOf(g.id) }), on: { load: up, error: () => camFail(ctx, `${base}/camera.mjpeg`) }, src: `${base}/camera.mjpeg` }));
    return;
  }
  attachHlsStream(ctx, g, base, start, up);
}

async function camFail(ctx, url) {
  const g = ctx.getPage();
  if (!g || !g.camOn) return;
  destroyHls(g);
  let many = false;
  try { const stop = new AbortController(), r = await fetch(url, { credentials: "same-origin", signal: stop.signal }); many = r.status === 429; stop.abort(); } catch (e) { /* general text */ }
  if (ctx.getPage() !== g || !g.camOn) return;
  destroyHls(g);
  for (const m of g.camBox.querySelectorAll("img, video")) { m.removeAttribute("src"); if (m.load) m.load(); }
  g.camBox.replaceChildren(h("div", { class: "pcam__text" }, h("p", {}, t(many ? "printer_camera_too_many" : "printer_camera_failed")),
    SW.btn(t("common_try_again"), { action: "try-again", run: () => camera(ctx, true) })));
}
