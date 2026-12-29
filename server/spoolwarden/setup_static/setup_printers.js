// The console's Printers section: collection, rows, detail, polling, and address routing.
import { api, S, needCode, theCode, say, working, boxFor, switchedOff, hubText } from "./setup_core.js";
import { careItem } from "./setup_printer_care.js";
import { later, readRegion } from "./setup_regions.js";
import { download } from "./setup_backup.js";
import {
  PRINTERS, printerPath, hostPort, X, E, klipperOf, lockedNow, laneWord, rowKeys, keyOf, serialOfKey, serialHash,
  matchesId, addressHash, addressOf, stateWord, stateBlock, slotStrip, slotLines, testConnection, detect,
  forgetPrinter, renamePrinter, changeAddress, accessCode, apiKey, clearKey, forgetCertificate, usePrinter,
  collectReport, startMap, followMap, mapSlot, showProgress, getDrawer, openDrawer, closeDrawerAsync,
  requestClose, addressNow, openReports, manualMap, loadByHand, registerPrinterActionHooks,
} from "./setup_printers_actions.js";
import { openAdd, openAddDrawer, toolCards, clearAddonOut, registerPrintersAddHooks } from "./setup_printers_add.js";

const SW = globalThis.SW;
let live = null, pollTimer = 0, rowViews = new Map(), listEl = null, drawnLocked = false, keptLives = null, pendingScroll = null, titleOverride = null;
Object.defineProperty(globalThis, "rowViews", { get: () => rowViews, set: (v) => { rowViews = v; }, configurable: true });
const expanded = new Set(), serialToHash = new Map(), watchers = new Set();
const stateOf = (p) => (live && live[p.serial] ? live[p.serial].state : p.state);
const slotsOf = (p) => (live && live[p.serial] && live[p.serial].slots ? live[p.serial].slots.flatMap((u) => u.slots || []) : null);

const shellHooks = { refresh: async () => {}, tabNow: () => "", shellView: () => null, sectionsEl: () => null, hubWebMenuItem: null };
export function registerPrintersHooks(next) { Object.assign(shellHooks, next); }

function expandedTitle() {
  const a = addressNow(), p = a.id && !a.what && S.printers.list.find((x) => matchesId(x, a.id));
  return p ? p.name : null;
}
function setTitle(page) {
  titleOverride = page ? SW.t("shell_title", { page, hub: S.server_name }) : null;
  if (titleOverride) document.title = titleOverride;
  else if (shellHooks.shellView()) shellHooks.shellView().paint(false);
}

registerPrinterActionHooks({
  refresh: (at) => shellHooks.refresh(at), listEl: () => listEl, setTitle, expandedTitle, stateOf, slotsOf,
});
registerPrintersAddHooks({
  refresh: (at) => shellHooks.refresh(at), listEl: () => listEl, expanded, expandedTitle, setTitle, followAddress,
});

const isExtension = (p) => p.family && !["bambu", "klipper"].includes(p.family);

// The one way into an action of a row drawn while the page is locked (its serial is a stand-in, which no route knows): ask for
// the code, wait for the list the unlock reads, and run what the same printer's own row runs
const rowActs = new Map();        // serial of each row drawn now -> { p, own: action key -> what that row runs }
let sheetAgain = null;            // settles once an open sheet shows the printer's own panel in place of the locked one
const standIn = (p) => /^locked-\d+$/.test(p.serial || "");
function doorsOf(p) {
  const own = {};
  rowActs.set(p.serial, { p, own });
  return (key, run) => { own[key] = run; return standIn(p) ? () => throughDoor(p, key) : run; };
}
async function throughDoor(p, key) {
  const inSheet = !!document.querySelector("#detail-host[open]");
  let run = null;
  await needCode(async () => {
    if (globalThis._swFreshPrinters) await globalThis._swFreshPrinters();
    await sheetAgain;
    const row = [...rowActs.values()].find((r) => r.p.serial_hash === p.serial_hash && !standIn(r.p));
    run = row && row.own[key];
    const unread = boxFor("printers-unread");
    if (run) SW.result(unread, null);
    else say(unread, SW.t("printers_row_unread", { name: p.name }), false);
  });
  if (run) await run(null, inSheet);
}
async function showOwnSheet(dlg, held, hash) {
  await new Promise((done) => { dlg.addEventListener("close", () => setTimeout(done), { once: true }); dlg.close(); });
  held.remove();                  // its row is gone, so nothing took it back out of the sheet
  const p = S.printers.list.find((x) => x.serial_hash === hash && !standIn(x));
  const region = p && listEl && listEl.querySelector("#" + CSS.escape("detail-" + keyOf(p.serial)));
  if (!region) return;
  expanded.add(p.serial);
  region.dataset.wasLocked = "";
  SW.openDetail(region, { opener: listEl.querySelector(`[aria-controls="${region.id}"]`) });
}

