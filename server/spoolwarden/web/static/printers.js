// Printers tab entrypoint and print-alerts panel.
import { BASE, HUB, PRODUCT, SW, backSettled, clear, failed, h, needsHub, ownReg, resultLine, says, stale } from "./app-core.js";
import { guidedAdd } from "./printers-add.js";
import { KEY, cardNode, enc, isUp, pj, t } from "./printers-helpers.js";
import { buildPage, camera, paintHead, stopStream, stream } from "./printers-live.js";
import { clearReport, drawSettings, loadMap, manualStop, openManual, paintFilled } from "./printers-mapping.js";
import { openLoad, paintSlots } from "./printers-slots.js";
import { loadUsage } from "./printers-usage.js";

function makeListDom(ctx) {
  const listLine = resultLine(), cards = h("ul", { class: "pcards", "aria-label": t("nav_printers") });
  const foundBox = h("div"), countBox = h("p", { class: "printers__count" }), noteBox = h("div");
  const addBtn = needsHub(SW.btn(t("common_add"), { icon: "plus", cls: "btn--ghost", name: t("printers_add"), action: "add" }));
  const addKlipper = needsHub(SW.btn(t("common_add_klipper_printer"), { action: "add-klipper", run: () => guidedAdd(ctx, addKlipper) }));
  const listAdd = h("p", { class: "printers__more" }, addKlipper);
  const listView = h("div", { class: "printers" }, h("div", { class: "printers__bar" }, countBox, addBtn), noteBox, listLine, cards, foundBox, listAdd);
  const pageView = h("div", { class: "printer", hidden: true });
  const el = h("section", { class: "hidden" }, listView, pageView);
  SW.menu(addBtn, () => [
    ...ctx.foundBambu().map((p) => ({ label: t("printers_menu_bambu"), reason: `${p.model_name || p.model || ""} · ${p.ip}`.replace(/^ · /, ""), run: () => guidedAdd(ctx, addBtn, { family: "bambu", ...p }) })),
    { label: t("printers_menu_klipper"), run: () => guidedAdd(ctx, addBtn) }], { label: t("printers_add") });
  return { listLine, cards, foundBox, countBox, noteBox, addBtn, addKlipper, listAdd, listView, pageView, el };
}

