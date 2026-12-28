import { S, api, hubText, needCode, theCode } from "./setup_core.js";

function canManageWebhooks() {
  const enterprise = S?.enterprise;
  if (!enterprise?.enabled) return !!S;
  return !enterprise.login_required && !enterprise.restricted && !!(S.enterprise_user || enterprise.user)
    && enterprise.permissions?.["system.settings"] === 2;
}

const FOLLOW_MS = 100; // how often the page's permission is looked at while a webhook panel is in the page

// The panel of one mount (`host` holds it). It follows the page's permission: when the permission falls it is emptied and taken out of the page.
function webhookPanel(host) {
  const { h, t, btn, check, field } = globalThis.SW;
  const body = h("div", {}), result = h("p", { role: "status" });
  const saved = h("p", { role: "status" }); // what the last save answered: a new key is shown only this once
  const panel = h("details", { class: "inventory-health" }, h("summary", {}, t("hook_title")), body, saved, result);
  let generation = 0; // Closing or locking invalidates pending reads and saves.
  function clear() {
    generation++;
    body.replaceChildren();
    saved.textContent = result.textContent = "";
  }
  function onLock() {
    if (!panel.isConnected || globalThis.SW.lock?.state === "locked" || !canManageWebhooks()) {
      clear();
      panel.open = false;
      document.removeEventListener("sw:lock", onLock);
    }
  }
  function active(token) {
    if (token !== generation || !panel.open) return false;
    if (canManageWebhooks()) return true;
    clear();
    return false;
  }
  function refusal(e, token) {
    if (!active(token)) return;
    if (e.locked || e.status === 401 || e.status === 403) clear();
    if (e.locked) throw e;
    result.textContent = hubText(e.message);
  }
  async function load(token) {
    if (!active(token)) return false;
    try {
      const data = await api("webhooks");
      if (!active(token)) return false;
      const url = field({ label: t("hook_url") }), privateIp = field({ label: t("hook_private"), optional: true });
      const events = data.kinds.map(kind => [kind, check({ label: kind })]);
      let editing = null;
      const save = async payload => {
        if (!active(token)) return;
        let response;
        result.textContent = "";
        try {
          response = await api("webhooks", { ...payload, code: theCode() });
        } catch (e) { return refusal(e, token); }
        if (!active(token)) return;
        saved.textContent = response.signing_key ? t("hook_key", { key: response.signing_key }) : t("hook_disabled");
        if (response.blocked) saved.append(h("p", {}, t(response.held ? "hook_blocked_enterprise" : "hook_blocked")));
        url._control.value = ""; editing = null; // a form left by a failed read must not add the same rule again
        // load handles its own refusal and may invalidate this token before throwing to the guard.
        await load(token);
      };
      body.replaceChildren(h("p", {}, t("hook_help")), h("ul", {}, ...data.rules.map(r => h("li", {},
        h("p", {}, r.url, " · ", r.kinds.join(", ")),
        data.blocked?.[r.id] ? h("p", {}, t(data.held ? "hook_blocked_enterprise" : "hook_blocked")) : null,
        btn(t("common_edit"), { run: () => {
          editing = r; url._control.value = r.url; privateIp._control.value = r.private_ip || "";
          events.forEach(([kind, c]) => { c._control.checked = r.kinds.includes(kind); }); url._control.focus();
        } }), r.enabled ? btn(t("hook_disable"), { run: () => needCode(() => save({ id: r.id, version: r.version, disable: true })) }) : t("hook_disabled")))),
        url, privateIp, ...events.map(([,c]) => c), btn(t("hook_save"), { run: () => needCode(() => save({
          ...(editing ? {id: editing.id, version: editing.version} : {}), url: url._control.value,
          private_ip: privateIp._control.value || null, kinds: events.filter(([,c]) => c._control.checked).map(([k]) => k) })) }),
        h("h3", {}, t("hook_receipts")), h("ul", {}, ...data.deliveries.map(r => h("li", {}, r.kind, " · ", r.id,
          " · ", t("hook_state_" + r.state), " · ", t("hook_tries", { count: r.attempts })))));
      return true;
    } catch (e) { refusal(e, token); return false; }
  }
  let follower = 0; // the timer that looks at the permission while this panel is in the page
  function unfollow() {
    clearInterval(follower);
    follower = 0;
    document.removeEventListener("sw:state-ready", follow);
  }
  let denied = false; // the permission is gone and the panel has already been emptied for it
  function follow() {
    if (!panel.isConnected) { unfollow(); return; }
    if (canManageWebhooks()) { denied = false; return; }
    if (denied) return;
    denied = true;
    clear();
    document.removeEventListener("sw:lock", onLock);
    panel.open = false;
    if (panel.parentElement === host) panel.remove();
  }
  follower = setInterval(follow, FOLLOW_MS);
  document.addEventListener("sw:state-ready", follow);
  panel.addEventListener("toggle", () => {
    clear();
    document.removeEventListener("sw:lock", onLock);
    if (!panel.open || !canManageWebhooks()) return;
    document.addEventListener("sw:lock", onLock);
    const token = generation;
    needCode(() => load(token));
  });
  return panel;
}

// The webhook controls of Settings > General: a place that holds the panel while the permission allows it and brings a new one back when it returns.
export function webhookControls() {
  const host = globalThis.SW.h("div", { class: "webhooks" });
  const mount = () => {
    if (!host.firstElementChild && canManageWebhooks()) host.append(webhookPanel(host));
    host.hidden = !host.firstElementChild;
  };
  mount();
  const timer = setInterval(() => {
    if (!host.isConnected) clearInterval(timer);
    else mount();
  }, FOLLOW_MS);
  return host;
}