function actionsOf(p, box) {
  // Detect asked for from a locked sheet answers in the sheet of the printer's own row
  const detectBox = (inSheet) => (inSheet ? boxFor("printer-sheet:" + p.serial) : box);
  if (isExtension(p)) return { act1: [], change1: [{ label: SW.t("common_rename"), run: () => renamePrinter(p, box) }],
    remove1: [{ label: SW.t("printers_forget"), danger: true, run: () => forgetPrinter(p, box, "bambu") }] };
  const klip = klipperOf(p), why = !klip && p.report_why, act1 = [], change1 = [], remove1 = [];
  if (!klip && !p.configured) act1.push({ label: SW.t("common_connect"), primary: true, run: () => accessCode(p, box) });
  else if (klip) {
    act1.push({ label: SW.t("printers_detect"), primary: true, run: (b, inSheet) => detect(p, detectBox(inSheet), b) }, { label: SW.t("printers_map_loading"), run: () => loadByHand(p, box) });
  } else {
    act1.push({ label: SW.t("printers_map_slots"), primary: !why, run: () => startMap(p, box) }, { label: SW.t("printers_map_loading"), run: () => loadByHand(p, box) });
  }
  change1.push({ label: SW.t("common_rename"), run: () => renamePrinter(p, box) }, { label: SW.t("printers_change_address"), run: () => changeAddress(p, box) });
  if (klip) {
    change1.push({ label: SW.t(p.api_key ? "printers_replace_key" : "printers_set_key"), run: () => apiKey(p, box) });
    if (p.api_key) change1.push({ label: SW.t("printers_clear_key"), run: () => clearKey(p, box) });
  } else if (p.configured) {
    change1.push({ label: SW.t("printers_replace_access_code"), run: () => accessCode(p, box) },
      { label: SW.t("printers_collect_report"), run: () => collectReport(p, box) }, { label: SW.t("printers_saved_reports"), run: () => openReports(p) });
    if (p.pinned) remove1.push({ label: SW.t("printers_forget_cert"), danger: true, run: () => forgetCertificate(p, box) });
  }
  remove1.push({ label: SW.t("printers_forget"), danger: true, run: () => forgetPrinter(p, box, klip ? "klipper" : "bambu") });
  return { act1, change1, remove1 };
}

const mkBtn = (a, cls) => { const b = SW.btn(a.label, { cls: cls || (a.primary ? "btn--primary" : "") }); b.addEventListener("click", () => a.run(b)); return b; };
const kv = (rows) => X("dl", { class: "kv" }, rows.map(([k, val, o = {}]) => E("div", "kv__row", E("dt", "kv__key", k),
  E("dd", "kv__value", o.node ? o.node : val == null ? E("span", "muted", SW.t("common_empty")) : E("span", o.mono ? "mono" : null, val), o.badge || null))));

function laneChoice(p, box) {
  const fs = SW.segmented({ legend: SW.t("printers_fact_lane_data"), name: "lane-" + keyOf(p.serial), value: p.lane_data || "auto", write: true, result: box, wide: false,
    options: ["auto", "on", "off"].map((m) => ({ value: m, label: laneWord(m) })),
    apply: async (mode) => { await api(printerPath(p, "lane_data"), { mode, code: theCode() }); await shellHooks.refresh(box); say(box, SW.t("printers_lane_saved", { mode: laneWord(mode) }), true); } });
  return E("div", "printers-lane", fs, E("p", "field__hint", SW.t("printers_lane_hint")));
}

function facts(p, box) {
  const hidden = lockedNow(), h_ = E("span", "muted", SW.t("common_hidden_locked"));
  if (isExtension(p)) return kv([[SW.t("printers_add_type"), p.family],
    [SW.t("printers_fact_serial"), hidden ? null : p.serial, { mono: true, node: hidden ? h_ : null }]]);
  if (klipperOf(p)) return kv([[SW.t("common_address"), hidden ? null : hostPort(p), { mono: true, node: hidden ? h_ : null }],
    [SW.t("common_moonraker_key"), null, { badge: SW.status(p.api_key ? "set" : "not_set"), node: E("span") }], [SW.t("printers_fact_lane_data"), null, { node: standIn(p) ? E("span", null, laneWord(p.lane_data || "auto")) : laneChoice(p, box) }]]);
  return kv([[SW.t("common_address"), hidden ? null : p.ip || SW.t("printers_no_address"), { mono: true, node: hidden ? h_ : null }],
    [SW.t("printers_fact_serial"), hidden ? null : p.serial, { mono: true, node: hidden ? E("span", "muted", SW.t("common_hidden_locked")) : null }],
    [SW.t("common_field_access_code"), null, { node: E("span", null, p.configured ? SW.t("common_saved_hidden") : null), badge: p.configured ? null : SW.status("not_set") }],
    [SW.t("printers_fact_certificate"), SW.t(p.pinned ? "printers_cert_pinned_short" : "printers_cert_not_pinned_short")]]);
}

