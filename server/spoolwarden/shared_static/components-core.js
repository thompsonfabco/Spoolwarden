// Spoolwarden shared components: core DOM helpers, i18n, config, API requests, and lock guard.
import { ANNOUNCE_DELAY_MS, API_TIMEOUT_MS, PROFILES } from "./constants.js";

export const doc = document;
export const root = doc.documentElement;
export const conf = {
  base: "api/",
  fetch: (u, i) => window.fetch(u, i),
  lock: true,
  hub: "",
  checkPath: "overview",
  trustPath: "trust",
};
export const configure = (o) => Object.assign(conf, o);
export const setting = (k) => conf[k];

// ----- texts, elements, small helpers -----
const plurals = {};
const plural = {
  select: (n) => {
    const l = root.lang || "en";
    try { return (plurals[l] = plurals[l] || new Intl.PluralRules(l)).select(n); }
    catch (e) { return (plurals.en = plurals.en || new Intl.PluralRules("en")).select(n); }
  },
};

export function t(key, vars) {
  let v = (globalThis.SW_TEXT || {})[key];
  if (v == null) return key;
  if (typeof v === "object") v = v[plural.select(vars && vars.count != null ? Number(vars.count) : 0)] || v.other;
  return vars ? v.replace(/\{([a-z][a-z0-9_]*)\}/g, (m, n) => (vars[n] != null ? String(vars[n]) : m)) : v;
}

const NS = "http://www.w3.org/2000/svg";
const SVG = new Set(["svg", "use", "circle"]);

export function h(tag, props, ...kids) {
  const svg = SVG.has(tag);
  const el = svg ? doc.createElementNS(NS, tag) : doc.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "on") for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
    else if (k === "text") el.textContent = v;
    else if (k === "data") { for (const [d, x] of Object.entries(v)) if (x != null) el.dataset[d] = x; }
    else if (!svg && k in el && k !== "list" && k !== "form" && typeof el[k] !== "object") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

export const E = (tag, cls, ...kids) => h(tag, { class: cls }, ...kids);
export const $ = (s, r = doc) => r.querySelector(s);
export const $$ = (s, r = doc) => [...r.querySelectorAll(s)];
export const on = (el, ev, fn, o) => el.addEventListener(ev, fn, o);
export const up = (e, s) => e.target.closest && e.target.closest(s);
export const attr = (el, k, v) => (v == null ? el.removeAttribute(k) : el.setAttribute(k, v));

let seq = 0;
export const uid = (p) => `sw-${p}-${++seq}`;
export const AH = { "aria-hidden": "true" };
export const HID = { ...AH, focusable: "false" };
export const icon = (name, cls) => h("svg", { class: "icon" + (cls ? " " + cls : ""), ...HID }, h("use", { href: "#i-" + name }));
export const shape = (id) => h("svg", { class: "status__shape", ...HID }, h("use", { href: "#" + id }));

const mq = (q) => matchMedia(q).matches;
export const phone = () => mq("(max-width: 600px)");
export const reduced = () => mq("(prefers-reduced-motion: reduce)");
export const pad = (n) => String(n).padStart(2, "0");
export const hm = (d) => pad(d.getHours()) + ":" + pad(d.getMinutes());
export const clamp01 = (v) => Math.min(1, Math.max(0, Number(v) || 0));
export const sec = (u) => (u.split("#")[1] || "").split(/[/?]/)[0];

export const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); return true; } catch (e) { return false; } },
  del(k) { try { localStorage.removeItem(k); return true; } catch (e) { return false; } },
};

export const focusTitle = () => { const t1 = $("main h1"); if (t1) t1.focus({ preventScroll: true }); };
export const returnFocus = (el) => (el && el.isConnected && el.getClientRects().length ? el.focus({ preventScroll: true }) : focusTitle());
export function renumber(row, hide) {
  row.hidden = hide;
  const c = row.closest(".coll");
  if (c && c._number) c._number();
}

// ----- profile() (foundations 6.1) and announce() (1.4) -----
export const profile = () => PROFILES[root.getAttribute("data-look")] || PROFILES.console;

export function announce(text) {
  let el = doc.getElementById("announcer");
  if (!el) doc.body.append(el = h("div", { class: "sr", id: "announcer", "aria-live": "polite" }));
  el.textContent = "";
  setTimeout(() => { el.textContent = text; }, ANNOUNCE_DELAY_MS);
}

// ----- the lock (1.4) and guard(); its chip and the unlock dialog (3.1, 3.2) are components-lock.js (globalThis.SW_LOCK) -----
export const lock = { state: "locked", generation: 0, code: null, trustId: null, until: "", trustOffered: true, trustDays: 90, off: false };   // off: the Hub asks no setup code

export function setLock(state, o = {}) {
  if (state === "locked") lock.off = false;   // the Hub asked for the code, or the page was told that it does
  const was = lock.state;
  // `generation` names one unlock: a trust refresh keeps it, every new unlock changes it, also with the same code. The code is never compared.
  const replaced = was !== state || (state === "unlocked" && Object.hasOwn(o, "code")) ||
    (state === "trusted" && Object.hasOwn(o, "trustId") && o.trustId !== lock.trustId);
  Object.assign(lock, o, { state, generation: lock.generation + (replaced ? 1 : 0) });
  if (state !== "unlocked") lock.code = null;
  for (const chip of $$(".chip--lock")) chip._paint();
  if (was !== state && !o.quiet) announce(t(state === "locked" ? "lock_announce_locked" : "lock_announce_unlocked"));
  doc.dispatchEvent(new CustomEvent("sw:lock", { detail: state }));
}

