// The Settings section: groups registry, loading, sub-navigation, and scroll tracking.
import { h, api, S, setState } from "./setup_core.js";
import { later, capture, stamp, carry, readFailed } from "./setup_regions.js";
import { isDirtyForm } from "./setup_form_kit.js";
import { invalidateStorageSave, loadStorage, storageGroup } from "./setup_storage.js";
import { ALERTS_GROUP, loadAlerts, alertsState } from "./setup_alerts.js";
import { backupsGroup } from "./setup_backup.js";
import { voiceGroup } from "./setup_voice.js";
import { setSeen, registerSettingsUiHooks } from "./setup_settings_ui.js";
import { groupAppearance, groupGeneral, groupLabelReader } from "./setup_settings_general.js";
import { inventoryGroup } from "./setup_inventory_migration.js";
import { groupNetwork, groupSecurity, groupCatalog } from "./setup_settings_system.js";

const SW = globalThis.SW;
const SET_GROUPS = [
  ["appearance", "settings_group_appearance", "half-circle", groupAppearance, null],
  ["general", "settings_group_general", "settings", groupGeneral, "general"],
  ["storage", "settings_group_storage", "spool", (d) => storageGroup(d), "storage"],
  ["inventory", "settings_group_inventory", "spool", inventoryGroup, "general"],
  ALERTS_GROUP,
  ["label-reader", "settings_group_label_reader", "camera", groupLabelReader, "general"],
  ["backups", "settings_group_backups", "download", (d) => backupsGroup(d), null],
  ["network", "settings_group_network", "plug", groupNetwork, "general"],
  ["security", "settings_group_security", "lock", groupSecurity, "security"],
  ["catalog", "settings_group_catalog", "tag", groupCatalog, "library"],
  ["voice", "settings_group_voice", "scale", (d) => voiceGroup(d), "general"],
];
const SET_KEY = Object.fromEntries(SET_GROUPS.map((g) => [g[0], g[1]]));
const SET_MOVED = { passphrase: "security" };

let setEl = null, setGeneral = null, setHashMove = false, setScrollOn = false, setScrollLock = 0;
const FRESH_MS = 5000;
let shellHooks = { pageHead: () => {}, tabNow: () => "", shellView: () => null, appearanceNow: () => "system" };
export function registerSettingsHooks(next) { Object.assign(shellHooks, next); }

const readGeneral = (fresh) => (!fresh && setGeneral) || (setGeneral = api("settings/general").catch((e) => { setGeneral = null; throw e; }));
const wrapOf = (id) => (setEl ? setEl.querySelector(`.settings__group[data-id="${id}"]`) : null);
function setGroupId() {
  let id = "";
  try { id = decodeURIComponent(location.hash.slice(1).split("/")[1] || ""); } catch { /* broken address */ }
  id = SET_MOVED[id] || id;
  return SET_KEY[id] ? id : "";
}
export const settingsGroupName = () => (setGroupId() ? SW.t(SET_KEY[setGroupId()]) : "");

function markDirty() {
  if (!setEl) return;
  for (const [id] of SET_GROUPS) {
    const w = wrapOf(id), d = !!(w && isDirtyForm(w)), m = setEl.querySelector(`.subnav__link[data-id="${id}"] .subnav__dirty`), t1 = w && w.querySelector(".settings__dirty");
    if (m) m.hidden = !d;
    if (t1) t1.hidden = !d;
  }
}

function listState(id) {
  const g = setSeen.g, v = g && g.values, lib = setSeen.lib;
  if (id === "appearance") return SW.t("settings_state_appearance", { mode: SW.t("appearance_" + shellHooks.appearanceNow()),
    theme: SW.t("theme_" + (document.documentElement.getAttribute("data-look") || "console") + "_name") });
  if (id === "security" && setSeen.tr?.governed) return SW.t("settings_security_governed");
  if (id === "security") return setSeen.tr ? SW.t(setSeen.tr.enabled ? "settings_security_state_trusted_on" : "settings_security_state_trusted_off") : "";
  if (id === "network") return S.web.public_set ? SW.t("status_set") : SW.t("settings_state_no_public");
  if (id === "backups") return S.backup && S.backup.last ? SW.t("settings_state_backups", { time: S.backup.last })
    : SW.lock.state === "locked" ? SW.t("common_unlock_to_show") : SW.t("common_none");
  if (id === "alerts") return setSeen.al ? alertsState(setSeen.al) : "";
  if (id === "storage") return setSeen.st ? SW.t("settings_state_storage", { count: setSeen.st.locations.length }) : "";
  if (id === "catalog") return lib ? (lib.source === "none" ? SW.t("settings_state_catalog_none") : String(lib.version)) : "";
  if (!g) return "";
  if (id === "inventory") return g.native_inventory ? SW.t("settings_inventory_native") : SW.t("settings_inventory_spoolman");
  if (id === "general") return String(v.server_name || "");
  if (id === "label-reader") {
    const order = g.ai_intake_on && g.local_intake_on ? SW.t("settings_reader_order_" + ({ auto: "auto", "local-then-cloud": "local_cloud", "cloud-then-local": "cloud_local",
      cloud: "cloud", local: "local" }[v["intake.reader"] || "auto"]))
      : g.ai_intake_on ? SW.t("settings_reader_order_cloud") : g.local_intake_on ? SW.t("settings_reader_order_local") : SW.t("settings_state_off");
    return setSeen.cw > 0 ? SW.t("settings_state_reader_waiting", { order, count: setSeen.cw }) : order;
  }
  if (id === "voice") return g.station_on ? SW.t(v["station.tts"] === "espeak" ? "settings_voice_espeak" : "settings_voice_piper") : SW.t("settings_state_off");
  return "";
}

