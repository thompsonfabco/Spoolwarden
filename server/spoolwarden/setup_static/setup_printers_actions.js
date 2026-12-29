// Printer actions, drawers, slot mapping, saved reports, and load-map session.
import { api, S, coded, needCode, theCode, say, working, slot, boxFor, hubText } from "./setup_core.js";
import { asking, destroy, entryField } from "./setup_form_kit.js";
import { fmtDate } from "./setup_tabs.js";
import { download } from "./setup_backup.js";

const SW = globalThis.SW;
export const PRINTERS = "printers";
// A row drawn while the page is locked carries a stand-in serial ("locked-0"); once unlocked, the Hub's own list has the real one (same hash)
const realSerial = (p) => {
  if (!/^locked-\d+$/.test(p.serial || "") || !p.serial_hash || SW.lock.state === "locked") return p.serial;
  const known = ((S.printers && S.printers.list) || []).find((x) => x.serial_hash === p.serial_hash && !/^locked-\d+$/.test(x.serial || ""));
  return known ? known.serial : p.serial;
};
const standIn = (p) => /^locked-\d+$/.test(p.serial || "");
const ownRow = (p) => ((S.printers && S.printers.list) || []).find((x) => x.serial_hash === p.serial_hash && !standIn(x));
// The message box of a locked row once it is drawn again after the unlock; an open sheet keeps the one it shows
const boxNow = (p, box) => {
  const known = standIn(p) && !box.closest("dialog[open]") && ownRow(p);
  return known ? boxFor("printer:" + known.serial) : box;
};
// Test connection and Detect ask no code of their own, so a locked row asks first and goes on as the Hub's own row
async function onOwnRow(p, box, run) {
  await needCode(async () => {
    if (globalThis._swFreshPrinters) await globalThis._swFreshPrinters();
    const known = ownRow(p);
    if (known) await run(known, boxNow(p, box));
  });
}
// The address of a printer's route once the Hub's own list is in: a row drawn while locked waits for the list read that an unlock starts
export const freshPrinterPath = async (p, what) => { if (/^locked-\d+$/.test(p.serial || "") && globalThis._swFreshPrinters) await globalThis._swFreshPrinters(); return printerPath(p, what); };
export const printerPath = (p, what) => `printers/${encodeURIComponent(realSerial(p))}/${what}`;
export const nice = (s) => String(s).replace(/_/g, " ");
export const hostPort = (p) => `${p.host.includes(":") ? `[${p.host}]` : p.host}:${p.port}`;
export const X = (...args) => SW.h(...args);
export const E = (tag, cls, ...kids) => {
  const props = kids[0] && kids[0].constructor === Object ? kids.shift() : {};
  return X(tag, { class: cls, ...props }, ...kids);
};
export const line = (kind, shape, text) => E("div", "printers-line", E("span", "status status--" + kind, SW.shape(shape), text));
export const klipperOf = (p) => p.family === "klipper";
export const lockedNow = () => SW.lock.state === "locked";
export const sentence = (s) => { const t = nice(s).trim(); return t ? t[0].toUpperCase() + t.slice(1) + "." : t; };
export const laneWord = (m) => SW.t(m === "auto" ? "printers_lane_auto" : m === "on" ? "status_on" : "status_off");

export const rowKeys = new Map();
export const keyOf = (serial) => { if (!rowKeys.has(serial)) rowKeys.set(serial, "p" + (rowKeys.size + 1)); return rowKeys.get(serial); };
export const serialOfKey = (key) => { for (const [serial, k] of rowKeys) if (k === key) return serial; return null; };
export function serialHash(s) {
  let h = 0xcbf29ce484222325n;
  for (const b of new TextEncoder().encode(String(s))) h = ((h ^ BigInt(b)) * 0x100000001b3n) & 0xffffffffffffffffn;
  return h.toString(16).padStart(16, "0");
}
export const matchesId = (p, id) => !!id && (p.serial === id || (p.serial_hash && p.serial_hash === serialHash(id)));
export const scrub = (p, text) => (lockedNow() ? [p.ip, p.host, p.serial].filter(Boolean).reduce((t, s) => t.split(s).join(SW.t("common_hidden_locked")), String(text)) : text);
export const addressHash = (p, what) => (lockedNow() ? "#printers" : `#printers/${encodeURIComponent(p.serial)}${what ? "/" + what : ""}`);
export const addressOf = (p) => (klipperOf(p) ? hostPort(p) : p.ip || "");