function stopRowLives(keep) {
  for (const [serial, v] of rowViews) {
    if (v.live && v.live.closest("dialog[open] .detail[data-was-locked]")) continue;   // the sheet drawn after an unlock keeps its panel
    if (keep && v.live) keep.set(serial, v.live);
    else if (v.live && typeof v.live.stop === "function") v.live.stop();
    v.live = null; if (v.region) v.region._live = null;
  }
}

function detailRegion(p, box, acts, door) {
  const id = "detail-" + keyOf(p.serial), view = rowViews.get(p.serial), hasLive = typeof globalThis.printerLive === "function";
  let slotsBox = null, liveEl = null;
  if (hasLive) { liveEl = (keptLives && keptLives.get(p.serial)) || globalThis.printerLive(p); if (keptLives) keptLives.delete(p.serial); view.live = liveEl; }
  else { slotsBox = E("div", "printers-slots"); slotsBox.append(slotLines(p)); view.detailSlots = slotsBox; }
  const back = SW.iconBtn("chevron", SW.t("detail_back", { name: SW.t("nav_printers") }), { cls: "detail__back" });
  const close = SW.iconBtn("close", SW.t("detail_close", { name: p.name }), { cls: "detail__close" });
  const sheet = SW.profile().detail === "sheet", testBox = sheet ? boxFor("printer-sheet:" + p.serial) : box;
  const testBtn = isExtension(p) ? null : SW.btn(SW.t("printers_test"), { cls: sheet ? "" : "panes-only", action: "test-connection", name: SW.t("printers_test_name", { name: p.name }) });
  if (testBtn) { const test = door("test-detail", (b) => testConnection(p, testBox, b)); testBtn.addEventListener("click", () => test(testBtn)); }
  const firstSection = hasLive ? E("div", "detail__section", liveEl, facts(p, box))
    : E("div", "detail__section", E("h3", "detail__heading", SW.t(klipperOf(p) ? "printers_slots_tool" : "printers_slots_ams")), slotsBox, facts(p, box));
  const region = X("section", { class: "detail", id, "aria-labelledby": id + "-title", hidden: !expanded.has(p.serial) },
    E("header", "detail__head", back, X("h2", { class: "detail__title", id: id + "-title", tabindex: "-1", text: p.name }), view.detailStatus = E("span", null, stateBlock(p)[0]), close),
    E("div", "detail__body", firstSection, E("div", "detail__section",
      E("h3", "detail__heading", SW.t("printers_group_actions")), E("div", "actions", [testBtn, ...acts.act1.map((a) => mkBtn(a))]), sheet ? testBox : null,
      E("h3", "detail__heading", SW.t("printers_group_change")), E("div", "actions actions--list", acts.change1.map((a) => mkBtn(a, "btn--ghost"))),
      E("div", "detail__remove", E("h3", "detail__heading", SW.t("printers_group_remove")), E("div", "actions", acts.remove1.map((a) => mkBtn(a, "btn--danger")))))));
  if (standIn(p)) region._standIn = p.serial_hash;       // an open sheet of it is drawn again after the unlock
  if (hasLive) {
    region._live = liveEl; view.region = region;
    const liveObs = new MutationObserver(() => {
      if (!region.hidden && !region._live && typeof globalThis.printerLive === "function") {
        const fresh = globalThis.printerLive(p), prev = firstSection.firstElementChild;
        if (prev && prev.classList && prev.classList.contains("plive")) prev.replaceWith(fresh); else firstSection.prepend(fresh);
        region._live = fresh; if (rowViews.get(p.serial) === view) view.live = fresh;
      }
    });
    liveObs.observe(region, { attributes: true, attributeFilter: ["hidden"] }); watchers.add(liveObs);
  }
  region.addEventListener("sw:detail-close", () => {
    if (region._live && typeof region._live.stop === "function") region._live.stop();
    region._live = null; if (rowViews.get(p.serial) === view) view.live = null;
    expanded.delete(p.serial);
    if (!getDrawer() && location.hash === addressHash(p)) history.replaceState(null, "", "#printers");
    setTitle(expandedTitle());
  });
  return region;
}

