// The kit server's setup console: shell, navigation, state refresh, and dynamic plugin loading.
import {
  h, api, S, setState, theCode, registerShellHooks, clearBoxResults, switchedOff, hubText,
} from "./setup_core.js";
import {
  capture, carry, draw, redraw, regionOf, readFailed, registerRegionHooks,
} from "./setup_regions.js";
import { registerFormKitHooks, dropAllSecrets } from "./setup_form_kit.js";
import { hubJobs, followApply, registerTabsHooks } from "./setup_tabs.js";
import { hubHistorySummary, hubReadHistorySummaries, registerHistoryHooks } from "./setup_history.js";
import { mountAlerts } from "./setup_alertbar.js";
import { startDemoBar, registerStartHooks } from "./setup_start.js";
import { overviewTab, registerOverviewHooks } from "./setup_overview.js";
import { modesCard, modulesCard, applyCard, registerFeaturesHooks } from "./setup_features.js";
import { updatesTab, registerUpdatesHooks } from "./setup_updates.js";
import { settingsTab, settingsGroupName, registerSettingsHooks } from "./setup_settings.js";
import { setLangApply, registerSettingsGeneralHooks } from "./setup_settings_general.js";
import { pairCard, stationAsksCard, webAppCard, readersCard, registerDevicesHooks } from "./setup_devices.js";
import { registerPairHooks } from "./setup_devices_pair.js";
import { printersTab, registerPrintersHooks } from "./setup_printers.js";
import { loadTrust, trustGone, trustDoubt, trustCard, registerTrustHooks } from "./setup_trust.js";
import { presetsTab, registerPresetsHooks } from "./setup_presets.js";
import { logsTab, registerLogsHooks } from "./setup_logs.js";
import { intakeTab, registerIntakeHooks } from "./setup_intake.js";
import { spoolsTab, registerSpoolsHooks } from "./setup_spools.js";
import { fleetVisible, productionTab, productionVisible } from "./setup_production.js";
import { analyticsTab } from "./setup_analytics.js";
import { flashTab, registerFlashHooks } from "./setup_flash.js";
import { enterpriseTab, mustChangePassword, enterprisePasswordCard, mustEnrol, enterpriseEnrolCard, entStepUpDialog, enterpriseSignInCard } from "./setup_enterprise.js";
import { registerEntAuthHooks } from "./setup_enterprise_auth.js";

const SW = globalThis.SW;
const SW_LOCK = globalThis.SW_LOCK;
const app = document.getElementById("app");
const sections = h("div");
let headParts = [], webMenuTrigger, shown = null, shellView = null;
const hubWebUrl = "/intake";
const enterpriseOn = () => !!(S && ((S.enterprise && S.enterprise.enabled)       // a converted Hub keeps these pages
  || (S.modules && S.modules.some((m) => m.name === "enterprise" && m.on))));
const hubWebMenuItem = () => ({ label: SW.t("start_open_web_app"), run: () => globalThis.open(hubWebUrl, "_blank", "noopener") });

const TABS = {
  overview: ["nav_overview", "overview", () => [overviewTab]],
  printers: ["nav_printers", "printer", () => printersTab()],
  spools: ["nav_spools", "spool", () => spoolsTab()],
  production: ["prod_title", "printer", () => [productionTab]],
  analytics: ["nav_analytics", "scale", () => [analyticsTab]],
  recent: ["nav_recently_added", "recent", () => [intakeTab]],
  devices: ["nav_devices", "devices", () => [pairCard, stationAsksCard, webAppCard, readersCard, trustCard]],
  presets: ["nav_slicer_presets", "presets", () => [presetsTab]],
  features: ["nav_features", "features", () => [modesCard, modulesCard, applyCard]],
  settings: ["nav_settings", "settings", () => [settingsTab]],
  flash: ["nav_flash_device", "flash", () => [flashTab]],
  updates: ["nav_updates", "updates", () => [updatesTab]],
  logs: ["nav_logs", "logs", () => [logsTab]],
  enterprise: ["nav_enterprise", "shield", () => (enterpriseOn() ? [enterpriseTab] : [() => switchedOff("enterprise")])],
};
globalThis.SW_TABS = TABS;
const GROUPS = [["everyday", "nav_everyday", 0, 7], ["system", "nav_system", 7, 13]];
const BAR = new Set(["overview", "printers", "recent", "settings"]);
const MOVED = { modules: "features", intake: "recent" };
// The addresses the apps' hand-off buttons open (#inventory/import, #backup/restore): a screen of a Settings group
const SCREEN_GROUPS = { inventory: "inventory", backup: "backups" };