const hooks = {
  refresh: async () => {},
  listEl: () => null,
  setTitle: () => {},
  expandedTitle: () => SW.t("nav_printers"),
  stateOf: (p) => p.state,
  slotsOf: () => null,
};
export function registerPrinterActionHooks(next) { Object.assign(hooks, next); }

const FIX = { offline: "printers_fix_offline", wrong_code: "printers_fix_wrong_code", needs_developer_mode: "printers_fix_developer_mode",
  cert_changed: "printers_fix_cert_changed", unauthorized: "printers_fix_unauthorized", klippy_not_ready: "printers_fix_klippy" };
export const hexOf = (s) => (/^[0-9A-Fa-f]{6}$/.test(s.color_hex || "") ? "#" + s.color_hex : "");
export const slotName = (s) => (s.spool && s.spool.name) || s.type || (s.present === true ? SW.t("printer_slot_unknown") : "");
// A printer that does not say what is in a slot (present unknown) is neither empty nor loaded, unless something is recorded there
export const slotFilled = (s) => s.present === true || (s.present !== false && !!(s.spool || s.type || hexOf(s)));
export const slotUnknown = (s) => s.present !== false && !slotFilled(s);

export function stateWord(p) {
  const st = p.configured === false ? "not_configured" : hooks.stateOf(p);
  return st === "unknown_model" ? "connected" : st;
}
export function stateBlock(p) {
  const st = p.configured === false ? "not_configured" : hooks.stateOf(p);
  if (st === "connecting") return [E("span", "printers-connecting", SW.spinner(), SW.t("common_connecting"))];
  if (st === "connected" || st === "unknown_model") {
    return [SW.status("connected"), st === "unknown_model" ? E("span", "status status--info status--s", SW.shape("s-diamond"), SW.t("printers_note_unknown_model")) : null];
  }
  if (st === "offline") return [SW.status("offline"), E("span", "coll__sub", SW.t(FIX.offline))];
  if (st === "not_configured") return [SW.status("not_configured"), E("span", "coll__sub", SW.t(klipperOf(p) ? "printers_fix_not_configured_klipper" : "printers_fix_not_configured"))];
  return [SW.status("needs_look"), E("span", "coll__sub", FIX[st] ? SW.t(FIX[st]) : sentence(st))];
}
const badgeFor = (st) => SW.status(st === "connected" || st === "unknown_model" ? "connected" : st === "offline" ? "offline" : st === "not_configured" ? "not_configured" : "needs_look");

export function slotStrip(p) {
  const slots = hooks.slotsOf(p), st = stateWord(p);
  if (p.configured === false) return [];
  if (st === "offline") return [E("span", "muted", SW.t("printers_slots_offline"))];
  if (!slots || !slots.length) return [E("span", "muted", SW.t("printers_slots_none"))];
  const loaded = slots.filter(slotFilled).length, unknown = slots.filter(slotUnknown).length, total = slots.length;
  return [E("div", "slot-strip slot-strip--compact",
    E("span", "slot-strip__swatches", { "aria-hidden": "true" }, slots.map((s) => SW.swatch(hexOf(s), { empty: s.present === false }))),
    E("span", "sr", slots.map((s) => (slotFilled(s) ? `${s.label} ${slotName(s)} ${hexOf(s)}` + (s.sensor_empty ? `, ${SW.t("slot_sensor_empty")}` : "") : SW.t(slotUnknown(s) ? "printers_slot_sr_unknown" : "printers_slot_sr_empty", { slot: s.label }))).join("; ") + "."),
    E("span", "slot-strip__count mono", { "aria-hidden": "true" }, SW.t(unknown ? "slot_count_unknown" : "slot_count", { loaded, total, unknown })))];
}

export function slotLines(p) {
  const slots = hooks.slotsOf(p);
  if (!slots || !slots.length) return E("p", "muted", SW.t(stateWord(p) === "offline" ? "printers_slots_offline" : "printers_slots_none"));
  return X("ul", { class: "slot-strip", "aria-label": SW.t("slot_list_label", { name: p.name }) }, slots.map((s) => X("li", { class: "slot-strip__row", data: { state: s.active ? "active" : null } },
    E("span", "slot-strip__label mono", s.label), SW.swatch(hexOf(s), { empty: s.present === false }),
    E("span", "slot-strip__name", slotFilled(s) ? [slotName(s), " ", E("span", "mono muted", hexOf(s))] : E("span", "muted", SW.t(slotUnknown(s) ? "slot_unknown" : "common_empty")), s.sensor_empty ? E("span", "muted", " · " + SW.t("slot_sensor_empty")) : null),
    E("span", "slot-strip__level", s.present !== false && s.spool && s.spool.remaining_weight != null ? E("span", "mono", SW.t("printers_slot_grams", { grams: Math.round(s.spool.remaining_weight) })) : null),
    E("span", "slot-strip__use", s.active ? SW.t("slot_in_use") : ""))));
}

