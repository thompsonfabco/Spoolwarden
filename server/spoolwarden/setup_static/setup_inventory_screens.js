// The inventory screens of Settings > Inventory (plan 5.2), at the hashes #inventory/<screen> and #backup/restore: import,
// import report and printers pending, old data, Klipper compatibility, field definitions, currency, vendors.
import { h, api, say, theCode, needCode, hubText, working } from "./setup_core.js";
import { followApply } from "./setup_tabs.js";
import { confirmed, sbox, settingAct } from "./setup_settings_ui.js";
import { apiClientsScreen } from "./setup_inventory_api_clients.js";

const SW = globalThis.SW;

// The texts of the screens by catalogue key, with the English words used until NI-9 adds the keys (wave 2).
const WORDS = {
  inv_import_title: "Import from Spoolman",
  inv_import_url_label: "Address of the Spoolman",
  inv_import_url_button: "Import from this address",
  inv_import_url_placeholder: "http://",
  inv_import_file_label: "Spoolman database file",
  inv_import_file_button: "Upload and import the file",
  inv_import_confirm: "Import the inventory? This Hub's inventory must be empty. The source is not changed.",
  inv_import_anyway: "Import even if the source changed while it was read",
  inv_import_cert: "The address uses a certificate this Hub does not know. Its fingerprint is {fingerprint}. Trust it only if you know it is right.",
  inv_import_cert_button: "Trust this certificate and import",
  inv_import_outside: "This page can reach only addresses on this network. To import from this address, run this on the Hub: `sudo spoolwarden inventory import --from-url {url} --yes`.",
  inv_import_started: "The import is running.",
  inv_import_uploading: "Uploading the file...",
  inv_import_file_wal: "If Spoolman was running when this file was copied, its newest changes may be missing. Stop Spoolman and copy the file again, or use its backup.",
  inv_report_title: "Import report",
  inv_report_none: "Nothing was imported on this Hub.",
  inv_report_counts: "Imported {vendors} vendors, {filaments} filaments and {spools} spools.",
  inv_report_anomalies: "Worth a look: {nulls} spools with no starting weight, {over} used beyond their starting weight, {shared} tags shared by several spools.",
  inv_report_pending: "Klipper printers still on another address",
  inv_report_pending_none: "No Klipper printer is waiting.",
  inv_report_pending_open: "Set them up",
  inv_old_title: "Old inventory data",
  inv_old_none: "No old inventory data is kept on this machine.",
  inv_old_remove: "Remove old Spoolman data",
  inv_old_text: "A final archive of this data is made and checked first, then the data is deleted. Type remove to go on.",
  inv_old_started: "The removal is running.",
  inv_klipper_title: "Klipper compatibility",
  inv_klipper_text: "Printers with stock Moonraker read their spools from this Hub's port 7912 when it is on.",
  inv_klipper_none: "No Klipper printer is registered.",
  inv_klipper_enable: "Turn on for the chosen printers",
  inv_klipper_disable: "Turn off",
  inv_klipper_write: "Set it on the printer for me",
  inv_klipper_edits: "Allow spool edits from printer web pages",
  inv_klipper_reader_only: "Tag readers only look up tags",
  inv_klipper_reader_only_help: "A tag reader admitted by its address cannot change spools. A registered printer at the same address keeps its rights.",
  inv_klipper_home: "An idle printer's Klipper restarts with its Moonraker, so the printer has to home again.",
  inv_klipper_started: "The change is running.",
  inv_klipper_port_taken: "Another program is using the Klipper compatibility port on this Hub, so Klipper printers cannot report their usage here. Stop that program, then turn the compatibility on again.",
  inv_klipper_port_unconfirmed: "The Hub cannot confirm that its own listener has the Klipper compatibility port, so Klipper printers may not be able to report their usage here. Check the Hub's status page, then turn the compatibility on again.",
  inv_fields_title: "Field definitions",
  inv_fields_key: "Key",
  inv_fields_name: "Name",
  inv_fields_order: "Order",
  inv_fields_type: "Type",
  inv_currency_save: "Save",
  inv_size_unknown: "size unknown",
  inv_fields_type_keep: "Type (needed for a new field)",
  inv_fields_add: "Add or save",
  inv_fields_unsure: "The answer did not arrive, so it is not known whether the field was saved.",
  inv_fields_exists: "A field with the key {key} already exists. It was not changed. To change it, choose Edit in the list.",
  inv_fields_stored: "Stored now: {name}, type {type}, order {order}.",
  inv_fields_not_stored: "The list has no field with the key {key}.",
  inv_fields_read_first: "Refresh the list first.",
  inv_currency_title: "Currency",
  inv_currency_label: "Currency code",
  inv_vendors_screen_title: "Vendors and filaments",
  inv_vendors_save: "Save vendor",
  inv_vendors_delete: "Delete",
  inv_vendors_in_use: "Still used by {count} filaments",
  inv_vendors_deleted: "Deleted.",
  inv_none: "None",
};

