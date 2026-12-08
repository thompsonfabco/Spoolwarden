// Inventory screens: first run and sample data, the import report, old data, the unfinished-update card, the Klipper
// switch's state, field definitions, currency, vendor edit and delete. What needs a root job is a hand-off to the Hub console.
import { HUB, HUB_PAGE, SW, act, api, fill, h, note, resultLine } from "./app-core.js";

// The new texts of Wave 1 have no catalogue entry until NI-9's Wave 2: use the English fallback while the key is missing.
export function ft(key, fallback, vars) {
  const known = globalThis.SW_TEXT && globalThis.SW_TEXT[key] != null;
  return known ? SW.t(key, vars) : fallback.replace(/\{([a-z][a-z0-9_]*)\}/g, (m, n) => (vars && vars[n] != null ? String(vars[n]) : m));
}

export const inventoryState = () => api("inventory/state");
const errorCode = (e) => (e instanceof SW.HubError ? (e.data && e.data.error) || e.error : null);
const group = (title, ...kids) => h("section", { class: "settings__group inventory__group" }, h("h2", { class: "settings__title" }, title), ...kids.filter(Boolean));

// A hand-off: the console screen `key` when the Hub's page is reachable, else the off-home sentence.
export function handoff(state, key, label) {
  const hash = state && state.console && state.console.screens && state.console.screens[key];
  if (!hash) return null;
  if (HUB_PAGE) return h("a", { class: "btn", href: HUB_PAGE + hash, "data-action": "handoff-" + key }, label);
  return h("p", { class: "muted", "data-handoff": key }, ft("handoff_off_home", "This is done in the Hub console on your home network: {address}", { address: HUB }));
}

export function firstRun(state, again) {
  if (!state || !state.empty || state.demo) return null;
  const line = resultLine();
  const sample = SW.btn(ft("inv_try_sample", "Try with sample data"), { cls: "btn--ghost", action: "demo-start", run: (e) => act(line, SW.t("common_working"), async () => {
    try { await api("demo/start", { body: {} }); } catch (x) {
      const code = errorCode(x);
      if (code === "not_empty") return { kind: "bad", text: ft("inv_sample_not_empty", "The Hub already has spools or printers, so the sample data cannot start.") };
      if (code === "not_mountable") return { kind: "bad", text: ft("inv_sample_unavailable", "Sample data is not available in this version.") };
      throw x;
    }
    if (again) again();
    location.reload();
    return null;
  }, { button: e.currentTarget }) });
  return h("section", { class: "inventory__first" }, h("h2", { class: "settings__title" }, ft("inv_first_run_title", "Your inventory is empty")),
    h("p", { class: "muted" }, ft("inv_first_run_text", "Add your first spool, try the sample data, or bring your inventory over from Spoolman.")),
    h("p", { class: "inventory__actions" }, h("a", { class: "btn btn--primary", href: "#add", "data-action": "add-first-spool" }, ft("inv_add_first_spool", "Add your first spool")), " ", sample,
      " ", handoff(state, "import", ft("inv_import_url", "Import from a Spoolman address")), " ", handoff(state, "import", ft("inv_import_file", "Import from a file"))), line);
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
  return group(ft("inv_klipper_title", "Klipper compatibility"),
    h("p", {}, l.on ? ft("inv_klipper_on", "On: Klipper printers can report their usage to this Hub.") : ft("inv_klipper_off", "Off.")),
    h("p", {}, handoff(state, "klipper", ft("inv_open_console", "Open in the Hub console"))));
}

function currencyBlock(refresh) {
  const line = resultLine(), f = SW.field({ label: ft("inv_currency_label", "Currency code"), value: "", attrs: { maxlength: "3", "data-inventory": "currency" } });
  api("inventory/currency").then((r) => { f._control.value = r.currency || ""; }).catch(() => {});
  const save = SW.btn(ft("inv_save", "Save"), { action: "currency-save", run: (e) => act(line, SW.t("common_working"), async () => {
    try { const r = await api("inventory/currency", { method: "PUT", body: { currency: f._control.value.trim() } }); f._control.value = r.currency; return SW.t("common_saved"); }
    catch (x) { if (errorCode(x) === "bad_currency") return { kind: "bad", text: ft("inv_currency_bad", "Use a three-letter code such as EUR or USD.") }; throw x; }
  }, { button: e.currentTarget }) });
  return group(ft("inv_currency_title", "Currency"), f, h("p", {}, save), line);
}

const ENTITIES = ["spool", "filament", "vendor"]; // the entities that carry field definitions
const TYPES = ["text", "integer", "float", "boolean", "datetime", "choice"]; // the field types a new field may have