function testResult(p, r) {
  const t = String(r.text || ""), m = (re) => re.exec(t);
  let x;
  const say1 = (key, vars) => SW.t(lockedNow() ? key.replace("printers_result_", "printers_result_locked_") : key, vars);
  if (klipperOf(p)) {
    if ((x = m(/^Moonraker at (.+):(\d+) answers; Klipper is (.+)$/))) return [say1("printers_result_klipper_ok", { host: x[1], port: x[2], state: x[3] }), true];
    if ((x = m(/^Moonraker at (.+):(\d+) answers but wants an API key/))) return [say1("printers_result_klipper_key", { host: x[1], port: x[2] }), "warn"];
    if ((x = m(/^no answer from Moonraker at (.+):(\d+)/))) return [say1("printers_result_klipper_none", { host: x[1], port: x[2] }), false];
    if ((x = m(/^(.+):(\d+) answers, but not as Moonraker/))) return [say1("printers_result_klipper_other", { host: x[1], port: x[2] }), false];
  } else {
    if ((x = m(/^(.+) answers; its certificate matches the pinned one$/))) return [say1("printers_result_bambu_pinned", { address: x[1] }), true];
    if ((x = m(/^(.+) answers; its certificate not pinned yet/))) return [say1("printers_result_bambu_new", { address: x[1] }), true];
    if ((x = m(/^(.+) answers; its certificate differs/))) return [say1("printers_result_bambu_differs", { address: x[1] }), false];
    if ((x = m(/^no answer from (.+):8883 \((.+)\)/))) return [say1("printers_result_bambu_none", { address: x[1], error_type: x[2] }), false];
  }
  return [hubText(scrub(p, t)), r.reachable];
}

const lastTest = {};
const testingText = (p) => (lockedNow() ? SW.t("printers_testing_name", { name: p.name }) : SW.t("printers_testing_address", { address: addressOf(p) }));
export async function testConnection(p, box, button) {
  if (standIn(p)) return onOwnRow(p, box, testConnection);
  if (lastTest[p.serial] && Date.now() - lastTest[p.serial] < 3000) { say(box, SW.t("printers_test_wait"), "warn"); return; }
  lastTest[p.serial] = Date.now();
  working(box, testingText(p));
  if (button) SW.busy(button, SW.t("common_testing"));
  try {
    const r = await api(printerPath(p, "test"), {}), [text, kind] = testResult(p, r);
    say(box, [text, " ", badgeFor(r.state)], kind);
  } catch (e) { say(box, scrub(p, e.message), false); } finally { if (button) SW.idle(button); }
}

export async function detect(p, box, button) {
  if (standIn(p)) return onOwnRow(p, box, detect);
  working(box, SW.t("printers_detecting", { name: p.name }));
  if (button) SW.busy(button, SW.t("printers_detecting", { name: p.name }));
  try {
    const d = await api(printerPath(p, "detect"), {});
    if (!d.ok) { say(box, hubText(scrub(p, d.message)), false); return; }
    const model = d.model || SW.t("common_klipper"), slots = (d.slots || []).join(", ");
    const head = SW.t(slots ? (d.verified ? "printers_detected" : "printers_detected_unconfirmed") : (d.verified ? "printers_detected_bare" : "printers_detected_bare_unconfirmed"), { model, slots });
    const warn = d.spoolman && d.spoolman.warning;
    say(box, [head, warn ? line("warn", "s-triangle", hubText(scrub(p, warn))) : null, d.message ? line("info", "s-diamond", hubText(scrub(p, d.message))) : null], true);
  } catch (e) { say(box, scrub(p, e.message), false); } finally { if (button) SW.idle(button); }
}

export async function act(box, label, path, body, done) {
  let out = null;
  await needCode(async () => {
    working(box, label);
    try { out = await api(typeof path === "function" ? await path() : path, { ...body, code: theCode() }); } catch (e) {
      if (e.locked) { SW.result(box, null); throw e; }
      say(box, hubText(e.message), false); return;
    }
    box._said = null; done(out);
  });
  return out;
}
export function sayWith(box, kind, text, action) { box._said = [kind, text]; return SW.result(box, kind, text, { action }); }