// `key`'s catalogue text, or its English words while the key is not in the catalogue yet; {name} fields filled from `vars`.
const T = (key, vars) => {
  let v = SW.t(key, vars);
  if (v === key) v = WORDS[key].replace(/\{(\w+)\}/g, (_, n) => (vars && n in vars ? vars[n] : `{${n}}`));
  return v;
};
const block = (screen, title, ...kids) => h("section", { class: "settings__block", "data-screen": screen, id: "inv-" + screen },
  h("h3", { class: "settings__subtitle", tabindex: "-1", textContent: title }), ...kids);
const shellQuote = (v) => "'" + String(v).replace(/'/g, "'\\''") + "'";   // one word for a shell
const mono = (text) => h("code", { class: "mono", textContent: text });
const line = (text) => h("p", { textContent: text });

function upload(file, code, onDone) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", "/setup/api/inventory/upload");
    x.withCredentials = true;
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.setRequestHeader("X-Setup-Code", code);
    x.onload = () => {
      let d;
      try { d = JSON.parse(x.responseText); } catch { d = { error: `HTTP ${x.status}` }; }
      if (x.status < 200 || x.status >= 300 || d.error) reject(Object.assign(new Error(SW.unconfirmedText(d) || d.error || `HTTP ${x.status}`), { status: x.status })); else { onDone?.(); resolve(d); }
    };
    x.onerror = () => reject(new Error(SW.t("common_hub_no_answer")));
    x.send(file);
  });
}

function startJob(box, name, body, question, opener) {
  const started = (text) => (r) => { say(box, text, true); followApply(true, r); };
  return confirmed({ kind: question.word ? "typed" : "destructive", word: question.word, opener, title: question.title, confirm: question.confirm,
    text: question.text }, "job", { name, ...body }, started(question.started));
}

function importScreen(state) {
  const box = sbox(), certBox = h("div");
  const url = SW.field({ label: T("inv_import_url_label"), name: "import_url", attrs: { autocomplete: "off", placeholder: T("inv_import_url_placeholder") } });
  const anyway = SW.check ? SW.check({ label: T("inv_import_anyway"), checked: false }) : null;
  const question = { title: T("inv_import_title"), confirm: T("inv_import_url_button"), text: T("inv_import_confirm"), started: T("inv_import_started") };
  const start = (trust) => (e) => startJob(box, "inventory_import_url", {
    url: url._control.value.trim(), confirm: "import", import_anyway: !!(anyway && anyway._control.checked), ...(trust ? { trust_cert: trust } : {}),
  }, question, e.currentTarget).catch((x) => say(box, hubText(x.message), false));
  // the address is read first (the helper's probe): a certificate the system does not trust is shown by its fingerprint and the owner confirms it
  const go = (e) => {
    const opener = e.currentTarget;
    certBox.replaceChildren();
    needCode(async () => {
      let r;
      try { r = await api("inventory/probe", { url: url._control.value.trim(), code: theCode() }); } catch (x) {
        // an address outside the networks the Hub's page may reach: say so, and show the command that has no such limit
        say(box, x.data && x.data.code === "outside_network" ? T("inv_import_outside", { url: shellQuote(url._control.value.trim()) }) : hubText(x.message), false);
        return;
      }
      if (r.tls && !r.trusted && r.cert_sha256) {
        certBox.replaceChildren(line(T("inv_import_cert", { fingerprint: r.cert_sha256 })),
          SW.btn(T("inv_import_cert_button"), { cls: "btn--ghost", action: "trust-cert", run: start(r.cert_sha256) }));
        return;
      }
      await start(null)({ currentTarget: opener });
    });
  };
  const file = SW.field({ type: "file", label: T("inv_import_file_label"), name: "import_file", attrs: { "aria-required": "false" } });
  const send = SW.btn(T("inv_import_file_button"), { cls: "btn--ghost", action: "import-file", run: (e) => {
    const f = file._control.files[0];
    if (!f) return;
    const opener = e.currentTarget;
    needCode(async () => {
      say(box, T("inv_import_uploading"), "run");
      try { await upload(f, theCode()); } catch (x) { say(box, hubText(x.message), false); return; }
      say(box, "", true);
      await startJob(box, "inventory_import_file", { confirm: "import" }, { ...question, confirm: T("inv_import_file_button") }, opener);
    });
  } });
  return block("import", T("inv_import_title"), url, anyway, h("div", { class: "actions" }, SW.btn(T("inv_import_url_button"), { cls: "btn--primary", action: "import-url", run: go })),
    certBox, file, line(T("inv_import_file_wal")), h("div", { class: "actions" }, send), box);
}