const tagOf = (p) => isExtension(p) ? E("span", "printers-tag", p.family) : (S.printers.bambu && S.printers.klipper ? E("span", "printers-tag", SW.t(klipperOf(p) ? "common_klipper" : "common_bambu_lab")) : null);
function addressCell(p) {
  if (lockedNow()) return [E("span", "muted", SW.t("common_hidden_locked"))];
  const sub = klipperOf(p) ? SW.t("printers_moonraker") : p.serial ? SW.t("printers_serial_line", { serial: p.serial }) : null;
  return [p.ip || p.host ? E("span", "mono", addressOf(p)) : E("span", "muted", SW.t("printers_no_address")), sub ? E("span", "coll__sub", sub) : null];
}
function connectionCell(p) {
  if (isExtension(p)) return [E("span", "muted", p.family)];
  if (klipperOf(p)) return [E("span", null, SW.t("common_moonraker_key"), " ", SW.status(p.api_key ? "set" : "not_set", { small: true })), E("span", "coll__sub", SW.t("printers_lane_data_line", { mode: laneWord(p.lane_data || "auto") }))];
  const mapped = live && live[p.serial] && live[p.serial].mapped;
  return [E("span", null, SW.t(p.pinned ? "printers_cert_pinned" : "printers_cert_not_pinned")), mapped ? E("span", "coll__sub", SW.t("printers_slots_mapped")) : null];
}
function setCell(c, ...kids) {
  if (c.contains(document.activeElement)) return;
  const k = c.querySelector(":scope > .coll__key");
  c.replaceChildren(...(k ? [k] : []), ...kids.flat().filter(Boolean));
}
function watchNote(row, slots, shown) {
  const sync = () => { row.hidden = !shown(); };
  sync();
  const o = new MutationObserver(sync);
  for (const s of slots) o.observe(s, { attributes: true, attributeFilter: ["data-state"] });
  watchers.add(o);
}
function noteRow(p, box, door) {
  const why = !klipperOf(p) && p.configured ? p.report_why : "";
  const problem = why ? E("div", "printers-problem", E("span", "status status--warn", SW.shape("s-triangle"), SW.t("printers_needs_look", { reason: why.replace(/\.$/, "") })),
    SW.btn(SW.t("printers_collect_report"), { cls: "btn--primary", name: SW.t("printers_collect_name", { name: p.name }), run: door("problem-report", () => collectReport(p, box)) })) : null;
  const prog = mapSlot(p); showProgress(p);
  const row = E("div", "coll__row coll__row--note", { role: "row" }, X("div", { class: "coll__cell", role: "cell", "aria-colspan": 7 }, problem, prog, box));
  watchNote(row, [box, prog], () => !!(why || box.dataset.state || prog.dataset.state));
  return row;
}
const menuItem = (a) => ({ label: a.label, danger: a.danger, run: () => a.run(null) });