export function forgetPrinter(p, box, kind) {
  const o = kind === "dismiss" ? destroy("printers_dismiss_title", "printers_dismiss_body", "common_dismiss", { name: p.name })
    : destroy("printers_forget_title", "printers_forget_body_" + kind, "printers_forget", { name: p.name });
  return asking(box, () => freshPrinterPath(p, "forget"), o, undefined,
    (r) => say(box, SW.t(kind === "dismiss" ? "printers_dismissed" : "printers_forgotten", { name: p.name })
      + (r && r.listener ? " " + SW.t("printers_listener_note", { note: r.listener }) : ""), true));
}
export const renamePrinter = (p, box) => asking(() => boxNow(p, box), () => freshPrinterPath(p, "rename"), {
  kind: "entry", title: SW.t("printers_rename_title"), confirm: SW.t("common_rename"),
  fields: [entryField({ label: SW.t("common_field_name"), name: "name", value: p.name }, "common_error_name")],
}, ([name]) => ({ name: name.trim() }));

export function changeAddress(p, box) {
  const bambu = !klipperOf(p);
  let typed = "";
  return asking(box, () => freshPrinterPath(p, "address"), {
    kind: "entry", title: SW.t("printers_change_address_title", { name: p.name }), confirm: SW.t("printers_change_address"),
    fields: [entryField({ label: SW.t(bambu ? "printers_field_address" : "common_address"), name: "address", value: lockedNow() ? "" : bambu ? p.ip || "" : p.host, mono: true,
      hint: bambu ? SW.t("printers_change_address_hint_bambu") : SW.t("printers_change_address_hint_klipper", { port: p.port }) }, "common_error_address"),
    ...(bambu ? [entryField({ type: "secret", label: SW.t("common_field_access_code"), name: "access_code", mono: true,
      hint: SW.t("printers_change_address_code_hint") }, "common_error_access_code")] : [])],
  }, ([address, access]) => { typed = address.trim(); return { address: typed, ...(bambu ? { access_code: access } : {}) }; },
  (r) => say(box, SW.t("printers_address_changed", { address: typed, note: r.note ? hubText(r.note) : "" }).replace(/\s+/g, " "), true));
}
export const accessCode = (p, box) => asking(box, () => freshPrinterPath(p, "code"), {
  kind: "entry", title: SW.t("printers_access_code_title", { name: p.name }), confirm: SW.t(p.configured ? "printers_replace_access_code" : "common_connect"),
  fields: [entryField({ type: "secret", label: SW.t("common_field_access_code"), name: "access_code", mono: true, hint: SW.t("printers_access_code_hint") }, "common_error_access_code")],
}, ([code]) => ({ access_code: code }));
export const apiKey = (p, box) => asking(box, () => freshPrinterPath(p, "api_key"), {
  kind: "entry", title: SW.t("printers_key_title", { name: p.name }), confirm: SW.t("common_save_key"),
  fields: [entryField({ type: "secret", label: SW.t("common_moonraker_key"), name: "key", mono: true, hint: SW.t("printers_key_hint") }, "printers_error_key")],
}, ([key]) => ({ key: key.trim() }));
export const clearKey = (p, box) => asking(box, () => freshPrinterPath(p, "api_key"),
  destroy("printers_clear_key_title", "printers_clear_key_body", "printers_clear_key_confirm", { name: p.name }), () => ({ key: "" }));
export const forgetCertificate = (p, box) => asking(box, () => freshPrinterPath(p, "unpin"), {
  ...destroy("printers_forget_cert_title", "printers_forget_cert_body", "printers_forget_cert", { name: p.name, address: p.ip }),
  fields: [entryField({ type: "secret", label: SW.t("common_field_access_code"), name: "access_code", mono: true, hint: SW.t("printers_forget_cert_hint") }, "common_error_access_code")],
}, ([access]) => ({ access_code: access }));

export function usePrinter(p, box) {
  const key = SW.field({ type: "secret", label: SW.t("common_moonraker_key"), optional: true, name: "api_key", mono: true, hint: SW.t("printers_key_hint") });
  return asking(box, () => freshPrinterPath(p, "connect"), { kind: "entry", title: SW.t("printers_use_title", { name: p.name }),
    text: SW.t("printers_use_body", { host: p.host, port: p.port }), confirm: SW.t("printers_use"), fields: [key] },
  ([k]) => ({ api_key: k.trim() }),
  (r) => say(box, r && r.listener ? SW.t("printers_listener_note", { note: r.listener }) : "Saved.", true));
}

