// The Recently added section: list of spool additions, filtering, CSV export, and record routing.
import { h, api, S, hubError, needCode, theCode, boxes, hubText } from "./setup_core.js";
import { later, fill, readRegion } from "./setup_regions.js";
import { hubCanExport } from "./setup_history.js";
import { corrSaved, corrMeta } from "./setup_corrections.js";
import { REC_STATE, histPath, recPhoto, recTime, recLabel, recNames, recSource, setRecentViewRef, recDraw } from "./setup_intake_record.js";

const SW = globalThis.SW;
const REC_LEVELS = ["low", "not_rated", "medium", "not_on_label"];
const REC_PAGE = 50, REC_PICK = "select";
let recentFilter = "all", recentAt = null, recentView = null, recLabelSize = "62x29", recLastPick = null;
const recChosen = new Set();
const recentViewRef = { get current() { return recentView; } };
setRecentViewRef(recentViewRef);

let pageHeadHook = () => {}, hubWebMenuItemHook = null, pageTitleGetter = () => null;
export function registerIntakeHooks({ pageHead, hubWebMenuItem, pageTitle }) {
  if (pageHead) pageHeadHook = pageHead;
  if (hubWebMenuItem) hubWebMenuItemHook = hubWebMenuItem;
  if (pageTitle) pageTitleGetter = pageTitle;
}

const recentMedia = new Promise((done) => {
  const css = h("link", { rel: "stylesheet", href: "/setup/shared/components-media.css" });
  css.addEventListener("load", done); css.addEventListener("error", done);
  document.head.append(css);
});

const recSpools = (ids) => SW.t("recent_spool_label", { count: ids.length, ids: ids.join(", ") });
const recToCheck = (r) => !!(r.confidence && (r.confidence.low.length || r.confidence.medium.length));
const recSize = (n) => SW.t(n >= 1048576 ? "recent_size_mb" : "recent_size_kb", { value: n >= 1048576 ? (n / 1048576).toFixed(1) : Math.ceil(n / 1024) });
const recAddress = () => {
  const m = location.hash.slice(1).match(/^recent(?:\/([^/?]+))?(?:\?(.*))?$/);
  return { id: m && m[1] ? decodeURIComponent(m[1]) : null, page: Math.max(1, Number(new URLSearchParams((m && m[2]) || "").get("page")) || 1) };
};

const REC_STUB = { recent_download_csv: "Download as CSV", recent_csv_failed: "Could not download the file: {reason}", recent_print_labels: "Print labels", common_clear_filter: "Clear filter" };
const recT = (key, vars) => {
  const v = SW.t(key, vars);
  return v !== key || !(key in REC_STUB) ? v : REC_STUB[key].replace(/\{([a-z]+)\}/g, (m, n) => (vars && vars[n] != null ? String(vars[n]) : m));
};

