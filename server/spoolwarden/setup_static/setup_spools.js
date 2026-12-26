import { displayMass } from "./setup_display_units.js";
// The Spools section of the Hub page.
import { api, S, hubError, needCode, theCode, hubText } from "./setup_core.js";
import { hubCanExport, hubHasHistory } from "./setup_history.js";
import { inventoryReportItems } from "./setup_inventory_report.js";
import { inventoryPreferences } from "./setup_inventory_preferences.js";
import { inventoryAdvice } from "./setup_inventory_advice.js";
import { openInventoryBulk } from "./setup_inventory_bulk.js";
import { inventoryHealth } from "./setup_inventory_health.js";
import { spName, spLabel, grams, when, spHomeText, spPrintAt, spoolDetail } from "./setup_spools_detail.js";

const SW = globalThis.SW;
const PAGE = 50, SECTION = "spools";
const tx = (key, vars) => SW.t(key, vars);
const spX = (...args) => SW.h(...args);
const spE = (tag, cls, ...kids) => {
  const props = kids[0] && kids[0].constructor === Object ? kids.shift() : {};
  return spX(tag, { class: cls, ...props }, ...kids);
};

let pageHeadHook = () => {};
let hubWebMenuItemHook = null;
export function registerSpoolsHooks({ pageHead, hubWebMenuItem }) {
  if (pageHead) pageHeadHook = pageHead;
  if (hubWebMenuItem) hubWebMenuItemHook = hubWebMenuItem;
}