const tabNow = () => { const t = location.hash.slice(1).split(/[/?]/)[0]; return Object.hasOwn(TABS, t) ? t : "overview"; };
const documentTitle = () => {
  const n = SW.t(TABS[tabNow()][0]), p = tabNow() === "settings" ? settingsGroupName() : "";
  return p ? p + " · " + n : n;
};

const hubName = h("span", {}, h("span", { class: "skeleton__line", "aria-hidden": "true" })), hubVersion = h("span", { class: "topbar__version mono" });
globalThis.hubName = hubName;
let restartLate = false;   // the restart the page asked for has outlasted its limit
// The top bar while the Hub does not answer: a restart the page asked for is not a Hub that is away, until its limit passes
function hubAway() {
  const waiting = !restartLate && !!document.querySelector(".shell[data-state=restarting]");
  hubName.parentElement.dataset.state = waiting ? "restarting" : "error";
  hubName.replaceChildren(...(waiting ? [SW.t("restart_title")] : [SW.shape("s-octagon"), SW.t("topbar_hub_unreachable")]));
}
document.addEventListener("sw:restart", (e) => { restartLate = e.detail; hubAway(); });
let applySent = false;     // an Apply was just sent: the Hub may be restarting before the job strip has noticed it
document.addEventListener("sw:applied", () => { applySent = true; });
const pageTitle = h("h1", { class: "page-head__title", tabindex: "-1" });
const page = h("section", { class: "page" }, h("header", { class: "page-head" }, h("div", { class: "page-head__text" }, pageTitle)));
const navEl = h("nav", { class: "nav" });
const entUserChip = h("span", { class: "ent__user-chip", hidden: true });

function pageHead(meta, actions) {
  for (const el of headParts) el.remove();
  if (webMenuTrigger) webMenuTrigger.remove();
  if (S?.passphrase.web && (tabNow() !== "printers" || !S.printers.on) && !(actions && actions.querySelector("[data-page-menu]"))) {
    const label = SW.t("common_page_actions");
    webMenuTrigger = SW.iconBtn("more", label, {});
    SW.menu(webMenuTrigger, [hubWebMenuItem()], { label });
    if (!actions) actions = h("div", { class: "page-head__actions" });
    actions.append(webMenuTrigger);
  }
  headParts = [meta, actions].filter(Boolean);
  if (meta) pageTitle.after(meta);
  if (actions) page.firstElementChild.append(actions);
}

function render() {
  const now = tabNow(), keep = new Map();
  if (now === shown) { for (const r of sections.children) if (r._key) keep.set(r._key, capture(r)); }
  else clearBoxResults();
  shown = now;
  pageHead();
  page.dataset.section = now;
  if (S && S.enterprise && S.enterprise.login_required && typeof enterpriseSignInCard === "function") {
    pageTitle.textContent = SW.t("ent_signin_title");
    sections.replaceChildren(draw(enterpriseSignInCard, "signin"));
    return;
  }
  if (mustChangePassword()) {
    pageTitle.textContent = SW.t("nav_enterprise");
    sections.replaceChildren(draw(enterprisePasswordCard, "password"));
    return;
  }
  if (mustEnrol()) {     // whatever the address says, also after a reload
    pageTitle.textContent = SW.t("nav_enterprise");
    sections.replaceChildren(draw(enterpriseEnrolCard, "enrol"));
    return;
  }
  pageTitle.textContent = SW.t(TABS[now][0]);
  const regions = TABS[now][2]().filter(Boolean).map((m, i) => draw(m, m.name || "#" + i)).filter(Boolean);
  // A section that keeps its element stays in the page: taking it out ends the edit in a focused field and the browser reports a change.
  if (regions.length !== sections.children.length || regions.some((r, i) => r !== sections.children[i])) sections.replaceChildren(...regions);
  for (const r of regions) { r._keep = keep.get(r._key); carry(r); }
  summaries();
}

let refreshSeq = 0;
let activeRefresh = null;

