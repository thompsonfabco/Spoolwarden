// Inventory screens: first run and sample data, the import report, old data, the unfinished-update card, the Klipper
// switch's state, field definitions, currency, vendor edit and delete, the API clients list. What needs a root job is a hand-off to the Hub console.
import { HUB, HUB_PAGE, SW, act, api, fill, h, note, resultLine } from "./app-core.js";
import { apiClientsBlock } from "./app-inventory-clients.js";

// The new texts of Wave 1 have no catalogue entry until NI-9's Wave 2: use the English fallback while the key is missing.
export function ft(key, fallback, vars) {
  const known = globalThis.SW_TEXT && globalThis.SW_TEXT[key] != null;
  return known ? SW.t(key, vars) : fallback.replace(/\{([a-z][a-z0-9_]*)\}/g, (m, n) => (vars && vars[n] != null ? String(vars[n]) : m));
}

export const inventoryState = () => api("inventory/state");
const group = (title, ...kids) => h("section", { class: "settings__group inventory__group" }, h("h2", { class: "settings__title" }, title), ...kids.filter(Boolean));

// A hand-off: the console screen `key` (null: the console's start page, where the sample data starts) when the Hub's
// page is reachable, else the off-home sentence.
export function handoff(state, key, label) {
  const hash = key == null ? "" : state && state.console && state.console.screens && state.console.screens[key];
  if (hash == null || hash === false || (key != null && !hash)) return null;
  if (key == null && !state) return null;
  if (HUB_PAGE) return h("a", { class: "btn", href: HUB_PAGE + hash, "data-action": "handoff-" + (key || "start") }, label);
  return h("p", { class: "muted", "data-handoff": key || "start" }, ft("handoff_off_home", "This is done in the Hub console on your home network: {address}", { address: HUB }));
}

// The admin-only actions (field definitions, currency, deleting a vendor or filament, starting the sample data) need
// the administrator's right, which the web app's own role does not hold: they are hand-offs from the start.
export function adminHandoffs(state) {
  return {
    fields: handoff(state, "fields", ft("inv_open_fields", "Edit field definitions in the Hub console")),
    currency: handoff(state, "currency", ft("inv_open_currency", "Change the currency in the Hub console")),
    vendors: handoff(state, "vendors", ft("inv_open_vendors", "Delete vendors and filaments in the Hub console")),
    sample: handoff(state, null, ft("inv_try_sample", "Try with sample data")),
  };
}

export function firstRun(state, again) {
  if (!state || !state.empty || state.demo) return null;
  const line = resultLine(), sample = adminHandoffs(state).sample;
  return h("section", { class: "inventory__first" }, h("h2", { class: "settings__title" }, ft("inv_first_run_title", "Your inventory is empty")),
    h("p", { class: "muted" }, ft("inv_first_run_text", "Add your first spool or try the sample data.")),
    h("p", { class: "inventory__actions" }, h("a", { class: "btn btn--primary", href: "#add", "data-action": "add-first-spool" }, ft("inv_add_first_spool", "Add your first spool")), " ", sample), line);
}

