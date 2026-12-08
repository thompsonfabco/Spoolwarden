// The API clients view: the other tools the Hub lets in without a password, read-only. Adding, removing and changing a
// role are root jobs of the Hub console: this view lists them and hands off to the console (D17).
import { SW, api, fill, h } from "./app-core.js";
import { ft, handoff } from "./app-inventory.js";

const ROLES = { read: ["inv_api_role_read", "Read only"], "read-write": ["inv_api_role_read_write", "Read and write"] }; // the words of each role the Hub names

const roleText = (role) => (ROLES[role] ? ft(ROLES[role][0], ROLES[role][1]) : String(role || ""));
const lineOf = (c) => (c.name || "—") + " · " + roleText(c.role);

// The block of the Settings page's Inventory group. A Hub without the route (older than the list) shows nothing.
export function apiClientsBlock() {
  const out = h("div", { class: "inventory__api-clients-body" });
  const title = ft("inv_api_clients_title", "API clients");
  const heading = h("h2", { class: "settings__title" }, title); // the count is added once the answer is in
  const el = h("section", { class: "settings__group inventory__group inventory__api-clients" }, heading, out);
  async function build() {
    let r;
    try { r = await api("inventory/api-clients"); } catch (e) { if (e instanceof SW.HubError && e.status === 404) { el.hidden = true; return null; } throw e; }
    // an entry with an unknown or missing role is dropped, as unknown shapes are
    const rows = (Array.isArray(r && r.clients) ? r.clients : []).filter((c) => c && ROLES[c.role]);
    const count = Number.isInteger(r && r.count) ? r.count : rows.length;
    heading.textContent = title + " (" + count + ")";
    // the console address of this screen comes with the answer; the hand-off wants it as the state's screen table
    const state = { console: { screens: { api_clients: (r && r.console_path) || "#inventory/api-clients" } } };
    return [h("p", { class: "muted" }, ft("inv_api_clients_text", "These tools send no credentials, so this address list is the access control.")),
      h("p", { class: "muted", "data-note": "api-clients-printers" }, ft("inv_api_clients_printers", "A network entry never lets a registered printer write; a printer gets full write only through a read-write entry for its exact address.")),
      rows.length ? h("ul", { class: "hubglance__list" }, ...rows.map((c) => h("li", { "data-client": c.name || "" }, lineOf(c))))
        : h("p", { class: "muted", "data-empty": "api-clients" }, ft("inv_api_clients_empty", "No other tools are listed. The list is changed in the Hub console.")),
      h("p", {}, handoff(state, "api_clients", ft("inv_open_console", "Open in the Hub console")))];
  }
  fill(out, title, build).catch(() => {});
  return el;
}
