// Spoolwarden web intake app entrypoint: shell, routing, navigation, Settings, More, and tab wiring.
import {
  BASE, HISTORY, HUB, HUB_PAGE, PRESETS, PRINTERS, PRODUCT, SW, api, app, backSettled,
  configureSheets, getSettingsRec, h, openHere, refreshStorage, setSettingsRec,
  ssoErrorNotice, track, tt,
} from "./app-core.js";
import { addTab } from "./app-add.js";
import { alertsGroup, initAlerts } from "./app-alerts.js";
import { gettingStartedText, hubInfo, hubSheet } from "./app-hub.js";
import { initOffline, registerServiceWorker } from "./app-offline.js";
import { presetsTab } from "./app-presets.js";
import { historyTab } from "./app-recent.js";
import { languageGroup, leaveDemo, voiceGroup } from "./app-settings-groups.js";
import { openTab } from "./app-spools.js";

export { api, backSettled };

SW.configure({ lock: false, hub: HUB || PRODUCT, base: BASE + "/api/" });
refreshStorage();

const PLACES = ["add", "spools", "printers", "recent", "presets"];
const TITLES = { add: "home_add_title", spools: "nav_spools", printers: "nav_printers", recent: "nav_recently_added", presets: "nav_slicer_presets", settings: "nav_settings" };
const ALIAS = { open: "spools", history: "recent" };
const PLACE_KEY = "spoolwarden.place";
const APPEARANCE = [["light", "sun"], ["dark", "moon"], ["system", "half-circle"]];
const PRINTER_CALM = new Set(["connected", "unknown_model", "offline", "connecting", "not_configured"]);

let place = null, shellView = null, installPrompt = null;
const paintShell = (flag = false) => { if (shellView) shellView.paint(flag); };

const hubLink = () => (HUB_PAGE ? h("a", { class: "btn", href: HUB_PAGE }, SW.t("common_open_hub_page")) : null);
const notice = (icon, title, text, link) => ({ el: h("section", { class: "hidden" }, SW.empty({ icon, title, text, actions: link ? hubLink() : null })) });
const settingsPage = h("section", { class: "hidden" });

const tabs = {
  add: addTab(),
  spools: openTab(() => paintShell(false)),
  printers: PRINTERS && typeof globalThis.printersTab === "function"
    ? globalThis.printersTab()
    : notice("printer", SW.t("common_feature_off_title", { feature: SW.t("nav_printers") }), SW.t("common_feature_off_hint"), true),
  recent: HISTORY ? historyTab(() => paintShell(false)) : notice("clock", SW.t("recent_public_title"), SW.t("recent_public_text", { product: PRODUCT })),
  presets: PRESETS ? presetsTab() : notice("presets", SW.t("presets_off_title"), SW.t("presets_off_text"), true),
  settings: { el: settingsPage, enter: () => settingsPage.replaceChildren(...settingsBody(true)), leave: () => settingsPage.replaceChildren() },
};
globalThis.tabs = tabs;

const pageTitle = h("h1", { class: "page-head__title", tabindex: "-1" });
const page = h("section", { class: "page" }, h("header", { class: "page-head" }, h("div", { class: "page-head__text" }, pageTitle)),
  ...Object.values(tabs).map((t) => t.el));

function storedPlace() {
  let v = null;
  try { v = localStorage.getItem(PLACE_KEY) || localStorage.getItem("tab"); } catch {}
  v = ALIAS[v] || v;
  return PLACES.includes(v) ? v : null;
}

function show(key) {
  const raw = location.hash.slice(1), head = raw.split(/[/?]/)[0];
  const rest = (ALIAS[head] || head) === key && raw.charAt(head.length) === "/" ? raw.slice(head.length + 1) : "";
  if (key !== place) {
    for (const [k, t] of Object.entries(tabs)) { t.el.classList.toggle("hidden", k !== key); (k === key ? t.enter : t.leave)?.(rest); }
    window.scrollTo(0, 0);
  } else tabs[key].go?.(rest);
  place = key;
  page.dataset.section = key;
  pageTitle.textContent = (tabs[key].heading && tabs[key].heading()) || SW.t(TITLES[key]);
  if (key !== "settings") { try { localStorage.setItem(PLACE_KEY, key); } catch {} }
  paintMore();
}

function route(initial) {
  const raw = location.hash.slice(1), head = raw.split(/[/?]/)[0], name = ALIAS[head] || head;
  if (name !== head) history.replaceState(history.state, "", "#" + name + raw.slice(head.length));
  if (name === "settings") {
    if (SW.phone()) {
      if (!place || place === "settings") show(storedPlace() || "add");
      openSettings(initial);
    } else { closeSettings(); show("settings"); }
    return;
  }
  closeSettings();
  if (PLACES.includes(name)) { show(name); if (name === "spools") tabs.spools.address(raw.slice(head.length + 1), initial); return; }
  const keep = storedPlace() || "add";
  history.replaceState(history.state, "", "#" + keep);
  show(keep);
}