const reporting = new Set();
export async function collectReport(p, box) {
  if (reporting.has(p.serial)) return null;
  reporting.add(p.serial);
  try {
    const inside = () => drawer && drawer.kind === "reports" && drawer.serial === p.serial;
    const r = await act(box, SW.t("printers_reporting", { name: p.name }), () => freshPrinterPath(p, "report"), {}, () => {});
    if (!r) return null;
    await hooks.refresh(hooks.listEl() || box);
    const text = SW.t("printers_report_saved", { report: r.name, note: r.note || "" }).trim();
    if (inside()) { say(box, text, true); drawer.reload(); }
    else sayWith(box, "ok", text, { label: SW.t("printers_saved_reports"), name: SW.t("printers_reports_title", { name: p.name }), run: () => openReports(p) });
    return r;
  } finally { reporting.delete(p.serial); }
}

const mapping = {}, mapSlots = {}, mapShown = {};
export const mapSlot = (p) => mapSlots[p.serial] || (mapSlots[p.serial] = slot());
export const showProgress = (p) => { const m = mapShown[p.serial]; if (m) SW.result(mapSlot(p), "run", m.textEl, { action: m.stop }); };
const mapLines = (v) => [...(v.problems || []).map((t) => line("bad", "s-octagon", hubText(t))),
  ...(v.notes || []).map((t) => line("info", "s-diamond", hubText(t))),
  v.report_why ? line("warn", "s-triangle", hubText(v.report_why)) : null];

export async function startMap(p, box) {
  if (!(await SW.ask({ title: SW.t("printers_map_title", { name: p.name }), text: SW.t("printers_map_body"), confirm: SW.t("printers_map_slots") }))) return;
  const r = await act(box, SW.t("printers_mapping"), () => freshPrinterPath(p, "map"), {}, () => {});
  if (r) { followMap(p, box); return; }
  try { if ((await api(printerPath(p, "map"))).state === "running") followMap(p, box); } catch { /* refusal in box */ }
}

export function followMap(p, box) {
  if (mapping[p.serial]) return;
  mapping[p.serial] = true;
  const prog = mapSlot(p), textEl = E("span", null, SW.t("printers_mapping"));
  let shown = false;
  const stop = { label: SW.t("common_stop"), name: SW.t("common_stop") + ": " + p.name,
    run: () => act(box, SW.t("common_working"), printerPath(p, "map/stop"), {}, () => { if (mapping[p.serial]) SW.result(box, null); }) };
  const tick = async () => {
    let v;
    try { v = await api(printerPath(p, "map")); } catch (e) {
      mapping[p.serial] = false; delete mapShown[p.serial]; SW.result(prog, null); say(box, scrub(p, e.message), false); return;
    }
    if (v.state === "running") {
      textEl.textContent = v.step ? `${SW.t("printers_mapping")} ${v.step}` : SW.t("printers_mapping");
      if (!shown) { shown = true; if (box.dataset.state === "run") { box._said = null; SW.result(box, null); } mapShown[p.serial] = { textEl, stop }; showProgress(p); }
      setTimeout(tick, 1500); return;
    }
    mapping[p.serial] = false; delete mapShown[p.serial]; SW.result(prog, null);
    if (!v.state || v.state === "none") return;
    const failed = v.state === "failed", slots = (v.slots || []).map((s) => s.label).join(", "), lines = mapLines(v);
    if (failed) sayWith(box, "bad", [SW.t("printers_map_failed"), ...lines, E("div", "muted", SW.t("printers_map_failed_hint"))],
      { label: SW.t("printers_map_loading"), name: SW.t("printers_map_loading") + ": " + p.name, run: () => manualMap(p, box) });
    else say(box, [v.state === "done" ? SW.t("printers_mapped", { slots }) : SW.t("printers_map_state", { state: nice(v.state) }), ...lines], v.state === "done" ? true : "neutral");
  };
  tick();
}

let drawer = null;
export const getDrawer = () => drawer;

