// The "API clients" screen of Settings > Inventory (plan 3.3), at #inventory/api-clients: the tools on the home network that
// may use the compatible inventory API. The list is the access control, so it shows after the setup code; each change is
// one POST that carries the code.
import { h, api, say, hubText } from "./setup_core.js";
import { sbox, settingAct } from "./setup_settings_ui.js";

const SW = globalThis.SW; // the shared page state the setup console scripts read

// The texts by catalogue key, with the English words used until the catalogue has the keys.
const WORDS = {
  inv_clients_title: "API clients",
  inv_clients_text: "These tools send no credentials, so this address list is the access control.",
  inv_clients_read_first: "A new client can only read until its role is changed.",
  inv_clients_printer_rule: "A network entry never lets a registered printer write; a printer gets full write only through a read-write entry for its exact address.",
  inv_clients_pending: "The list is saved; it takes effect once the Hub uses the built-in inventory.",
  inv_clients_show: "Show the list",
  inv_clients_none: "No tools are listed.",
  inv_clients_address: "Address or private network",
  inv_clients_name: "Name",
  inv_clients_role: "Role",
  inv_clients_role_read: "Read only",
  inv_clients_role_write: "Read and write",
  inv_clients_add: "Add",
  inv_clients_remove: "Remove",
  inv_clients_set_role: "Change role",
  inv_clients_listener: "The list is saved, but the listener could not follow: {error}",
};
const T = (key, vars) => {
  let v = SW.t(key, vars);
  if (v === key) v = WORDS[key].replace(/\{(\w+)\}/g, (_, n) => (vars && n in vars ? vars[n] : `{${n}}`));
  return v;
};
const ROLES = ["read", "read-write"];   // the two roles the list takes
const roleLabel = (role) => T(role === "read" ? "inv_clients_role_read" : "inv_clients_role_write");

export function apiClientsScreen() {
  const box = sbox(), list = h("div", { "data-clients": "" });
  const address = SW.field({ label: T("inv_clients_address"), name: "client_address", attrs: { autocomplete: "off" } });
  const name = SW.field({ label: T("inv_clients_name"), name: "client_name", attrs: { maxlength: "64" } });
  const paint = (r) => {
    list.replaceChildren(...((r.clients || []).length ? r.clients.map((c) => {
      const pick = SW.field({ label: T("inv_clients_role"), type: "select", name: "role_" + c.address, value: c.role, options: ROLES.map((x) => ({ value: x, label: roleLabel(x) })) });
      return h("div", { "data-client": c.address },
        h("span", { textContent: [c.address, c.name].join("  ") }), pick,
        SW.btn(T("inv_clients_set_role"), { cls: "btn--ghost", action: "client-role-" + c.address, run: () => act("role", { address: c.address, role: pick._control.value }) }),
        SW.btn(T("inv_clients_remove"), { cls: "btn--danger", action: "client-remove-" + c.address, run: () => act("remove", { address: c.address }) }));
    }) : [h("p", { textContent: T("inv_clients_none") })]));
  };
  const act = (kind, body, clear) => settingAct(box, "inventory/api-clients/" + kind, body, (r) => {
    paint(r);
    if (r.listener_error) say(box, T("inv_clients_listener", { error: hubText(r.listener_error) }), false);
    else if (kind !== "list") say(box, r.note ? T("inv_clients_pending") : SW.t("common_saved"), true);
  }, clear);
  const show = SW.btn(T("inv_clients_show"), { cls: "btn--ghost", action: "show-clients", run: () => act("list", {}) });
  const add = SW.btn(T("inv_clients_add"), { cls: "btn--primary", action: "add-client",
    run: () => act("add", { address: address._control.value.trim(), name: name._control.value.trim() }, [address._control, name._control]) });
  return h("section", { class: "settings__block", "data-screen": "api-clients", id: "inv-api-clients" },
    h("h3", { class: "settings__subtitle", tabindex: "-1", textContent: T("inv_clients_title") }),
    h("p", { textContent: T("inv_clients_text") }), h("p", { textContent: T("inv_clients_read_first") }), h("p", { textContent: T("inv_clients_printer_rule") }),
    h("div", { class: "actions" }, show), list, address, name, h("div", { class: "actions" }, add), box);
}