function openSettings(direct) {
  if (getSettingsRec()) return;
  const dlg = SW.sheet({ title: SW.t("nav_settings"), body: settingsBody(false) });
  setSettingsRec(track(dlg, "address", direct));
  SW.openModal(dlg, moreBtn);
  paintMore();
}

function closeSettings() {
  const rec = getSettingsRec();
  if (!rec) return;
  rec.popped = true;
  rec.dlg.close();
}

function goFrom(rec, hash) {
  rec.popped = true; rec.dlg._noReturn = true;
  history.replaceState(null, "", hash);
  rec.dlg.close();
  route();
  paintShell(true);
}

const appearanceNow = () => { const v = document.documentElement.getAttribute("data-theme"); return v === "light" || v === "dark" ? v : "system"; };
const appearanceControl = (o = {}) => SW.segmented({ legend: SW.t("appearance_title"), legendSr: true, cls: "appearance", value: appearanceNow(),
  options: APPEARANCE.map(([value, icon]) => ({ value, icon, label: SW.t("appearance_" + value) })), ...o });

function appearanceButton() {
  const [v, icon] = APPEARANCE.find(([x]) => x === appearanceNow());
  return h("button", { class: "btn btn--ghost btn--icon appearance appearance--menu", type: "button",
    "aria-label": SW.t("appearance_name", { choice: SW.t("appearance_" + v) }) }, SW.icon(icon));
}

window.addEventListener("storage", (e) => {
  if (e.key === "spoolwarden.appearance" || e.key === null) {
    const v = e.key === null ? null : e.newValue;
    SW.setAppearance(v === "light" || v === "dark" ? v : "system");
  }
  if (e.key === "spoolwarden.look" || e.key === null) {
    const v = e.key === null ? null : e.newValue;
    if (SW.setLook && v) SW.setLook(v);
  }
});

const installed = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const markInstall = (box, label) => { box.setAttribute("data-install", ""); label.setAttribute("data-install-label", ""); return box; };
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault(); installPrompt = e;
  for (const l of document.querySelectorAll("[data-install-label]")) l.textContent = SW.t("nav_more_install");
});
window.addEventListener("appinstalled", () => {
  installPrompt = null;
  for (const b of document.querySelectorAll("[data-install]")) b.remove();
});

function installSheet(opener, reuse) {
  const dlg = SW.sheet({ title: SW.t("install_title", { product: PRODUCT }),
    body: [h("ol", { class: "install" }, [1, 2, 3].map((n) => h("li", {}, SW.t("install_step_" + n)))),
      SW.banner({ kind: "info", text: SW.t("install_note"), inline: true })],
    foot: SW.btn(SW.t("status_done"), { cls: "btn--primary", action: "done", run: () => dlg.close() }) });
  openHere(dlg, opener, reuse);
}

function addToHome(opener) {
  if (installPrompt) { installPrompt.prompt(); installPrompt = null; } else installSheet(opener);
}

function settingsBody(wide) {
  const group = (title, ...kids) => h("section", { class: "settings__group" }, h("h2", { class: "settings__title" }, title), ...kids);
  const live = () => h("p", { class: "result", role: "status" });
  const hubPageLink = () => (HUB_PAGE ? h("a", { class: "btn", href: HUB_PAGE }, SW.t("common_open_hub_page")) : null);
  const homeBtn = h("button", { class: "btn", type: "button", on: { click: (e) => addToHome(e.currentTarget) } }, installPrompt ? SW.t("nav_more_install") : SW.t("nav_more_home_screen"));
  return [h("div", { class: "settings" },
    group(SW.t("appearance_title"), appearanceControl({ wide: true, name: null }), h("p", { class: "muted" }, SW.t("settings_saved_on_phone")), live()),
    group(SW.t("appearance_theme_title"), SW.themePicker(), h("p", { class: "muted" }, SW.t("settings_theme_help")), live()),
    languageGroup(group),
    alertsGroup(group, { addToHome, markInstall }),
    voiceGroup(group),
    group(SW.t("settings_this_hub"), HUB ? h("p", { class: "settings__hub" }, HUB) : null,
      h("p", { class: "settings__address" }, location.origin + location.pathname), hubPageLink()),
    wide && !installed() ? markInstall(group(SW.t("nav_more_home_screen"), h("p", { class: "muted" }, SW.t("nav_more_home_screen_summary", { product: PRODUCT })),
      h("p", {}, homeBtn)), homeBtn) : null)];
}