export function openDrawer(kind, p, title, body, foot, o = {}) {
  const id = `drawer-${kind}-${keyOf(p.serial)}`;
  const close = SW.iconBtn("close", SW.t("detail_close", { name: title }), { cls: "detail__close", run: (e) => { e.stopPropagation(); requestClose(); } });
  const region = X("section", { class: "detail detail--drawer", id, "aria-labelledby": id + "-title" },
    E("header", "detail__head", X("h2", { class: "detail__title", id: id + "-title", tabindex: "-1", text: title }), close),
    E("div", "drawer__body", body), foot ? E("div", "detail__foot", foot) : null);
  const dlg = X("dialog", { class: "dialog dialog--drawer", "aria-labelledby": id + "-title" }, region);
  const address = o.address || `#printers/${encodeURIComponent(p.serial)}/${kind}`, back = o.back || addressHash(p);
  drawer = { kind, serial: p.serial, address, region, running: () => false, busy: () => false, dirty: () => 0, reload() {}, end() {}, ...o };
  hooks.setTitle(title);
  SW.modal(dlg, { temp: true, scrim: true });
  dlg.addEventListener("cancel", (e) => {
    if (drawer && drawer.region === region && (drawer.running() || drawer.busy() || drawer.dirty())) { e.preventDefault(); requestClose(); }
    else if (region.querySelector('form[data-state="dirty"]')) { e.preventDefault(); SW.closeDetail(region); }
  });
  dlg.addEventListener("close", () => {
    for (const f of dlg.querySelectorAll("input[type=password]")) f.value = "";
    const d = drawer;
    if (!d || d.region !== region) return;
    d.end(); drawer = null;
    if (location.hash === address) { history.replaceState(null, "", back); hooks.setTitle(hooks.expandedTitle()); }
  }, { once: true });
  SW.openModal(dlg, o.opener);
  region.querySelector(".detail__title").focus({ preventScroll: true });
  return drawer;
}

export function closeDrawerAsync() {
  if (!drawer) return Promise.resolve();
  const d = drawer, dlg = d.region.closest("dialog");
  d.end();
  if (!dlg) { drawer = null; return Promise.resolve(); }
  return new Promise((done) => { dlg.addEventListener("close", () => setTimeout(done), { once: true }); dlg.close(); });
}

export async function requestClose() {
  const d = drawer;
  if (!d) return;
  if (d.busy()) { say(d.result, SW.t("common_busy_wait"), "warn"); return; }
  if (d.running()) {
    const p = (S.printers.list.find((x) => x.serial === d.serial)) || { name: d.serial };
    const stopIt = await SW.ask({ kind: "destructive", title: SW.t("printers_load_stop_title", { name: p.name }), text: SW.t("printers_load_stop_body"),
      confirm: SW.t("printers_load_stop"), cancel: SW.t("printers_load_keep") });
    if (!stopIt) return;
    if (d.stop) await d.stop();
  } else if (d.dirty() && !(await SW.leaveAsk(SW.t("form_leave_first", { count: d.dirty(), group: SW.t("printers_add") })))) return;
  if (drawer === d) SW.closeDetail(d.region);
}

export function addressNow() {
  const [section, id, what] = location.hash.slice(1).split("/").map((s) => { try { return decodeURIComponent(s); } catch { return s; } });
  return section === PRINTERS ? { id: id || "", what: what || "" } : { id: "", what: "" };
}
export function pushAddress(p, what) { if (!lockedNow()) history.pushState(null, "", addressHash(p, what)); }

export const pcell = (col, kids, key, prio) => X("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": prio },
  key ? E("span", "coll__key", { "aria-hidden": "true" }, key) : null, kids);

function reportTable(p, reports, result) {
  const rows = reports.map((r) => E("div", "coll__item", { role: "rowgroup", "data-id": r.name }, E("div", "coll__row", { role: "row" },
    pcell("name", E("span", "mono", r.name)),
    pcell("date", fmtDate(r.at) || "", SW.t("printers_reports_made"), 2),
    pcell("size", SW.t("printers_reports_size", { size: Math.max(1, Math.round(r.size / 1024)) }), SW.t("common_col_size"), 2),
    pcell("actions", E("div", "actions", SW.btn(SW.t("common_download"), { icon: "download",
      run: () => coded(result, () => download(printerPath(p, "reports/" + encodeURIComponent(r.name)), { code: theCode() }, r.name)) }))))));
  return X("div", { class: "coll coll--reports", role: "table", "aria-label": SW.t("printers_saved_reports") },
    E("div", "coll__head", { role: "rowgroup" }, E("div", "coll__row", { role: "row" },
      ["name", "date", "size", "actions"].map((c) => X("div", { class: "coll__cell", role: "columnheader", "data-col": c, "data-prio": c === "date" || c === "size" ? 2 : 1 },
        c === "actions" ? E("span", "sr", SW.t("common_actions")) : SW.t(c === "name" ? "common_field_name" : c === "date" ? "printers_reports_made" : "common_col_size"))))),
    ...rows);
}