async function recDownloadCsv(set, fallback) {
  const sent = SW.heldGrant();
  const r = await fetch(`/setup/api/export/${set}.csv`, { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
  const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(await r.blob());
  const a = h("a", { href: url, download: m ? m[1] : fallback });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

const REC_LABEL_SIZES = [["62x29", "labels_size_62x29"], ["50x30", "labels_size_50x30"], ["a4-63x34", "labels_size_a4_63x34"], ["a4-70x37", "labels_size_a4_70x37"], ["letter-66x25", "labels_size_letter_66x25"]];
const recPrintAt = (ids, size = recLabelSize) => globalThis.open(`/setup/api/labels?${new URLSearchParams({ ids: ids.join(","), size })}`, "_blank", "noopener");

function recSizePicker() {
  const field = SW.field({ type: "select", label: SW.t("labels_size"), name: "recent-label-size", value: recLabelSize,
    options: REC_LABEL_SIZES.map(([value, key]) => ({ value, label: SW.t(key) })) });
  field._control.addEventListener("change", (e) => { recLabelSize = e.target.value; });
  return field;
}

function recListMore() {
  const canCsv = hubCanExport("recent"), canWeb = !!S?.passphrase?.web;
  if (!canCsv && !canWeb) return null;
  const more = SW.iconBtn("more", SW.t("common_more_actions_for", { name: SW.t("nav_recently_added") }), { cls: "recent-listmore" });
  more.dataset.pageMenu = "1";
  SW.menu(more, () => {
    const items = [];
    if (hubCanExport("recent")) items.push({ label: recT("recent_download_csv"), icon: "download", action: "download-csv",
      run: () => needCode(async () => { try { await recDownloadCsv("recent", "recent.csv"); } catch (e) { if (e.locked) throw e; SW.toast(recT("recent_csv_failed", { reason: hubText(e.message) }), "bad"); } }) });
    if (S?.passphrase?.web && hubWebMenuItemHook) { if (items.length) items.push({ separator: true }); items.push(hubWebMenuItemHook()); }
    return items;
  }, { label: SW.t("common_actions_for", { name: SW.t("nav_recently_added") }) });
  return more;
}

function recSelectedSpoolIds(records) {
  const seen = new Set(), ids = [];
  for (const r of records) {
    if (!recChosen.has(r.id)) continue;
    for (const s of r.spools || []) if (Number.isInteger(s.spool_id) && !seen.has(s.spool_id)) { seen.add(s.spool_id); ids.push(s.spool_id); }
  }
  return ids;
}

function recStyleCheck(c) {
  c.style.minWidth = "44px"; c.style.minHeight = "44px"; c.style.justifyContent = "center";
  c._control.style.width = "18px"; c._control.style.flex = "none";
  return c;
}

function recThumb(r) {
  if (!r.photos) return h("span", { class: "thumb thumb--none" }, SW.icon("camera", "icon--s"), h("span", { class: "sr" }, SW.t("photo_none")));
  return h("span", { class: "thumb" }, h("img", { class: "thumb__img", src: recPhoto(r.id, 1), alt: "", width: 44, height: 44, loading: "lazy" }),
    r.photos > 1 ? h("span", { class: "thumb__count mono", "aria-hidden": "true" }, r.photos) : null);
}

function recSummary(r) {
  const c = r.confidence;
  if (c === undefined) return null;
  if (c === null) return h("span", { class: "muted" }, SW.t("confidence_not_read_short"));
  if (c.level === "high") return SW.status("high", { small: true });
  const parts = REC_LEVELS.map((lv) => {
    const fields = (c[lv] || []).map(recLabel).join(", ");
    if (lv === "not_rated") return c.level === "not_rated" || r.confidence_rated === false ? h("span", { class: "muted" }, SW.t("recent_confidence_not_rated")) : null;
    if (!fields) return null;
    return SW.status(lv, { small: true, text: SW.t("confidence_summary_" + lv, { fields }) });
  }).filter(Boolean);
  return h("p", { class: "confidence__summary" }, parts.flatMap((p, i) => (i ? [" · ", p] : [p])));
}

function recRow(r) {
  const cell = (col, key, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": { added: 2, spool: 3, confidence: 2 }[col] || 1,
    "data-sort": col === "added" ? r.at : col === "title" ? (names || "").toLowerCase() : undefined }, key ? h("span", { class: "coll__key", "aria-hidden": "true" }, key) : null, ...kids);
  const ids = r.spools.map((s) => s.spool_id), names = recNames(r.spools);
  const pick = recStyleCheck(SW.check({ label: SW.t("recent_select_name", { name: names || SW.t("recent_no_spools") }), sr: true, checked: recChosen.has(r.id) }));
  pick._control.classList.add("recent-pick"); pick._control.dataset.id = r.id;
  const selCell = cell(REC_PICK, null, pick);
  selCell.style.width = "auto"; selCell.style.flex = "none";
  return h("div", { class: "coll__item", role: "rowgroup", "data-id": r.id }, h("div", { class: "coll__row", role: "row" },
    selCell, cell("visual", null, recThumb(r)),
    cell("title", null, h("a", { class: "coll__title" + (names ? "" : " muted"), href: "#recent/" + encodeURIComponent(r.id) }, names || SW.t("recent_no_spools")),
      r.spools.length > 1 ? [" ", h("span", { class: "mono" }, SW.t("recent_times", { count: r.spools.length }))] : null,
      h("span", { class: "coll__sub muted" }, recSource(r))),
    cell("added", SW.t("recent_col_added"), h("span", { class: "mono" }, recTime(r.at))),
    cell("status", null, SW.status(REC_STATE[r.state] || "as_detected", { text: REC_STATE[r.state] ? null : r.state })),
    cell("spool", SW.t("recent_col_spool"), ids.length ? h("span", { class: "mono" }, recSpools(ids)) : h("span", { class: "muted" }, SW.t("common_none"))),
    cell("confidence", SW.t("recent_col_confidence"), recSummary(r)),
    cell("go", null, SW.icon("chevron", "icon--s"))));
}

function recCollection(recs, paged, getIds, syncSel) {
  const head = (col, kids, o = {}) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": o.prio, "aria-sort": o.sort }, kids);
  const sorter = (col, name) => (paged ? name : h("button", { class: "coll__sort", type: "button", "data-sort": col }, name, SW.icon("chevron", "icon--s")));
  const all = recStyleCheck(SW.check({ label: SW.t("recent_select_all"), sr: true }));
  all._control.classList.add("recent-pickall");
  const el = h("div", { class: "coll coll--recent", role: "table", "aria-label": SW.t("nav_recently_added") },
    h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" },
      head(REC_PICK, all), head("visual", SW.t("recent_col_photo")), head("title", sorter("title", SW.t("recent_col_filament"))),
      head("added", sorter("added", SW.t("recent_col_added")), { prio: 2 }), head("status", SW.t("common_field_state")),
      head("spool", SW.t("recent_col_spool"), { prio: 3 }), head("confidence", SW.t("recent_col_confidence"), { prio: 2 }),
      head("go", h("span", { class: "sr" }, SW.t("a11y_action_open"))))),
    ...recs.map(recRow));
  SW.collection(el, paged ? { name: "recent", ...paged } : { name: "recent", sort: "added:descending" });
  el.addEventListener("click", (e) => {
    const box = e.target.closest(".recent-pick"), allBox = e.target.closest(".recent-pickall");
    if (!box && !allBox) return;
    const ids = getIds ? getIds() : recs.map((r) => r.id);
    if (allBox) for (const id of ids) (allBox.checked ? recChosen.add(id) : recChosen.delete(id));
    else {
      const id = box.dataset.id, a = ids.indexOf(recLastPick), b = ids.indexOf(id);
      const span = e.shiftKey && a >= 0 ? ids.slice(Math.min(a, b), Math.max(a, b) + 1) : [id];
      for (const x of span) (box.checked ? recChosen.add(x) : recChosen.delete(x));
      recLastPick = id;
    }
    if (syncSel) syncSel(true);
  });
  return el;
}