function reportScreen(state) {
  const r = state.report, kids = [];
  if (!r) kids.push(line(T("inv_report_none")));
  else {
    const c = r.counts || {}, a = r.anomalies || {};
    kids.push(line(T("inv_report_counts", { vendors: c.vendors ?? 0, filaments: c.filaments ?? 0, spools: c.spools ?? 0 })));
    const nulls = (a.null_initial_weight || []).length, over = (a.used_over_initial || []).length, shared = (a.shared_nfc || []).length;
    if (nulls || over || shared) kids.push(line(T("inv_report_anomalies", { nulls, over, shared })));
    if (r.difference) kids.push(line(String(r.difference)));
    for (const n of r.notes || []) kids.push(h("p", { class: "muted", textContent: String(n) }));
  }
  kids.push(h("h4", { textContent: T("inv_report_pending") }));
  const p = state.printers_pending || [];
  if (!p.length) kids.push(line(T("inv_report_pending_none")));
  else {
    kids.push(h("ul", {}, ...p.map((x) => h("li", { textContent: x.name + (x.server ? " (" + x.server + ")" : "") }))),
      h("div", { class: "actions" }, SW.btn(T("inv_report_pending_open"), { cls: "btn--ghost", action: "pending-open", run: () => { location.hash = "#inventory/klipper"; } })));
  }
  return block("report", T("inv_report_title"), ...kids);
}

function oldDataScreen(state) {
  const box = sbox(), items = state.old_data || [];
  const size = (n) => (typeof n !== "number" ? T("inv_size_unknown") : n >= 1e6 ? (n / 1e6).toFixed(1) + " MB" : n >= 1e3 ? (n / 1e3).toFixed(1) + " kB" : n + " B");
  const kids = items.length ? [h("ul", {}, ...items.map((i) => h("li", { textContent: [i.name, i.date, size(i.size)].join(", ") })))] : [line(T("inv_old_none"))];
  if (items.length) kids.push(h("div", { class: "actions" }, SW.btn(T("inv_old_remove"), { cls: "btn--danger", action: "remove-old-data", run: (e) => startJob(box, "inventory_old_data_remove",
    { confirm: "remove" }, { word: "remove", title: T("inv_old_remove"), confirm: T("inv_old_remove"), text: T("inv_old_text"), started: T("inv_old_started") }, e.currentTarget) })));
  return block("old-data", T("inv_old_title"), ...kids, box);
}