export async function openReports(p) {
  if (location.hash !== `#printers/${encodeURIComponent(p.serial)}/reports`) pushAddress(p, "reports");
  const list = E("div"), result = E("p", "result", { role: "status" }), foot = E("div", "actions", SW.btn(SW.t("printers_collect_report"), { run: () => collectReport(p, result) }));
  const load = () => {
    const open = SW.lock.state !== "locked";
    if (!open) { list.replaceChildren(SW.banner({ kind: "info", inline: true, text: SW.t("printers_reports_locked"), actions: [SW.btn(SW.t("common_unlock_to_show"), { run: (e) => globalThis.SW_LOCK.unlock(null, null, null, e.currentTarget) })] })); return; }
    const L = SW.loading(list, { thing: SW.t("printers_saved_reports"), items: 2, onTry: load, title: SW.t("printers_reports_error") });
    freshPrinterPath(p, "reports").then((path) => api(path, { code: theCode() })).then((r) => {
      L.done(r.reports.length ? reportTable(p, r.reports, result) : SW.empty({ icon: "logs", title: SW.t("printers_reports_empty"), level: 3 }));
    }, (e) => { L.done(); if (e.locked) { SW.setLock("locked"); return; } L.done(SW.errorState({ title: SW.t("printers_reports_error"), text: hubText(e.message), level: 3, onTry: load })); });
  };
  const d = openDrawer("reports", p, SW.t("printers_reports_title", { name: p.name }), [list, result], foot, { opener: document.activeElement, reload: load });
  const onLock = () => { if (d.region.isConnected) load(); else document.removeEventListener("sw:lock", onLock); };
  document.addEventListener("sw:lock", onLock);
  load();
}

const manualOn = {}, starting = new Set();
export async function manualMap(p, box, start = true) {
  let base = printerPath(p, "manual-map"), v = null;
  if (start) {
    if (starting.has(p.serial)) return;
    starting.add(p.serial);
  }
  if (!start) box.setAttribute("aria-busy", "true");
  try {
    if (start) await coded(box, async () => { base = await freshPrinterPath(p, "manual-map"); v = await api(base + "/start", { code: theCode() }); });
    else {
      try { v = await api(base); } catch (e) { if (e.status !== 404 && e.status !== 409) throw e; }
    }
    if (start && !v) return;
    await closeDrawerAsync();
    openLoadDrawer(p, box, v);
  } finally {
    if (start) starting.delete(p.serial);
    else box.removeAttribute("aria-busy");
  }
}
export const loadByHand = (p, box) => manualMap(p, box, true);

