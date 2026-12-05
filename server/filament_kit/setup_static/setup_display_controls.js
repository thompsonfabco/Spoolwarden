import { api, hubText, needCode, theCode } from "./setup_core.js";

export function kioskControls() {
  const { h, t, btn } = globalThis.SW;
  const status = h("p", { role: "status" });
  const action = (label, path) => btn(t(label), { run: () => needCode(async () => {
    try {
      const data = await api("kiosk/" + path, { code: theCode() });
      status.textContent = data.pairing_code ? t("kiosk_pairing", { code: data.pairing_code }) : t("kiosk_revoked");
    } catch (e) { if (e.locked) throw e; status.textContent = hubText(e.message); }
  }) });
  return h("details", { class: "inventory-health" }, h("summary", {}, t("kiosk_title")), h("p", {}, t("kiosk_help")),
    h("p", {}, location.origin + "/setup/display"), action("kiosk_issue", "issue"), action("kiosk_revoke", "revoke"), status);
}
