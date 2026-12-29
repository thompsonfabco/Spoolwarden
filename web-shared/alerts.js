// Spoolwarden shared alerts: the alert banner host, the
// Alerts list, the events poller and the browser-notification helper.
// With alerts.css, loaded by every interface that shows alerts.
// Exports alert helpers and sets globalThis.SW_ALERTS. It reads GET api/events with
// api(); nothing here writes to the Hub. Texts: the `alert_*` keys of the string catalogue.
import {
  ALERTS_DEFAULT_LIMIT,
  ALERTS_PAINT_INTERVAL_MS,
  ALERTS_POLL_INTERVAL_MS,
  ALERTS_ROLE_CLEAR_MS,
  ALERTS_SKEW_MS,
  DAY_MS,
  WEEK_MS,
} from "./constants.js";
import { api, ask, banner, btn, field, h, icon, openModal, t, toast, toggle } from "./components.js";

const doc = document;
const E = (tag, cls, ...kids) => h(tag, { class: cls }, ...kids);
const FLAG = "spoolwarden.alerts.notifications"; // Browser opt-in for system notifications.

// ----- CONTRACT NAMES TO CHECK AGAINST EA3 -----
// Names this file GUESSES because the design left them open; when EA3 lands, check each against the real event `data`.
// A list is tried in order, the first one present wins. Also guessed (keys of PLACES and HUB_HREF below): action.place values
// printer, storage-use (or storage), running-low, devices. Other data names read (settled): job, percent, reason, text, free,
// total, spool, filament, last_seen; subject.name is the printer or device name.
const CONTRACT = {
  data: {
    others: ["others", "in_stock"],              // spool.low: how many more of the filament are in stock
    grams: ["grams", "grams_left"],              // spool.low: what is left on the spool
    pausedWhy: ["reason_text", "stage"],         // print.paused: the sentence after "paused at n %"
    failedWhy: ["error", "error_text"],          // print.failed: the sentence after "stopped at n %" (reason "cancelled" has its own)
  },
};
const pick = (d, names) => { for (const n of names) if (d[n] != null && d[n] !== "") return d[n]; return null; };

// ----- texts: the catalogue's own (strings/en.json holds every alert_* key) -----
const tx = t;