function klipperScreen(data) {
  const box = sbox(), list = h("div"), edits = h("div"), taken = sbox();
  const chosen = [];
  const write = SW.check ? SW.check({ label: T("inv_klipper_write"), checked: false }) : null;
  const ask = (action) => (e) => startJob(box, "klipper_compat", { action, printers: chosen.map((c) => c.id).filter((_, i) => chosen[i].box._control.checked),
    write_printer_config: !!(write && write._control.checked) }, { title: T("inv_klipper_title"), confirm: T(action === "enable" ? "inv_klipper_enable" : "inv_klipper_disable"),
    text: T("inv_klipper_text") + (action === "enable" && write && write._control.checked ? " " + T("inv_klipper_home") : ""),
    started: T("inv_klipper_started") }, e.currentTarget);
  const paint = (k) => {
    chosen.length = 0;
    const rows = (k.printers || []).map((p) => {
      const cb = SW.check({ label: p.name + ((k.off_hub || []).some((o) => o.printer_id === p.printer_id) ? " *" : ""), checked: true });
      chosen.push({ id: p.printer_id, box: cb });
      return cb;
    });
    list.replaceChildren(...(rows.length ? rows : [line(T("inv_klipper_none"))]));
    const l = k.listener;
    if (l && l.on && l.port_holder === "other") say(taken, T(l.port_reason === "foreign" ? "inv_klipper_port_taken" : "inv_klipper_port_unconfirmed"), false);     // as on the web block: only while the switch is on (turning it on is refused until the port is free)
    const sw = SW.check ? SW.check({ label: T("inv_klipper_edits"), checked: !!(l && l.printer_edits) }) : null;
    if (sw) sw._control.addEventListener("change", () => settingAct(box, "inventory/printer-edits", { on: sw._control.checked }));
    const only = SW.check && l && (l.nfc_readers || []).length ? SW.check({ label: T("inv_klipper_reader_only"), checked: !!l.reader_only }) : null;
    if (only) only._control.addEventListener("change", () => settingAct(box, "inventory/reader-only", { on: only._control.checked }));
    edits.replaceChildren(...(sw ? [sw] : []), ...(only ? [only, h("p", { class: "muted", textContent: T("inv_klipper_reader_only_help") })] : []));
  };
  api("inventory/klipper").then(paint).catch((e) => say(box, hubText(e.message), false));
  return block("klipper", T("inv_klipper_title"), line(T("inv_klipper_text")), taken, list, write,
    h("div", { class: "actions" }, SW.btn(T("inv_klipper_enable"), { cls: "btn--primary", action: "klipper-enable", run: ask("enable") }),
      SW.btn(T("inv_klipper_disable"), { cls: "btn--ghost", action: "klipper-disable", run: ask("disable") })), edits, box);
}

const FIELD_TYPES = ["text", "integer", "float", "boolean", "datetime", "choice"];   // the types a new field may have