function printerItem(p) {
  const box = boxFor("printer:" + p.serial), acts = actionsOf(p, box), id = "detail-" + keyOf(p.serial), open = expanded.has(p.serial) && SW.profile().detail !== "sheet";
  rowViews.set(p.serial, {});
  const view = rowViews.get(p.serial);
  if (p.mapping) followMap(p, box);
  const door = doorsOf(p), wrap = (list) => list.map((a) => ({ ...a, run: door(a.label, a.run) }));
  for (const k of ["act1", "change1", "remove1"]) acts[k] = wrap(acts[k]);
  const care = wrap([careItem(p)])[0];
  const test = isExtension(p) ? null : SW.btn([E("span", "printers-long", SW.t("printers_test")), E("span", "printers-short", SW.t("printers_test_short"))], { name: SW.t("printers_test_name", { name: p.name }) });
  if (test) { const run = door("test", (b, inSheet) => testConnection(p, inSheet ? boxFor("printer-sheet:" + p.serial) : box, b)); test.addEventListener("click", () => run(test)); }
  const more = SW.iconBtn("more", SW.t("common_more_actions_for", { name: p.name }), {});
  SW.menu(more, () => [care, ...acts.act1.map(menuItem), { separator: true }, ...acts.change1.map(menuItem), { separator: true }, ...acts.remove1.map(menuItem)].filter((it, i, all) => !(it.separator && (i === 0 || all[i - 1].separator))), { label: SW.t("common_actions_for", { name: p.name }) });
  const expand = X("button", { class: "btn btn--ghost btn--icon coll__expand", type: "button", "aria-expanded": String(open), "aria-controls": id, "aria-label": SW.t("detail_for", { name: p.name }) }, SW.icon("chevron"), E("span", "printers-expand__label", SW.t("common_details")));
  const st = E("div", "printers-state"), sl = E("div", "printers-slots-cell");
  st.replaceChildren(...stateBlock(p).filter(Boolean)); sl.replaceChildren(...slotStrip(p));
  const cells = {
    title: X("div", { class: "coll__cell", role: "cell", "data-col": "title", "data-prio": 1, "data-sort": p.name }, X("a", { class: "coll__title", href: addressHash(p), text: p.name }), tagOf(p), p.model_name || p.model ? E("span", "coll__sub", p.model_name || p.model) : null),
    address: X("div", { class: "coll__cell", role: "cell", "data-col": "address", "data-prio": 3, "data-sort": lockedNow() ? "" : addressOf(p) }, E("span", "coll__key", { "aria-hidden": "true" }, SW.t("common_address")), addressCell(p)),
    status: X("div", { class: "coll__cell", role: "cell", "data-col": "status", "data-prio": 1, "data-sort": stateWord(p) }, st),
    slots: X("div", { class: "coll__cell", role: "cell", "data-col": "slots", "data-prio": 1 }, E("span", "coll__key", { "aria-hidden": "true" }, SW.t("printers_col_slots")), sl),
    connection: X("div", { class: "coll__cell", role: "cell", "data-col": "connection", "data-prio": 3 }, E("span", "coll__key", { "aria-hidden": "true" }, SW.t("printers_col_connection")), connectionCell(p)),
  };
  Object.assign(view, { p, statusEl: st, slotsEl: sl, statusCell: cells.status, addressCell: cells.address, connectionCell: cells.connection });
  const detail = detailRegion(p, box, acts, door);
  return X("div", { class: "coll__item", role: "rowgroup", "data-id": keyOf(p.serial) },
    E("div", "coll__row", { role: "row" }, X("div", { class: "coll__cell", role: "cell", "data-col": "expand" }, expand), cells.title, cells.address, cells.status, cells.slots, cells.connection,
      X("div", { class: "coll__cell", role: "cell", "data-col": "actions" }, E("div", "actions", test, more))),
    noteRow(p, box, door), E("div", "coll__row coll__row--detail", { role: "row", hidden: !open }, X("div", { class: "coll__cell", role: "cell", "aria-colspan": 7 }, detail)));
}

function foundItem(p) {
  const box = boxFor("printer:" + p.serial), door = doorsOf(p);
  const test = SW.btn([E("span", "printers-long", SW.t("printers_test")), E("span", "printers-short", SW.t("printers_test_short"))], { name: SW.t("printers_test_name", { name: p.name }) });
  const tested = door("test", (b) => testConnection(p, box, b));
  test.addEventListener("click", () => tested(test));
  const row = E("div", "coll__row", { role: "row" }, X("div", { class: "coll__cell", role: "cell", "data-col": "expand" }),
    X("div", { class: "coll__cell", role: "cell", "data-col": "title", "data-prio": 1 }, E("span", "coll__title-text", p.name), tagOf(p)),
    X("div", { class: "coll__cell", role: "cell", "data-col": "address", "data-prio": 3 }, E("span", "coll__key", { "aria-hidden": "true" }, SW.t("common_address")),
      lockedNow() ? E("span", "muted", SW.t("common_hidden_locked")) : [E("span", "mono", hostPort(p)), E("span", "coll__sub", SW.t("printers_moonraker"))]),
    X("div", { class: "coll__cell", role: "cell", "data-col": "status", "data-prio": 1 }, E("div", "printers-state", SW.status("not_configured"))),
    X("div", { class: "coll__cell", role: "cell", "data-col": "slots", "data-prio": 1 }), X("div", { class: "coll__cell", role: "cell", "data-col": "connection", "data-prio": 3 }),
    X("div", { class: "coll__cell", role: "cell", "data-col": "actions" }, E("div", "actions",
      SW.btn(SW.t("printers_use"), { cls: "btn--primary", name: SW.t("printers_use_name", { name: p.name }), run: door("use", () => usePrinter(p, box)) }), test,
      SW.btn(SW.t("common_dismiss"), { cls: "btn--ghost", name: SW.t("printers_dismiss_name", { name: p.name }), run: door("dismiss", () => forgetPrinter(p, box, "dismiss")) }))));
  const note = E("div", "coll__row coll__row--note", { role: "row" }, X("div", { class: "coll__cell", role: "cell", "aria-colspan": 7 }, box));
  watchNote(note, [box], () => !!box.dataset.state);
  return X("div", { class: "coll__item", role: "rowgroup", "data-id": keyOf(p.serial), data: { state: "off" } }, row, note);
}

const COLUMNS = [["expand", "common_details", 0, true], ["title", "printers_col_printer", 1], ["address", "common_address", 3], ["status", "common_field_state", 1],
  ["slots", "printers_col_slots", 1], ["connection", "printers_col_connection", 3], ["actions", "common_actions", 1, true]];