const sizeText = (n) => (typeof n === "number" ? (n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB") : "");
const list = (rows) => h("ul", { class: "hubglance__list" }, ...rows.map((r) => h("li", {}, r)));

function reportBlock(state) {
  const r = state.report, c = r && r.counts;
  const lines = [];
  if (c) lines.push(h("p", {}, ft("inv_report_counts", "{vendors} vendors, {filaments} filaments and {spools} spools were imported.", { vendors: c.vendors ?? 0, filaments: c.filaments ?? 0, spools: c.spools ?? 0 })));
  if (r && Array.isArray(r.notes) && r.notes.length) lines.push(list(r.notes));
  const pending = state.printers_pending || [];
  if (pending.length) {
    const why = { elsewhere: ft("inv_printer_elsewhere", "points to another address"), none: ft("inv_printer_none", "has no inventory setting"), unreachable: ft("inv_printer_unreachable", "could not be reached") };
    lines.push(h("h3", {}, ft("inv_printers_pending_title", "Printers still to set")), list(pending.map((p) => `${p.name}: ${why[p.reason] || p.reason}`)));
  }
  return group(ft("inv_report_title", "Last import"), ...(lines.length ? lines : [h("p", { class: "muted" }, ft("inv_report_none", "No import has been recorded on this Hub."))]),
    h("p", {}, handoff(state, "report", ft("inv_open_console", "Open in the Hub console"))));
}

function oldDataBlock(state) {
  const rows = state.old_data || [];
  if (!rows.length) return null;
  return group(ft("inv_old_data_title", "Old inventory data"), h("p", { class: "muted" }, ft("inv_old_data_text", "These copies are kept until they are removed in the Hub console.")),
    list(rows.map((o) => [o.name, o.kind, o.date ? new Date(o.date).toLocaleDateString() : "", sizeText(o.size)].filter(Boolean).join(" · "))),
    h("p", {}, handoff(state, "old_data", ft("inv_open_console", "Open in the Hub console"))));
}

function unfinishedBlock(state) {
  const f = state.fail_closed;
  if (!f) return null;
  return group(ft("inv_unfinished_title", "Update not finished"), note("warn", f.text), f.fix ? h("pre", { class: "code__text", tabindex: "0" }, f.fix) : null);
}

// Importing and restoring are root jobs: the web app only opens the console screen (or says where to do it).
function bringInBlock(state) {
  const links = [handoff(state, "import", ft("inv_import_url", "Import from a Spoolman address")), handoff(state, "import", ft("inv_import_file", "Import from a file")),
    handoff(state, "restore", ft("inv_restore_import", "Restore with import"))].filter(Boolean);
  return links.length ? group(ft("inv_bring_in_title", "Bring in data"), h("p", { class: "inventory__actions" }, ...links)) : null;
}

function klipperBlock(state) {
  const l = state.listener;
  if (!l) return null;
  const taken = l.on && l.port_holder === "other";     // the switch is on, but the port is not confirmed to be the listener's
  const seen = l.port_reason === "foreign";            // a program was seen on it; otherwise only say it is not confirmed
  return group(ft("inv_klipper_title", "Klipper compatibility"),
    taken ? note("warn", seen ? ft("inv_klipper_port_taken", "Another program is using the Klipper compatibility port on this Hub, so Klipper printers cannot report their usage here. Stop that program, then turn the compatibility on again.")
        : ft("inv_klipper_port_unconfirmed", "The Hub cannot confirm that its own listener has the Klipper compatibility port, so Klipper printers may not be able to report their usage here. Check the Hub's status page, then turn the compatibility on again."))
      : h("p", {}, l.on ? ft("inv_klipper_on", "On: Klipper printers can report their usage to this Hub.") : ft("inv_klipper_off", "Off.")),
    l.reader_only === undefined ? null : h("p", {}, l.reader_only ? ft("inv_klipper_readers_only", "Tag readers only look up tags: on.")
      : ft("inv_klipper_readers_open", "Tag readers only look up tags: off. They may change spools.")),
    h("p", {}, handoff(state, "klipper", ft("inv_open_console", "Open in the Hub console"))));
}

function currencyBlock(state) {
  const shown = h("p", {}, "");
  api("inventory/currency").then((r) => { shown.textContent = (r && r.currency) || ""; }).catch(() => {});
  return group(ft("inv_currency_title", "Currency"), h("p", { class: "muted" }, ft("inv_currency_label", "Currency code")), shown, h("p", {}, adminHandoffs(state).currency));
}

const ENTITIES = ["spool", "filament", "vendor"]; // the entities that carry field definitions

// The field definitions are read here; adding, renaming and ordering them is the administrator's, in the console.
function fieldsBlock(state) {
  const out = h("div", { class: "inventory__fields" });
  async function build() {
    const lists = await Promise.all(ENTITIES.map((e) => api("inventory/fields/" + e)));
    return ENTITIES.map((entity, i) => h("div", { class: "inventory__entity" }, h("h3", {}, entity),
      list(lists[i].map((f) => `${f.key} (${f.field_type}): ${f.name || ""}`))));
  }
  const el = group(ft("inv_fields_title", "Field definitions"), out, h("p", {}, adminHandoffs(state).fields));
  fill(out, ft("inv_fields_title", "Field definitions"), build).catch(() => {});
  return el;
}

// A vendor's name stays an edit here (the inventory right); a 403 from it is the console's job. Deleting is the administrator's.
function vendorsBlock(state) {
  const out = h("div"), line = resultLine();
  const refused = (x) => (x instanceof SW.HubError && x.status === 403 ? { kind: "bad", text: ft("inv_admin_only", "Only an administrator can do this: use the Hub console.") } : null);
  async function build() {
    const [v, f] = await Promise.all([api("vendors"), api("filaments?limit=200")]);
    const unused = (f.filaments || []).filter((x) => !x.spools);
    const vendors = (v.vendors || []).map((x) => {
      const name = SW.field({ label: ft("inv_vendor_name", "Vendor name"), value: x.name, attrs: { "data-vendor": String(x.id) } });
      return h("span", { class: "inventory__row" }, name,
        SW.btn(ft("inv_save", "Save"), { cls: "btn--ghost", action: "vendor-save", run: (e) => act(line, SW.t("common_working"), async () => {
          try { await api(`vendors/${x.id}`, { method: "PATCH", body: { name: name._control.value.trim() } }); } catch (y) { const r = refused(y); if (r) return r; throw y; }
          await repaint(); return SW.t("common_saved"); }, { button: e.currentTarget }) }));
    });
    return [h("h3", {}, ft("inv_vendors_title", "Vendors")), list(vendors), h("h3", {}, ft("inv_unused_filaments_title", "Filaments without spools")),
      unused.length ? list(unused.map((x) => [x.vendor, x.name].filter(Boolean).join(" "))) : h("p", { class: "muted" }, ft("inv_none", "None."))];
  }
  const repaint = async () => out.replaceChildren(...await build());
  const el = group(ft("inv_vendors_title", "Vendors"), out, h("p", {}, adminHandoffs(state).vendors), line);
  fill(out, ft("inv_vendors_title", "Vendors"), build).catch(() => {});
  return el;
}

// The Settings page's Inventory group: state-driven read-only cards, then the edits the Hub API takes.
export function inventoryGroup() {
  const region = h("div", { class: "inventory" });
  const paint = () => fill(region, ft("inv_group_title", "Inventory"), async () => {
    let state;
    try { state = await inventoryState(); } catch (e) { if (e instanceof SW.HubError && e.status === 404) return null; throw e; }   // a Hub without the routes: nothing to show
    return [firstRun(state, paint), unfinishedBlock(state), bringInBlock(state), reportBlock(state), oldDataBlock(state), klipperBlock(state), apiClientsBlock(), fieldsBlock(state), currencyBlock(state), vendorsBlock(state)].filter(Boolean);
  });
  paint();
  return h("section", { class: "settings__group" }, h("h2", { class: "settings__title" }, ft("inv_group_title", "Inventory")), region);
}

// The Spools tab's first-run card (nothing when the inventory has spools or the sample data is on).
export function firstRunBox() {
  const box = h("div", { class: "spools__firstrun", hidden: true });
  const load = async () => {
    try { const card = firstRun(await inventoryState(), load); box.replaceChildren(...(card ? [card] : [])); box.hidden = !card; }
    catch (e) { box.replaceChildren(); box.hidden = true; }
  };
  return { box, load };
}
