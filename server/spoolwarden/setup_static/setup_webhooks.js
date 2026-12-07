import { api, hubText, needCode, theCode } from "./setup_core.js";

export function webhookControls() {
  const { h, t, btn, check, field } = globalThis.SW;
  const body = h("div", {}), result = h("p", { role: "status" });
  const panel = h("details", { class: "inventory-health" }, h("summary", {}, t("hook_title")), body, result);
  async function load() {
    try {
      const data = await api("webhooks");
      const url = field({ label: t("hook_url") }), privateIp = field({ label: t("hook_private"), optional: true });
      const events = data.kinds.map(kind => [kind, check({ label: kind })]);
      let editing = null;
      const save = async payload => {
        try {
          const response = await api("webhooks", { ...payload, code: theCode() });
          await load();
          result.textContent = response.signing_key ? t("hook_key", { key: response.signing_key }) : t("hook_disabled");
        } catch (e) { if (e.locked) throw e; result.textContent = hubText(e.message); }
      };
      body.replaceChildren(h("p", {}, t("hook_help")), h("ul", {}, ...data.rules.map(r => h("li", {},
        h("p", {}, r.url, " · ", r.kinds.join(", ")),
        btn(t("common_edit"), { run: () => {
          editing = r; url._control.value = r.url; privateIp._control.value = r.private_ip || "";
          events.forEach(([kind, c]) => { c._control.checked = r.kinds.includes(kind); }); url._control.focus();
        } }), r.enabled ? btn(t("hook_disable"), { run: () => needCode(() => save({ id: r.id, version: r.version, disable: true })) }) : t("hook_disabled")))),
        url, privateIp, ...events.map(([,c]) => c), btn(t("hook_save"), { run: () => needCode(() => save({
          ...(editing ? {id: editing.id, version: editing.version} : {}), url: url._control.value,
          private_ip: privateIp._control.value || null, kinds: events.filter(([,c]) => c._control.checked).map(([k]) => k) })) }),
        h("h3", {}, t("hook_receipts")), h("ul", {}, ...data.deliveries.map(r => h("li", {}, r.kind, " · ", r.id,
          " · ", t("hook_state_" + r.state), " · ", t("hook_tries", { count: r.attempts })))));
    } catch (e) { result.textContent = hubText(e.message); }
  }
  panel.addEventListener("toggle", () => {
    if (panel.open) needCode(load); else { result.textContent = ""; body.replaceChildren(); }
  });
  return panel;
}