function fieldLabel(field) {
  if (field.name && field.name !== field.key) return field.name;
  if (field.key === "box_humidity") return SW.t("spool_sheet_humidity");
  const words = field.key.replace(/_+/g, " ").trim() || field.key;
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function fieldTypeLabel(type) {
  return FIELD_TYPES.includes(type) ? SW.t("inventory_type_" + type) : type.replace(/_/g, " ");
}

// The answer did not say whether the save was stored: none came, it broke off, or the Hub itself does not know
const unsureSave = (e) => !e.status || e.status < 300 || !!(e.data && e.data.code === "save_uncertain") || SW.isUnconfirmed(e)
  || (e.status >= 500 && e.message === `HTTP ${e.status}`);

// The fields of one entity: the stored list, and the form that adds a field or changes the one chosen with Edit. A change
// sends only what differs from the stored field. One save runs at a time, and an older list never replaces a newer one.
function fieldsPanel(entity) {
  const path = "inventory/fields/" + entity, box = sbox(), table = h("div"), key = SW.field({ label: T("inv_fields_key"), name: entity + "_key" }), name = SW.field({ label: T("inv_fields_name"), name: entity + "_name" }),
    order = SW.field({ label: T("inv_fields_order"), name: entity + "_order", type: "number" }),
    type = SW.field({ label: T("inv_fields_type"), type: "select", name: entity + "_type", value: "", options: [{ value: "", label: T("inv_fields_type_keep") }, ...FIELD_TYPES.map((t) => ({ value: t, label: fieldTypeLabel(t) }))] });
  let fields = [], asked = 0, shown = 0;      // the list on the page; the turn of the newest request, and of the newest one the page follows
  let base = null, saving = false, open = null;   // the edited field as last confirmed; a save is on its way; the save to look up
  let saves = 0;      // how many saves were sent: a Refresh from before the newest one says nothing
  const parts = { name, order, type }, touched = new Set();      // the parts of a field, and those typed in since they were filled
  for (const [part, field] of Object.entries(parts)) field._control.oninput = () => touched.add(part);
  const form = () => Object.fromEntries(Object.entries({ key, name, order, type }).map(([k, f]) => [k, f._control.value.trim()]));
  const stored = (f) => ({ name: (f.name || f.key).trim(), order: String(f.order ?? 0), type: FIELD_TYPES.includes(f.field_type) ? f.field_type : "" });
  // The edited field follows the list on the page: what was typed stays, the other parts show what is stored now
  const follow = () => {
    const f = base && fields.find((x) => x.key === base.key), now = form();
    if (!f) return;
    for (const [part, value] of Object.entries(stored(f))) {
      if (now.key === base.key && !touched.has(part)) {
        if (now[part] !== value) parts[part]._control.value = value;
        base[part] = form()[part];      // as the form holds it: a text field drops line breaks
      } else base[part] = value;
    }
  };
  const edit = (f) => {
    key._control.value = f.key;
    touched.clear();
    base = { key: f.key };
    follow();
    name._control.focus();
  };
  const paint = (list) => {
    fields = list || [];
    follow();
    again.hidden = true;
    table.replaceChildren(h("ul", {}, ...fields.map((f) => h("li", {}, fieldLabel(f), " · ", fieldTypeLabel(f.field_type), " · ", T("inv_fields_order"), " ", String(f.order ?? 0), " ",
      SW.btn(SW.t("common_edit"), { cls: "btn--ghost", run: () => edit(f) })))));
  };
  const load = async () => {
    const turn = ++asked;
    try {
      const r = await api(path);
      if (turn > shown) { shown = turn; paint(r.fields); }
    } catch (e) {
      if (turn < shown) return;      // a newer list is on the page already
      again.hidden = false;
      throw e;
    }
  };
  // Shows what is stored under `k` after `why`; no further save before the list was read. `ok`: the save itself is confirmed
  const lookUp = async (why, k, ok = false) => {
    if (!open) {
      shown = ++asked;      // a list asked for before the save cannot tell what it stored
      open = { why, k, ok };
    }
    const mine = open;      // Refresh again asks for the same save: the first list answers it, a later one says nothing
    SW.disable(save, T("inv_fields_read_first"));
    try { await load(); } catch (e) { if (open === mine) say(box, why + " " + hubText(e.message), false); return; }
    if (open !== mine) return;
    open = null;
    SW.disable(save, null);
    const f = fields.find((x) => x.key === k);
    say(box, why + " " + (f ? T("inv_fields_stored", { name: fieldLabel(f), type: fieldTypeLabel(f.field_type), order: f.order ?? 0 }) : T("inv_fields_not_stored", { key: k })), ok);
  };
  const readAgain = () => {
    const before = saves, tell = (done) => { if (!open && !saving && saves === before) done(); };
    return load().then(() => tell(() => SW.result(box, null)), (e) => tell(() => say(box, hubText(e.message), false)));
  };
  const again = SW.btn(SW.t("common_refresh"), { cls: "btn--ghost", action: "read-fields-" + entity, run: () => (open ? lookUp(open.why, open.k, open.ok) : readAgain()) });
  again.hidden = true;
  const changes = (now) => {
    const was = base && base.key === now.key ? base : null, body = {};
    if (now.type && now.type !== (was ? was.type : "")) Object.assign(body, { field_type: type._control.value });
    if (body.field_type || (was ? now.name !== was.name : now.name)) body.name = now.name;
    if (now.order !== "" && now.order !== (was ? was.order : "")) body.order = Number(now.order);
    return was && !Object.keys(body).length ? null : body;
  };
  const send = async () => {
    if (saving) return;
    follow();
    const now = form(), started = base, body = changes(now);
    if (!body) { say(box, SW.t("common_nothing_changed"), true); return; }
    let r, failed = null;
    saving = true;
    saves++;
    working(box, SW.t("common_saving"));
    SW.busy(save, SW.t("common_saving"));
    try { r = await api(`${path}/${encodeURIComponent(now.key)}`, { ...body, code: theCode() }); } catch (e) { failed = e; }
    saving = false;
    SW.idle(save);
    if (failed) {
      if (failed.locked) { SW.result(box, null); throw failed; }
      if (unsureSave(failed)) return lookUp(SW.unconfirmedText(failed) || T("inv_fields_unsure"), now.key);
      if (failed.data && failed.data.code === "field_exists") return lookUp(T("inv_fields_exists", { key: now.key }), now.key);
      say(box, hubText(failed.message), false);
      return;
    }
    const left = form();
    if (base === started && left.key === now.key) {      // the form now continues from what was saved
      base = now;
      for (const part of Object.keys(parts)) if (left[part] === now[part]) touched.delete(part);
    }
    if (r.fields) { shown = ++asked; paint(r.fields); say(box, SW.t("common_saved"), true); } else await lookUpSaved(now.key);
  };
  // The save is confirmed but the answer has no list
  const lookUpSaved = async (k) => {
    shown = ++asked;
    const mine = open = { why: SW.t("common_saved"), k, ok: true };
    SW.disable(save, T("inv_fields_read_first"));
    try { await load(); } catch { if (open === mine) say(box, SW.t("inventory_saved_refresh_failed"), false); return; }
    if (open !== mine) return;
    open = null;
    SW.disable(save, null);
    say(box, SW.t("common_saved"), true);
  };
  const save = SW.btn(T("inv_fields_add"), { cls: "btn--ghost", action: "save-field-" + entity, run: () => needCode(send) });
  load().catch((e) => { if (!saving) say(box, hubText(e.message), false); });
  return h("div", { "data-entity": entity }, h("h4", { textContent: SW.t("inventory_field_" + entity) }), table, key, name, order, type, h("div", { class: "actions" }, save, again), box);
}

function fieldsScreen() {
  return block("fields", T("inv_fields_title"), ...["spool", "filament", "vendor"].map(fieldsPanel));
}

function currencyScreen() {
  const box = sbox(), code = SW.field({ label: T("inv_currency_label"), name: "currency", attrs: { maxlength: "3" } });
  api("inventory/currency").then((r) => { if (r.currency) code._control.value = r.currency; }).catch((e) => say(box, hubText(e.message), false));
  return block("currency", T("inv_currency_title"), code, h("div", { class: "actions" }, SW.btn(T("inv_currency_save"), { cls: "btn--primary", action: "save-currency",
    run: () => settingAct(box, "inventory/currency", { currency: code._control.value.trim() }, (r) => { code._control.value = r.currency; say(box, SW.t("common_saved"), true); }) })), box);
}

function vendorsScreen() {
  const box = sbox(), list = h("div");
  let asked = 0, shown = 0;      // the turn of the newest request, and of the newest one the page follows
  const paint = (r) => {
    list.replaceChildren(...(r.vendors || []).map((v) => {
      const name = SW.field({ label: T("inv_fields_name"), name: "vendor_name_" + v.id, value: v.name });
      const del = SW.btn(T("inv_vendors_delete"), { cls: "btn--danger", action: "delete-vendor-" + v.id, run: () => settingAct(box, `inventory/vendors/${v.id}/delete`, {}, () => deleted("vendor", v.id)) });
      if (v.filaments) SW.disable(del, T("inv_vendors_in_use", { count: v.filaments }));
      return h("div", { "data-vendor": v.id }, name, SW.btn(T("inv_vendors_save"), { cls: "btn--ghost", action: "save-vendor-" + v.id,
        run: () => settingAct(box, "inventory/vendors/" + v.id, { name: name._control.value.trim() }, () => say(box, SW.t("common_saved"), true)) }), del);
    }), ...(r.filaments || []).map((f) => h("div", { "data-filament": f.id }, h("span", { class: "inventory__name", textContent: [f.vendor, f.name].join(" ") }),
      SW.btn(T("inv_vendors_delete"), { cls: "btn--danger", action: "delete-filament-" + f.id, run: (e) => confirmed({
        kind: "destructive", opener: e.currentTarget, title: SW.t("inventory_delete_filament_title"),
        text: [f.vendor, f.name].join(" ") + " — " + SW.t("inventory_delete_body"), confirm: SW.t("inventory_delete"),
      }, `inventory/filaments/${f.id}/delete`, {}, () => deleted("filament", f.id)) }))));
  };
  const load = async (done = "") => {
    const turn = ++asked;
    try {
      const r = await api("inventory/vendors");
      if (turn > shown) { shown = turn; paint(r); }
    } catch (e) { if (turn > shown) say(box, done + hubText(e.message), false); }
  };
  // A confirmed delete takes its row away at once; a list asked for earlier cannot bring it back
  const deleted = (kind, id) => {
    shown = ++asked;
    list.querySelector(`[data-${kind}="${id}"]`)?.remove();
    say(box, T("inv_vendors_deleted"), true);
    load(T("inv_vendors_deleted") + " ");
  };
  load();
  return block("vendors", T("inv_vendors_screen_title"), list, box);
}

// The screens, in the order of the group; `state` is the reply of GET inventory/state.
export function inventoryScreens(state) {
  return [importScreen(state), reportScreen(state), oldDataScreen(state), klipperScreen(state), fieldsScreen(), currencyScreen(), vendorsScreen(), apiClientsScreen()];
}

// The screen a hash like #inventory/import named, scrolled to once the group is drawn
export function openScreen(root) {
  const want = globalThis.__swScreen;
  if (!want) return;
  const el = root.querySelector(`[data-screen="${want}"]`);
  if (!el) return;       // kept for the group that holds the screen, drawn later
  globalThis.__swScreen = "";
  el.scrollIntoView({ block: "start" });
  el.querySelector(".settings__subtitle")?.focus({ preventScroll: true });
}