function printerTable(found, configured) {
  const head = E("div", "coll__head", { role: "rowgroup" }, E("div", "coll__row", { role: "row" }, COLUMNS.map(([col, key, prio, hiddenName]) => {
    const label = SW.t(key);
    return X("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio || null },
      hiddenName ? E("span", "sr", label) : ["title", "address", "status"].includes(col) ? X("button", { class: "coll__sort", type: "button", "data-sort": col }, label, SW.icon("chevron", "icon--s")) : label);
  })));
  const group = found.length ? E("div", "printers-found", E("div", "coll__item", { role: "rowgroup" }, E("div", "coll__row", { role: "row" },
    X("div", { class: "coll__cell", role: "cell", "aria-colspan": 7 }, E("strong", null, SW.t("printers_found_group"))))), found.map(foundItem)) : null;
  const table = X("div", { class: "coll coll--printers", role: "table", "aria-label": SW.t("nav_printers") }, head, configured.map(printerItem), group);
  SW.collection(table, { name: "printers", sort: "title:ascending", emptyPane: SW.t("printers_pane_empty") });
  if (group) table.append(group);
  table.addEventListener("click", (e) => {
    const t = e.target.closest(".coll__sort");
    if (t && group) queueMicrotask(() => table.append(group));
    const lnk = e.target.closest("a.coll__title"), btn = e.target.closest(".coll__expand") || (lnk && lnk.closest(".coll__item").querySelector(".coll__expand"));
    if (!btn) return;
    if (lnk) { e.preventDefault(); btn.click(); return; }
    const serialOf = (b) => serialOfKey(b.getAttribute("aria-controls").replace(/^detail-/, "")), id = serialOf(btn), open = btn.getAttribute("aria-expanded") === "true";
    if (open) { if (SW.phone()) for (const o of table.querySelectorAll('.coll__expand[aria-expanded="true"]')) if (o !== btn) { expanded.delete(serialOf(o)); o.click(); } expanded.add(id); } else expanded.delete(id);
    const rowP = S.printers.list.find((x) => x.serial === id) || { serial: id };
    if (!getDrawer() && /^#printers(\/[^/]*)?$/.test(location.hash) && (open ? !matchesId(rowP, addressNow().id) : matchesId(rowP, addressNow().id))) history.replaceState(null, "", open ? addressHash({ serial: id }) : "#printers");
    setTitle(expandedTitle());
  });
  return table;
}

new MutationObserver(() => { if (titleOverride && shellHooks.tabNow() === PRINTERS && document.title !== titleOverride) document.title = titleOverride; })
  .observe(document.querySelector("title") || document.head, { childList: true, characterData: true, subtree: true });
globalThis.addEventListener("hashchange", () => { if (shellHooks.tabNow() !== PRINTERS) { stopRowLives(); titleOverride = null; clearAddonOut(); } });

function printersMeta(list, found) {
  const on = list.filter((p) => p.configured), up = on.filter((p) => ["connected", "unknown_model"].includes(stateOf(p))).length;
  return E("p", "page-head__meta printers-meta", [E("span", null, SW.t("printers_meta_total", { count: on.length })),
    on.length ? SW.status("connected", { text: SW.t("printers_meta_connected", { count: up }) }) : null,
    on.length - up > 0 ? SW.status("offline", { text: SW.t("printers_meta_offline", { count: on.length - up }) }) : null,
    found.length ? SW.status("note", { text: SW.t("printers_meta_found", { count: found.length }) }) : null].filter(Boolean));
}
function goTo(make) {
  const sec = shellHooks.sectionsEl(), r = sec && [...sec.children].find((x) => x._make === make);
  if (!r) return;
  r.scrollIntoView({ block: "start", behavior: "smooth" });
  const f = r.querySelector("input, select"); if (f) f.focus({ preventScroll: true });
}
function printersMenu() {
  const label = SW.t("common_page_actions"), more = SW.iconBtn("more", label, {}), result = boxFor("printers-export"), downloadCSV = SW.t("common_download_csv");
  let pending = false;
  SW.menu(more, [
    ...(S.passphrase.web && shellHooks.hubWebMenuItem ? [shellHooks.hubWebMenuItem()] : []),
    { label: downloadCSV, run: async () => {
      if (pending) return;
      pending = true;
      try { await SW.guard(downloadCSV.toLowerCase(), async () => {
        working(result, SW.t("common_file_preparing"));
        try { await download("export/printers.csv", undefined, "printers.csv", theCode()); } catch (e) {
          if (e.locked) throw e; say(result, hubText(e.message), false); return;
        } finally { if (result.dataset.state === "run") SW.result(result, null); }
      }); } finally { pending = false; }
    } },
  ], { label });
  return more;
}
function header(found) {
  const P = S.printers, find = P.klipper ? SW.btn(SW.t("printers_find"), { run: () => goTo(toolCards) }) : null;
  return E("div", "printers-head", printersMeta(P.list, found), E("div", "page-head__actions", find, SW.btn([SW.icon("plus", "icon--s"), SW.t("printers_add")], { cls: "btn--primary", run: () => openAdd() }), printersMenu()));
}
function drawList(body, keepLive = false) {
  keptLives = keepLive ? new Map() : null;
  try { drawListNow(body); } finally { if (keptLives) for (const l of keptLives.values()) if (typeof l.stop === "function") l.stop(); keptLives = null; }
}
function drawListNow(body) {
  const P = S.printers, found = P.list.filter((p) => klipperOf(p) && !p.configured), configured = P.list.filter((p) => !(klipperOf(p) && !p.configured));
  for (const p of P.list) if (p.serial_hash) serialToHash.set(p.serial, p.serial_hash);
  stopRowLives(keptLives); rowViews = new Map(); rowActs.clear();
  for (const o of watchers) o.disconnect();
  watchers.clear(); body._drawn = true; drawnLocked = lockedNow();
  if (!P.list.length) {
    body.replaceChildren(E("div", "printers-head", E("div", "page-head__actions", printersMenu())), boxFor("printers-unread"), boxFor("printers-export"),
      SW.empty({ icon: "printer", title: SW.t("printers_empty_title"), text: [P.bambu ? SW.t("printers_empty_bambu") : null, P.klipper ? SW.t("printers_empty_klipper") : null].filter(Boolean).join(" "),
        level: 2, actions: [SW.btn(SW.t("printers_add"), { cls: "btn--primary", run: () => openAdd() }), P.klipper ? SW.btn(SW.t("printers_find"), { run: () => goTo(toolCards) }) : null].filter(Boolean) }));
    return;
  }
  body.replaceChildren(header(found), boxFor("printers-unread"), boxFor("printers-export"), printerTable(found, configured));
  if (pendingScroll) { const it = body.querySelector(`.coll__item[data-id="${CSS.escape(rowKeys.get(pendingScroll) || "")}"]`); pendingScroll = null; if (it) it.scrollIntoView({ block: "start" }); }
}
function paintLive(body, r) {
  const ids = (list) => list.map((p) => p.serial).sort().join();
  live = Object.fromEntries(r.printers.map((p) => [p.serial, p]));
  if (!body._drawn) { drawList(body); return; }
  if (ids(r.printers) !== ids(S.printers.list)) { shellHooks.refresh(body); return; }
  for (const v of rowViews.values()) {
    const p = v.p;
    if (v.statusEl.isConnected) { v.statusEl.replaceChildren(...stateBlock(p).filter(Boolean)); v.statusCell.dataset.sort = stateWord(p); }
    if (v.slotsEl.isConnected) v.slotsEl.replaceChildren(...slotStrip(p));
    if (v.detailSlots && !v.detailSlots.contains(document.activeElement)) v.detailSlots.replaceChildren(slotLines(p));
    if (v.detailStatus) v.detailStatus.replaceChildren(stateBlock(p)[0]);
    setCell(v.connectionCell, E("span", "coll__key", { "aria-hidden": "true" }, SW.t("printers_col_connection")), connectionCell(p));
  }
  const meta = body.querySelector(".printers-meta");
  if (meta) meta.replaceWith(printersMeta(S.printers.list, S.printers.list.filter((p) => klipperOf(p) && !p.configured)));
}
function readPrinterStates() {
  const signedIn = !!(S && (S.enterprise_user || (S.enterprise && S.enterprise.user)));
  if (!signedIn && SW.lock && SW.lock.state !== "locked" && theCode()) {
    return api("printers/states", { code: theCode() }).catch((e) => { if (e && e.locked) { SW.setLock("locked"); return api("printers/states"); } throw e; });
  }
  return api("printers/states");
}
function printersList() {
  const body = E("div", "printers-list"); listEl = body;
  if (live) { body._loaded = true; drawList(body); }
  later(readRegion(body, PRINTERS, () => readPrinterStates(), (r) => paintLive(body, r)));
  return body;
}
function poll() {
  clearTimeout(pollTimer);
  if (shellHooks.tabNow() !== PRINTERS) return;
  pollTimer = setTimeout(async () => {
    if (shellHooks.tabNow() !== PRINTERS) return;
    if (!document.hidden && listEl && listEl.isConnected) { try { paintLive(listEl, await readPrinterStates()); } catch { /* next read tells */ } }
    poll();
  }, 10000);
}
document.addEventListener("sw:lock", () => { if (shellHooks.tabNow() === PRINTERS && listEl && listEl.isConnected && listEl._drawn && lockedNow() !== drawnLocked) drawList(listEl, true); });
document.addEventListener("sw:state-printers", () => {
  if (shellHooks.tabNow() !== PRINTERS || !listEl || !listEl.isConnected || !listEl._drawn) return;
  const hashes = new Set();
  for (const s of expanded) { if (serialToHash.has(s)) hashes.add(serialToHash.get(s)); hashes.add(serialHash(s)); }
  for (const p of S.printers.list) { if (!expanded.has(p.serial) && ((p.serial_hash && (expanded.has(p.serial_hash) || hashes.has(p.serial_hash))) || [...expanded].some((s) => matchesId(p, s)))) expanded.add(p.serial); }
  const held = document.querySelector("#detail-host[open] > .detail:not([hidden])");
  drawList(listEl, true);
  if (held && held._standIn) sheetAgain = showOwnSheet(held.closest("dialog"), held, held._standIn);
  readPrinterStates().then((r) => paintLive(listEl, r), () => {});
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden || shellHooks.tabNow() !== PRINTERS || !listEl || !listEl.isConnected) return;
  readPrinterStates().then((r) => paintLive(listEl, r), () => {}); poll();
});