const sphexOf = (v) => (/^[0-9A-Fa-f]{6}$/.test(v.color_hex || "") ? "#" + v.color_hex : "");
const num = (n) => (typeof n === "number" && Number.isFinite(n) ? n : null);
const levelOf = (v) => (num(v.remaining_g) != null && num(v.net_g) > 0 ? v.remaining_g / v.net_g : null);
const spCanCO = () => Array.isArray(st.filters) && st.filters.includes("checked_out");
const spaddressOf = (id) => `#${SECTION}${id != null ? "/" + id : ""}`;
const addressId = () => { const m = /^#spools\/(\d+)$/.exec(location.hash); return m ? Number(m[1]) : null; };

const spEventId = (r) => {
  const e = r && r.event;
  if (e && e.id != null) return e.undo && e.undo.possible === false ? null : e.id;
  return r && r.event_id != null ? r.event_id : null;
};

const spUndo = (id, view) => needCode(async () => {
  try {
    const r = await api(`events/${encodeURIComponent(id)}/undo`, { code: theCode() });
    SW.toast([tx("spools_put_back"), r.note].filter(Boolean).join(" "), "ok");
    const one = await api(`spools/${view.v.id}`).catch(() => null);
    if (one && one.spool) view.update(one.spool);
    view.events(true); spRecount();
  } catch (e) {
    if (e.locked) throw e;
    const raw = e.data && e.data.error && e.data.error !== "bad origin" ? e.data.error : "";
    if (SW.isUnconfirmed(e)) SW.toast(SW.unconfirmedText(e), "warn");    // it may be undone: never "could not"
    else if (e.status === 409) SW.toast(raw && !/^[a-z0-9_]+$/.test(raw) ? hubText(raw) : tx("spools_undo_refused"), "warn");
    else SW.toast(tx("spools_undo_failed", { reason: hubText(e.message) }), "bad");
  }
});

function spToast(text, r, view) {
  const id = hubHasHistory("event_undo") ? spEventId(r) : null;
  SW.toast(text, "ok", id == null ? {} : { action: { label: tx("common_undo"), name: tx("spools_undo_name", { what: text }), run: () => spUndo(id, view) } });
}

const spReturn = (id, button) => needCode(async () => {
  const view = views.get(id);
  if (!view) return;
  SW.busy(button, tx("common_working"));
  try {
    const r = await api(`spools/${id}/return`, { code: theCode() });
    view.update(r.spool);
    const msg = r.location ? tx("spools_returned_to", { location: r.location }) : tx("spools_returned");
    spToast(r.printer_notified === false ? `${msg} ${tx("spools_return_printer_not_told")}` : msg, r, view);
    view.events(true); spRecount();
  } catch (e) {
    SW.idle(button);
    if (e.locked) throw e;
    SW.toast(hubText(e.message), "warn");
    spRecount();
  }
});

async function spDownloadCsv(path, fallback) {
  const sent = SW.heldGrant();
  const r = await fetch("/setup/api/" + path, { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
  const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(await r.blob());
  const a = spX("a", { href: url, download: m ? m[1] : fallback });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
const spCsvItem = (set, key) => ({ label: tx(key), icon: "download", action: `download-${set}`,
  run: () => needCode(async () => { try { await spDownloadCsv("export/" + encodeURIComponent(set) + ".csv", set + ".csv"); } catch (e) { if (e.locked) throw e; SW.toast(tx("spools_csv_failed", { reason: hubText(e.message) }), "bad"); } }) });

// Current list query, selection authority, pagination and rendered stock.
const st = { q: "", filter: "", sort: "id_asc", filamentId: null, authority: null, listAuthority: null, rows: [], extra: 0, next: 0, total: 0, more: false, url: null, ready: false, filters: null, checked: null, reorder: null };
const wanted = new Set(), chosen = new Set(), views = new Map();
let lastPick = null, box = null, parts = null, seq = 0, storage = null;
const queryOf = (offset) => `spools?${new URLSearchParams({ ...(st.q ? { q: st.q } : {}), ...(st.filter ? { filter: st.filter } : {}), ...(st.sort === "id_desc" ? { sort: st.sort } : {}), ...(st.filamentId ? { filament_id: st.filamentId, authority: st.authority } : {}), offset, limit: PAGE })}`;

const spPICK = "select";
const spCOLUMNS = [[spPICK, "spools_select_all", 1], ["expand", "common_details", 1, true], ["visual", "spools_col_colour", 1, true], ["number", "spools_col_number", 1, false, true], ["title", "spools_col_spool", 1, false, true],
  ["material", "common_field_material", 2, false, true], ["left", "spools_col_left", 1, false, true], ["where", "spools_col_where", 3, false, true], ["state", "common_field_state", 1, false, true]];
const spCell = (col, prio, ...kids) => spX("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": prio }, ...kids);
const key = (k) => spE("span", "coll__key", { "aria-hidden": "true" }, tx(k));

function spCheckedLines(v) {
  const what = v.home ? tx("spools_return_to", { home: v.home }) : tx("spools_return");
  return [v.location && v.loaded ? spE("span", "coll__sub spools-in", tx("spools_in_place", { place: v.location })) : null,
    spE("span", "coll__sub spools-home", spHomeText(v)),
    v.checked_out_since ? spE("span", "coll__sub spools-since", tx("spools_since", { at: when(v.checked_out_since) })) : null,
    spX("button", { class: "btn btn--ghost spools-return", type: "button", "data-id": String(v.id), "aria-label": tx("spools_return_name", { what, name: spLabel(v) }), text: what })];
}

function cellsOf(v) {
  const left = grams(v.remaining_g);
  return {
    visual: [SW.swatch(sphexOf(v), { level: levelOf(v) })],
    number: [spE("span", "mono", `#${v.id}`)],
    title: [spName(v)],
    material: [key("common_field_material"), v.material || null],
    left: [key("spools_col_left"), left == null ? spE("span", "muted", tx("spools_not_weighed")) : spE("span", "mono", displayMass(left, g => tx("common_grams", { grams: g })))],
    where: [key("spools_col_where"), v.location ? v.location : spE("span", "muted", tx("spools_no_place"))],
    state: [SW.status(v.state === "sealed" ? "note" : v.state === "opened" ? "ok" : "off", { small: true, text: tx(v.state === "sealed" ? "common_sealed" : v.state === "opened" ? "spool_state_opened" : "common_empty") }),
      v.low ? SW.status("needs_look", { small: true, text: tx("spools_low") }) : null,
      spE("span", "coll__sub", tx(v.tag ? "spools_tagged" : "spools_untagged"))],
  };
}
function spsetCell(c, kids) {
  const k = c.querySelector(":scope > .coll__key");
  c.replaceChildren(...(k && !kids.some((x) => x && x.classList && x.classList.contains("coll__key")) ? [k] : []), ...kids.flat().filter((x) => x != null && x !== false));
}
async function spPlaces() {
  if (!storage) storage = api("settings/storage").then((s) => (s.locations || []).map((l) => l.name), (e) => { storage = null; throw e; });
  return storage;
}

function item(v) {
  const id = `spool-detail-${v.id}`, open = wanted.has(v.id) && SW.profile().detail !== "sheet", view = { v };
  views.set(v.id, view);
  const pick = SW.check({ label: tx("spools_select_name", { name: spLabel(v) }), sr: true, checked: chosen.has(v.id) });
  pick._control.classList.add("spools-pick"); pick._control.dataset.id = String(v.id);
  const expand = spX("button", { class: "btn btn--ghost btn--icon coll__expand", type: "button", "aria-expanded": String(open), "aria-controls": id, "aria-label": tx("detail_for", { name: spLabel(v) }) },
    SW.icon("chevron"), spE("span", "spools-expand__label", tx("common_details")));
  const co = spE("span", "spools-co");
  const title = spX("div", { class: "coll__cell", role: "cell", "data-col": "title", "data-prio": 1 }, spX("a", { class: "coll__title", href: spaddressOf(v.id) }), co);
  const c = { title, visual: spCell("visual", 1), number: spCell("number", 1), material: spCell("material", 2), left: spCell("left", 1), where: spCell("where", 3), state: spCell("state", 1) };
  const detailRegion = spoolDetail(v, view, id, { spPlaces, spToast, spCanCO, spReturn, wanted, spaddressOf });
  view.update = (nv) => {
    view.v = v = nv;
    const k = cellsOf(nv);
    title.querySelector("a").textContent = k.title[0];
    co.replaceChildren(...(spCanCO() && nv.checked_out ? spCheckedLines(nv) : []));
    pick.querySelector(".check__label").textContent = tx("spools_select_name", { name: spLabel(nv) });
    for (const col of ["visual", "number", "material", "left", "where", "state"]) spsetCell(c[col], k[col]);
    it.dataset.state = nv.state === "empty" ? "off" : "";
    if (!it.dataset.state) delete it.dataset.state;
    view.paintDetail(nv);
  };
  if (open) view.events();
  const it = spX("div", { class: "coll__item", role: "rowgroup", "data-id": String(v.id) },
    spE("div", "coll__row", { role: "row" }, spCell(spPICK, 1, pick), spCell("expand", 1, expand), c.visual, c.number, title, c.material, c.left, c.where, c.state),
    spE("div", "coll__row coll__row--detail", { role: "row", hidden: !open }, spX("div", { class: "coll__cell", role: "cell", "aria-colspan": spCOLUMNS.length }, detailRegion)));
  const k = cellsOf(v);
  title.querySelector("a").textContent = k.title[0];
  co.replaceChildren(...(spCanCO() && v.checked_out ? spCheckedLines(v) : []));
  for (const col of ["visual", "number", "material", "left", "where", "state"]) spsetCell(c[col], k[col]);
  if (v.state === "empty") it.dataset.state = "off";
  if (chosen.has(v.id)) it.dataset.selected = "true";
  return it;
}

function table(rows) {
  const all = SW.check({ label: tx("spools_select_all"), sr: true });
  all._control.classList.add("spools-pickall");
  const head = spE("div", "coll__head", { role: "rowgroup" }, spE("div", "coll__row", { role: "row" }, spCOLUMNS.map(([col, k, prio, hidden, sortable]) => spX("div",
    { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio },
    col === spPICK ? all : hidden ? spE("span", "sr", tx(k)) : sortable ? spX("button", { class: "coll__sort", type: "button", "data-sort": col }, tx(k)) : tx(k)))));
  views.clear();
  const el = spX("div", { class: "coll coll--spools", role: "table", "aria-label": tx("nav_spools") }, head, rows.map((v) => item(v)));
  SW.collection(el, { name: SECTION, total: st.total, first: 0, emptyPane: tx("spools_pane_empty") });
  el.addEventListener("click", (e) => {
    const ret = e.target.closest(".spools-return");
    if (ret) { spReturn(Number(ret.dataset.id), ret); return; }
    const pickBox = e.target.closest(".spools-pick"), allBox = e.target.closest(".spools-pickall");
    if (pickBox || allBox) {
      const ids = st.rows.map((v) => v.id);
      if (allBox) for (const id of ids) (allBox.checked ? chosen.add(id) : chosen.delete(id));
      else {
        const id = Number(pickBox.dataset.id), a = ids.indexOf(lastPick), b = ids.indexOf(id);
        const span = e.shiftKey && a >= 0 ? ids.slice(Math.min(a, b), Math.max(a, b) + 1) : [id];
        for (const x of span) (pickBox.checked ? chosen.add(x) : chosen.delete(x));
        lastPick = id;
      }
      spSync(true); return;
    }
    const lnk = e.target.closest("a.coll__title"), btn = e.target.closest(".coll__expand") || (lnk && lnk.closest(".coll__item").querySelector(".coll__expand"));
    if (!btn) return;
    if (lnk) { e.preventDefault(); btn.click(); return; }
    const id = Number(btn.getAttribute("aria-controls").replace("spool-detail-", "")), open = btn.getAttribute("aria-expanded") === "true";
    if (open && views.has(id)) views.get(id).events();
    if (open) {
      if (SW.phone()) for (const o of el.querySelectorAll('.coll__expand[aria-expanded="true"]')) if (o !== btn) { wanted.delete(Number(o.getAttribute("aria-controls").replace("spool-detail-", ""))); o.click(); }
      wanted.add(id);
    } else wanted.delete(id);
    if (/^#spools(\/\d*)?$/.test(location.hash)) history.replaceState(null, "", open ? spaddressOf(id) : spaddressOf());
  });
  return el;
}

function spHeader() {
  const meta = spE("p", "page-head__meta spools-head", spE("span", "spools-count", tx("spools_count", { count: st.total })));
  if (st.url) meta.append(spX("a", { class: "btn btn--ghost spools-link", href: st.url, target: "_blank", rel: "noopener" }, tx("spools_open_spoolman")));
  const csv = [hubCanExport("spoolman-spools") ? spCsvItem("spoolman-spools", "spools_csv_spools") : null,
    hubCanExport("spoolman-filaments") ? spCsvItem("spoolman-filaments", "spools_csv_filaments") : null].filter(Boolean);
  const more = SW.iconBtn("more", tx("spools_more_actions"), { cls: "spools-more" });
  more.dataset.pageMenu = "1";
  SW.menu(more, () => [
    ...inventoryReportItems(() => ({ q: st.q, filter: st.filter, sort: st.sort, filament_id: st.filamentId, authority: st.listAuthority, ids: [...chosen] })),
    ...(csv.length ? [{ heading: tx("spools_download_csv") }, ...csv, { separator: true }] : []),
    { label: SW.t("csv_import_menu"), icon: "upload", action: "import-csv",
      run: () => needCode(() => globalThis.SW_CSV_IMPORT && globalThis.SW_CSV_IMPORT({ kind: "spools", opener: more, onDone: () => reload() })) },
    { label: tx("inventory_epoch_title"), action: "rotate-inventory-generation", run: () => needCode(() => SW.ask({
      title: tx("inventory_epoch_title"), kind: "confirm", text: tx("inventory_epoch_explain"), confirm: tx("inventory_epoch_confirm"),
      run: async () => { await api("spools/rotate-generation", { authority: st.listAuthority, confirmed: true, code: theCode() }); await reload(); }
    })) },
    ...(S?.passphrase?.web && hubWebMenuItemHook ? [{ separator: true }, hubWebMenuItemHook()] : []),
  ], { label: tx("spools_more_actions") });
  pageHeadHook(null, spX("div", { class: "page-head__actions" }, more));
  return meta;
}

function spSync(say) {
  const el = parts.list.querySelector(".coll--spools");
  if (el) {
    for (const b of el.querySelectorAll(".spools-pick")) {
      const on = chosen.has(Number(b.dataset.id));
      b.checked = on;
      const it = b.closest(".coll__item");
      if (on) it.dataset.selected = "true"; else delete it.dataset.selected;
    }
    const some = st.rows.some((v) => chosen.has(v.id)), every = st.rows.length > 0 && st.rows.every((v) => chosen.has(v.id)), all = el.querySelector(".spools-pickall");
    all.checked = every; all.indeterminate = some && !every;
  }
  parts.sel.hidden = !chosen.size;
  parts.sel.querySelector(".spools-selcount").textContent = tx("spools_selected", { count: chosen.size });
  if (say && chosen.size) SW.announce(tx("spools_selected", { count: chosen.size }));
}

function spClear(focus) {
  chosen.clear(); lastPick = null; spSync();
  SW.announce(tx("spools_selection_cleared"));
  const all = focus && parts.list.querySelector(".spools-pickall");
  if (all) all.focus();
}

function spSelectionBar() {
  return spE("div", "spools-selbar", { role: "group", "aria-label": tx("spools_selection"), hidden: true }, spE("span", "spools-selcount"),
    SW.btn(tx("bulk_title"), { run: e => openInventoryBulk(e.currentTarget, [...chosen], st.listAuthority, reload, new Map(st.rows.map((v) => [v.id, spName(v)]))) }),
    spX("button", { class: "btn spools-print", type: "button", on: { click: () => { const ids = st.rows.filter((v) => chosen.has(v.id) && Number.isFinite(v.id)).map((v) => v.id); if (ids.length) spPrintAt(ids); } } }, tx("spools_print_labels")),
    spX("button", { class: "btn btn--ghost spools-clearsel", type: "button", on: { click: () => spClear(true) } }, tx("spools_clear_selection")));
}

const CHIPS = [["sealed", "common_sealed"], ["opened", "spool_state_opened"], ["loaded", "spools_chip_loaded"], ["low", "spools_chip_low"], ["reorder", "spools_chip_reorder"]];
const spChipText = (f, k) => (f === "checked_out" ? (st.checked == null ? tx("spools_chip_checked_out_plain") : tx("spools_chip_checked_out", { count: st.checked })) : tx(k));
function spPaintChips() {
  const group = parts.chips;
  group.replaceChildren(...(spCanCO() ? [...CHIPS.slice(0, 3), ["checked_out", "spools_chip_checked_out"], ...CHIPS.slice(3)] : CHIPS).map(([f, k]) => spX("button", {
    class: "chip spools-chip", type: "button", "aria-pressed": String(st.filter === f), "data-filter": f,
    on: { click: () => { st.filter = st.filter === f ? "" : f; for (const b of group.children) b.setAttribute("aria-pressed", String(b.dataset.filter === st.filter)); reload(); } } }, spChipText(f, k))));
}
async function spCount(mine = seq) {
  if (!spCanCO()) return;
  try {
    const r = await api("spools?filter=checked_out&limit=1");
    if (mine !== seq) return;
    st.checked = r.total;
  } catch { return; }
  if (parts && parts.chips) spPaintChips();
}
const spRecount = () => { if (st.filter === "checked_out") reload(); else spCount(); };

function spToolbar() {
  const search = SW.field({ type: "search", label: tx("spools_search"), name: "q", hint: tx("spools_search_hint"), value: st.q, onSearch: (q) => { st.q = q; reload(); } });
  parts.chips = spE("div", "spools-chips", { role: "group", "aria-label": tx("spools_filters") });
  spPaintChips();
  return spE("div", "coll__toolbar spools-toolbar", search, parts.chips);
}

function clearFilters() {
  st.q = ""; st.filter = ""; st.sort = "id_asc"; st.filamentId = null; st.authority = null;
  const inp = box && box.querySelector('input[type="search"]');
  if (inp) inp.value = "";
  if (parts && parts.chips) spPaintChips();
  reload();
}

function shoppingPanel(data) {
  const section = spE("section", "panel", spE("h3", "", tx("shopping_title")));
  const rows = data.shopping.filter(r => r.quantity === null || r.quantity > 0);
  if (rows.length) {
    section.append(spX("ul", {}, rows.map(r => spX("li", {}, tx("shopping_line", {
      name: r.name, qty: r.quantity ?? tx("common_unknown"), unit: tx(r.unit === "g" ? "shopping_grams" : "shopping_spools")
    })))));
    section.append(SW.btn(tx("shopping_export"), { run: () => needCode(async () => {
      try { await spDownloadCsv("spools/export/shopping.csv", "shopping-list.csv"); }
      catch (e) { if (e.locked) throw e; SW.toast(hubText(e.message), "bad"); }
    }) }));
  } else section.append(spE("p", "muted", tx("shopping_empty")));
  if (!data.shopping.length) return section;

  const selector = SW.field({ label: tx("shopping_product"), type: "select",
    options: data.shopping.map(r => ({ value: String(r.filament_id), label: r.name + " (#" + r.filament_id + ")" })) });
  const editor = spX("div", {});
  function edit() {
    const row = data.shopping.find(r => String(r.filament_id) === selector._control.value);
    const unit = SW.field({ label: tx("shopping_unit"), type: "select", value: row.unit,
      options: ["spools", "g"].map(u => ({ value: u, label: tx(u === "g" ? "shopping_grams" : "shopping_spools") })) });
    const field = (key, value) => SW.field({ label: tx(key), type: "number", optional: true, decimal: true,
      attrs: { type: "number", min: "0", max: "1000000000" }, value: value ?? "" });
    const target = field("shopping_target", row.target), pending = field("shopping_pending", row.pending);
    const quantity = field("shopping_override", row.override);
    const fields = [target, pending, quantity].map(f => f._control);
    function setStep() { fields.forEach(el => { el.step = unit._control.value === "g" ? "any" : "1"; }); }
    unit._control.addEventListener("change", () => { fields.forEach(el => { el.value = ""; }); setStep(); });
    setStep();
    editor.replaceChildren(spE("p", "muted", tx("shopping_stock", {
      sealed: row.sealed, opened: row.opened, grams: row.remaining_g ?? tx("common_unknown")
    })), unit, target, pending, quantity, SW.btn(tx("common_save_changes"), { run: () => {
      if (!fields.every(el => el.reportValidity())) return;
      const number = f => f._control.value === "" ? null : f._control.valueAsNumber;
      needCode(async () => {
        try {
          await api(`spools/reorder/${row.filament_id}`, { code: theCode(), authority: data.authority,
            revision: row.revision, unit: unit._control.value, target: number(target), pending: number(pending), quantity: number(quantity) });
          await reload();
        } catch (e) { if (e.locked) throw e; SW.toast(hubText(e.message), "bad"); }
      });
    } }));
  }
  selector._control.addEventListener("change", edit);
  section.append(spX("details", {}, spX("summary", {}, tx("shopping_edit")),
    selector, editor));
  edit();
  return section;
}

function paintReorder() {
  if (st.reorder && st.reorder.shopping) parts.shopping.replaceChildren(shoppingPanel(st.reorder));
  const data = st.reorder, q = st.q.trim().toLowerCase(), allItems = (data && data.items) || [];
  const items = q ? allItems.filter((r) => String(r.id).includes(q) || (r.filament || "").toLowerCase().includes(q) || (r.material || "").toLowerCase().includes(q) || (r.last_seller || "").toLowerCase().includes(q)) : allItems;
  views.clear(); chosen.clear(); spSync();
  if (!items.length) {
    parts.list.replaceChildren(q ? SW.empty({ icon: "spool", title: tx("spools_empty_filtered"), actions: [SW.btn(tx("spools_clear"), { run: clearFilters })] })
      : SW.empty({ icon: "spool", title: tx("spools_reorder_empty_title"), text: tx("spools_reorder_empty_text") }));
    parts.foot.replaceChildren(); return;
  }
  const cols = [["visual", "spools_col_colour", 1, true], ["number", "spools_col_number", 1, false, true], ["title", "spools_col_spool", 1, false, true],
    ["material", "common_field_material", 2, false, true], ["left", "spools_col_left", 1, false, true], ["stock", "spools_reorder_col_stock", 2, false, true],
    ["burn", "spools_reorder_col_burn", 3, false, true], ["days", "spools_reorder_col_days_left", 1, false, true], ["order", "spools_reorder_col_order", 2]];
  const head = spE("div", "coll__head", { role: "rowgroup" }, spE("div", "coll__row", { role: "row" },
    cols.map(([col, k, prio, hidden, sortable]) => spX("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio },
      hidden ? spE("span", "sr", tx(k)) : sortable ? spX("button", { class: "coll__sort", type: "button", "data-sort": col }, tx(k)) : tx(k)))));
  const rows = items.map((r) => {
    const left = grams(r.remaining_g);
    const stock = r.last_one ? SW.status("needs_look", { small: true, text: tx("running_low_last_one") }) : spE("span", "muted", tx("running_low_in_stock", { count: r.in_stock || 0 }));
    const burn = r.burn_rate_g_day != null ? spE("span", "mono", tx("spools_reorder_burn_rate", { grams: r.burn_rate_g_day })) : spE("span", "muted", tx("spools_reorder_burn_none"));
    const days = r.days_left != null ? spE("span", "mono", tx("spools_reorder_days_left", { days: r.days_left })) : spE("span", "muted", tx("spools_reorder_days_unknown"));
    const orderParts = [r.last_seller, r.last_price != null ? tx("spools_reorder_price", { price: r.last_price }) : null].filter(Boolean);
    const order = orderParts.length ? spE("span", "", orderParts.join(" · ")) : spE("span", "muted", tx("spools_reorder_order_none"));
    return spX("div", { class: "coll__item", role: "rowgroup", "data-id": String(r.id) }, spE("div", "coll__row", { role: "row" },
      spCell("visual", 1, SW.swatch(sphexOf({ color_hex: r.color }), {})), spCell("number", 1, spE("span", "mono", `#${r.id}`)),
      spCell("title", 1, spX("a", { class: "coll__title", href: spaddressOf(r.id) }, r.filament || tx("spools_unnamed"))),
      spCell("material", 2, key("common_field_material"), r.material || null),
      spCell("left", 1, key("spools_col_left"), left == null ? spE("span", "muted", tx("spools_not_weighed")) : spE("span", "mono", displayMass(left, g => tx("common_grams", { grams: g })))),
      spCell("stock", 2, key("spools_reorder_col_stock"), stock), spCell("burn", 3, key("spools_reorder_col_burn"), burn),
      spCell("days", 1, key("spools_reorder_col_days_left"), days), spCell("order", 2, key("spools_reorder_col_order"), order)));
  });
  const el = spX("div", { class: "coll coll--spools coll--reorder", role: "table", "aria-label": tx("spools_reorder_title") }, head, rows);
  SW.collection(el, { name: "spools-reorder", total: items.length, first: 0 });
  el.addEventListener("click", (e) => {
    const lnk = e.target.closest("a.coll__title");
    if (!lnk) return;
    e.preventDefault();
    const id = Number(lnk.closest(".coll__item").dataset.id);
    st.filter = ""; if (parts && parts.chips) spPaintChips();
    wanted.add(id);
    if (/^#spools(\/\d*)?$/.test(location.hash)) history.replaceState(null, "", spaddressOf(id));
    reload();
  });
  parts.list.replaceChildren(el);
  parts.foot.replaceChildren(spE("p", "muted spools-shown", tx("spools_reorder_note", { grams: data.threshold_g, days: data.window_days })));
}

function paint() {
  parts.head.replaceChildren(spHeader());
  parts.shopping.replaceChildren();
  if (st.filter === "reorder") { paintReorder(); return; }
  if (!st.rows.length) {
    views.clear();
    const filtered = st.q || st.filter;
    parts.list.replaceChildren(filtered
      ? SW.empty({ icon: "spool", title: st.filter === "checked_out" && !st.q ? tx("spools_empty_checked_out") : tx("spools_empty_filtered"), actions: [SW.btn(tx("spools_clear"), { run: clearFilters })] })
      : SW.empty({ icon: "spool", title: tx("spools_empty_title"), text: tx("spools_empty_text") }));
    parts.foot.replaceChildren(); chosen.clear(); spSync(); return;
  }
  parts.list.replaceChildren(table(st.rows));
  spSync(); paintFoot();
}
// The address's spool joins the rows. An emptied one is in no list, so it is counted beside the list's total.
function spAddressed(r, one) {
  st.extra = 0;
  if (!one || one.authority !== r.authority || st.rows.some((v) => v.id === one.spool.id)) return;
  st.rows.unshift(one.spool);
  if (one.spool.state === "empty") { st.extra = 1; st.total += 1; }
}
function paintFoot() {
  parts.foot.replaceChildren(spE("p", "muted spools-shown", tx("spools_shown", { shown: st.rows.length, total: st.total })),
    ...(st.more ? [SW.btn(tx("spools_show_more"), { run: (e) => more(e.currentTarget) })] : []));
}

async function reload() {
  const mine = ++seq;
  const renderedQuery = st.q, renderedFilter = st.filter;
  parts.list.setAttribute("aria-busy", "true");
  try {
    if (st.filter === "reorder") {
      const r = await api("spools/reorder");
      if (mine !== seq) return;
      Object.assign(st, { reorder: r, rows: [], total: (r.items || []).length, more: false });
      chosen.clear(); lastPick = null; paint();
      Object.assign(parts.list.dataset, { renderedQuery, renderedFilter });
      parts.list.removeAttribute("aria-busy"); SW.announce(tx("spools_count", { count: st.total }));
      return;
    }
    const at = addressId();
    const [r, one] = await Promise.all([api(queryOf(0)), at != null ? api(`spools/${at}`).catch(() => null) : null]);
    if (mine !== seq) return;
    Object.assign(st, { reorder: null, listAuthority: r.authority, next: r.offset + r.spools.length, rows: r.spools, total: r.total, more: r.has_more, url: r.spoolman_url || null, ready: true, filters: r.filters || null });
    spAddressed(r, one);
    spPaintChips(); spCount(); chosen.clear(); lastPick = null; paint();
    Object.assign(parts.list.dataset, { renderedQuery, renderedFilter });
    parts.list.removeAttribute("aria-busy"); SW.announce(tx("spools_count", { count: st.total }));
  } catch (e) { if (mine !== seq) return; parts.list.removeAttribute("aria-busy"); SW.toast(hubText(e.message), "bad"); }
}

async function more(button) {
  SW.busy(button, tx("common_working"));
  const mine = seq;
  try {
    const r = await api(queryOf(st.next));
    if (mine !== seq) return;
    if (r.authority !== st.listAuthority) return reload();
    const known = new Set(st.rows.map((v) => v.id));
    st.rows.push(...r.spools.filter((v) => !known.has(v.id)));
    Object.assign(st, { next: r.offset + r.spools.length, total: r.total + st.extra, more: r.has_more });
    const tableEl = parts.list.querySelector(".coll--spools");
    if (tableEl) for (const v of r.spools) if (!known.has(v.id)) tableEl.append(item(v));
    if (tableEl) SW.collection(tableEl, { name: SECTION, total: st.total, first: 0 });
    spSync(); parts.head.replaceChildren(spHeader()); paintFoot();
    const first = tableEl && tableEl.querySelector(`.coll__item[data-id="${r.spools[0] && r.spools[0].id}"] .coll__title`);
    if (first) first.focus({ preventScroll: true });
  } catch (e) { SW.idle(button); SW.toast(tx("spools_more_failed", { reason: hubText(e.message) }), "bad"); }
}

function region() {
  const code = /^#spools\/q\/([sl][A-Za-z0-9_-]{16})$/.exec(location.hash);
  if (code) {
    const result = spE("div", "spools", spE("p", "", tx("common_working")));
    api("spools/labels/" + code[1]).then(row => {
      result.replaceChildren(spE("h2", "", row.name || "#" + row.id),
        spE("p", "", [row.id, row.material, row.location, row.archived ? tx("adv_archived") : ""].filter(Boolean).join(" · ")));
    }).catch(e => result.replaceChildren(spE("p", "", hubText(e.message))));
    return result;
  }
  box = spE("div", "spools"); chosen.clear(); lastPick = null;
  parts = { head: spE("div", "spools-headbox"), sel: spSelectionBar(), shopping: spE("div", ""), list: spE("div", "spools-listbox"), foot: spE("div", "spools-foot") };
  const preferences = inventoryPreferences({
    current: () => ({ q: st.q, filter: st.filter, sort: st.sort, filament_id: st.filamentId, authority: st.authority }),
    apply: ({ q, filter, sort, filament_id, authority }) => {
      Object.assign(st, { q, filter, sort, filamentId: filament_id, authority: filament_id ? authority : null });
      box.querySelector('input[type="search"]').value = q;
      spPaintChips(); return reload();
    }
  });
  box.append(parts.head, spToolbar(), preferences, parts.sel, parts.shopping, parts.list, parts.foot, inventoryHealth(), inventoryAdvice());
  box.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented || !chosen.size || document.querySelector("dialog[open]") || e.target.closest("input:not([type=checkbox]), select, textarea")) return;
    spClear(false);
  });
  const L = SW.loading(parts.list, { thing: tx("nav_spools"), items: 3, onTry: () => { start(); }, title: tx("spools_error") });
  const mine = ++seq;
  async function start() {
    try {
      const at = addressId();
      const [r, one] = await Promise.all([api(queryOf(0)), at != null ? api(`spools/${at}`).catch(() => null) : null]);
      if (mine !== seq) return;
      Object.assign(st, { listAuthority: r.authority, next: r.offset + r.spools.length, rows: r.spools, total: r.total, more: r.has_more, url: r.spoolman_url || null, ready: true, filters: r.filters || null });
      spAddressed(r, one);
      if (at != null) wanted.add(at);
      // Initial ready state includes the checked-out count when supported.
      // A failed count still leaves the plain label and does not hide inventory.
      await spCount(mine);
      if (mine !== seq) return;
      L.done(); spPaintChips(); paint();
      Object.assign(parts.list.dataset, { renderedQuery: st.q, renderedFilter: st.filter });
      if (at != null) {
        const it = parts.list.querySelector(`.coll__item[data-id="${at}"]`);
        if (it) {
          if (SW.profile().detail === "sheet") it.querySelector(".coll__expand").click();       // a sheet look opens no row by itself: the link opens the sheet
          it.scrollIntoView({ block: "start" });
        }
      }
    } catch (e) { if (mine !== seq) return; L.done(SW.errorState({ title: tx("spools_error"), text: hubText(e.message), onTry: start })); }
  }
  start(); storage = null;
  return box;
}

export const spoolsTab = () => [region];
globalThis.spoolsTab = spoolsTab;
