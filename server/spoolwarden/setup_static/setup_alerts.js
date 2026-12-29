// The Settings section's Alerts group.
import { h, api, theCode, say, hubText } from "./setup_core.js";
import { axt } from "./setup_alertbar.js";
import { sbox, requiredField, setGroup, setRefusal, wireGroup } from "./setup_settings_ui.js";

const SW = globalThis.SW; // the shared components of the Hub page
const SW_ALERTS = globalThis.SW_ALERTS; // the alerts helpers (notifications, device state) of the shared components

const ALERT_TYPES = ["runout", "paused", "failed", "printer_error", "finished", "storage", "running_low", "humidity", "device_down", "setup_code", "admin_login_lost", "rule"]; // the alert types the page lists, in order
export const loadAlerts = () => api("alerts");
export const ALERTS_GROUP = ["alerts", "settings_group_alerts", "warning", (d) => alertsGroup(d), "alerts"]; // the Alerts group as the settings page registers it
const alertsOnCount = (al) => (al.types || []).filter((x) => x.on).length;
export const alertsState = (al) => axt("settings_alerts_summary", { count: alertsOnCount(al), total: (al.types || []).length });

const alertsRange = (min, max) => (v) => (/^\d+$/.test(v.trim()) && +v >= min && +v <= max ? null : axt("alerts_error_whole", { low: min, high: max }));

// ----- On this device: applies at once, needs no code, kept in this browser -----
function alertsDevice() {
  const N = () => SW_ALERTS.notifications;
  const res = sbox(), note = h("div", { class: "alerts__state", role: "status" });
  const notify = SW.toggle({ label: axt("settings_alerts_browser"), hint: axt("settings_alerts_browser_hint"), checked: N().on() });
  let painting = false;
  // the switch and the words under it from what the browser says now: Blocked, or cannot show notifications
  const paint = () => {
    const say1 = N().say(), on = N().on();
    painting = true;
    notify._control.checked = on;
    notify._control.dispatchEvent(new Event("change"));      // the toggle writes its On / Off word
    painting = false;
    notify.dataset.state = say1 ? "refused" : on ? "on" : "off";
    note.replaceChildren(...(say1 ? [h("b", { textContent: say1.text }), " ", say1.hint] : []));
  };
  notify._control.addEventListener("change", async () => {
    if (painting) return;
    const want = notify._control.checked;
    SW.result(res, null);
    notify._control.setAttribute("aria-busy", "true");
    try {
      await N().set(want);
    } finally {
      notify._control.removeAttribute("aria-busy");
    }
    paint();
    if (!N().say()) say(res, axt(N().on() ? "alerts_notify_on" : "alerts_notify_off"), true);
  });
  const test = SW.btn(axt("settings_alerts_test"), { action: "alerts-test", run: async () => {
    SW.busy(test, SW.t("common_working"));
    try {
      await api("alerts/test", { client: SW_ALERTS.clientId() });
      say(res, axt("settings_alerts_sent"), true);
      SW_ALERTS.poll();                                       // it arrives in the next events answer: ask now, not in 10 s
    } catch (e) {
      if (e.status === 404 || e.status === 405) test.hidden = true;       // an older Hub: the button is hidden
      else say(res, hubText(e.message), false);
    } finally { SW.idle(test); }
  } });
  const recent = SW.btn(axt("settings_alerts_recent"), { cls: "btn--ghost", action: "alerts-recent", run: (e) => SW_ALERTS.openList(e.currentTarget) });
  paint();
  return h("section", { class: "alerts__device", "aria-labelledby": "alerts-device-title" },
    h("h3", { class: "settings__heading", id: "alerts-device-title", textContent: axt("settings_alerts_this_device") }),
    notify, note, SW_ALERTS.browserSchedule(), h("div", { class: "actions" }, test, recent), res);
}

function ruleQueue() {
  const result = h("div", { role: "status" });
  const show = async () => {
    const view = await api("alerts/rules", { code: theCode() });
    if (!view.available || !view.pending.length) {
      result.replaceChildren(axt(view.available ? "settings_rule_queue_empty" : "settings_rule_queue_unavailable"));
    } else {
      result.replaceChildren(h("ul", {}, ...view.pending.map(queueRow)));
    }
  };
  const queueRow = (row) => {
    const entry = axt("settings_rule_queue_entry", {
      event: row.event_id, rule: row.rule, action: row.action, status: axt("settings_rule_" + row.status),
    });
    // a claimed row without a code may have run too: the Hub stopped in between
    const why = row.reason || (row.status === "claimed" ? "failed" : "");
    const id = "rule-entry-" + row.event_id + "-" + row.rule;
    const words = h("span", { id, textContent: why ? entry + " · " + axt("settings_rule_reason_" + why) : entry });
    if (row.status === "pending") return h("li", {}, words);
    const discard = SW.btn(axt("settings_rule_discard"), { cls: "btn--ghost", action: "rule-discard", run: async () => {
      const yes = await SW.ask({ kind: "destructive", opener: discard, title: axt("settings_rule_discard_title"),
        text: axt("settings_rule_discard_ask_" + row.status, { event: row.event_id, rule: row.rule }),
        confirm: axt("settings_rule_discard") });
      if (!yes) return;
      SW.busy(discard, SW.t("common_working"));
      let refused = "";
      try {
        await api("alerts/rules/discard", { rule: row.rule, event_id: row.event_id, code: theCode() });
      } catch (err) { refused = hubText(err.message); }
      try {
        await show();
      } catch (err) { result.replaceChildren(hubText(err.message)); }
      if (refused) result.prepend(h("p", { textContent: refused }));
      SW.idle(discard);
      button.focus();                                         // the pressed button left with the old list
    } });
    discard.setAttribute("aria-describedby", id);
    return h("li", {}, words, " ", discard);
  };
  const button = SW.btn(axt("settings_rule_queue"), { cls: "btn--ghost", action: "rule-queue", run: async () => {
    result.replaceChildren();
    SW.busy(button, SW.t("common_working"));
    try {
      await show();
    } catch (err) {
      result.textContent = hubText(err.message);
    } finally { SW.idle(button); }
  } });
  return h("div", {}, button, result);
}