const moreBtn = h("button", { class: "nav__more", type: "button", "aria-haspopup": "dialog", "aria-expanded": "false" },
  SW.icon("more", "nav__icon"), h("span", { class: "nav__label" }, SW.t("nav_more")), h("span", { class: "sr nav__more-current" }));
globalThis.moreBtn = moreBtn;

function moreRow(icon, name, summary, props, run) {
  return h(props.href ? "a" : "button", { class: "more__row", ...(props.href ? {} : { type: "button" }), ...props, on: run ? { click: run } : undefined },
    SW.icon(icon, "more__icon"), h("span", { class: "more__name" }, name), summary ? h("span", { class: "more__summary" }, summary) : null,
    SW.icon("chevron", "icon--s more__chevron"));
}

moreBtn.addEventListener("click", () => {
  const cur = (k) => (place === k ? "page" : undefined), standalone = installed();
  let rec = null;
  const to = (hash) => (e) => { e.preventDefault(); goFrom(rec, hash); };
  const gsRow = moreRow("overview", "", "", { hidden: true }, () => { rec.popped = true; rec.dlg._noReturn = true; rec.dlg.close(); hubSheet(moreBtn, true); });
  const spoolmanRow = moreRow("spool", tt("hub_open_spoolman"), "", { href: "#", hidden: true, target: "_blank", rel: "noopener" });
  const installRow = standalone ? null : moreRow("plus", SW.t(installPrompt ? "nav_more_install" : "nav_more_home_screen"), SW.t("nav_more_home_screen_summary", { product: PRODUCT }), {},
    () => { rec.popped = true; rec.dlg._noReturn = true; rec.dlg.close(); if (installPrompt) { installPrompt.prompt(); installPrompt = null; history.back(); } else installSheet(moreBtn, true); });
  if (installRow) markInstall(installRow, installRow.querySelector(".more__name"));
  const rows = [
    moreRow("presets", SW.t("nav_slicer_presets"), "", { href: "#presets", "aria-current": cur("presets"),
      ...(PRESETS ? {} : { "data-state": "off", "aria-label": SW.t("nav_slicer_presets") + SW.t("nav_off_suffix") }) }, to("#presets")),
    moreRow("settings", SW.t("nav_settings"), SW.t("nav_more_settings_summary"), { href: "#settings" }, to("#settings")),
    standalone ? null : installRow,
    HUB_PAGE ? moreRow("overview", tt("hub_screen_title"), "", {}, () => { rec.popped = true; rec.dlg._noReturn = true; rec.dlg.close(); hubSheet(moreBtn, true); })
      : h("p", { class: "more__row more__row--off muted" }, SW.icon("overview", "more__icon"), h("span", { class: "more__name" }, tt("hub_screen_title")), h("span", { class: "more__summary" }, tt("hub_only_at_home"))),
    gsRow, spoolmanRow,
    HUB_PAGE ? moreRow("overview", SW.t("common_open_hub_page"), SW.t("nav_more_hub_page_summary"),
      { href: HUB_PAGE, ...(standalone ? { target: "_blank", rel: "noopener" } : {}) }) : null,
  ];
  const dlg = SW.sheet({ title: SW.t("nav_more"), bodyTag: "nav", bodyLabel: SW.t("nav_more_sections"), body: h("div", { class: "more" }, rows),
    onClose: () => moreBtn.setAttribute("aria-expanded", "false") });
  rec = openHere(dlg, moreBtn);
  moreBtn.setAttribute("aria-expanded", "true");
  const first = dlg.querySelector(".more__row");
  if (first) first.focus();
  hubInfo().then((d) => {
    if (!d) return;
    const line = gettingStartedText(d.getting_started);
    if (line) { gsRow.querySelector(".more__name").textContent = line; gsRow.hidden = false; }
    if (d.spoolman_url) { spoolmanRow.href = d.spoolman_url; spoolmanRow.hidden = false; }
  }).catch(() => {});
});

function paintMore() {
  const key = getSettingsRec() ? "settings" : place === "presets" ? "presets" : null, name = key ? SW.t(TITLES[key]) : "";
  moreBtn.querySelector(".nav__more-current").textContent = key ? ", " + name : "";
  if (key) { moreBtn.dataset.state = "current"; moreBtn.setAttribute("aria-label", SW.t("nav_more_current", { section: name })); }
  else { delete moreBtn.dataset.state; moreBtn.removeAttribute("aria-label"); }
}

function topBar() {
  const hub = HUB ? h("span", { class: "topbar__hub" }, h("span", { "aria-hidden": "true" }, "/"), " ", HUB) : null;
  return h("header", { class: "topbar" },
    h("div", { class: "topbar__brand" }, SW.h("svg", { class: "topbar__mark", "aria-hidden": "true", focusable: "false" }, SW.h("use", { href: "#i-spoolwarden" })),
      h("span", { class: "topbar__name" }, PRODUCT), " ", hub),
    h("div", { class: "topbar__tools" }, HUB_PAGE ? h("a", { class: "topbar__hubpage", href: HUB_PAGE }, tt("topbar_hub_page")) : null,
      appearanceControl({ name: "appearance" }), appearanceButton()));
}