// The Hub's switch for the setup code, as its state says: off leaves the page open with no code and no lock chip.
export function setCodeOff(off) {
  if (off === lock.off) return;
  if (!off) return setLock("locked");
  lock.off = true;
  setLock("unlocked", { code: null, quiet: true });
}

// the unlock or trust a request is sent under, taken before it is sent
export const heldGrant = () => ({ generation: lock.generation, trustId: lock.state === "trusted" ? lock.trustId : null });
// Whether a late trust loss is about what the page holds now. A newer unlock or trust is not; the same trust read again is.
export const isHeldGrant = (sent) => !sent || lock.state === "locked" || sent.generation === lock.generation ||
  (lock.state === "trusted" && sent.trustId != null && sent.trustId === lock.trustId);

// After a trust loss that is not about the held grant: the page asks the Hub whether it still trusts this browser.
export const doubtTrust = () => { if (lock.state === "trusted" && conf.trustDoubt) conf.trustDoubt(); };

const unlock = (...a) => globalThis.SW_LOCK.unlock(...a);
const restarting = () => !!$('.shell[data-state="restarting"]');

export function guard(what, run, onCancel) {
  if (restarting()) { announce(t("common_wait_hub_back")); if (onCancel) onCancel(); return Promise.resolve(); }
  if (conf.lock && lock.state === "locked") return unlock(what, run, onCancel);
  return Promise.resolve().then(run).catch((err) => {
    if (!(err && err.locked && conf.lock)) throw err;
    setLock("locked");
    return unlock(what, run, onCancel);
  });
}

// ----- the Hub request helper: api(path, {method, body, form, code, signal, timeout}) -----
// The Hub's answer for a change that may have been stored: an answer, an Error made from one, or the bare code.
const UNCONFIRMED = "ent_db_unconfirmed"; // the Hub's word for it
export const isUnconfirmed = (x) => !!x && [x, x.error, x.code, x.message, x.data?.error, x.data?.code].includes(UNCONFIRMED);
// the one place that gives its sentence, for the console and the page: "" for any other answer
export const unconfirmedText = (x) => (isUnconfirmed(x) ? t(UNCONFIRMED) : "");

export class HubError extends Error {
  constructor(o) { super(o.message || o.error || ""); Object.assign(this, o); if (isUnconfirmed(o)) this.message = unconfirmedText(o); }
  text(fallback) { return this.timeout ? (this.message || t("common_timeout")) : this.unreachable ? t("common_hub_no_answer") : this.message || this.error || fallback; }
}

// the words of a refusal: the shared helper's own error says them; so does the Hub page's (a plain Error with the Hub's status)
export const errText = (err, fallback) => (err && err.text ? err.text(fallback) : err && err.status && err.message ? err.message : fallback);

export async function api(path, o = {}) {
  const method = o.method || (o.body !== undefined || o.form ? "POST" : "GET"), sent = heldGrant();
  const headers = {};
  let reqBody;
  const code = method !== "GET" && o.code !== false ? lock.code : null;
  if (o.form) { if (code) o.form.set("code", code); reqBody = o.form; }
  else if (o.body !== undefined || code) {
    reqBody = JSON.stringify(code ? Object.assign({}, o.body, { code }) : o.body);
    headers["Content-Type"] = "application/json";
  }
  const timeoutMs = o.timeout ?? API_TIMEOUT_MS;
  const useCtrl = timeoutMs > 0 && (!o.signal || o.timeout != null);
  const ctrl = useCtrl ? new AbortController() : null;
  let timer = 0, timedOut = false, onAbort = null;
  if (ctrl) {
    if (o.signal) {
      if (o.signal.aborted) ctrl.abort();
      else { onAbort = () => ctrl.abort(); o.signal.addEventListener("abort", onAbort, { once: true }); }
    }
    timer = setTimeout(() => { timedOut = true; ctrl.abort(); }, timeoutMs);
  }
  const init = { method, credentials: "same-origin", headers, signal: ctrl ? ctrl.signal : o.signal };
  if (reqBody !== undefined) init.body = reqBody;
  let r, data = null;
  try {
    try { r = await conf.fetch(conf.base + path, init); }
    catch (e) {
      if (timedOut) { if (conf.down) conf.down(); throw new HubError({ unreachable: true, timeout: true, message: t("common_timeout") }); }
      if (e && e.name === "AbortError") throw e;
      if (conf.down) conf.down();
      throw new HubError({ unreachable: true });
    }
    if (conf.up) conf.up();
    // the timer and the caller's abort still hold while the body is read: a body that stops half-way ends as a timeout
    try { data = await r.json(); } catch (e) {
      if (timedOut) { if (conf.down) conf.down(); throw new HubError({ unreachable: true, timeout: true, message: t("common_timeout") }); }
      if (e && e.name === "AbortError") throw e;
      data = null;
    }
  } finally {
    clearTimeout(timer);
    if (onAbort) o.signal.removeEventListener("abort", onAbort);
  }
  const lost = !!(data && data.trust_gone), held = !lost || isHeldGrant(sent);
  if (lost && held && lock.state === "trusted") setLock("locked");
  if (!held) doubtTrust();
  if (!r.ok || !data || data.error) {
    throw new HubError({ status: r.status, error: data && data.error, message: data && data.message,
      field: data && data.field, data, locked: r.status === 401 && held });
  }
  return data;
}