// ----- what an event says: title, sentence and the place that fixes it -----
const num = (n) => (n == null || n === "" ? null : n);
const size = (n) => {
  const v = typeof n === "string" && /^\d+(\.\d+)?$/.test(n.trim()) ? Number(n) : n;          // a stored value is text
  if (typeof v !== "number") return n;
  for (const [unit, step] of [["TB", 1e12], ["GB", 1e9], ["MB", 1e6], ["kB", 1e3]]) if (v >= step) { const x = v / step; return (x >= 10 || step < 1e9 ? x.toFixed(0) : x.toFixed(1)) + " " + unit; }
  return v.toFixed(0) + " B";          // as the Hub writes a size (alerts_api.size_text)
};
const pad = (n) => String(n).padStart(2, "0");
let clock = () => Date.now();
const at = (e) => Date.parse(e.at) || 0;
function stamp(ms) {
  const d = new Date(ms), hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short" }) + " " + hm;
}
function ago(ms) {
  const m = Math.max(0, Math.floor((clock() - ms) / 60000));
  if (m < 1) return tx("alert_just_now");
  if (m < 60) return tx("alert_minutes_ago", { count: m });
  if (m < 1440) return tx("alert_hours_ago", { count: Math.floor(m / 60) });
  return tx("alert_days_ago", { count: Math.floor(m / 1440) });
}
// [title key, title values, sentence parts]; a null value in a sentence falls back to the Hub's own built text
function words(e) {
  const d = e.data || {}, sub = (e.subject && e.subject.name) || null, bad = e.severity === "bad";
  const last = num(d.last_seen) != null ? Date.parse(d.last_seen) || at(e) : at(e);
  switch (e.kind) {
    case "print.runout": return [["alert_title_runout", { printer: sub }], [["alert_text_runout", { job: num(d.job), percent: num(d.percent) }]]];
    case "print.paused": return [["alert_title_paused", { printer: sub }], [["alert_text_paused", { job: num(d.job), percent: num(d.percent) }], pick(d, CONTRACT.data.pausedWhy)]];
    case "print.failed": return [["alert_title_failed", { printer: sub }], [["alert_text_failed", { job: num(d.job), percent: num(d.percent) }], pick(d, CONTRACT.data.failedWhy) || (d.reason === "cancelled" ? tx("alert_cancelled") : null)]];
    case "printer.error": return [["alert_title_error", { printer: sub }], [d.text || d.error || null]];
    case "print.finished": return [["alert_title_finished", { printer: sub }], [["alert_text_finished", { job: num(d.job) }]]];
    case "storage.low": return [[bad ? "alert_title_storage_bad" : "alert_title_storage_warn", {}],
      [[bad ? "alert_text_storage_bad" : "alert_text_storage_warn", { free: size(num(d.free)), total: size(num(d.total)), percent: num(d.percent) }]]];
    case "spool.low": {
      const more = num(pick(d, CONTRACT.data.others));
      return [["alert_title_low", { filament: num(d.filament) }], [["alert_text_low", { id: num(d.spool), grams: num(pick(d, CONTRACT.data.grams)) }],
        more == null ? null : more > 0 ? ["alert_text_low_more", { count: more }] : ["alert_text_low_last", {}]]];
    }
    case "device.down": return [["alert_title_device_down", { device: sub }], [["alert_text_device_down", { time: stamp(last) }]]];
    case "printer.offline": return [["alert_title_offline", { printer: sub }], [["alert_text_offline", { time: stamp(last) }]]];
    case "rule.alert": {
      const about = e.subject && e.subject.type !== "hub" ? sub || num(e.subject.id) : null;
      return [null, [[about ? "alert_text_rule_about" : "alert_text_rule", { rule: num(d.rule), event: num(d.event), ...(about ? { subject: about } : {}) }],
        d.held ? ["alert_text_rule_held", {}] : null]];
    }
    default: return null;
  }
}
const have = (vars) => Object.values(vars).every((v) => v != null);
export function describe(e) {
  const w = words(e);
  let title = e.title || "", text = e.text || "";
  if (w && (!w[0] || have(w[0][1]))) {
    if (w[0]) title = tx(w[0][0], w[0][1]);
    const parts = w[1].filter((p) => p != null);
    if (parts.length && parts.every((p) => typeof p === "string" || have(p[1]))) text = parts.map((p) => (typeof p === "string" ? p : tx(p[0], p[1]))).join(" ");
  }
  return { kind: e.severity === "bad" ? "bad" : e.severity === "ok" ? "ok" : e.severity === "info" ? "info" : "warn", title, text, action: actionOf(e) };
}
const PLACES = { printer: "alert_open_printer", "storage-use": "alert_show_storage", storage: "alert_show_storage", "running-low": "alert_show_low",
  devices: "alert_open_devices" };
const PLACE_OF = { "print.runout": "printer", "print.paused": "printer", "print.failed": "printer", "printer.error": "printer", "print.finished": "printer",
  "printer.offline": "printer", "storage.low": "storage-use", "spool.low": "running-low", "device.down": "devices" };
function actionOf(e) {
  const place = (e.action && e.action.place) || PLACE_OF[e.kind] || (e.kind === "rule.alert" && e.subject && { printer: "printer", device: "devices" }[e.subject.type]);
  if (!PLACES[place]) return null;
  return { place, id: (e.action && e.action.id) || (e.subject && e.subject.id) || null, label: tx(PLACES[place]) };
}
// where an action goes: the Hub page's addresses; an interface with other places passes `href` or `open`
const HUB_HREF = { printer: "#printers", "storage-use": "#overview/storage-use", storage: "#overview/storage-use", "running-low": "#overview/running-low", devices: "#devices" };

// ----- state -----
const alertState = { cursor: null, events: new Map(), conditions: [], raised: new Map(), first: true, painted: false };
const opts = { host: null, interval: ALERTS_POLL_INTERVAL_MS, href: (a) => HUB_HREF[a.place] || null, open: null, limit: ALERTS_DEFAULT_LIMIT };
let loaded = 0;                 // the clock when the page started polling; events from before it (less the clock skew allowed) never arrive as new
let timer = 0, tick = 0, running = false, polling = false, pollPending = false, host = null, dlg = null;
const shown = new Map();      // banner key -> {ver, el}
const rank = (s) => (s === "bad" ? 2 : s === "warn" ? 1 : 0);

