// Shared device UI primitives: collection tables, formatting, code blocks, QR, and lock-gated watchers.
import { h, S, say } from "./setup_core.js";
import { later } from "./setup_regions.js";

const SW = globalThis.SW;

const DEV_STUB = {
  devices_ota_now: "Update now (OTA)",
  devices_ota_confirm_title: "Update {name}?",
  devices_ota_confirm_body: "This sends the latest firmware update to {name} and restarts it.",
  devices_ota_queued: "OTA update queued.",
  devices_restart: "Restart",
  devices_restart_confirm_title: "Restart {name}?",
  devices_restart_confirm_body: "This restarts {name} now.",
  devices_restart_queued: "Restart queued.",
};

let devBlocks = 0;
let devMetaEl = null;
let devTrusted = null;

export const setDevMetaEl = (el) => { devMetaEl = el; };
export const setDevTrusted = (n) => { devTrusted = n; };

export const devRetry = (run) => () => Promise.resolve(run()).catch((e) => {
  if (!e.locked) throw e;
  SW.setLock("locked");
});

const devFill = (text, vars) => (vars ? String(text).replace(/\{([a-z][a-z0-9_]*)\}/g, (m, n) => (vars[n] != null ? String(vars[n]) : m)) : String(text));
export const devT = (key, vars) => {
  const v = SW.t(key, vars);
  return v !== key || !(key in DEV_STUB) ? v : devFill(DEV_STUB[key], vars);
};
export const devKindKey = (kind) => String(kind || "").replace(/-/g, "_");

const devPad = (n) => String(n).padStart(2, "0");
export const devStamp = (t) => {
  if (!t) return null;
  const d = new Date(t * 1000);
  return `${d.getFullYear()}-${devPad(d.getMonth() + 1)}-${devPad(d.getDate())} ${devPad(d.getHours())}:${devPad(d.getMinutes())}`;
};
export const devGroup = (code) => (code.length === 6 ? `${code.slice(0, 3)} ${code.slice(3)}` : code);
export const devParts = (text) => text.split("`").map((p, i) => (i % 2 ? h("code", { class: "mono", textContent: p }) : p));

export function devCodeBlock(caption, text) {
  const id = "dev-code-" + ++devBlocks;
  return h("div", { class: "code" },
    h("div", { class: "code__bar" }, h("span", { class: "code__caption mono", id: id + "-name", textContent: caption }),
      h("span", { class: "result", role: "status" }), SW.btn(SW.t("common_copy"), { cls: "btn--ghost", icon: "copy", action: "copy" })),
    h("pre", { class: "code__text", tabindex: "0", "aria-labelledby": id + "-name", textContent: text }));
}

export function devQr(svg, alt, keep) {
  if (!svg) return null;
  const url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
  keep.push(url);
  return h("img", { class: "qr", alt, src: url });
}

export const devHead = (col, label, prio) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio, textContent: label });
export const devActionsHead = () => h("div", { class: "coll__cell", role: "columnheader", "data-col": "actions" }, h("span", { class: "sr", textContent: SW.t("common_actions") }));
export const devCell = (col, prio, key, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": prio },
  key ? h("span", { class: "coll__key", "aria-hidden": "true", textContent: key }) : null, ...kids);
export const devRow = (key, box, cols, ...cells) => h("div", { class: "coll__item", role: "rowgroup", "data-key": key, "data-id": key },
  h("div", { class: "coll__row", role: "row" }, ...cells),
  h("div", { class: "coll__row coll__row--result", role: "row", hidden: !box.dataset.state }, h("div", { class: "coll__cell", role: "cell", "aria-colspan": cols }, box)));
export const devTable = (cls, name, heads, rows) => h("div", { class: "coll " + cls, role: "table", "aria-label": name },
  h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" }, ...heads)), ...rows);

const devPlaces = new Set();
export function devWhenOpen(el, paint) {
  for (const p of devPlaces) if (p.checked && !p.el.isConnected) devPlaces.delete(p);
  const p = { el, open: null, checked: false, run() {
    const open = SW.lock.state !== "locked";
    if (open === p.open) return;
    p.open = open;
    later(Promise.resolve(paint(open)).catch((e) => (e.locked ? SW.setLock("locked") : say(el, e.message, false))));
  } };
  devPlaces.add(p);
  queueMicrotask(() => { p.checked = true; });
  p.run();
}

document.addEventListener("sw:lock", () => {
  for (const p of devPlaces) if (p.el.isConnected) p.run(); else if (p.checked) devPlaces.delete(p);
});

export function devMeta() {
  if (!devMetaEl || !S) return;
  const parts = [SW.t("devices_meta_paired", { count: S.devices.length }), SW.t("devices_meta_readers", { count: S.readers.list.length })];
  if (devTrusted != null) parts.push(SW.t("devices_meta_trusted", { count: devTrusted }));
  devMetaEl.textContent = parts.join(" · ");
}
