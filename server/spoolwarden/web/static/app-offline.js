// Service worker registration, alert migration, offline/DB-down banners, and Hub-mark observer.
import { BASE, SW, ago, api, entDbBannerText, h, hubBack, setHubGone, setHubMarks } from "./app-core.js";

const scopeOf = (r) => new URL(r.scope).pathname;

async function migrateAlerts() {
  const regs = await navigator.serviceWorker.getRegistrations(), old = regs.find((r) => scopeOf(r) === BASE + "/");
  if (!old) return;
  const sub = await old.pushManager.getSubscription();
  if (sub) {
    if (Notification.permission !== "granted") return;
    const cur = regs.find((r) => scopeOf(r) === BASE);
    if (!cur) return;
    if (!cur.active) await navigator.serviceWorker.ready;
    const key = (await api("printers/push/key")).key;
    const pad = "=".repeat((4 - (key.length % 4)) % 4), raw = atob((key + pad).replace(/-/g, "+").replace(/_/g, "/"));
    const fresh = await cur.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: Uint8Array.from(raw, (c) => c.charCodeAt(0)) });
    await api("printers/push/subscribe", { method: "POST", body: { subscription: fresh.toJSON() } });
    await api("printers/push/unsubscribe", { method: "POST", body: { subscription: sub.toJSON() } });
    await sub.unsubscribe();
  }
  await old.unregister();
}
globalThis.migrateAlerts = migrateAlerts;

export function registerServiceWorker() {
  if (!("serviceWorker" in navigator)) return;
  const hadController = !!navigator.serviceWorker.controller;
  let updateShown = false;
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (!hadController || updateShown) return;
    updateShown = true;
    SW.toast(SW.t("event_title_hub_updated"), "ok", { action: { label: SW.t("restart_reload"), run: () => location.reload() } });
  });
  navigator.serviceWorker.register(BASE + "/sw.js", { scope: BASE }).then(() => migrateAlerts()).catch(() => {});
}

function markButton(b, on, reasonOf) {
  let r = b._hubWhy;
  if (!on) {
    if (!r) return;
    const ids = (b.getAttribute("aria-describedby") || "").split(" ").filter((x) => x && x !== r.id);
    r.remove(); b._hubWhy = null;
    if (ids.length) b.setAttribute("aria-describedby", ids.join(" ")); else b.removeAttribute("aria-describedby");
    if (!b._reason && b.getAttribute("aria-busy") !== "true") b.removeAttribute("aria-disabled");
    if (b._repaint) b._repaint();
    return;
  }
  if (!r || !r.isConnected) { r = b._hubWhy = h("span", { class: "btn__reason", id: r ? r.id : SW.uid("hub"), "data-hub-why": "" }); b.after(r); }
  if (r.textContent !== reasonOf(b)) r.textContent = reasonOf(b);
  r.hidden = !!b.closest("[hidden]");
  if (b.getAttribute("aria-disabled") !== "true") b.setAttribute("aria-disabled", "true");
  const ids = (b.getAttribute("aria-describedby") || "").split(" ").filter(Boolean);
  if (!ids.includes(r.id)) b.setAttribute("aria-describedby", [...ids, r.id].join(" "));
}

function markGroup(g, on, answered) {
  let p = g._hubAge;
  if (!on) { if (p) { p.remove(); g._hubAge = null; } return; }
  const host = g.querySelector(":scope > .group__body") || g, at = (g._hubAt && g._hubAt()) || answered;
  const text = SW.t("common_last_update", { age: ago(Math.max(0, Math.round((Date.now() - at) / 1000))) });
  if (!p) p = g._hubAge = h("p", { class: "hub-age" }, SW.shape("s-triangle"), h("span", { class: "hub-age__text" }));
  if (p.parentNode !== host || host.firstChild !== p) host.prepend(p);
  const said = p.querySelector(".hub-age__text");
  if (said.textContent !== text) {
    if (said.firstChild?.nodeType === 3) said.firstChild.data = text;
    else said.textContent = text;
  }
}