// ----- the group -----
export function alertsGroup({ al }) {
  const sw = (key, label, hint, on) => {
    const t1 = SW.toggle({ label, hint, checked: !!on });
    t1._control.name = key;                                   // the form group reads the named controls
    return t1;
  };
  const types = Array.isArray(al.types) && al.types.length
    ? al.types
    : ALERT_TYPES.map((key) => ({ key, title: axt("alerts_type_" + key), on: false }));
  const switches = [];
  for (const item of types) {
    const key = item.key;
    const lbl = SW.t("alerts_type_" + key) !== "alerts_type_" + key ? axt("alerts_type_" + key) : (item.title || key);
    switches.push(sw(key, lbl, key === "device_down" ? axt("alerts_type_device_down_hint") : undefined, item.on));
    if (key === "running_low") {
      const sub = sw("last_spool_only", axt("settings_alerts_last_spool"), undefined, al.last_spool_only);
      sub.classList.add("alerts__sub");
      switches.push(sub);
    }
  }
  const bad = al.storage_bad_percent ?? 95;
  const hum = al.humidity_high_pct ?? 45;
  let el;
  const fields = [
    requiredField({ name: "running_low_g", type: "number", mono: true, label: axt("settings_alerts_running_low"), unit: axt("settings_alerts_running_low_unit"), hint: axt("settings_alerts_running_low_hint"),
      value: String(al.running_low_g), check: alertsRange(10, 2000) }),
    requiredField({ name: "storage_warn_percent", type: "number", mono: true, label: axt("settings_alerts_storage_warn"), unit: axt("settings_alerts_storage_unit"),
      hint: axt("settings_alerts_storage_hint", { percent: bad }), value: String(al.storage_warn_percent),
      check: (v) => {
        const b = Number(el?.elements?.storage_bad_percent?.value ?? bad);
        const max = Number.isFinite(b) && b > 1 ? b - 1 : 98;
        return alertsRange(1, max)(v);
      } }),
    requiredField({ name: "storage_bad_percent", type: "number", mono: true, label: axt("alerts_storage_bad_pct"), unit: axt("settings_alerts_storage_unit"),
      value: String(bad), check: alertsRange(2, 100) }),
    requiredField({ name: "humidity_high_pct", type: "number", mono: true, label: axt("alerts_humidity_high_pct"), unit: axt("alerts_humidity_unit"),
      value: String(hum), check: alertsRange(10, 95) }),
  ];
  el = setGroup("alerts", { desc: axt("settings_alerts_desc"), save: axt("settings_alerts_save"),
    badges: [SW.status("note", { small: true, cls: "alerts__count", text: alertsState(al) })],
    body: [h("div", { class: "alerts__types" }, ...switches), ...fields] });
  el._after = h("div", {}, alertsDevice(), ruleQueue());

  const syncDependents = () => {
    const form = el.elements;
    const setOff = (ctrl, off) => {
      if (!ctrl) return;
      const wrap = ctrl.closest(".toggle, .field");
      if (wrap) {
        if (off && wrap.dataset.state !== "error") wrap.dataset.state = "off";
        else if (!off && wrap.dataset.state === "off") wrap.removeAttribute("data-state");
      }
      ctrl.disabled = !!off;
    };
    setOff(form.last_spool_only, !form.running_low?.checked);
    setOff(form.running_low_g, !form.running_low?.checked);
    setOff(form.storage_warn_percent, !form.storage?.checked);
    setOff(form.storage_bad_percent, !form.storage?.checked);
    setOff(form.humidity_high_pct, !form.humidity?.checked);
  };
  el.addEventListener("change", syncDependents);
  el.addEventListener("sw:dirty", syncDependents);
  syncDependents();

  // one request for the whole group: the first changed key sends all the fields, the others have nothing more to send
  let plan = null;
  const o = { send: null };
  const typeKeys = types.map((x) => x.key);
  o.send = async (key) => {
    if (!plan) {
      const form = el.elements, body = {
        types: typeKeys.map((k) => ({ key: k, on: form[k].checked })),
        last_spool_only: form.last_spool_only ? form.last_spool_only.checked : al.last_spool_only,
        running_low_g: Number(form.running_low_g.value),
        storage_warn_percent: Number(form.storage_warn_percent.value),
        storage_bad_percent: Number(form.storage_bad_percent.value),
        humidity_high_pct: Number(form.humidity_high_pct.value),
      };
      plan = { left: o.group.changed(), reply: null };
      try { plan.reply = await api("settings/alerts", { ...body, code: theCode() }); } catch (e) { plan = null; throw setRefusal(el, e); }
    }
    plan.left = plan.left.filter((k) => k !== key);
    return {};
  };
  o.send.reset = () => { plan = null; };
  wireGroup(el, "alerts", o);
  return el;
}