function listPage(body, d, page) {
  recentAt = null; recentView = null; recChosen.clear(); recLastPick = null;
  const all = d.records, conf = all.some((r) => r.confidence !== undefined), check = all.filter(recToCheck).length;
  if (!conf) recentFilter = "all";
  const settings = h("a", { class: "btn btn--ghost", href: "#settings/label-reader" }, SW.t("recent_meta_change"));
  const meta = h("p", { class: "page-head__meta" },
    h("span", {}, d.keep ? SW.t("recent_meta_kept", { count: d.keep, size: recSize(d.photo_bytes) }) : SW.t("recent_keep_none")), settings,
    h("span", {}, SW.t("common_label_reader"), " ", SW.status(d.ai ? "on" : "off", { small: true })), corrMeta());
  const more = recListMore();
  pageHeadHook(null, more ? h("div", { class: "page-head__actions" }, more) : null);
  const filter = conf && all.length ? SW.segmented({ legend: SW.t("recent_col_filament"), legendSr: true, name: "recent-filter", value: recentFilter,
    options: [{ value: "all", label: SW.t("recent_filter_all", { count: all.length }) }, { value: "check", label: SW.t("recent_filter_check", { count: check }) }] }) : null;
  const selCount = h("span", { class: "spools-selcount recent-selcount" }), list = h("div");
  let shownIds = [];
  const selBar = h("div", { class: "spools-selbar recent-selbar", role: "group", "aria-label": SW.t("recent_selection"), hidden: true },
    selCount, recSizePicker(),
    h("button", { class: "btn recent-print-multi", type: "button", on: { click: () => {
      const ids = recSelectedSpoolIds(all);
      if (ids.length) recPrintAt(ids, recLabelSize); else SW.toast(SW.t("recent_print_no_spools"), "warn");
    } } }, recT("recent_print_labels")),
    h("button", { class: "btn btn--ghost recent-clearsel", type: "button", on: { click: () => { recChosen.clear(); recLastPick = null; syncSel(false); SW.announce(SW.t("spools_selection_cleared")); } } }, SW.t("spools_clear_selection")));
  const syncSel = (say) => {
    const el = list.querySelector(".coll--recent");
    if (el) {
      for (const b of el.querySelectorAll(".recent-pick")) {
        const on = recChosen.has(b.dataset.id); b.checked = on;
        const it = b.closest(".coll__item"); if (on) it.dataset.selected = "true"; else delete it.dataset.selected;
      }
      const some = shownIds.some((id) => recChosen.has(id)), every = shownIds.length > 0 && shownIds.every((id) => recChosen.has(id)), pickAll = el.querySelector(".recent-pickall");
      if (pickAll) { pickAll.checked = every; pickAll.indeterminate = some && !every; }
    }
    selBar.hidden = !recChosen.size;
    selCount.textContent = SW.t("recent_selected_summary", { records: SW.t("recent_selected", { count: recChosen.size }), spools: SW.t("recent_selected_spools", { count: recSelectedSpoolIds(all).length }) });
    if (say && recChosen.size) SW.announce(selCount.textContent);
  };
  if (filter) filter.addEventListener("change", (e) => { recentFilter = e.target.value; paint(); });
  const paint = () => {
    const recs = recentFilter === "check" ? all.filter(recToCheck) : all;
    if (!all.length) { selBar.hidden = true; fill(list, SW.empty({ icon: "spool", title: SW.t("recent_empty_title"), text: SW.t("recent_empty_text") })); return; }
    if (!recs.length) {
      selBar.hidden = true;
      fill(list, SW.empty({ icon: "spool", title: SW.t("spools_empty_filtered"),
        actions: [SW.btn(recT("common_clear_filter"), { action: "clear-filter", run: () => { recentFilter = "all"; if (filter) for (const o of filter.elements) o.checked = o.value === "all"; paint(); } })] }));
      return;
    }
    const pages = Math.max(1, Math.ceil(recs.length / REC_PAGE)), now = Math.min(page, pages), shown = recs.slice((now - 1) * REC_PAGE, now * REC_PAGE);
    shownIds = shown.map((r) => r.id);
    const table = recCollection(shown, recs.length > REC_PAGE ? { total: recs.length, first: (now - 1) * REC_PAGE } : null, () => shownIds, syncSel);
    fill(list, table, pages > 1 ? SW.pager({ from: (now - 1) * REC_PAGE + 1, to: (now - 1) * REC_PAGE + shown.length, total: recs.length, page: now, pages,
      go: (p) => { location.hash = p > 1 ? "#recent?page=" + p : "#recent"; } }) : null);
    syncSel(false);
  };
  fill(body, meta, filter ? h("div", { class: "coll__toolbar" }, filter) : null, selBar, list);
  paint();
  if (page > 1) { const a = list.querySelector(".coll__title"); if (a) a.focus({ preventScroll: true }); }
}