function fieldsBlock() {
  const out = h("div", { class: "inventory__fields" }), line = resultLine();
  const post = (entity, key, body, button) => act(line, SW.t("common_working"), async () => {
    try { await api(`inventory/fields/${encodeURIComponent(entity)}/${encodeURIComponent(key)}`, { body }); }
    catch (x) { if (errorCode(x) === "bad_field") return { kind: "bad", text: ft("inv_field_bad", "That field cannot be changed that way.") }; throw x; }
    await repaint();
    return SW.t("common_saved");
  }, { button });
  async function build() {
    const lists = await Promise.all(ENTITIES.map((e) => api("inventory/fields/" + e)));
    const kids = ENTITIES.map((entity, i) => h("div", { class: "inventory__entity" }, h("h3", {}, entity),
      list(lists[i].map((f) => {
        const name = SW.field({ label: f.key + " (" + f.field_type + ") " + ft("inv_field_name", "Name"), value: f.name || "", attrs: { "data-field": f.key } });
        const order = SW.field({ type: "number", label: f.key + " " + ft("inv_field_order", "Order"), value: String(f.order ?? 0), short: true });
        return h("span", { class: "inventory__row" }, name, order,
          SW.btn(ft("inv_save", "Save"), { cls: "btn--ghost", action: "field-save", run: (e) => post(entity, f.key, { name: name._control.value.trim(), order: Number(order._control.value) || 0 }, e.currentTarget) }));
      }))));
    return kids;
  }
  const repaint = async () => out.replaceChildren(...await build());
  const entity = SW.field({ type: "select", label: ft("inv_field_entity", "Applies to"), options: ENTITIES.map((e) => ({ value: e, label: e })) });
  const key = SW.field({ label: ft("inv_field_key", "Key"), value: "" }), name = SW.field({ label: ft("inv_field_name", "Name"), value: "" });
  const type = SW.field({ type: "select", label: ft("inv_field_type", "Type"), options: TYPES.map((t) => ({ value: t, label: t })) });
  const add = SW.btn(ft("inv_field_add", "Add a field"), { action: "field-add", run: (e) => post(entity._control.value, key._control.value.trim(), { name: name._control.value.trim(), field_type: type._control.value }, e.currentTarget) });
  const el = group(ft("inv_fields_title", "Field definitions"), out, h("div", { class: "inventory__add" }, entity, key, name, type, add), line);
  fill(out, ft("inv_fields_title", "Field definitions"), build).catch(() => {});
  return el;
}

function vendorsBlock() {
  const out = h("div"), line = resultLine();
  const gone = (path) => async (e) => act(line, SW.t("common_working"), async () => {
    try { await api(path, { method: "DELETE" }); } catch (x) {
      if (errorCode(x) === "in_use") return { kind: "bad", text: ft("inv_delete_in_use", "Still used by {count}: it cannot be deleted.", { count: (x.data && x.data.used_by) ?? 0 }) };
      throw x;
    }
    await repaint();
    return ft("inv_deleted", "Deleted.");
  }, { button: e.currentTarget });
  async function build() {
    const [v, f] = await Promise.all([api("vendors"), api("filaments?limit=200")]);
    const unused = (f.filaments || []).filter((x) => !x.spools);
    const vendors = (v.vendors || []).map((x) => {
      const name = SW.field({ label: ft("inv_vendor_name", "Vendor name"), value: x.name, attrs: { "data-vendor": String(x.id) } });
      return h("span", { class: "inventory__row" }, name,
        SW.btn(ft("inv_save", "Save"), { cls: "btn--ghost", action: "vendor-save", run: (e) => act(line, SW.t("common_working"), async () => {
          await api(`vendors/${x.id}`, { method: "PATCH", body: { name: name._control.value.trim() } }); await repaint(); return SW.t("common_saved"); }, { button: e.currentTarget }) }),
        SW.btn(ft("inv_delete", "Delete"), { cls: "btn--ghost", action: "vendor-delete", run: gone(`vendors/${x.id}`) }));
    });
    return [h("h3", {}, ft("inv_vendors_title", "Vendors")), list(vendors), h("h3", {}, ft("inv_unused_filaments_title", "Filaments without spools")),
      unused.length ? list(unused.map((x) => h("span", { class: "inventory__row" }, [x.vendor, x.name].filter(Boolean).join(" ") + " ",
        SW.btn(ft("inv_delete", "Delete"), { cls: "btn--ghost", action: "filament-delete", run: gone(`filaments/${x.id}`) }))))
        : h("p", { class: "muted" }, ft("inv_none", "None."))];
  }
  const repaint = async () => out.replaceChildren(...await build());
  const el = group(ft("inv_vendors_title", "Vendors"), out, line);
  fill(out, ft("inv_vendors_title", "Vendors"), build).catch(() => {});
  return el;
}

// The Settings page's Inventory group: state-driven read-only cards, then the edits the Hub API takes.
export function inventoryGroup() {
  const region = h("div", { class: "inventory" });
  const paint = () => fill(region, ft("inv_group_title", "Inventory"), async () => {
    let state;
    try { state = await inventoryState(); } catch (e) { if (e instanceof SW.HubError && e.status === 404) return null; throw e; }   // a Hub without the routes: nothing to show
    return [firstRun(state, paint), unfinishedBlock(state), bringInBlock(state), reportBlock(state), oldDataBlock(state), klipperBlock(state), fieldsBlock(), currencyBlock(), vendorsBlock()].filter(Boolean);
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