function refresh(at, sent) {
  const seq = ++refreshSeq;
  const run = (async () => {
    let loaded = false, nextState = null;
    try {
      const fetched = await api("state");
      if (seq !== refreshSeq) return activeRefresh;
      nextState = setState(fetched);
      loaded = true;
      if (nextState.printers_redacted && SW.lock && SW.lock.state !== "locked" && theCode()) {
        try {
          const unredacted = await api("state", { code: theCode() });
          if (seq !== refreshSeq) return activeRefresh;
          nextState = setState(unredacted);
        } catch (e2) { if (e2 && e2.locked) SW.setLock("locked"); }
      }
    } catch (e) {
      if (e && e.locked) {
        SW.setLock("locked");
        try {
          const fetched = await api("state");
          if (seq !== refreshSeq) return activeRefresh;
          nextState = setState(fetched);
          loaded = true;
        } catch (e2) { e = e2; }
      }
      if (!loaded) {
        if (seq !== refreshSeq) return activeRefresh;
        const restarting = applySent && (e.unreachable || e.timeout || [502, 503, 504].includes(e.status));
        applySent = false;
        if (restarting) return;       // the job strip says so, or reads again once the Hub answers
        if (e.data?.error === "admin_ip_denied") hubName.replaceChildren(SW.t("app_name"));   // the Hub answered
        else hubAway();
        if (!at) { const box = h("div"); readFailed(box, "overview_error", e, () => refresh()); sections.replaceChildren(box); shown = null; }
        return;
      }
    }
    if (seq !== refreshSeq) return activeRefresh;
    applySent = false;
    if (hubName.parentElement) delete hubName.parentElement.dataset.state;
    hubName.replaceChildren(nextState.server_name);
    hubVersion.replaceChildren(SW.h("span", { class: "sr", text: SW.t("topbar_version_prefix") }), nextState.version);
    SW.configure({ hub: nextState.server_name, noCode: !nextState.code_set });
    hubReadHistorySummaries();
    startDemoBar(nextState.demo === true, page.parentElement);
    setLangApply().catch(() => {});      // deliberate: this only reads the list of languages (<html lang> is never changed before a new load); the Language panels say when the list was not read
    paintEnterpriseUser();
    const fleetItem = navEl.querySelector('a[href="#production"]')?.parentElement;
    if (productionVisible() && !fleetItem) {
      navEl.querySelector('a[href="#printers"]').parentElement.after(h("li", {}, navItem("production")));
    } else if (!productionVisible() && fleetItem) fleetItem.remove();
    // Unlocking can move the form's result box while the state request is in flight.
    const r = at && regionOf(at);
    if (!at) render();
    else if (r && r.isConnected) {
      const also = r._make.also && [...sections.children].find((x) => x._make === r._make.also);
      const drawn = [redraw(r, sent), also && redraw(also)];
      summaries();
      await Promise.all(drawn);
    }
    if (shellView) shellView.paint(false);
    document.dispatchEvent(new CustomEvent("sw:state-ready"));
    if (nextState.apply.running) followApply(); else hubJobs().recall(nextState.apply);
  })();
  activeRefresh = run;
  return run;
}

let shownEntUser;      // key of the Enterprise user last painted (undefined before the first state); a change drops held secrets

function paintEnterpriseUser() {
  const eu = S && (S.enterprise_user || (S.enterprise && S.enterprise.user));
  const userKey = eu ? (typeof eu === "string" ? eu : (eu.id || eu.username || eu.display_name || "")) : null;
  if (shownEntUser !== undefined && shownEntUser !== userKey) dropAllSecrets();
  shownEntUser = userKey;
  if (!eu) { entUserChip.hidden = true; entUserChip.replaceChildren(); return; }
  const label = typeof eu === "string" ? eu : (eu.display_name || eu.username || "");
  entUserChip.hidden = false;
  entUserChip.replaceChildren(
    h("span", { class: "ent__user-name", textContent: SW.t("ent_user_badge", { user: label }) }),
    SW.btn(SW.t("ent_sign_out"), { cls: "btn--ghost", run: async () => {
      try { await api("auth/logout", {}); dropAllSecrets(); SW.toast(SW.t("ent_signed_out")); await refresh(); } catch (e) { SW.toast(e.message, "bad"); }
    } }));
}

const APPEARANCE_KEY = "spoolwarden.appearance";
const APPEARANCE = [["light", "sun"], ["dark", "moon"], ["system", "half-circle"]];
const appearanceNow = () => { const v = document.documentElement.getAttribute("data-theme"); return v === "light" || v === "dark" ? v : "system"; };
const appearanceControl = () => SW.segmented({ legend: SW.t("appearance_title"), legendSr: true, cls: "appearance", name: "appearance",
  value: appearanceNow(), options: APPEARANCE.map(([value, icon]) => ({ value, icon, label: SW.t("appearance_" + value) })) });
function appearanceButton() {
  const [v, icon] = APPEARANCE.find(([x]) => x === appearanceNow());
  return h("button", { class: "btn btn--ghost btn--icon appearance appearance--menu", type: "button",
    "aria-label": SW.t("appearance_name", { choice: SW.t("appearance_" + v) }) }, SW.icon(icon));
}
globalThis.addEventListener("storage", (e) => {
  if (e.key === APPEARANCE_KEY || e.key === null) {
    const v = e.key === null ? localStorage.getItem(APPEARANCE_KEY) : e.newValue;
    SW.setAppearance(v === "light" || v === "dark" ? v : "system");
  }
  if (e.key === "spoolwarden.look" || e.key === null) {
    const v = e.key === null ? localStorage.getItem("spoolwarden.look") : e.newValue;
    SW.setLook(v || "console");
  }
});

