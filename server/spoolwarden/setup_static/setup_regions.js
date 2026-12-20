// Region rendering, async read tracking, and focus/input preservation across redraws.
import { h, hubText } from "./setup_core.js";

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

export function readFailed(el, key, e, retry) {
  fill(el, SW.errorState({
    title: SW.t(key, { reason: "" }).trim(),
    text: hubText(e.message),
    onTry: retry,
    details: (e.path ? `/setup/api/${e.path}\n` : "") + (e.status ? `HTTP ${e.status}: ` : "") + e.message,
  }));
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
