// Small helpers, status/slot formatters, form fields, and printer card builders.
import { SW, BASE, HUB_PAGE, api, h, needsHub, openHere, resultLine, says } from "./app-core.js";

export const API = BASE + "/api/printers";
export const KEY = "spoolwarden.printer";
export const HEX = /^[0-9A-Fa-f]{6}$/;
export const t = SW.t;
export const enc = encodeURIComponent;

export const words = (s) => { const w = String(s).replace(/_/g, " "); return w.charAt(0).toUpperCase() + w.slice(1); };
export const isUp = (p) => p.state === "connected" || p.state === "unknown_model";
export const isLive = (s) => ["RUNNING", "PAUSE", "PREPARE", "SLICING"].includes((s || {}).gcode_state);
export const timeLeft = (m) => (m > 0 ? (m >= 60 ? t("printer_time_hours", { hours: Math.floor(m / 60), minutes: m % 60 }) : t("printer_time_minutes", { minutes: m })) : "");
export const stamp = (at) => (at || "").replace("T", " ").slice(0, 16);

const SHAPE = { run: "s-half", warn: "s-triangle", ok: "s-filled", bad: "s-octagon", neutral: "s-hollow", info: "s-diamond" };
export const sentence = (kind, text) => h("p", { class: "pstate", "data-state": kind }, SW.shape(SHAPE[kind]), h("span", { class: "pstate__text" }, text));

const JOB = {
  RUNNING: ["printer_job_printing", "run"],
  PAUSE: ["printer_job_paused", "warn"],
  PREPARE: ["printer_job_preparing", "run"],
  FINISH: ["printer_job_finished", "ok"],
  FAILED: ["printer_job_failed", "bad"],
  IDLE: ["printer_job_idle", "neutral"],
  SLICING: ["printer_job_slicing", "run"],
};
export function jobWord(s) { const j = JOB[s.gcode_state]; return j ? t(j[0]) : words(s.gcode_state); }
export const jobKind = (s) => (JOB[s.gcode_state] || [0, "neutral"])[1];
export const jobText = (s) => (s.job ? t("printer_state_job", { state: jobWord(s), job: s.job }) : jobWord(s));

const FIX = {
  offline: "printers_fix_offline",
  not_configured: "printers_fix_not_configured",
  wrong_code: "printers_fix_wrong_code",
  unauthorized: "printers_fix_unauthorized",
  needs_developer_mode: "printers_fix_developer_mode",
  cert_changed: "printers_fix_cert_changed",
  klippy_not_ready: "printers_fix_klippy_not_ready",
};

export function connection(p) {
  const s = p.state;
  if (s === "connecting") return { badge: h("span", { class: "status" }, SW.spinner(), t("common_connecting")) };
  if (s === "connected") return { badge: SW.status("connected") };
  if (s === "unknown_model") return { badge: SW.status("connected"), note: t("printers_note_unknown_model") };
  if (s === "offline") return { badge: SW.status("offline"), fix: t(FIX.offline) };
  if (s === "not_configured") return { badge: SW.status("not_configured"), fix: t(p.family === "klipper" ? "printers_fix_not_configured_klipper" : FIX.not_configured) };
  return { badge: SW.status("needs_look"), fix: FIX[s] ? t(FIX[s]) : words(s || "") };
}

export function modelText(p, metaFn) {
  const m = metaFn(p.id), name = m.model_name || p.model_name || (p.family === "klipper" ? "" : p.model) || "";
  return p.family === "klipper"
    ? (name ? t("printer_list_model_klipper", { model: name }) : t("common_klipper"))
    : (name ? t("printer_list_model_bambu", { model: name }) : t("common_bambu_lab"));
}

export const slotsOf = (s) => ((s && s.ams) || []).flatMap((u) => u.slots || []);
export const loadedSlot = (sl) => sl.present === true || (sl.present !== false && !!(sl.spool || sl.type || HEX.test(sl.color_hex || "")));
// The printer does not say whether anything is there, and nothing is recorded: neither empty nor loaded
export const unknownSlot = (sl) => sl.present !== true && sl.present !== false && !(sl.spool || sl.type || HEX.test(sl.color_hex || ""));
export const hexOf = (sl) => (HEX.test(sl.color_hex || "") ? "#" + sl.color_hex.toUpperCase() : "");
export const slotName = (sl) => (sl.spool ? sl.spool.name : sl.type || (sl.present === false ? t("common_empty") : sl.reading ? t("common_reading") : unknownSlot(sl) ? t("slot_unknown") : t("printer_slot_unknown")));
export const grams = (sl) => (sl.spool && sl.spool.remaining_weight != null ? Math.round(sl.spool.remaining_weight) : null);

export function slotSr(sl) {
  if (sl.present === false) return t("printers_slot_sr_empty", { slot: sl.label });
  if (unknownSlot(sl) && !sl.reading) return t("printers_slot_sr_unknown", { slot: sl.label });
  const g = grams(sl), name = slotName(sl), hex = hexOf(sl);
  const said = g != null ? t("printers_slot_sr_grams", { slot: sl.label, name, hex, grams: g }).replace(/\s+,/, ",") : `${sl.label} ${name} ${hex}`.trim();
  return sl.sensor_empty ? `${said}, ${t("slot_sensor_empty")}` : said;
}