function paintList() {
  if (!setEl) return;
  for (const [id] of SET_GROUPS) { const s = setEl.querySelector(`.settings__row[data-id="${id}"] .settings__state`); if (s) s.textContent = listState(id); }
}

function markCurrent(id) {
  if (!setEl) return;
  for (const a of setEl.querySelectorAll(".subnav__link, .settings__row")) { if (a.dataset.id === id) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current"); }
}

function onScroll() {
  if (!setEl || !setEl.isConnected) { setScrollOn = false; globalThis.removeEventListener("scroll", onScroll); return; }
  if (SW.phone() || Date.now() < setScrollLock) return;
  let cur = SET_GROUPS[0][0];
  for (const [id] of SET_GROUPS) { const w = wrapOf(id); if (w && w.getBoundingClientRect().top <= globalThis.innerHeight / 3) cur = id; }
  if (globalThis.innerHeight + globalThis.scrollY >= document.documentElement.scrollHeight - 2) {
    const last = [...SET_GROUPS].reverse().find(([id]) => wrapOf(id));
    if (last) cur = last[0];
  }
  markCurrent(cur);
}

function scrollToGroup(id, focus, instant) {
  const w = wrapOf(id);
  if (!w) return;
  setScrollLock = Date.now() + (instant ? 100 : 600);
  w.scrollIntoView({ behavior: instant || matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  const t1 = w.querySelector(".group__title");
  if (focus && t1) t1.focus({ preventScroll: true });
  markCurrent(id);
}

function jump(e) {
  const id = e.currentTarget.dataset.id;
  e.preventDefault();
  if (SW.phone()) { location.hash = "#settings/" + id; return; }
  if (location.hash !== "#settings/" + id) invalidateStorageSave();
  history.replaceState(null, "", "#settings/" + id);
  scrollToGroup(id, true);
  if (shellHooks.shellView()) shellHooks.shellView().paint(false);
}

function applyHash() {
  const id = setGroupId();
  if (id && SET_MOVED[location.hash.slice(1).split("/")[1]]) history.replaceState(null, "", "#settings/" + id);
  if (id) setEl.dataset.open = id; else delete setEl.dataset.open;
  for (const w of setEl.querySelectorAll(".settings__group")) w.toggleAttribute("data-shown", w.dataset.id === id);
  if (id) markCurrent(id);
}

globalThis.addEventListener("hashchange", () => {
  setHashMove = true; setTimeout(() => { setHashMove = false; }, 0);
  if (setEl && setEl.isConnected && shellHooks.tabNow() === "settings") {
    const was = setEl.dataset.open; applyHash(); const id = setGroupId();
    if (id === "label-reader" && globalThis.__swReaderArrived) {
      globalThis.__swReaderArrived = false;
      const box = setEl.querySelector(".settings__reader");
      if (box) {
        box.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "nearest" });
        const checkBtn = box.querySelector('[data-action="check-reader"]');
        if (checkBtn && !box.querySelector('[data-action="install-reader"]')) checkBtn.click();
      }
      markCurrent(id); return;
    }
    if (id && !SW.phone() && was !== id) scrollToGroup(id, true);
  }
});

function loadGroup(id, o = {}) {
  const wrap = wrapOf(id), def = SET_GROUPS.find((g) => g[0] === id);
  if (!wrap || (o.quiet && wrap._hold)) return Promise.resolve();
  const retry = () => loadGroup(id, { fresh: true });
  const L = o.quiet ? null : SW.loading(wrap, { thing: SW.t(def[1]), items: 3, onTry: retry, title: SW.t("settings_read_error", { reason: "" }).trim() });
  return (async () => {
    try {
      if (o.fresh) {
        setGeneral = null;
        try {
          const state = await api("state");
          if (o.current && !o.current()) return;
          setState(state);
        } catch { if (o.current && !o.current()) return; }
      }
      const data = {};
      if (def[4] === "general") data.g = setSeen.g = await readGeneral(o.fresh);
      if (def[4] === "library") data.lib = setSeen.lib = await api("library");
      if (def[4] === "storage") {
        data.st = await loadStorage();
        if (o.current && !o.current()) return;
        setSeen.st = data.st;
      }
      if (def[4] === "alerts") data.al = setSeen.al = await loadAlerts();
      if (def[4] === "security") { data.g = setSeen.g = await readGeneral(o.fresh); try { data.trust = setSeen.tr = await api("trust"); } catch { data.trust = setSeen.tr = null; } }
      if (o.quiet && (isDirtyForm(wrap) || wrap._hold || !wrap.isConnected)) {
        if (id === "security" && wrap.isConnected) await wrap.querySelector('[data-row="backup_password"]')?.refresh();
        paintList(); return;
      }
      // A second, unchanged Storage submit can finish before the first save's readback.
      // The state changes synchronously, before the live region receives its text.
      const unchanged = id === "storage" && o.result && wrap.querySelector('#set-storage > .group__foot .result[data-state="neutral"]');
      wrap._readAt = Date.now();
      const had = wrap.contains(document.activeElement), keep = o.quiet && !o.result ? capture(wrap) : null, el = def[3](data, o);
      // A group that kept its element holds an edit or a save without an answer: it stays in the page, with its focus.
      if (o.quiet && el.parentElement === wrap) { stamp(wrap); markDirty(); paintList(); return; }
      if (L) L.done(el); else wrap.replaceChildren(el);
      if (el._after) wrap.append(el._after);
      stamp(wrap);
      if (keep && keep.size) { wrap._keep = keep; carry(wrap); const f = el.matches("form") ? el : null; if (f) f.dispatchEvent(new Event("change", { bubbles: true })); }
      if (o.result) {
        const r = el.querySelector(".group__foot .result");
        if (r && unchanged) SW.result(r, "neutral", SW.t("common_nothing_changed"));
        else if (r) SW.result(r, o.result[0], o.result[1]);
      }
      if (had) { const t1 = el.querySelector(".group__title"); if (t1) t1.focus({ preventScroll: true }); }
    } catch (e) { if (L) L.done(); if (e.locked) return; if (!o.quiet) readFailed(wrap, "settings_read_error", e, retry); }
    markDirty(); paintList();
  })();
}

registerSettingsUiHooks({ loadGroup, paintList });

export function settingsTab() {
  shellHooks.pageHead(h("p", { class: "page-head__meta", textContent: SW.t("settings_intro") }));
  if (setEl && setEl.isConnected) {
    applyHash();
    if (!setHashMove) { setGeneral = null; for (const [id] of SET_GROUPS) if (Date.now() - (wrapOf(id)._readAt || 0) > FRESH_MS) loadGroup(id, { quiet: true }); }
    return setEl;
  }
  setGeneral = null; setSeen.g = setSeen.lib = setSeen.st = setSeen.al = setSeen.cw = setSeen.tr = null;
  const link = ([id, key]) => h("li", {}, h("a", { class: "subnav__link", href: "#settings/" + id, "data-id": id, on: { click: jump } },
    SW.t(key), SW.status("needs_look", { small: true, cls: "subnav__dirty", text: SW.t("common_unsaved") })));
  const row = ([id, key]) => h("li", {}, h("a", { class: "settings__row", href: "#settings/" + id, "data-id": id },
    h("span", { class: "settings__name", textContent: SW.t(key) }), h("span", { class: "settings__state" }), SW.icon("chevron", "icon--s")));
  setEl = h("div", { class: "settings" },
    h("nav", { class: "subnav", "aria-label": SW.t("settings_groups_label") }, h("ul", { class: "subnav__list" }, SET_GROUPS.map(link))),
    h("ul", { class: "settings__list" }, SET_GROUPS.map(row)),
    h("div", { class: "settings__main" }, h("a", { class: "btn btn--ghost settings__back", href: "#settings" }, SW.icon("chevron", "icon--s"), SW.t("nav_settings")),
      h("div", { class: "settings__groups" }, SET_GROUPS.map(([id]) => h("div", { class: "settings__group", "data-id": id })))));
  for (const d of setEl.querySelectorAll(".subnav__dirty")) d.hidden = true;
  setEl.addEventListener("sw:dirty", markDirty); applyHash(); paintList();
  const loads = SET_GROUPS.map(([id]) => loadGroup(id)); later(Promise.all(loads));
  const first = setGroupId();
  Promise.all(loads).then(() => {
    const arrivedReader = first === "label-reader" && setEl && setEl.querySelector('.settings__reader[data-arrived="1"]');
    if (arrivedReader) { delete arrivedReader.dataset.arrived; arrivedReader.scrollIntoView({ behavior: "auto", block: "nearest" }); markCurrent(first); }
    else if (first && setEl && !SW.phone()) scrollToGroup(first, false, true);
  });
  if (!setScrollOn) { setScrollOn = true; globalThis.addEventListener("scroll", onScroll, { passive: true }); }
  markCurrent(first || SET_GROUPS[0][0]);
  return setEl;
}