function topBar() {
  const hub = h("span", { class: "topbar__hub" }, h("span", { "aria-hidden": "true" }, "/"), " ", hubName);
  return h("header", { class: "topbar" },
    h("a", { class: "topbar__brand", href: "#overview" }, SW.h("svg", { class: "topbar__mark", "aria-hidden": "true", focusable: "false" }, SW.h("use", { href: "#i-spoolwarden" })),
      h("span", { class: "topbar__name" }, SW.t("app_name")), " ", hub),
    hubVersion,
    h("div", { class: "topbar__tools" }, entUserChip, hubJobs().chip, SW_LOCK.lockChip({ loading: true }), appearanceControl(), appearanceButton()));
}

function navItem(s) {
  const [key, icon] = TABS[s];
  const label = s === "recent"
    ? h("span", { class: "nav__label" }, h("span", { class: "nav__label-full" }, SW.t(key)), h("span", { class: "nav__label-short", "aria-hidden": "true" }, SW.t("nav_recent")))
    : h("span", { class: "nav__label" }, SW.t(key));
  const a = h("a", { class: "nav__item", href: "#" + s }, SW.icon(icon, "nav__icon"), label, h("span", { class: "nav__summary" }), SW.icon("chevron", "icon--s nav__chevron"));
  if (BAR.has(s)) a.setAttribute("data-tab", "");
  return a;
}

function navigation() {
  navEl.setAttribute("aria-label", SW.t("nav_label"));
  const names = Object.keys(TABS).filter(name => name !== "production");
  for (const [group, key, from, to] of GROUPS) {
    navEl.append(h("h2", { class: "nav__heading", id: "nav-" + group }, SW.t(key)),
      h("ul", { class: "nav__group", "data-group": group, "aria-labelledby": "nav-" + group }, names.slice(from, to).map((s) => h("li", {}, navItem(s)))));
  }
  navEl.append(h("button", { class: "nav__more", type: "button", "aria-haspopup": "dialog", "aria-expanded": "false" },
    SW.icon("more", "nav__icon"), h("span", { class: "nav__label" }, SW.t("nav_more")), h("span", { class: "sr nav__more-current" })));
  return navEl;
}

function summaries() {
  const put = (s, text) => { const el = navEl.querySelector(`a[href="#${s}"] .nav__summary`); if (el) el.textContent = text || ""; };
  if (S.summaries) { for (const s of Object.keys(TABS)) put(s, hubHistorySummary[s] ?? S.summaries[s]); return; }
  const P = S.printers.on ? S.printers.list.filter((p) => p.configured) : [];
  const up = P.filter((p) => ["connected", "unknown_model"].includes(p.state)).length;
  put("printers", P.length ? SW.t("nav_summary_printers", { connected: up, offline: P.length - up }) : "");
  put("devices", SW.t("nav_summary_devices", { paired: S.devices.length, count: S.readers.list.length }));
}

function settleAddress() {
  const [t, screen] = location.hash.slice(1).split(/[/?]/);
  if (Object.hasOwn(SCREEN_GROUPS, t)) {
    globalThis.__swScreen = screen || "";
    history.replaceState(null, "", "#settings/" + SCREEN_GROUPS[t]);
    return;
  }
  if (t && !Object.hasOwn(TABS, t)) history.replaceState(null, "", MOVED[t] ? "#" + MOVED[t] + location.hash.slice(1 + t.length) : "#overview");
}

// The refusals of a browser that has still to sign in or to finish its sign-in: the page shows that card, no message
const SIGN_IN_FIRST = ["login_required", "password_change_required", "mfa_enroll_required", "phr_enroll_required"];