export function initOffline({ getPlace, getTabEnter, pageTitle }) {
  const RETRY = 10000;
  const chip = SW.status("offline", { cls: "topbar__offline" });
  chip.hidden = true;
  document.querySelector(".topbar__tools").prepend(chip);
  let down = false, lanRefused = false, banner = null, timer = 0, probing = false, answered = Date.now(), tick = 0;
  let dbDown = false, dbBanner = null, dbMessage = "", dbReason = "";
  let dbSince = 0;     // when the database was last told down (performance.now)
  const sentence = () => (lanRefused ? SW.t("common_offline_text") : navigator.onLine === false ? SW.t("shell_banner_no_network") : `${SW.t("shell_banner_offline")} ${SW.t("shell_banner_retrying")}`);
  const reasonOf = (b) => SW.t(b.dataset.needsHub === "reach" ? "shell_hub_cannot_be_reached" : "shell_needs_hub");

  function paintOffline() {
    if (banner) banner.remove();
    const text = h("span", {}, h("span", { class: "sr" }, SW.t("status_needs_look") + ": "), sentence());
    banner = SW.banner({ kind: "warn", text, inline: true, late: true, actions: SW.btn(SW.t("common_try_now"), { action: "try-now", run: () => probe() }) });
    banner.classList.add("offline-banner"); banner.querySelector(".icon").replaceWith(SW.icon("wifi-off"));
    document.getElementById("main").prepend(banner);
  }
  function paintDbDown(msg) {
    if (msg) dbMessage = msg;
    if (dbBanner) dbBanner.remove();
    const text = h("span", {}, h("span", { class: "sr" }, SW.t("status_needs_look") + ": "), entDbBannerText(dbMessage, dbReason) || SW.t("shell_error_status", { status: 503 }));
    dbBanner = SW.banner({ kind: "warn", text, inline: true, late: true, actions: SW.btn(SW.t("common_try_now"), { action: "try-now", run: () => probe() }) });
    dbBanner.classList.add("ent-db-banner");
    document.getElementById("main").prepend(dbBanner);
  }
  function dbUnavailable(msg, reason = "") { if (down) hubUp(); dbDown = true; dbSince = performance.now(); dbReason = reason; paintDbDown(msg); later(); }     // the Hub answered (with its database error): no "offline" banner beside this one
  function dbRestored(began) { if (!dbDown || began < dbSince) return; dbDown = false; dbMessage = ""; if (dbBanner) dbBanner.remove(); dbBanner = null; if (!down) refreshPlace(); }
  const seen = new MutationObserver(() => marks());
  function marks() {
    seen.disconnect();
    for (const b of document.querySelectorAll("[data-needs-hub]")) markButton(b, down, reasonOf);
    for (const g of document.querySelectorAll("[data-hub-group]")) markGroup(g, down, answered);
    if (down) seen.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["aria-disabled", "data-needs-hub", "data-hub-group", "hidden"] });
  }
  function tickAges() {
    if (!down) return;
    const groups = document.querySelectorAll("[data-hub-group]");
    for (const g of groups) {
      if (!g._hubAge || !g._hubAge.isConnected) { marks(); return; }
    }
    for (const g of groups) markGroup(g, true, answered);
  }
  function later() { clearTimeout(timer); timer = setTimeout(() => { if (document.hidden) later(); else probe(); }, RETRY); }

  async function probe() {
    if (probing) return;
    probing = true;
    const stop = new AbortController(), cut = setTimeout(() => stop.abort(), 8000);
    const began = performance.now();     // as in api(): this answer does not end a "database down" told after it was asked for
    try {
      const resp = await fetch(BASE + "/api/vendors", { credentials: "same-origin", cache: "no-store", signal: stop.signal });
      if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
        let d = null; try { d = await resp.clone().json(); } catch {}
        if (resp.status === 503 && d && d.error === "ent_db_unavailable") { lanRefused = false; hubUp(); dbUnavailable(d.message || "", d.reason || ""); return; }
        if (!(d && (d.error || d.message))) throw new Error("unreachable");
      }
      if (resp.status === 403) {
        let isLan = false; try { const d = await resp.clone().json(); isLan = !!(d && d.error === "home network only"); } catch {}
        if (isLan) { lanRefused = true; if (!down) hubDown(); else paintOffline(); later(); return; }
      }
      lanRefused = false; dbRestored(began); hubUp();
    } catch { lanRefused = false; if (down) later(); else hubDown(); }
    finally { clearTimeout(cut); probing = false; }
  }
  function hubDown() {
    if (down) return;
    down = true; setHubGone(true); chip.hidden = false; paintOffline(); later(); marks();
    tick = setInterval(() => { if (!document.hidden) tickAges(); }, 1000);
  }
  function hubUp() {
    answered = Date.now(); lanRefused = false;
    if (!down) return;
    down = false; setHubGone(false); clearInterval(tick); marks(); clearTimeout(timer); chip.hidden = true;
    const focused = banner && banner.contains(document.activeElement);
    if (banner) banner.remove();
    banner = null;
    if (focused) pageTitle.focus({ preventScroll: true });
    SW.toast(SW.t("shell_banner_back_online"), "ok");
    refreshPlace();
  }
  // what a screen does when the Hub answers again after it could not: read its data again
  function refreshPlace() {
    const raw = location.hash.slice(1), slash = raw.indexOf("/"), rest = slash >= 0 ? raw.slice(slash + 1) : undefined;
    const place = getPlace(), enter = ["recent", "presets", "printers", "spools"].includes(place) ? getTabEnter(place) : null;
    if (enter) enter(rest);
    for (const f of hubBack) f();
  }
  setHubMarks({ markHubDown: hubDown, markDbDown: dbUnavailable, markDbUp: dbRestored });
  SW.configure({ down: hubDown, up: hubUp });
  window.addEventListener("offline", hubDown);
  window.addEventListener("online", () => { if (down || dbDown) { if (down) paintOffline(); probe(); } });
  document.addEventListener("visibilitychange", () => { if ((down || dbDown) && !document.hidden) probe(); });
  probe();
}