function navItem([key, name, icon], tab) {
  const label = key === "recent"
    ? h("span", { class: "nav__label" }, h("span", { class: "nav__label-full" }, SW.t("nav_recently_added")), h("span", { class: "nav__label-short", "aria-hidden": "true" }, SW.t("nav_recent")))
    : h("span", { class: "nav__label" }, SW.t(name));
  const a = h("a", { class: "nav__item", href: "#" + key }, SW.icon(icon, "nav__icon"), label);
  if (tab) a.setAttribute("data-tab", "");
  const off = key === "printers" && !PRINTERS ? SW.t("nav_printers_off") : key === "recent" && !HISTORY ? SW.t("nav_recent_public")
    : key === "presets" && !PRESETS ? SW.t("nav_slicer_presets") + SW.t("nav_off_suffix") : null;
  if (off) { a.dataset.state = "off"; a.setAttribute("aria-label", off); }
  return h("li", {}, a);
}

async function printersNeedLook() {
  const list = ((await api("printers")).printers || []);
  if (list.some((p) => !PRINTER_CALM.has(p.state))) return true;
  const up = list.filter((p) => p.state === "connected" || p.state === "unknown_model");
  const states = await Promise.all(up.map((p) => api(`printers/${encodeURIComponent(p.id)}/state`).catch(() => null)));
  return states.some((s) => s && s.status && Array.isArray(s.status.hms) && s.status.hms.length > 0);
}

function paintPrintersBadge(look) {
  const a = document.querySelector('.nav__item[href="#printers"]');
  if (!a) return;
  a.querySelector(".nav__badge--warn")?.remove();
  if (look) {
    a.append(h("span", { class: "nav__badge nav__badge--warn", "aria-hidden": "true", dataset: { state: "warn" } }, SW.shape("s-triangle")));
    a.setAttribute("aria-label", SW.t("nav_printers_look"));
  } else a.removeAttribute("aria-label");
}

function watchPrinters() {
  let reading = false;
  const look = async () => {
    if (document.hidden || reading) return;
    reading = true;
    try { paintPrintersBadge(await printersNeedLook()); } catch (e) { /* keep current badge */ }
    finally { reading = false; }
  };
  look(); setInterval(look, 15000); document.addEventListener("visibilitychange", look);
}

function navigation() {
  const main = [["add", "nav_add", "plus"], ["spools", "nav_spools", "spool"], ["printers", "nav_printers", "printer"], ["recent", "nav_recent", "recent"]];
  const rest = [["presets", "nav_slicer_presets", "presets"], ["settings", "nav_settings", "settings"]];
  return h("nav", { class: "nav", "aria-label": SW.t("nav_label") },
    h("h2", { class: "nav__heading", id: "nav-main" }, SW.t("nav_everyday")), h("ul", { class: "nav__group", "aria-labelledby": "nav-main" }, main.map((i) => navItem(i, true))),
    h("h2", { class: "nav__heading", id: "nav-rest" }, SW.t("nav_more")), h("ul", { class: "nav__group", "aria-labelledby": "nav-rest" }, rest.map((i) => navItem(i, false))));
}

configureSheets({ onClose: paintMore, getPlace: () => place });
const skip = h("a", { class: "skip", href: "#main" }, SW.t("common_skip_to_content"));
const main = h("main", { class: "shell__main", id: "main", tabindex: "-1" }, page);
skip.addEventListener("click", (e) => { e.preventDefault(); main.focus(); });
const nav = navigation();
app.replaceWith(skip, h("div", { class: "shell" }, topBar(), nav, main),
  h("div", { class: "toasts", "aria-live": "polite" }), h("div", { class: "sr", id: "announcer", "aria-live": "polite" }));
route(true);
shellView = SW.shell({ hub: HUB || PRODUCT, home: "add", titleOf: (s) => { const k = ALIAS[s] || s; return (s === "spools" && tabs.spools.sheetTitle()) || (tabs[k] && tabs[k].title && tabs[k].title()) || SW.t(TITLES[k] || TITLES[place]); }, onSection: () => route() });
nav.append(moreBtn);
paintMore();
if (PRINTERS) watchPrinters();
ssoErrorNotice();
matchMedia("(max-width: 600px)").addEventListener("change", () => route());
initAlerts(page, leaveDemo);
registerServiceWorker();
initOffline({ getPlace: () => place, getTabEnter: (k) => tabs[k]?.enter, pageTitle });