function recordPage(body, d, rec, id, corrOn) {
  if (recentAt !== id) {
    for (const [k, b] of Object.entries(boxes)) if (k.startsWith("record:") && b.dataset.state) SW.result(b, null);
    recentAt = id;
  }
  const tab = (name) => { document.title = SW.t("shell_title", { page: `${name} · ${SW.t("nav_recently_added")}`, hub: S.server_name }); };
  if (!rec) {
    tab(SW.t("recent_record_title"));
    fill(body, h("div", { class: "error-state" }, h("span", { class: "error-state__disc", "aria-hidden": "true" }, SW.shape("s-octagon")),
      h("h2", { class: "error-state__title", tabindex: "-1" }, SW.t("recent_not_found", { keep: d.keep })),
      h("div", { class: "actions" }, h("a", { class: "btn btn--primary", href: "#recent" }, SW.t("recent_back_to_list")))));
    return;
  }
  tab(recNames(rec.spools) || SW.t("recent_no_spools"));
  const view = recentView && recentView.id === id ? Object.assign(recentView, { d }) : (recentView = { d, id, item: null, editing: false, proposal: null, note: "" });
  const host = h("div", { "data-key": "record:" + id });
  fill(body, host);
  recDraw(host, view, rec, true, { recSizePicker, recPrintAt, recT, corrOn, pageTitle: pageTitleGetter() });
}

export function intakeTab() {
  const body = h("div"), at = recAddress();
  later(readRegion(body, "recent", async () => {
    await recentMedia;
    const corrOn = await corrSaved();
    const d = await api("intake/history");
    if (!at.id) return { d, corrOn };
    try { return { d, corrOn, rec: await api(histPath(at.id)) }; } catch (e) { if (e.status === 404) return { d, corrOn, gone: true }; throw e; }
  }, (r) => { if (at.id) recordPage(body, r.d, r.rec, at.id, r.corrOn); else listPage(body, r.d, at.page); }));
  return [body];
}
