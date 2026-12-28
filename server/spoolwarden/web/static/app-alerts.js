// Alert banners, conditions notifications, and Settings alerts rules group.
import { BASE, HUB_PAGE, PRINTERS, PUSH, SW, api, h, hubBack, hubGroup, isHubGone, needsHub, note, ownReg, resultLine, says, tt } from "./app-core.js";

const alertHost = h("div", { class: "alert-host" });
const voiceAway = (e) => e instanceof SW.HubError && (!!e.unreachable || [e.data?.error, e.data?.code].includes("unreachable"));

export function alertHref(a) {
  const hubPage = HUB_PAGE ? HUB_PAGE.replace(/#.*$/, "") : "";
  if (a.place === "printer") return PRINTERS ? "#printers" + (a.id ? "/" + encodeURIComponent(a.id) : "") : null;
  if (a.place === "running-low") return "#spools/low";
  if (a.place === "storage-use" || a.place === "storage") return hubPage ? hubPage + "#overview/storage-use" : null;
  if (a.place === "devices") return hubPage ? hubPage + "#devices" : null;
  return null;
}

export async function closeStaleNotifications(conditions, registration) {
  try {
    const reg = registration || (typeof ownReg === "function" ? await ownReg() : null);
    if (!reg || !reg.getNotifications || !Array.isArray(conditions)) return;
    const raised = new Set(conditions.map((c) => c && c.condition && c.condition.key).filter(Boolean).map((k) => "sw-condition-" + k));
    for (const n of await reg.getNotifications()) if (n.tag && n.tag.startsWith("sw-condition-") && !raised.has(n.tag)) n.close();
  } catch (e) { /* notification left open is harmless */ }
}

function startAlerts() {
  if (!window.SW_ALERTS) return;
  SW_ALERTS.start({
    host: alertHost,
    interval: 10000,
    href: alertHref,
    api: async (path) => {
      if (document.hidden) throw new Error("hidden");
      const res = await api(path);
      if (res && Array.isArray(res.conditions)) closeStaleNotifications(res.conditions);
      return res;
    },
    onError: (e) => { if (e && e.status === 404) SW_ALERTS.stop(); },
  });
}
globalThis.startAlerts = startAlerts;

export function initAlerts(page, leaveDemo) {
  page.prepend(alertHost);
  if (document.body.dataset.demo === "1") {
    page.prepend(SW.banner({ kind: "info", text: tt("demo_banner"), actions: [SW.btn(tt("demo_leave"), { cls: "btn--ghost", action: "leave-demo", run: (e) => leaveDemo(e.currentTarget) })] }));
  }
  const link = document.createElement("link"), script = document.createElement("script");
  link.rel = "stylesheet"; link.href = BASE + "/shared/alerts.css";
  script.type = "module"; script.src = BASE + "/shared/alerts.js"; script.onload = startAlerts;
  document.head.append(link); document.body.append(script);
}

function buildRuleRows(now, home, mark, patch) {
  const why = now.public_changes === "printers" ? "public_changes_printers_only" : "public_changes_off";
  const ruleToggle = (label, hint, checked, apply) => {
    const tog = SW.toggle({ label, hint, checked: !!checked, disabled: !home, apply });
    mark(tog._control).addEventListener("click", (e) => { if (isHubGone()) e.preventDefault(); });
    return tog;
  };
  const numRow = (key, labelKey, unitKey) => {
    const line = resultLine();
    const f = SW.field({ type: "number", mono: true, label: tt(labelKey), unit: tt(unitKey),
      value: now[key] != null ? String(now[key]) : "", disabled: !home, attrs: { "data-alert-rule": key } });
    mark(f._control);
    f._control.addEventListener("change", async () => {
      const was = now[key], raw = f._control.value.trim(), v = Number(raw);
      if (isHubGone()) { f._control.value = was != null ? String(was) : ""; return; }
      if (!/^\d+$/.test(raw)) { f._control.value = was != null ? String(was) : ""; SW.fieldError(f, tt("alerts_save_failed")); return; }
      SW.fieldError(f, null);
      try { await patch({ [key]: v }); now[key] = v; SW.result(line, "ok", tt("alerts_saved")); }     // the saved value is what a later failure goes back to
      catch (e) { f._control.value = was != null ? String(was) : ""; SW.fieldError(f, says(e)); }
    });
    return h("div", { class: "alerts__rule-row" }, f, line);
  };
  const items = [h("h3", { class: "settings__subtitle" }, tt("alerts_rules_title")), h("p", { class: "muted" }, tt("alerts_rules_hint"))];
  let addedLastSpool = false;
  for (const item of now.types || []) {
    items.push(ruleToggle(item.title || tt("alerts_type_" + item.key), item.description || undefined, item.on, async (on) => {
      await patch({ types: { [item.key]: on } }); return tt("alerts_saved");
    }));
    if (item.key === "running_low") {
      items.push(ruleToggle(tt("alerts_last_spool_only"), undefined, now.last_spool_only, async (on) => {
        await patch({ last_spool_only: on }); return tt("alerts_saved");
      }));
      addedLastSpool = true;
    }
  }
  if (!addedLastSpool && "last_spool_only" in now) {
    items.push(ruleToggle(tt("alerts_last_spool_only"), undefined, now.last_spool_only, async (on) => {
      await patch({ last_spool_only: on }); return tt("alerts_saved");
    }));
  }
  items.push(
    numRow("running_low_g", "alerts_running_low_g", "settings_alerts_running_low_unit"),
    numRow("storage_warn_percent", "alerts_storage_warn_pct", "settings_alerts_storage_unit"),
    numRow("storage_bad_percent", "alerts_storage_bad_pct", "settings_alerts_storage_unit"),
    numRow("humidity_high_pct", "alerts_humidity_high_pct", "alerts_humidity_unit"),
    home ? null : h("p", { class: "muted" }, tt(why)),
  );
  return items;
}

export function alertsGroup(group, { addToHome, markInstall } = {}) {
  const home = !!HUB_PAGE;
  const panel = PUSH && typeof globalThis.alertsPanel === "function" ? globalThis.alertsPanel((e) => addToHome && addToHome(e && e.currentTarget)) : null;
  const homeBtn = panel && panel.querySelector('[data-action="home"]');
  if (homeBtn && markInstall) markInstall(homeBtn, homeBtn);
  const recent = window.SW_ALERTS ? SW.btn(tt("settings_alerts_recent"), { cls: "btn--ghost", action: "alerts-recent", run: (e) => SW_ALERTS.openList(e.currentTarget) }) : null;
  const as = alertsGroup.state || (alertsGroup.state = { last: null, at: 0, again: null });
  if (!as.hooked) { as.hooked = true; hubBack.push(() => { if (as.again) as.again(); }); }
  const rulesBox = hubGroup(h("div", { class: "alerts__rules" }), () => as.at);
  const sec = group(SW.t("settings_alerts_title"), panel, window.SW_ALERTS?.browserSchedule?.(), recent, rulesBox);
  const hasLocal = !!(panel || recent);
  if (!hasLocal) sec.hidden = true;
  const patch = async (body) => { const r = await api("alerts", { method: "PATCH", body }); as.last = { public_changes: as.last?.public_changes, ...r }; return r; };
  let waiting = false;
  function draw(v, isAway) {
    const can = home || v.public_changes === "on";       // at the public address the Hub says what may be changed
    const mark = (c) => (can ? needsHub(c) : c);
    rulesBox.replaceChildren(...[isAway && !isHubGone() ? note("warn", SW.t("shell_hub_cannot_be_reached")) : null, ...buildRuleRows(v, can, mark, patch)].filter(Boolean));
    sec.hidden = false;
  }
  function away() {
    waiting = true;
    if (as.last) { draw(as.last, true); return; }
    rulesBox.replaceChildren(note("warn", SW.t("shell_hub_cannot_be_reached")), h("p", {}, SW.btn(SW.t("common_try_again"), { action: "try-again", run: () => read() })));
    sec.hidden = false;
  }
  async function read() {
    let v;
    try { v = await api("alerts"); }
    catch (e) {
      if (voiceAway(e)) { away(); return; }
      as.last = null; waiting = false; rulesBox.replaceChildren();
      if (!hasLocal) sec.hidden = true;
      return;
    }
    waiting = false; as.last = v; as.at = Date.now();
    draw(v, false);
  }
  as.again = () => { if (waiting && sec.isConnected) read(); };
  if (isHubGone()) away(); else read();
  return sec;
}
globalThis.alertsGroup = alertsGroup;