function openLoadDrawer(p, _box, first) {
  const base = printerPath(p, "manual-map");
  if (location.hash !== `#printers/${encodeURIComponent(p.serial)}/load-map`) pushAddress(p, "load-map");
  const sheet = E("div"), note = E("p", "result result--block", { role: "status" });
  let v = first || { open: false, positions: [], summary: "" }, shown = { pos: null, vals: {} }, picks = {}, timer = 0, ended = false;
  const send = (what, body) => coded(note, async () => { v = await api(`${base}/${what}`, { session: v.session, code: theCode(), ...body }); draw(); });
  const offer = (share) => coded(note, async () => { const r = await api(`${base}/offer`, { session: v.session, code: theCode(), share }); v.offer_report = false; draw(); say(note, r.message, true); });
  const begin = async () => { if (starting.has(p.serial)) return; starting.add(p.serial); try { await coded(note, async () => { v = await api(base + "/start", { code: theCode() }); draw(); loop(); }); } finally { starting.delete(p.serial); } };
  openDrawer("load-map", p, SW.t("printers_load_title", { name: p.name }), [sheet, note], null,
    { opener: document.activeElement, running: () => !!(v && v.open), stop: () => (v && v.open ? send("stop", {}) : Promise.resolve()), end: () => { ended = true; clearTimeout(timer); manualOn[p.serial] = false; } });
  const status = (q) => (q.status === "confirmed" ? SW.status("done", { text: SW.t(q.nozzle ? "printers_load_confirmed" : "printers_load_confirmed_plain", { label: q.reported_label, nozzle: q.nozzle }) })
    : q.status === "by_hand" ? SW.status("note", { text: SW.t("printers_load_by_hand", { label: q.reported_label }) })
    : !q.status || q.status === "pending" || q.status === "waiting" ? SW.status("not_set", { text: SW.t("printers_load_waiting") }) : SW.status("off", { text: sentence(q.status).replace(/\.$/, "") }));
  const keep = (k, f) => { picks[k] = f._control; if (shown.vals[k] !== undefined && [...f._control.options].some((o) => o.value === shown.vals[k])) f._control.value = shown.vals[k]; return f; };
  const draw = () => {
    if (ended) return;
    const st = v.step, pos = st ? st.position.id : null;
    shown = { pos, vals: shown.pos === pos ? Object.fromEntries(Object.entries(picks).map(([k, e]) => [k, e.value])) : {} }; picks = {};
    let ask = null;
    if (st && st.seen && st.ask) {
      const otherOpts = v.positions.filter((q) => q.id !== st.position.id).map((q) => ({ value: q.id, label: q.label }));
      const other = otherOpts.length ? keep("other", SW.field({ type: "select", label: SW.t("printers_load_no"), name: "other", options: otherOpts, value: otherOpts[0].value })) : null;
      const noz = v.dual_nozzle && !st.seen.nozzle_reported ? keep("noz", SW.field({ type: "select", label: SW.t("common_field_nozzle"), name: "nozzle", options: [{ value: "right", label: SW.t("printers_load_nozzle_right") }, { value: "left", label: SW.t("printers_load_nozzle_left") }] })) : null;
      const nozzle = () => (st.seen.nozzle_reported ? st.seen.nozzle : noz ? noz._control.value : null);
      ask = E("div", "printers-ask", E("p", null, st.ask), noz,
        E("div", "actions", SW.btn(SW.t("common_yes"), { cls: "btn--primary", run: () => send("confirm", { position: st.position.id, reported: st.seen.reported, nozzle: nozzle() }) })),
        other ? E("div", "printers-ask__other", other, SW.btn(SW.t("printers_load_save"), { run: () => send("confirm", { position: other._control.value, reported: st.seen.reported, nozzle: nozzle() }) })) : null);
    } else if (st && !v.reports_loads) {
      const pick = keep("pick", SW.field({ type: "select", label: SW.t("printers_load_slot"), name: "slot", options: (v.choices || []).map((c, i) => ({ value: String(i), label: c.label })) }));
      ask = E("div", "printers-ask", pick, E("div", "actions", SW.btn(SW.t("printers_load_save_unchecked"), { cls: "btn--primary", run: () => send("confirm", { position: st.position.id, reported: v.choices[Number(pick._control.value)].reported, by_hand: true }) })));
    } else if (st && st.seen && !st.seen.settled) ask = E("p", "muted", SW.spinner(), SW.t("printers_load_settling"));
    const positions = X("div", { class: "coll coll--load", role: "table", "aria-label": SW.t("printers_manual_positions") },
      E("div", "coll__head", { role: "rowgroup" }, E("div", "coll__row", { role: "row" }, ["position", "status"].map((c) => X("div", { class: "coll__cell", role: "columnheader", "data-col": c }, SW.t(c === "position" ? "printers_load_col_position" : "common_field_status"))))),
      v.positions.map((q) => E("div", "coll__item", { role: "rowgroup", "data-id": q.id }, E("div", "coll__row", { role: "row" }, pcell("position", E("span", "mono", q.label), SW.t("printers_load_col_position")), pcell("status", status(q), SW.t("common_field_status"))))));
    const idle = !st && !v.open && !v.summary;
    sheet.replaceChildren(...[E("p", null, st ? st.say : v.summary || SW.t("printers_load_idle")), ask,
      st ? E("div", "actions", SW.btn(SW.t("printers_load_skip", { position: st.position.label }), { cls: "btn--ghost", run: () => send("skip", { position: st.position.id }) }),
        SW.btn(SW.t("printers_load_stop"), { run: async () => { if (await SW.ask({ kind: "destructive", title: SW.t("printers_load_stop_title", { name: p.name }), text: SW.t("printers_load_stop_body"), confirm: SW.t("printers_load_stop"), cancel: SW.t("printers_load_keep") })) await send("stop", {}); } })) : null,
      st && v.summary ? E("p", "muted", v.summary) : null, idle ? E("div", "actions", SW.btn(SW.t("printers_manual_start"), { cls: "btn--primary", run: begin })) : positions,
      !v.open && v.offer_report ? E("div", "printers-offer", E("p", null, SW.t("printers_load_offer")),
        E("div", "actions", SW.btn(SW.t("printers_load_offer_yes"), { cls: "btn--primary", run: () => offer(true) }), SW.btn(SW.t("printers_load_offer_no"), { run: () => offer(false) }))) : null].filter(Boolean));
  };
  const loop = () => {
    clearTimeout(timer); manualOn[p.serial] = true;
    const tick = async () => {
      if (ended || !v || !v.open) { manualOn[p.serial] = false; return; }
      const was = JSON.stringify(v);
      try { v = await api(base); } catch (e) { manualOn[p.serial] = false; say(note, e.message, false); return; }
      if (JSON.stringify(v) !== was) draw();
      timer = setTimeout(tick, 2000);
    };
    timer = setTimeout(tick, 2000);
  };
  draw(); if (v.open) loop();
}