async function loadPluginTabs() {
  try {
    const manifest = await api("plugins/manifest");
    const tabs = Array.isArray(manifest && manifest.tabs) ? manifest.tabs : [];
    const loaded = new Set([...document.querySelectorAll("script[src]")].map((s) => new URL(s.src, location.href).pathname));
    for (const t of tabs) {
      if (!t || !t.js_entry) continue;
      const entry = String(t.js_entry);
      if (entry.includes("\\") || entry.startsWith("//") || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(entry)) continue;
      const url = entry.startsWith("/") && !entry.startsWith("//")
        ? entry
        : `/setup/plugins/${encodeURIComponent(t.plugin)}/${entry}`;
      const parsed = new URL(url, location.href);
      if (parsed.origin !== location.origin) continue;
      const path = parsed.pathname;
      if (!loaded.has(path)) {
        loaded.add(path);
        try { await import(url); } catch { /* plugin module failed to load */ }
      }
    }
  } catch (e) {
    // an unreachable Hub is already said by the top bar; any other failure leaves the plugin tabs out, which the page now says
    if (!(e && (e.unreachable || SIGN_IN_FIRST.includes(e.message)))) SW.toast(SW.t("plugins_unread", { reason: hubText(e && e.message) }), "bad");
  }
}

function wireHooks() {
  registerShellHooks({ refresh, pageTitle: () => pageTitle, hubJobs, trustGone, entStepUpDialog });
  registerRegionHooks({ pageTitle: () => pageTitle, tabName: (s) => SW.t(TABS[s][0]) });
  registerFormKitHooks({ refresh });
  registerTabsHooks({ refresh });
  registerHistoryHooks({ summaries });
  registerStartHooks({ refresh, pageTitle: () => pageTitle });
  registerOverviewHooks({ pageHead });
  registerFeaturesHooks({ refresh, tabNow, render, sectionsEl: () => sections });
  registerUpdatesHooks({ pageHead });
  registerSettingsHooks({ pageHead, tabNow, shellView: () => shellView, appearanceNow });
  registerSettingsGeneralHooks({ refresh, APPEARANCE, appearanceNow });
  registerDevicesHooks({ pageHead, hubWebMenuItem });
  registerPairHooks({ refresh, pageTitle: () => pageTitle });
  registerPrintersHooks({ refresh, tabNow, shellView: () => shellView, sectionsEl: () => sections, hubWebMenuItem });
  registerTrustHooks({ render, refresh });
  registerPresetsHooks({ pageHead, refresh, hubWebMenuItem });
  registerLogsHooks({ pageHead, hubWebMenuItem });
  registerIntakeHooks({ pageHead, hubWebMenuItem, pageTitle: () => pageTitle });
  registerSpoolsHooks({ pageHead, hubWebMenuItem });
  registerFlashHooks({ tabNow });
  registerEntAuthHooks({ refresh });
  globalThis.refresh = refresh;
  globalThis.render = render;
  globalThis.hubJobs = hubJobs;
  globalThis.tabNow = tabNow;
}
wireHooks();

document.addEventListener("DOMContentLoaded", () => {
  SW.configure({ base: "/setup/api/", checkPath: "code/check", trustDoubt });
  settleAddress();
  const skip = h("a", { class: "skip", href: "#main" }, SW.t("common_skip_to_content"));
  const main = h("main", { class: "shell__main", id: "main", tabindex: "-1" }, page);
  skip.addEventListener("click", (e) => { e.preventDefault(); main.focus(); });
  page.append(sections);
  app.replaceWith(skip, h("div", { class: "shell" }, topBar(), navigation(), main), hubJobs().strip,
    h("div", { class: "toasts", "aria-live": "polite" }), h("div", { class: "sr", id: "announcer", "aria-live": "polite" }));
  pageTitle.textContent = SW.t(TABS[tabNow()][0]);
  shellView = SW.shell({ hub: document.title, home: "overview", titleOf: documentTitle,
    off: () => (!S ? [] : [
      !S.printers.on && "printers",
      S.modules && S.modules.some((m) => m.name === "presets" && !m.on) && "presets",
      !enterpriseOn() && "enterprise",
    ].filter(Boolean)),
    onSection: () => {
      settleAddress();
      const now = tabNow();
      if (now !== shown) globalThis.scrollTo(0, 0);
      if (S && now === "features" && shown !== now) {
        // Another tab may have changed modules while this page was elsewhere.
        refresh();
      } else if (S) render();
      else pageTitle.textContent = SW.t(TABS[now][0]);
    } });
  // Refresh only the mounted module list. A focus event must not replace a draft or an open drawer.
  let featureRefresh = null;
  function resumeFeatures() {
    if (featureRefresh || document.hidden || shown !== "features" || tabNow() !== "features" ||
        document.querySelector("dialog[open]")) return;
    const list = [...sections.children].find((region) => region._make === modulesCard);
    if (list) featureRefresh = refresh(list).finally(() => { featureRefresh = null; });
  }
  globalThis.addEventListener("focus", resumeFeatures);
  document.addEventListener("visibilitychange", resumeFeatures);
  mountAlerts(main);
  Promise.all([loadPluginTabs(), loadTrust()]).then(() => refresh());
});