// Browser delivery preferences are scoped to this surface and the Hub's verified feed audience.
let deliveryScope = "local", accountSchedule = null;
const deliveryDefaults = () => ({ enabled: false, zone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  start: "22:00", end: "07:00", urgent: false, digest: false }); // Initial quiet-hours choices.
function journal(change) {
  const key = "spoolwarden.alert-delivery.v1." + (globalThis.location?.pathname || "/") + "." + deliveryScope;
  let data = {};
  try { data = JSON.parse(localStorage.getItem(key) || "{}"); } catch { /* Storage is unavailable. */ }
  if (!data || typeof data !== "object" || Array.isArray(data)) data = {};
  if (change) {
    const before = JSON.stringify(data);
    change(data);
    if (JSON.stringify(data) === before) return data;
    try { localStorage.setItem(key, JSON.stringify(data)); } catch { /* Storage is unavailable. */ }
  }
  return data;
}
function quietHours(schedule) {
  if (!schedule.enabled) return false;
  const time = new Intl.DateTimeFormat("en-GB", { timeZone: schedule.zone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(clock());
  return schedule.start < schedule.end ? schedule.start <= time && time < schedule.end : time >= schedule.start || time < schedule.end;
}
function fingerprint(e) { return e.condition ? "c:" + e.condition.key : "e:" + e.id; }
function isMuted(entry, e) {
  return entry && rank(e.severity) <= rank(entry.severity) && (entry.ack || entry.until > clock());
}
function manageAlert(e, action) {
  journal((data) => {
    const entries = data.entries ||= {}, key = fingerprint(e);
    entries[key] = { ...entries[key], severity: e.severity, ack: action === "ack", until: action === "snooze" ? clock() + 3600000 : 0 };
  });
  paint();
}
export function schedulePanel(title, initial, save) {
  const inputs = {}, result = h("p", { role: "status" });
  const fields = [["enabled","checkbox"], ["zone","text"], ["start","time"], ["end","time"], ["urgent","checkbox"], ["digest","checkbox"]];
  const panel = h("fieldset", {}, h("legend", {}, tx(title)));
  for (const [name, type] of fields) {
    const label = tx("alert_quiet_" + name);
    const row = type === "checkbox" ? toggle({ label, checked: initial[name] }) : field({ type, label, value: initial[name] });
    inputs[name] = row._control;
    panel.append(row);
  }
  panel.append(btn(tx("alert_quiet_save"), { run: async () => {
    const values = Object.fromEntries(fields.map(([name, type]) => [name, type === "checkbox" ? inputs[name].checked : inputs[name].value]));
    try {
      new Intl.DateTimeFormat("en", { timeZone: values.zone });
      if (!values.start || !values.end || values.start === values.end) throw new Error(tx("alert_quiet_time_error"));
      await save(values);
      result.textContent = tx("alerts_saved");
    } catch (e) { result.textContent = e.message; }
  } }), result);
  return panel;
}
export function browserSchedule() {
  return schedulePanel("alert_browser_schedule", accountSchedule || journal().schedule || deliveryDefaults(), async (values) => {
    if (accountSchedule && opts.saveSchedule) accountSchedule = (await opts.saveSchedule(values)).schedule;
    else journal((data) => { data.schedule = values; if (!values.digest) delete data.pending; });
  });
}

// the banners wanted now: raised conditions (alert types that are on), then moments (warn or bad, at most 24 h old)
function candidates() {
  const out = [];
  for (const c of alertState.conditions) {
    if (c.alert === false || !c.condition) continue;
    out.push({ key: c.condition.key, ver: `${c.id}:${c.severity}`, e: c, at: at(c), condition: true });
  }
  for (const e of alertState.events.values()) {
    if (e.alert !== true || rank(e.severity) === 0 || (e.condition && e.condition.state !== "cleared") || clock() - at(e) > DAY_MS) continue;
    out.push({ key: "e" + e.id, ver: `${e.id}:${e.severity}`, e, at: at(e), condition: false });
  }
  return out.sort((a, b) => rank(b.e.severity) - rank(a.e.severity) || b.at - a.at || b.e.id - a.e.id);
}
function dismissalPrefix() {
  return deliveryScope === "local" ? "alert." : "scoped-alert." + deliveryScope + ".";
}
const dismissed = (c) => keep.get("spoolwarden.dismissed." + dismissalPrefix() + c.key) === c.ver;
// Read and clear only dismissal keys belonging to the current alert audience.
const keep = { get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  keys(prefix) { try { return Object.keys(localStorage).filter((k) => k.startsWith(prefix)); } catch (e) { return []; } },
  del(k) { try { localStorage.removeItem(k); } catch (e) { /* none */ } } };
const hrefOf = (a) => (opts.href ? opts.href(a) : null);
function actionEl(a, name, primary) {
  if (!a) return null;
  const cls = "btn" + (primary ? " btn--primary" : "");
  if (opts.open) return btn(a.label, { cls, name: `${a.label}: ${name}`, run: () => { if (dlg && dlg.open) dlg.close(); opts.open(a); } });
  const href = hrefOf(a);
  return href ? h("a", { class: cls, href, "aria-label": `${a.label}: ${name}`, on: { click: () => { if (dlg && dlg.open) dlg.close(); } } }, a.label) : null;
}
const timeOf = (c) => (!c.at ? "" : c.condition ? tx("alert_since", { time: stamp(c.at) }) : tx("alert_time_stamped", { ago: ago(c.at), time: stamp(c.at) }));

function makeBanner(c, late) {
  const d = describe(c.e), time = E("span", "alert__time", timeOf(c));
  if (c.at) time.title = new Date(c.at).toLocaleString();
  const el = banner({ kind: d.kind === "bad" ? "bad" : "warn", title: d.title, text: [d.text, " ", time], late,
    actions: actionEl(d.action, d.title, true), dismiss: dismissalPrefix() + c.key, version: c.ver });
  if (!el) return null;
  el.dataset.alert = c.key;
  if (late) setTimeout(() => el.removeAttribute("role"), ALERTS_ROLE_CLEAR_MS);       // announced once; later time changes are not
  return el;
}
export function paint() {
  if (!host) return;
  const all = candidates(), live = new Set(all.map((c) => c.key));
  const prefix = "spoolwarden.dismissed." + dismissalPrefix();
  for (const k of keep.keys(prefix)) if (!live.has(k.slice(prefix.length))) keep.del(k);
  const entries = journal().entries || {};
  const vis = all.filter((c) => !dismissed(c) && !isMuted(entries[fingerprint(c.e)], c.e)), top = vis.slice(0, 2), els = [];
  for (const [k, s] of [...shown]) if (!top.some((c) => c.key === k && c.ver === s.ver)) shown.delete(k);
  for (const c of top) {
    let s = shown.get(c.key);
    if (!s || !s.el.isConnected) {
      const el = makeBanner(c, alertState.painted);
      if (!el) continue;
      shown.set(c.key, s = { ver: c.ver, el });
    }
    const tm = s.el.querySelector(".alert__time"), now = timeOf(c);
    if (tm && tm.textContent !== now) tm.textContent = now;
    if (tm && c.at) { const title = new Date(c.at).toLocaleString(); if (tm.title !== title) tm.title = title; }
    els.push(s.el);
  }
  if (vis.length > top.length) {
    let more = host.querySelector(".alert-more");
    const label = tx("alert_more", { count: vis.length - top.length });
    if (!more) more = E("p", "alert-more", btn(label, { cls: "btn--ghost", action: "alerts-more", run: (ev) => openList(ev.currentTarget) }));
    const b = more.querySelector("button");
    if (b.textContent !== label) b.textContent = label;
    els.push(more);
  }
  if (els.length !== host.children.length || els.some((el, i) => host.children[i] !== el)) host.replaceChildren(...els);
  alertState.painted = true;
}

// ----- the Alerts list: raised conditions first, then the alert events of the last 7 days, newest first -----
function row(c) {
  const d = describe(c.e), name = d.title;
  const act = actionEl(d.action, name, false);
  const time = E("span", "alert-row__time", timeOf(c));
  if (c.at) time.title = new Date(c.at).toLocaleString();
  return h("li", { class: `alert-row alert-row--${d.kind}` }, icon(d.kind === "bad" ? "error" : d.kind === "ok" ? "check" : d.kind === "info" ? "info" : "warning"),
    E("div", "alert-row__body", E("b", "alert-row__title", d.title), d.text ? E("span", "alert-row__text", d.text) : null,
      time), act, c.condition ? h("div", { class: "actions" },
        ...["snooze", "ack", "resume"].map((action) => btn(tx("alert_action_" + action), { run: () => {
          manageAlert(c.e, action);
          time.textContent = tx("alert_done_" + action);
        } }))) : null);
}
function listBody() {
  const raised = alertState.conditions.filter((c) => c.condition).map((c) => ({ key: c.condition.key, e: c, at: at(c), condition: true }))
    .sort((a, b) => rank(b.e.severity) - rank(a.e.severity) || b.at - a.at);
  const ids = new Set(raised.map((c) => c.e.id));
  const events = [...alertState.events.values()].filter((e) => e.alert === true && !ids.has(e.id) && clock() - at(e) <= WEEK_MS)
    .sort((a, b) => at(b) - at(a) || b.id - a.id).map((e) => ({ key: "e" + e.id, e, at: at(e), condition: false }));
  const group = (title, rows) => (rows.length ? [h("h3", { class: "alert-list__heading", text: title }), E("ul", "alert-list__items", rows.map(row))] : []);
  if (!raised.length && !events.length) return E("div", "alert-list", E("p", "alert-list__empty", tx("alert_list_empty")));
  return E("div", "alert-list", group(tx("alert_list_raised"), raised), group(tx("alert_list_earlier"), events));
}
export function openList(opener) {
  return ask({ kind: "info", wide: true, title: tx("alert_list_title"), body: listBody(), opener, open: (d, op) => { dlg = d; openModal(d, op); } })
    .then((r) => { dlg = null; return r; });
}

// ----- arrival: a toast and a browser notification per new alert; a condition only when it is raised, not while it lasts -----
function deliveryToast(...args) {
  const element = toast(...args);
  element.dataset.deliveryToast = "1";
}
function arrive(e) {
  if (e.alert !== true) return;
  const key = fingerprint(e);
  let suppress = false;
  journal((data) => {
    const entries = data.entries ||= {}, previous = entries[key] || {};
    const expired = previous.until && previous.until <= clock();
    if (previous.id >= e.id) { suppress = true; return; }
    const raised = e.condition?.state === "raised";
    // A quiet condition is already in the banner but still owes its first notification.
    const repeated = raised && !expired && !previous.deferred &&
      (previous.severity === e.severity || alertState.raised.get(e.condition.key) === e.severity);
    const schedule = accountSchedule || data.schedule || deliveryDefaults();
    const quiet = quietHours(schedule) && !(schedule.urgent && e.severity === "bad");
    const muted = isMuted(previous, e);
    if (!repeated && !muted && quiet && schedule.digest) data.pending = Math.min(9999, (data.pending || 0) + 1);
    suppress = repeated || quiet || muted;
    delete entries[key];
    entries[key] = { ...(muted ? previous : {}), id: e.id, severity: e.severity };
    if (raised && !repeated && !muted && quiet && !schedule.digest) entries[key].deferred = true;
    const keys = Object.keys(entries);
    if (keys.length > 256) delete entries[keys[0]];
  });
  if (suppress) return;
  const d = describe(e), a = d.action, href = a && hrefOf(a);
  deliveryToast(d.title, d.kind, a && (opts.open || href) ? { action: { label: t("common_show"), name: `${a.label}: ${d.title}`, run: () => { if (opts.open) opts.open(a); else location.href = href; } } } : {});
  notifications.show(e, d, href);
}
export function ingest(res) {
  if (res.delivery_scope && deliveryScope !== res.delivery_scope) {
    deliveryScope = res.delivery_scope;
    for (const element of doc.querySelectorAll("[data-delivery-toast]")) element.remove();
    shown.clear();
    for (const key of [...notifications.held.keys()]) notifications.close(key);
    if (dlg?.open) dlg.close();
    Object.assign(alertState, { first: true, events: new Map(), conditions: [], raised: new Map() });
  }
  accountSchedule = res.delivery_schedule || null;
  const waiting = journal();
  const schedule = accountSchedule || waiting.schedule || deliveryDefaults();
  if (waiting.pending && (!schedule.digest || !quietHours(schedule))) {
    journal((data) => { delete data.pending; });
    if (schedule.digest) {
      const title = tx("alert_quiet_digest_title", { count: waiting.pending });
      deliveryToast(title, "info");
      notifications.show({ id: "quiet-digest" }, { title, text: "", kind: "info" }, null);
    }
  }
  const first = alertState.first || res.gap === true, seen = alertState.events;      // a gap: older events were dropped, so resync from the conditions, no replay
  const list = (res.events || []).slice().sort((a, b) => a.id - b.id);
  // the first answers are the backfill of the last 7 days, oldest first: a full one means more follow, and all of it is history
  const full = alertState.first && res.gap !== true && list.length >= opts.limit;
  const fresh = [];
  for (const e of list) {
    if (seen.has(e.id)) continue;
    seen.set(e.id, e);
    if (!first && at(e) >= loaded - ALERTS_SKEW_MS) fresh.push(e);          // an event from before the page opened is history, whatever its place in the answer
  }
  if (Array.isArray(res.conditions)) {
    const live = new Map(res.conditions.filter((c) => c.condition).map((c) => [fingerprint(c), c]));
    journal((data) => {
      for (const [key, entry] of Object.entries(data.entries || {})) {
        if (key.startsWith("c:") && !live.has(key)) delete data.entries[key];
        else if (entry.id != null && res.next != null && entry.id > res.next) delete data.entries[key];
      }
    });
  }
  if (first && Array.isArray(res.conditions)) alertState.raised = new Map(res.conditions.filter((c) => c.condition).map((c) => [c.condition.key, c.severity]));
  for (const e of fresh) {
    arrive(e);
    if (e.condition?.state === "raised") alertState.raised.set(e.condition.key, e.severity);
    if (e.condition?.state === "cleared") {
      alertState.raised.delete(e.condition.key);
      journal((data) => { if (data.entries) delete data.entries[fingerprint(e)]; });
    }
  }
  if (Array.isArray(res.conditions)) {
    alertState.conditions = res.conditions;
    alertState.raised = new Map(res.conditions.filter((c) => c.condition).map((c) => [c.condition.key, c.severity]));
  }
  for (const e of list) if (e.condition && e.condition.state === "cleared") notifications.close(e.condition.key);
  notifications.sync(new Set(alertState.raised.keys()));
  if (res.gap === true && res.oldest != null) for (const id of [...seen.keys()]) if (id < res.oldest) seen.delete(id);
  if (res.test && (res.test.title || res.test.text)) {        // "Send a test alert": once, to this browser only
    const d = { kind: "ok", title: res.test.title || tx("alert_test_title"), text: res.test.text || "", action: null };
    deliveryToast(d.title, "ok");
    notifications.show({ id: "test" }, d, null);
  }
  const top = Math.max(0, ...[...seen.keys()]);
  if (full) alertState.cursor = Math.max(alertState.cursor || 0, list[list.length - 1].id);      // page on from the last id of this answer, not from `next`
  else alertState.cursor = Math.max(Number(res.next) || 0, alertState.cursor || 0, top);
  for (const [id, e] of seen) if (clock() - at(e) > WEEK_MS) seen.delete(id);
  alertState.first = full;
  paint();
}
// the page's own id (random, kept in this browser; the Hub stores nothing about it)
export function clientId() {
  let id = keep.get("spoolwarden.browser");
  if (!id) {
    id = (window.crypto && crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now().toString(36));
    try { localStorage.setItem("spoolwarden.browser", id); } catch (e) { /* none */ }
  }
  return id;
}
export async function poll() {
  if (polling) { pollPending = true; return; }
  polling = true;
  try {
    // the first call asks for the last 7 days by time, and pages on (since the last id, same limit) while the answer is full; the
    // next ones ask for what is after the cursor; `client` is this browser's own id
    for (let more = true; more;) {
      const before = alertState.cursor, lim = `&limit=${opts.limit}`;
      const from = alertState.cursor == null ? `since_at=${new Date(clock() - WEEK_MS).toISOString().replace(/\.\d+Z$/, "Z")}${lim}` : `since=${alertState.cursor}${alertState.first ? lim : ""}`;
      const q = `${from}&alert=1${opts.saveSchedule ? "&delivery=1" : ""}&wait=0&client=${encodeURIComponent(clientId())}`;
      const res = await (opts.api || api)("events?" + q);
      // the Hub's ids went back (restored from a backup, or reinstalled): our cursor is from another store, so start over as the first call does
      if (alertState.cursor != null && res && res.next != null && Number(res.next) < alertState.cursor) {
        Object.assign(alertState, { cursor: null, events: new Map(), first: true });
        more = true;
        continue;
      }
      ingest(res);
      more = alertState.first && alertState.cursor !== before;
      if (alertState.first && !more) alertState.first = false;          // a full answer that moved nothing: stop paging
    }
  } catch (err) {
    if (opts.onError) opts.onError(err);
  } finally {
    polling = false;
    if (pollPending) {
      pollPending = false;
      poll();
    }
  }
}
export function stop() { running = false; pollPending = false; clearTimeout(timer); clearInterval(tick); }
// start({host, interval, href(action) -> address | null, open(action), api(path), now(), Notification, onError}): the first poll's promise
export function start(o = {}) {
  stop();
  Object.assign(opts, { api: null, open: null, onError: null, Notification: null, saveSchedule: null }, o);
  clock = opts.now || (() => Date.now());
  loaded = clock();
  notifications.held.clear();
  host = opts.host || doc.querySelector(".alert-host");
  if (!host) {
    const main = doc.querySelector("main");
    if (main) main.prepend(host = E("div", "alert-host"));
  }
  Object.assign(alertState, { cursor: null, events: new Map(), conditions: [], raised: new Map(), first: true, painted: false });
  shown.clear();
  if (host) {
    host.replaceChildren();
    host.onclick = (ev) => { if (ev.target.closest('[data-action="dismiss"]')) paint(); };     // the banner stored its dismissal first
  }
  running = true;
  const loop = () => { timer = setTimeout(async () => { await poll(); if (running) loop(); }, opts.interval); };
  const first = poll();
  first.then(() => { if (running) loop(); });
  tick = setInterval(paint, ALERTS_PAINT_INTERVAL_MS);           // the times and the 24 h end
  return first;
}

// ----- browser notifications: only while a page tab is open; the Hub's own address needs its certificate accepted -----
const Note = () => opts.Notification || window.Notification;
export const notifications = {
  // "unsupported" | "denied" | "granted" | "default"
  permission() { const N = Note(); return !N || window.isSecureContext === false ? "unsupported" : N.permission; },
  on() { return SW_FLAG.get() && this.permission() === "granted"; },
  // the device switch: asks the browser once; on only when it said yes; answers the permission
  async set(on) {
    if (!on) { SW_FLAG.set(false); return this.permission(); }
    let p = this.permission();
    if (p === "default") { try { p = await Note().requestPermission(); } catch (e) { p = "denied"; } }
    SW_FLAG.set(p === "granted");
    return p;
  },
  // the words under the switch: null when nothing is to be said
  say() {
    const p = this.permission();
    return p === "denied" ? { text: tx("alert_notify_blocked"), hint: tx("alert_notify_blocked_hint") }
      : p === "unsupported" ? { text: tx("alert_notify_unsupported"), hint: tx("alert_notify_unsupported_hint") } : null;
  },
  held: new Map(),            // condition key -> its notification, so the clearing event can close it
  // a raised condition is tagged by its key (the clearing event finds it again), a moment by its event id
  show(e, d, href) {
    if (!this.on()) return null;
    const key = e.condition && e.condition.state === "raised" ? e.condition.key : null;
    try {
      const n = new (Note())(d.title, { body: d.text, tag: key ? "sw-condition-" + key : "sw-event-" + e.id });
      n.onclick = () => { try { window.focus(); n.close(); } catch (x) { /* none */ } if (href) location.href = href; };
      if (key) { this.held.set(key, n); n.onclose = () => { if (this.held.get(key) === n) this.held.delete(key); }; }
      return n;
    } catch (err) { return null; }
  },
  // where the platform allows: close what a cleared condition showed (nothing new is sent)
  close(key) {
    const n = this.held.get(key);
    this.held.delete(key);
    if (n) try { n.close(); } catch (err) { /* none */ }
  },
  sync(raised) { for (const key of [...this.held.keys()]) if (!raised.has(key)) this.close(key); },
};
const SW_FLAG = { get() { try { return localStorage.getItem(FLAG) === "1"; } catch (e) { return false; } },
  set(on) { try { on ? localStorage.setItem(FLAG, "1") : localStorage.removeItem(FLAG); } catch (e) { /* none */ } } };

export const state = () => ({
  cursor: alertState.cursor,
  events: [...alertState.events.values()],
  conditions: alertState.conditions.slice(),
});

// Public alert controls shared by the Hub and the per-printer web app.
export const SW_ALERTS = Object.freeze({ start, stop, poll, ingest, paint, openList, describe, notifications, clientId, state, browserSchedule, schedulePanel });
globalThis.SW_ALERTS = SW_ALERTS;
export default SW_ALERTS;