export function slotStrip(s) {
  const slots = slotsOf(s);
  if (!slots.length) return null;
  const n = slots.filter(loadedSlot).length, unknown = slots.filter(unknownSlot).length;
  const count = unknown ? t("slot_count_unknown", { loaded: n, total: slots.length, unknown }) : "";
  return h("div", { class: "slot-strip slot-strip--compact" },
    h("span", { class: "slot-strip__swatches", "aria-hidden": "true" }, slots.map((sl) => SW.swatch(hexOf(sl), { level: 1, empty: sl.present === false }))),
    h("span", { class: "sr" }, slots.map(slotSr).join("; ") + ". " + (count || t("printers_slots_loaded_of", { loaded: n, count: slots.length }))),
    h("span", { class: "slot-strip__count mono", "aria-hidden": "true" }, count || t("slot_count", { loaded: n, total: slots.length })));
}

export function sheetAsk(o) {
  const run = o.run;
  return SW.ask({ open: openHere, ...o, run: run && (async (v, c) => { try { return await run(v, c); } catch (e) { throw Object.assign(e, { text: () => says(e) }); } }) });
}

export async function pj(path, body) {
  return api(path ? "printers/" + path : "printers", body === undefined ? {} : { method: "POST", body });
}

// What the Klipper listener did about a printer change; when this Hub could not change it, the toast opens the console's
// Klipper screen (`console_path`, the same hand-off as the inventory's) when the Hub's page is reachable.
export function listenerToast(r) {
  if (!r || !r.listener) return;
  const open = r.console_path && HUB_PAGE ? { action: { label: t("inv_open_console"), run: () => { location.href = HUB_PAGE + r.console_path; } } } : {};
  SW.toast(t("printers_listener_note", { note: r.listener }), "ok", open);
}
export const lineNodes = (lines) => [lines].flat().flatMap((x, i) => (i ? [h("br"), x] : [x]));
export const needs = (key) => (v) => (v.trim() ? null : t(key));
export const codeField = (hint) => SW.field({ type: "secret", label: t("common_field_access_code"), hint, check: needs("common_error_access_code") });
export function parsePort(v) { const n = /^\d{1,5}$/.test(v) ? Number(v) : 0; return n >= 1 && n <= 65535 ? n : null; }
export const addressField = (label, hint, value) => SW.field({ label, hint, value, mono: true, check: needs("common_error_address"), attrs: { autocapitalize: "off", spellcheck: "false" } });
export const portField = (value, optional) => SW.field({
  type: "number", label: t("printer_field_port"), hint: optional ? t("printer_set_port_hint") : undefined, value, optional,
  check: (v) => (optional && !v.trim() ? null : parsePort(v.trim()) === null ? t("common_error_port") : null),
});
export const keyField = (o) => SW.field({ type: "secret", label: t("common_moonraker_key"), ...o });

export const group = (titleKey, ...kids) => {
  const hid = SW.uid("ph"), title = h("h2", { class: "group__title", id: hid }, t(titleKey));
  const body = h("div", { class: "group__body" }, ...kids), head = h("header", { class: "group__head" }, title);
  return { el: h("section", { class: "group", "aria-labelledby": hid }, head, body), body, head };
};

export function undoToast(ctx, spoolId, text, eventId) {
  const h2 = window.SW_HISTORY;
  return (h2 && spoolId != null ? h2.offerUndo(spoolId, text, () => { if (ctx.getPage()) ctx.pollStates(); }, eventId) : Promise.resolve(false))
    .then((offered) => { if (!offered) SW.toast(text); });
}

export const slotPath = (g, label) => `${enc(g.id)}/slots/${enc(label)}`;
export const spoolTitle = (s) => `${s.vendor || ""} ${s.name || ""}`.trim() || t("spool_title", { id: s.id });
export function slotLine(ctx, label) {
  const g = ctx.getPage();
  if (!g.slotLines.has(label)) g.slotLines.set(label, resultLine());
  return g.slotLines.get(label);
}
export const slotSay = (ctx, label, lines, kind) => SW.result(slotLine(ctx, label), kind, lineNodes(lines));

export function cardHref(id) { return "#printers/" + enc(id) === location.hash && !SW.phone() ? "#printers" : "#printers/" + enc(id); }

export function cardNode(ctx, p) {
  const s = (ctx.snaps.get(p.id) || {}).status, info = connection(p), up = isUp(p), live = up && isLive(s);
  const pc = live ? Math.max(0, Math.min(100, Number(s.percent) || 0)) : 0, left = live ? timeLeft(s.remaining_min) : "";
  const alerts = up && s ? (s.hms || []).map((x) => sentence("bad", x.text || t("printer_alert_code", { code: x.code }))) : [];
  return h("li", { class: "pitem", "data-id": p.id }, h("div", { class: "pcard", "data-open": p.id === ctx.getCurrent() && !SW.phone() ? "true" : undefined },
    h("div", { class: "pcard__head" }, h("a", { class: "pcard__name", href: cardHref(p.id) }, p.name || p.id), info.badge),
    h("p", { class: "pcard__model muted" }, modelText(p, ctx.meta)),
    up && s && s.gcode_state ? sentence(jobKind(s), [jobText(s), live ? t("printer_percent", { percent: pc }) : "", left ? t("printer_progress_left", { time: left }) : ""].filter(Boolean).join(" · ")) : null,
    live ? SW.progress({ value: pc / 100, name: t("printer_progress_name"), valuetext: t("printer_percent", { percent: pc }) }) : null,
    info.fix ? sentence("warn", info.fix) : null, info.note ? sentence("info", info.note) : null,
    up && s ? slotStrip(s) : null, ...alerts,
    SW.icon("chevron", "icon--s pcard__go")));
}
