// Region rendering, async read tracking, and focus/input preservation across redraws.
import { h, hubText, dbAwayText } from "./setup_core.js";

const SW = globalThis.SW;

let reads = null;
let titleElGetter = () => null;
let tabNameGetter = () => "";

export function registerRegionHooks({ pageTitle, tabName }) {
  if (pageTitle) titleElGetter = pageTitle;
  if (tabName) tabNameGetter = tabName;
}

export const later = (p) => { if (reads) reads.push(Promise.resolve(p).catch(() => {})); return p; };

const CONTROLS = "button, a[href], input, select, textarea";
const TYPED = "input:not([type=checkbox], [type=radio], [type=file]), select, textarea";

export function spots(root) {
  const n = {}, out = new Map();
  for (const el of root.querySelectorAll(CONTROLS)) {
    const row = el.closest("[data-key]");
    const k = [row && root.contains(row) ? row.dataset.key : "", el.tagName, el.type, el.getAttribute("aria-label"), el.placeholder,
      el.matches("button, a") ? el.textContent : ""].join("|");
    n[k] = (n[k] || 0) + 1;
    out.set(k + "|" + n[k], el);
  }
  return out;
}

export function capture(root, sent) {
  const keep = new Map(), now = document.activeElement;
  for (const [k, el] of spots(root)) {
    const typed = el.matches(TYPED) && el._was !== undefined && el.value !== el._was && !(sent && sent.contains(el));
    if (typed || el === now) {
      keep.set(k, {
        value: typed ? el.value : null,
        focus: el === now,
        sel: el === now && el.matches(TYPED) ? [el.selectionStart, el.selectionEnd] : null,
      });
    }
  }
  return keep;
}

export const stamp = (root) => {
  for (const f of root.querySelectorAll(TYPED)) if (f._was === undefined) f._was = f.value;
};

export function carry(root) {
  stamp(root);
  const keep = root._keep, a = document.activeElement, titleEl = titleElGetter();
  if (!keep || !keep.size) return;
  const lost = !a || a === document.body || a === titleEl;
  for (const [k, el] of spots(root)) {
    const v = keep.get(k);
    if (!v) continue;
    keep.delete(k);
    if (v.value != null && (el.tagName !== "SELECT" || [...el.options].some((o) => o.value === v.value))) el.value = v.value;
    if (v.focus && lost) {
      el.focus({ preventScroll: true });
      try { if (v.sel && v.sel[0] != null) el.setSelectionRange(...v.sel); } catch { /* field without selection */ }
    }
  }
}

export function draw(make, key) {
  const mine = reads = [];
  let el;
  try { el = make(); } finally { reads = null; }
  if (Array.isArray(el)) el = h("div", {}, el);
  if (!el) return null;
  Object.assign(el, { _make: make, _key: key, _reads: Promise.all(mine) });
  stamp(el);
  return el;
}

export const regionOf = (el) => { while (el && !el._make) el = el.parentElement; return el; };

export function redraw(r, sent) {
  const keep = capture(r, sent), fresh = draw(r._make, r._key);
  if (!fresh) { r.remove(); return Promise.resolve(); }
  if (fresh !== r) r.replaceWith(fresh);      // a kept element is not taken out: that would end the edit in a focused field
  fresh._keep = keep;
  carry(fresh);
  return Promise.race([fresh._reads, new Promise((done) => setTimeout(done, 5000))]);
}

export function fill(el, ...kids) {
  el._said = null;
  SW.result(el, null).replaceChildren(...kids.filter(Boolean));
  const r = regionOf(el);
  if (r) carry(r);
  return el;
}

// Match only known Enterprise read responses. The transport keeps the original
// fields for sign-in, step-up and lock handling.
function enterpriseReadText({ status, data }) {
  if (!data || data.code === "step_up_required") return null;
  let reason;
  if (status === 401 && data.error === "login_required" && data.login_required === true) {
    reason = SW.t("ent_signin_title");
  } else if (status === 403 && data.error === "insufficient permission" && !data.code) {
    reason = SW.t("ent_perm_na_title");
  } else if (status === 503 && data.code === "ent_db_unavailable") {
    if (data.reason === "pool_exhausted" || data.reason === "conflict") return SW.t("ent_db_busy");
    reason = SW.t("ent_db_unavailable_banner");
    const said = data.message ? dbAwayText(data.message) : "";
    if (said.startsWith(reason)) return said;
  } else {
    return null;
  }
  const detail = typeof data.message === "string" ? data.message.trim() : "";
  if (!detail || detail === reason || detail === data.error || detail === data.code) return reason;
  if (/^Traceback \(most recent call last\):/m.test(detail)) return reason;
  return reason + " " + detail;
}

const AGAIN_MS = 10000;  // how long an outage box waits before it reads again

export function readFailed(el, key, e, retry) {
  const text = key === "enterprise_error" || e.data?.code === "ent_db_unavailable" ? enterpriseReadText(e) : null;
  const box = SW.errorState({
    title: SW.t(key, { reason: "" }).trim(),
    text: text ?? hubText(e.message),
    onTry: SW.isUnconfirmed(e) ? undefined : retry,
    details: text ? `HTTP ${e.status}` : (e.path ? `/setup/api/${e.path}\n` : "") + (e.status ? `HTTP ${e.status}: ` : "") + e.message,
  });
  // signed out while the page stayed open: the whole page is read again and shows the sign-in form
  if (e.status === 401 && e.data?.login_required === true) box.append(SW.btn(SW.t("ent_signin_title"), { run: () => globalThis.refresh() }));
  // the database is away: ask again by itself
  if (retry && e.status === 503 && ["ent_db_unavailable", "datastore_refused"].includes(e.data?.code)) {
    setTimeout(() => { if (box.isConnected) retry(); }, AGAIN_MS);
  }
  fill(el, box);
}

export function readRegion(el, section, read, show, stale) {
  const key = section + "_error";
  const go = () => {
    const L = el._loaded ? null : SW.loading(el, {
      thing: tabNameGetter(section),
      items: 3,
      onTry: go,
      title: SW.t(key, { reason: "" }).trim(),
    });
    return Promise.resolve().then(read).then((r) => {
      if (stale && stale()) { if (L && L.cancel) L.cancel(); return; }
      if (L) L.done();
      el._loaded = true;
      show(r);
    }, (e) => {
      if (stale && stale()) { if (L && L.cancel) L.cancel(); return; }
      if (L) L.done();
      if (e.locked) throw e;
      el._loaded = false;
      readFailed(el, key, e, go);
    });
  };
  return go();
}