export function printersTab() {
  let active = false, printers = [], manageList = [], changes = true;
  const snaps = new Map();
  let current = null, addedId = null, listAt = null, listTimer = 0, stateTimer = 0, listLoad = null;
  let autoOpened = false, autoTried = false, pageLoad = null, page = null;

  const meta = (id) => manageList.find((x) => x.id === id) || {};
  const known = (id) => printers.find((x) => x.id === id) || null;
  const nameOf = (id) => { const p = known(id) || meta(id); return (p && p.name) || id; };
  const foundBambu = () => manageList.filter((p) => !p.configured && p.family !== "klipper" && p.ip);
  const shown = () => (!current || autoOpened || !listAt ? null : known(current) || meta(current).id ? nameOf(current) : t("printer_unknown_title"));
  const title = () => shown(), heading = () => (SW.phone() ? shown() : null);
  const routeId = () => { const [sec, id] = location.hash.slice(1).split("?")[0].split("/"); return sec === "printers" && id ? decodeURIComponent(id) : null; };
  const wantList = () => active && !document.hidden && (!current || !SW.phone());

  function retitle() {
    const h1 = document.querySelector(".page-head__title");
    if (h1 && active) { h1.textContent = heading() || t("nav_printers"); document.title = t("shell_title", { page: title() || t("nav_printers"), hub: HUB || PRODUCT }); }
  }

  const ctx = {
    snaps, meta, known, nameOf, foundBambu, retitle, canChange: () => changes,
    getCurrent: () => current, getPage: () => page, setPage: (g) => { page = g; },
    getAddedId: () => addedId, setAddedId: (id) => { addedId = id; },
    loadAll, drawList, openPrinter, closePrinter, pollStates,
    paintHead: () => paintHead(ctx), paintSlots: (p, s) => paintSlots(ctx, p, s),
    paintFilled: () => paintFilled(ctx), loadUsage: () => loadUsage(ctx), loadMap: (poll) => loadMap(ctx, poll),
    openLoad: (sl, opener) => openLoad(ctx, sl, opener), openManual: (opener) => openManual(ctx, opener),
    added: async (r) => {
      addedId = (r.printer && r.printer.id) || null;
      try { await loadAll(); drawList(); } catch (e) { /* list reads again */ }
      await backSettled();
      if (addedId) location.hash = "#printers/" + enc(addedId);
    },
  };
  const dom = makeListDom(ctx);
  ctx.pageView = dom.pageView;

  async function loadAll() {
    const [l, m] = await Promise.all([pj(""), pj("manage")]);
    printers = l.printers; manageList = m.printers; changes = m.changes; listAt = Date.now();
  }
  async function startList() {
    clearTimeout(listTimer); clearTimeout(stateTimer);
    if (!printers.length && !listLoad) listLoad = SW.loading(dom.cards, { thing: t("nav_printers"), items: 2 });
    try { await loadAll(); clear(dom.listLine); }
    catch (e) {
      if (listLoad) { const line = resultLine(); listLoad.done(line); listLoad = null; failed(line, e, startList); } else stale(dom.listLine, listAt ?? Date.now());
      schedule(); return;
    }
    if (listLoad) { listLoad.done(); listLoad = null; }
    drawList();
    if (current && !page) openPrinter(current);
    else if (!current && !autoTried && !SW.phone() && !routeId()) {
      autoTried = true;
      let want = null;
      try { want = localStorage.getItem(KEY) || localStorage.getItem("printer"); } catch (e) { /* none remembered */ }
      if (want && known(want)) { autoOpened = true; openPrinter(want); }
    }
    retitle(); schedule();
  }
  function schedule() {
    clearTimeout(listTimer); clearTimeout(stateTimer);
    if (!wantList() || !listAt) return;
    listTimer = setTimeout(pollList, 5000);
    pollStates();
  }
  async function pollList() {
    clearTimeout(listTimer);
    if (!wantList()) return;
    try { printers = (await pj("")).printers; listAt = Date.now(); clear(dom.listLine); drawList(); }
    catch (e) { stale(dom.listLine, listAt ?? Date.now()); }
    if (wantList()) listTimer = setTimeout(pollList, 5000);
  }
  async function pollStates() {
    clearTimeout(stateTimer);
    if (!wantList()) return;
    await Promise.all(printers.filter(isUp).map(async (p) => { try { snaps.set(p.id, await pj(`${enc(p.id)}/state`)); } catch (e) { /* card keeps last data */ } }));
    drawList();
    if (wantList()) stateTimer = setTimeout(pollStates, 10000);
  }
  function drawList() {
    const up = printers.filter(isUp).length, off = printers.filter((p) => p.state === "offline").length;
    const look = printers.filter((p) => !isUp(p) && p.state !== "offline" && p.state !== "connecting" && p.state !== "not_configured").length;
    dom.countBox.replaceChildren(t("printers_meta_total", { count: printers.length }),
      ...(printers.length ? [" · ", SW.status("connected", { small: true, count: up }), " · ", SW.status("offline", { small: true, count: off }),
        ...(look ? [" · ", SW.status("needs_look", { small: true, count: look })] : [])] : []));
    dom.addBtn.hidden = dom.addKlipper.hidden = !changes;
    dom.noteBox.replaceChildren(...(changes ? [] : [SW.banner({ kind: "info", text: t("printer_set_readonly"), inline: true })]));
    const have = new Map([...dom.cards.children].map((c) => [c.dataset.id, c]));
    dom.cards.replaceChildren(...printers.map((p) => {
      const old = have.get(p.id);
      if (!old) return cardNode(ctx, p);
      if (old.contains(document.activeElement)) return old;
      if (old.contains(dom.pageView)) { old.firstElementChild.replaceWith(cardNode(ctx, p).firstElementChild); return old; }
      return cardNode(ctx, p);
    }));
    const found = foundBambu();
    dom.foundBox.replaceChildren(...(found.length ? [h("h2", { class: "printers__heading" }, t("printers_found_group")),
      h("ul", { class: "pfound" }, found.map((p) => h("li", { class: "pfound__row" },
        h("span", { class: "pfound__name" }, p.model_name || p.model || t("common_bambu_lab")), h("span", { class: "mono muted" }, p.ip),
        changes ? needsHub(SW.btn(t("common_add"), { action: "add-found", name: t("printer_add_title", { model: p.model_name || p.model || p.ip }), run: (e) => guidedAdd(ctx, e.currentTarget, { family: "bambu", ...p }) })) : null)))] : []));
    if (!printers.length && !found.length) {
      dom.cards.replaceChildren(SW.empty({ icon: "printer", title: t("home_printers_empty"), text: t("printer_list_empty_text"), actions: changes ? needsHub(SW.btn(t("common_add_klipper_printer"), { action: "add-klipper", run: (e) => guidedAdd(ctx, e.currentTarget) })) : null }));
    }
    dom.listAdd.hidden = !changes || (!printers.length && !found.length);
    layout();
  }
  function openPrinter(id) {
    closePrinter(true);
    current = id;
    try { localStorage.setItem(KEY, id); } catch (e) { /* choice not kept */ }
    if (!listAt) { pageLoad = SW.loading(dom.pageView, { thing: t("nav_printers"), items: 2 }); layout(); return; }
    if (pageLoad) { pageLoad.done(); pageLoad = null; }
    if (!known(id) && !meta(id).id) {
      dom.pageView.replaceChildren(h("a", { class: "printer__back", href: "#printers" }, SW.icon("chevron", "icon--s printer__back-icon"), t("nav_printers")),
        SW.empty({ icon: "printer", title: t("printer_unknown_title"), text: t("printer_unknown_text"),
          actions: SW.btn(t("nav_printers"), { cls: "btn--primary", run: () => { location.hash = "#printers"; } }) }));
      layout(); retitle(); return;
    }
    buildPage(ctx); layout(); retitle();
    paintHead(ctx); drawSettings(ctx); stream(ctx); loadUsage(ctx); loadMap(ctx);
  }
  function closePrinter(keepId) {
    if (page) { stopStream(ctx); camera(ctx, false); clearTimeout(page.mapTimer); manualStop(ctx); clearReport(ctx); }
    if (pageLoad) { pageLoad.done(); pageLoad = null; }
    page = null;
    if (!keepId) { current = null; dom.pageView.replaceChildren(); layout(); retitle(); }
  }
  function layout() {
    const wide = !SW.phone(), open = !!current;
    dom.pageView.hidden = !open; dom.listView.hidden = open && !wide;
    const item = open && wide ? [...dom.cards.children].find((c) => c.dataset.id === current) : null;
    if (item) { if (dom.pageView.parentNode !== item) item.append(dom.pageView); } else if (dom.pageView.parentNode !== dom.el) dom.listView.after(dom.pageView);
    dom.pageView.classList.toggle("printer--inline", !!item);
    const back = dom.pageView.querySelector(".printer__back"); if (back) back.hidden = wide;
  }
  function sync() {
    if (!active) return;
    const id = routeId();
    if (id && id !== current) openPrinter(id);
    else if (!id && current && !autoOpened) closePrinter();
    else layout();
    if (listAt) drawList();
    retitle(); schedule();
  }

  window.addEventListener("hashchange", () => { if (active && /^#printers(\/|\?|$)/.test(location.hash)) { autoOpened = false; sync(); } });
  document.addEventListener("visibilitychange", () => {
    if (!active) return;
    if (document.hidden) { stopStream(ctx); if (page) camera(ctx, false); clearTimeout(listTimer); clearTimeout(stateTimer); }
    else { if (page) stream(ctx); schedule(); }
  });
  matchMedia("(max-width: 600px)").addEventListener("change", () => { if (active) sync(); });
  return {
    el: dom.el, title, heading,
    enter() { active = true; autoTried = autoOpened = false; sync(); startList(); },
    leave() { active = false; clearTimeout(listTimer); clearTimeout(stateTimer); closePrinter(); },
  };
}

export function alertsPanel(addToHome) {
  const ok = "serviceWorker" in navigator && "PushManager" in window;
  const line = h("p", { class: "alerts__state" }), testBox = h("p", { class: "result", role: "status" });
  const said = (e) => { const words = says(e); return Object.assign(e, { text: () => words }); };   // worded once: says() reads e.text
  const setState = (word, text) => line.replaceChildren(SW.status(word, text ? { text } : {}));
  const b64 = (s) => {
    const pad = "=".repeat((4 - (s.length % 4)) % 4);
    return Uint8Array.from(atob((s + pad).replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  };
  const policyBox = h("div");
  async function showPolicy(on) {
    policyBox.replaceChildren();
    if (!on || !window.SW_ALERTS) return;
    const reg = await ownReg(), subscription = (await reg?.pushManager.getSubscription())?.toJSON();
    if (!subscription) return;
    const update = (body) => pj("push/preferences", { subscription, ...body });
    const mine = painted;
    let policy;
    try { policy = await update({}); } catch (e) {
      // only the Hub's own "not known" turns the switch off; no answer or a failing Hub says nothing about it
      if (e.data?.code !== "unknown_subscription") throw e;
      if (mine !== painted) return;
      slot.replaceChildren(makeToggle(false));
      if (window.Notification?.permission !== "denied") setState("off", SW.t("settings_alerts_forgotten"));
      return;
    }
    policyBox.replaceChildren(SW_ALERTS.schedulePanel("alert_push_schedule", policy.schedule, (schedule) => update({ schedule })));
    for (const ref of policy.conditions) {
      const result = h("span", { role: "status" });
      policyBox.append(h("div", {}, ref.slice(2), ...["snooze", "ack", "resume"].map((action) =>
        SW.btn(SW.t("alert_action_" + action), { run: async () => {
          try { await update({ action, fingerprint: ref }); result.textContent = SW.t("alert_done_" + action); }
          catch (e) { result.textContent = says(e); }
        } })), result));
    }
  }
  let painted = 0;      // an answer about an earlier state of the switch changes nothing
  const paint = (on) => {
    painted++;
    showPolicy(on).catch((e) => { policyBox.textContent = says(e); });
    if (!ok) setState("note", SW.t("settings_alerts_unsupported", { product: SW.t("app_name") }));
    else if (window.Notification && Notification.permission === "denied") setState("needs_look", SW.t("settings_alerts_blocked"));
    else if (on) setState("on", SW.t("settings_alerts_on"));
    else setState("off");
  };
  async function subscribe() {
    if ((await Notification.requestPermission()) !== "granted") { paint(false); throw said(new Error(SW.t("settings_alerts_blocked"))); }
    const reg = await navigator.serviceWorker.register(BASE + "/sw.js", { scope: BASE });
    await navigator.serviceWorker.ready;
    const key = b64((await pj("push/key")).key);
    const old = await reg.pushManager.getSubscription(), made = old?.options?.applicationServerKey;
    // the browser refuses a second key while a subscription made with another one is still there
    if (made && new Uint8Array(made).join() !== key.join()) {
      await pj("push/unsubscribe", { subscription: old.toJSON() }).catch(() => {});
      await old.unsubscribe();
    }
    const send = async () => {
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
      await pj("push/subscribe", { subscription: sub.toJSON(), lang: window.SW_LANG ? window.SW_LANG.code() : undefined });
    };
    try { await send(); } catch (e) {
      if (e.error !== "Subscription is unavailable.") throw e;
      await (await reg.pushManager.getSubscription())?.unsubscribe();    // a new subscription has a new address
      await send();
    }
  }
  async function unsubscribe() {
    const reg = await ownReg(), sub = reg && (await reg.pushManager.getSubscription());
    if (sub) { await pj("push/unsubscribe", { subscription: sub.toJSON() }); await sub.unsubscribe(); }
  }
  paint(false);
  if (!ok) return h("div", { class: "alerts" }, line, addToHome ? SW.btn(SW.t("nav_more_home_screen"), { run: addToHome, action: "home" }) : null);
  // a dropped subscription leaves this mark, so the page says why it is off until the switch is used
  const FORGOTTEN = "spoolwarden.push_forgotten";
  const mark = (on) => { try { if (on) localStorage.setItem(FORGOTTEN, "1"); else localStorage.removeItem(FORGOTTEN); } catch (e) { /* not kept */ } };
  const marked = () => { try { return !!localStorage.getItem(FORGOTTEN); } catch (e) { return false; } };
  const sayForgotten = () => {      // painted 1: nobody has used the switch meanwhile
    if (painted === 1 && window.Notification?.permission !== "denied") setState("off", SW.t("settings_alerts_forgotten"));
  };
  const makeToggle = (checked) => SW.toggle({ label: SW.t("settings_alerts_toggle"), checked, apply: async (on) => {
    try { if (on) await subscribe(); else await unsubscribe(); } catch (e) { paint(!on); throw said(e); }
    mark(false);
    paint(on); return on ? SW.t("settings_alerts_on") : SW.t("status_off");
  } });
  const slot = h("div", {}, makeToggle(false));
  // a subscription of an earlier key gets no alerts: the Hub and the browser drop it, and the page says to switch on again
  const stale = async (sub) => {
    const made = sub.options && sub.options.applicationServerKey;
    if (!made) return false;
    let key;
    try { key = b64((await pj("push/key")).key); } catch { return false; }
    const had = new Uint8Array(made);
    return had.length !== key.length || had.some((x, i) => x !== key[i]);
  };
  ownReg().then((reg) => reg && reg.pushManager.getSubscription()).then(async (sub) => {
    if (!sub) { if (marked()) sayForgotten(); return; }
    if (await stale(sub)) {
      mark(true);
      await pj("push/unsubscribe", { subscription: sub.toJSON() }).catch(() => {});
      await sub.unsubscribe();
      sayForgotten();
      return;
    }
    slot.replaceChildren(makeToggle(true)); paint(true);
  }).catch(() => {});
  const test = needsHub(SW.btn(SW.t("settings_alerts_test"), { action: "test", run: async () => {
    SW.busy(test, SW.t("common_working"));
    try { await pj("push/test", {}); SW.result(testBox, "ok", SW.t("settings_alerts_sent")); }
    catch (e) { SW.result(testBox, "bad", says(e)); }
    finally { SW.idle(test); }
  } }));
  return h("div", { class: "alerts" }, line, slot, policyBox, test, testBox);
}

globalThis.printersTab = printersTab;
globalThis.alertsPanel = alertsPanel;
