// The Security group of Settings: what the Hub's Security settings are now, read-only. They are changed on the Hub page.
import { HUB_PAGE, PRODUCT, SW, api, fill, h } from "./app-core.js";
import { ft } from "./app-inventory.js";

const onOff = (v) => (typeof v === "boolean" ? SW.t(v ? "status_on" : "status_off") : null);
const STATES = { // the words of a value, by the row's kind; null: a shape this page does not know
  bool: (v) => onOff(v),
  link: (v) => onOff(v),
  action: (v) => (v && typeof v.set === "boolean" ? SW.t(v.set ? "status_set" : "status_not_set") : null),
  list: (v) => (v && Number.isInteger(v.count) ? String(v.count) : null),
  int: (v, row) => (!Number.isInteger(v) ? null : v === row.off ? SW.t("status_off") : String(v)),
  choice: (v, row) => (typeof v === "string" ? ft("settings_security_" + row.id + "_" + v, v) : null),
};

function stateText(row) {
  if (!row || !Object.hasOwn(STATES, row.kind)) return null;
  if (row.state === "unknown") return SW.t("hub_not_known");
  if (row.state === "governed") return SW.t("settings_security_governed");
  if (row.printers_only) return SW.t("settings_security_public_printers_only");
  return row.state === "ok" ? STATES[row.kind](row.value, row) : null;
}

function rowBlock(row) {
  const state = stateText(row);
  if (state === null) return null; // an unknown kind or state is left out, never shown as off
  const explain = row.printers_only ? "settings_security_public_printers_only_explain" : row.explain;
  return h("div", { "data-setting": row.id },
    h("p", {}, SW.t(row.label, { product: PRODUCT }) + " · " + state),
    explain ? h("p", { class: "muted" }, SW.t(explain, { product: PRODUCT })) : null);
}

// A Hub without the route (404) and a caller it is not for (403) get no group.
export function securityGroup() {
  const out = h("div", { class: "security__body" });
  const title = SW.t("settings_group_security");
  const el = h("section", { class: "settings__group security" }, h("h2", { class: "settings__title" }, title), out);
  async function build() {
    let r;
    try { r = await api("security"); } catch (e) { if (e instanceof SW.HubError && (e.status === 404 || e.status === 403)) { el.hidden = true; return null; } throw e; }
    const path = String((r && r.console_path) || "");
    return [...(Array.isArray(r && r.rows) ? r.rows : []).map(rowBlock),
      HUB_PAGE && path.startsWith("#") ? h("p", {}, h("a", { class: "btn", href: HUB_PAGE + path, "data-action": "open-security" }, SW.t("common_open_hub_page"))) : null];
  }
  fill(out, title, build).catch(() => {});
  return el;
}