function familyNote() {
  const P = S.printers;
  if (P.bambu && P.klipper) return null;
  return E("p", "muted printers-note", SW.t(P.bambu ? "printers_klipper_off" : "printers_bambu_off"), " ", X("a", { href: "#features", text: SW.t("common_open_features") }));
}
async function followAddress() {
  if (S.printers_redacted && !lockedNow() && globalThis._swFreshPrinters?.()) await globalThis._swFreshPrinters();
  const a = addressNow(), wantsMap = !a.id && a.what === "map", p = wantsMap ? S.printers.list.find((x) => x.configured && !isExtension(x)) : a.id && S.printers.list.find((x) => matchesId(x, a.id)), wantsAdd = a.id === "add";
  if (p) {
    expanded.add(p.serial);
    const it = listEl && listEl.querySelector(`.coll__item[data-id="${CSS.escape(keyOf(p.serial))}"]`), x = it && it.querySelector(".coll__expand"), reg = document.getElementById("detail-" + keyOf(p.serial));
    if (SW.profile().detail === "sheet" && !a.what && !getDrawer() && reg && !reg.closest("dialog")) SW.openDetail(reg, { opener: x || it, focusTitle: true });
    else if (x && x.getAttribute("aria-expanded") !== "true") x.click();
    if (it && !a.what && !getDrawer()) it.scrollIntoView({ block: "start" });
  } else { const openDlg = document.querySelector("#detail-host .detail"); if (openDlg) SW.closeDetail(openDlg); }
  const d = getDrawer();
  if (d && !(wantsAdd && d.kind === "add") && (!p || a.what !== d.kind || p.serial !== d.serial)) {
    if (d.running() || d.busy() || d.dirty()) { history.pushState(null, "", d.address); requestClose(); return; }
    await closeDrawerAsync();
  }
  if (wantsAdd) { if (!getDrawer()) openAddDrawer(document.activeElement); return; }
  if (p && isExtension(p) && a.what) { history.replaceState(null, "", addressHash(p)); return; }
  if (wantsMap && shellHooks.tabNow() === PRINTERS) {
    history.replaceState(null, "", p ? addressHash(p) : "#printers/add");
    if (!p) { openAddDrawer(document.activeElement); return; }
    const box = boxFor("printer:" + p.serial);
    return klipperOf(p) ? manualMap(p, box, false).catch((e) => say(box, hubText(e.message), false)) : startMap(p, box);
  }
  if (a.id === "find") { goTo(toolCards); return; }
  if (p && a.what === "load-map" && !getDrawer() && p.configured) manualMap(p, boxFor("printer:" + p.serial), false).catch(() => {});
  else if (p && a.what === "reports" && !getDrawer() && !klipperOf(p)) openReports(p);
  else if (!getDrawer()) setTitle(expandedTitle());
}
export function printersTab() {
  const P = S.printers; clearTimeout(pollTimer); stopRowLives();
  if (!P.on) return [() => switchedOff("printers")];
  const a = addressNow();
  if (a.id && a.id !== "add" && a.id !== "find") {
    const matched = P.list.find((x) => matchesId(x, a.id)), target = matched ? matched.serial : a.id;
    expanded.add(target); pendingScroll = a.what ? null : target;
  }
  poll(); setTimeout(followAddress);
  return [printersList, toolCards, familyNote];
}
