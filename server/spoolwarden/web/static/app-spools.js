// Spools tab: last tapped NFC tag, search, running-low filter, checked-out filter, and spool sheet.
import { PICKS, PRINTERS, SW, act, api, clear, failed, h, hubGroup, needsHub, placeEntries, refreshStorage, resultLine, says, stale, storageWatchers, tt } from "./app-core.js";
import { checkedOutFilter } from "./app-hub.js";
import { firstRunBox } from "./app-inventory.js";
import { openSpoolSheet } from "./app-spools-sheet.js";

const hexOf = (v) => (/^[0-9A-Fa-f]{6}$/.test(v || "") ? "#" + v : "");
const grams = (v) => Math.round(Number(v) || 0);
const nameOf = (v) => [v.vendor, v.name].filter(Boolean).join(" ");
const ageText = (s) => SW.t(s < 60 ? "common_age_seconds" : s < 3600 ? "common_age_minutes" : "common_age_hours",
  { count: s < 60 ? s : s < 3600 ? Math.floor(s / 60) : Math.floor(s / 3600) });
const atStation = (t) => t.reader === ["sta", "tion"].join("");
const onScale = (t) => atStation(t) && !!t.scale;
const readerOf = (t, the) => SW.t(atStation(t) ? (the ? "common_reader_the_weigh_station" : "common_reader_weigh_station")
  : (the ? "common_reader_the_tag_reader" : "common_reader_tag_reader"));
const group = (title, ...kids) => { const id = SW.uid("g"); return h("section", { class: "group", "aria-labelledby": id },
  h("header", { class: "group__head" }, h("h2", { class: "group__title", id }, title)), h("div", { class: "group__body" }, ...kids)); };

export function openTab(onPaintShell) {
  const EDIT = document.body.dataset.spoolEdit === "1", SEALED_KEY = "spoolwarden.sealedOnly", PAGE = 50;
  let sealedOnly = false;
  try { sealedOnly = localStorage.getItem(SEALED_KEY) === "1"; } catch {}
  let shown = false, timer = null, polling = false, lastKey = null, tagAt = null, lastTag = null, tagStamp = 0, tagLoad = null, ageEl = null;
  let sheet = null, changed = false, rows = [], page = 1, cut = false, asked = false, lastQ = "", findStamp = 0, firstLoad = null;
  let foundAt = 0, low = false, lowRows = null, lowStamp = 0;

  const tagBody = h("div", { class: "spools__tag" }), tagLine = resultLine(), tagFirst = resultLine(), linkedBox = h("div", { class: "spools__linked" });
  const tagKids = (t) => {
    if (!t.nfc_id) { ageEl = null; return [h("p", { class: "spools__state" }, SW.shape("s-hollow"), h("span", { textContent: SW.t("common_no_tag_yet") }))]; }
    ageEl = h("span", { class: "spools__age muted" });
    const meta = [readerOf(t), t.scale ? SW.t("spools_tag_scale", { grams: t.scale.grams }) : null].filter(Boolean).join(" · ");
    return [h("p", { class: "spools__tagline" }, SW.icon("tag"), h("span", { class: "mono spools__tagid", textContent: t.nfc_id }), ageEl),
      h("p", { class: "muted spools__meta", textContent: meta }), h("p", { class: "spools__hub", textContent: t.text || "" }), linkedBox];
  };
  async function showLinked(t, stamp) {
    linkedBox.replaceChildren();
    if (!PRINTERS || !t.nfc_id) return;
    try {
      const r = await api("printers/tagged");
      if (stamp !== tagStamp || !r.spool) return;
      const s = r.spool;
      linkedBox.replaceChildren(h("p", { textContent: SW.t("spools_tag_linked", { id: s.id, name: nameOf(s) }) }),
        SW.btn(SW.t("spools_show", { id: s.id }), { run: (e) => openSheet(s.id, e.currentTarget) }));
    } catch { /* stay without link line */ }
  }
  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const t = await api("tag");
      tagAt = Date.now(); clear(tagLine);
      const key = `${t.nfc_id}|${t.read_at}`, fresh = key !== lastKey;
      if (fresh) {
        lastKey = key; const kids = tagKids(t);
        if (tagLoad) { const l = tagLoad; tagLoad = null; l.done(...kids); } else tagBody.replaceChildren(...kids);
        showLinked(t, ++tagStamp);
      }
      lastTag = t;
      if (ageEl && t.age_seconds != null) ageEl.textContent = ageText(t.age_seconds);
      if (sheet) sheet.tag(t, fresh, key);
    } catch (e) {
      if (tagAt != null) stale(tagLine, tagAt);
      else if (tagFirst._said !== says(e)) {
        tagFirst._said = says(e);
        if (tagLoad) { const l = tagLoad; tagLoad = null; l.done(tagFirst); }
        failed(tagFirst, e, poll);
      }
    } finally { polling = false; }
  }
  const stopPoll = () => { clearInterval(timer); timer = null; };
  const startPoll = () => { stopPoll(); poll(); timer = setInterval(poll, 3000); };
  document.addEventListener("visibilitychange", () => { if (shown) { if (document.hidden) stopPoll(); else startPoll(); } });

  const searchField = SW.field({ type: "search", label: SW.t("spools_find_label"), placeholder: SW.t("common_search_placeholder"), onSearch: (q) => find(q) });
  searchField.classList.add("spools__search"); searchField.querySelector(".field__label").classList.add("sr");
  searchField.querySelector(".field__box").append(needsHub(SW.iconBtn("search", SW.t("common_search"), { run: () => find(searchField._control.value.trim()) })));
  const sealedBox = SW.check({ label: SW.t("spools_sealed_only"), checked: sealedOnly });
  sealedBox._control.addEventListener("change", () => {
    sealedOnly = sealedBox._control.checked;
    try { localStorage.setItem(SEALED_KEY, sealedOnly ? "1" : "0"); } catch {}
    find(searchField._control.value.trim());
  });
  const findLine = resultLine(), resultsBox = hubGroup(h("div", { class: "spools__results" }), () => foundAt);
  const lowBtn = h("button", { class: "btn spools__low hidden", type: "button", "aria-pressed": "false", on: { click: () => setLow(!low) } });
  const co = checkedOutFilter({ box: resultsBox, open: (id, opener) => openSheet(id, opener), toggle: (on) => setCo(on), known: () => { if (sheet && sheet.co) sheet.co(); } });

  function paintLow() {
    const n = lowRows ? lowRows.length : 0;
    lowBtn.classList.toggle("hidden", !lowRows || (n === 0 && !low));
    lowBtn.textContent = tt("running_low_chip", { count: n }); lowBtn.setAttribute("aria-pressed", String(low));
    sealedBox.classList.toggle("hidden", low || co.st.on);
  }
  function lowRow(r) {
    const colour = hexOf(r.color), more = Number(r.in_stock) || 0;
    const kept = [r.location || "?", tt("running_low_left", { grams: grams(r.remaining_g) }), r.last_one ? null : tt("running_low_in_stock", { count: more })].filter(Boolean).join(" · ");
    return h("button", { class: "spools__row", type: "button", on: { click: (e) => openSheet(r.id, e.currentTarget) } },
      SW.swatch(colour, {}),
      h("span", { class: "spools__row-text" }, h("b", { textContent: r.filament || SW.t("spool_title", { id: r.id }) }),
        h("span", { class: "muted mono", textContent: SW.t("spool_title", { id: r.id }) }),
        h("span", { class: "muted", textContent: kept }), r.last_one ? h("span", { class: "spools__last", textContent: tt("running_low_last_one") }) : null),
      SW.icon("chevron", "icon--s spools__chevron"));
  }
  function drawLow() {
    if (!lowRows) { resultsBox.replaceChildren(h("p", { class: "muted", textContent: SW.t("common_working") })); return; }
    const q = searchField._control.value.trim().toLowerCase();
    const number = /^#([0-9]{1,18})$/.exec(q);      // "#10" is one spool number, as inventory.spool_number reads it
    const hit = number ? (r) => r.id === Number(number[1]) : (r) => [r.filament, r.location, r.id].some((x) => String(x || "").toLowerCase().includes(q));
    const shownRows = q ? lowRows.filter(hit) : lowRows;
    resultsBox.replaceChildren(shownRows.length ? h("ul", { class: "spools__rows" }, ...shownRows.map((r) => h("li", {}, lowRow(r))))
      : h("p", { class: "spools__none", textContent: tt(q ? "spools_empty_filtered" : "running_low_empty") }));
  }
  async function loadLow() {
    const mine = ++lowStamp;
    try { const res = await api("spools/low"); if (mine !== lowStamp) return; lowRows = res.spools || []; foundAt = Date.now(); }
    catch (e) { if (mine !== lowStamp) return; if (lowRows == null && low) { low = false; find(lastQ); } }
    paintLow(); if (low) drawLow();
  }
  const setLow = (on) => { low = on; if (on) { co.st.on = false; co.paint(); } paintLow(); if (on) { drawLow(); loadLow(); } else find(lastQ); };
  const setCo = (on) => { co.st.on = on; if (on) low = false; co.paint(); paintLow(); if (on) { findStamp++; searchField._busy(false); co.draw(); co.load(); } else find(lastQ); };

  async function find(q) {
    lastQ = q;
    if (low) { if (lowRows) drawLow(); else loadLow(); return; }
    if (co.st.on) { co.load(); return; }
    const mine = ++findStamp;
    if (!asked && !firstLoad) firstLoad = SW.loading(resultsBox, { thing: SW.t("nav_spools"), items: 3 });
    searchField._busy(true);
    await act(findLine, SW.t("common_searching"), async () => {
      try {
        const res = await api(`find?q=${encodeURIComponent(q)}&sealed=${sealedOnly ? 1 : 0}`);
        if (mine !== findStamp) return null;
        rows = res.filaments.flatMap((f) => f.spools.map((s) => ({ f, s }))); cut = !!res.truncated; page = 1; asked = true;
        if (firstLoad) { firstLoad.done(); firstLoad = null; }
        if (low) { drawLow(); return null; }
        foundAt = Date.now(); drawResults(false);
      } catch (e) { if (firstLoad && mine === findStamp) { firstLoad.done(); firstLoad = null; } throw e; }
      return null;
    });
    if (mine === findStamp) searchField._busy(false);
  }
  function rowButton(f, s) {
    const net = Number(f.net_g), level = net > 0 && s.remaining_g != null ? s.remaining_g / net : null, colour = hexOf(f.color_hex);
    const detail = [s.location || "?", s.emptied ? SW.t("common_empty") : SW.t("common_grams", { grams: s.remaining_g == null ? "?" : grams(s.remaining_g) }), s.sealed ? SW.t("common_sealed") : null,
      s.tagged ? SW.t("spools_row_tag") : null, s.lot ? SW.t("spools_row_lot", { lot: s.lot }) : null].filter(Boolean).join(" · ");
    return h("button", { class: "spools__row", type: "button", on: { click: (e) => openSheet(s.spool_id, e.currentTarget) } },
      SW.swatch(colour, { level }), h("span", { class: "spools__row-text" }, h("b", { class: "mono", textContent: SW.t("spool_title", { id: s.spool_id }) }), h("span", { class: "muted", textContent: detail })),
      SW.icon("chevron", "icon--s spools__chevron"), h("span", { class: "sr", textContent: SW.t("a11y_swatch", { hex: colour || SW.t("common_no_colour") }) }));
  }
  function drawResults(focus) {
    if (!rows.length) { resultsBox.replaceChildren(h("p", { class: "spools__none", textContent: SW.t(sealedOnly ? "spools_empty_sealed" : "spools_empty_filtered") })); return; }
    const pages = Math.ceil(rows.length / PAGE), kids = []; page = Math.min(page, pages);
    let cur = null, list = null;
    for (const { f, s } of rows.slice((page - 1) * PAGE, page * PAGE)) {
      if (!cur || cur.filament_id !== f.filament_id) {
        cur = f; list = h("ul", { class: "spools__rows" });
        kids.push(h("div", { class: "spools__fil" }, h("h3", { class: "spools__fil-name", textContent: nameOf(f) }),
          h("p", { class: "muted spools__fil-meta", textContent: [f.material, SW.t("common_filament_number", { id: f.filament_id })].filter(Boolean).join(" · ") })), list);
      }
      list.append(h("li", {}, rowButton(f, s)));
    }
    if (rows.length > PAGE) kids.push(SW.pager({ from: (page - 1) * PAGE + 1, to: Math.min(rows.length, page * PAGE), total: rows.length, page, pages, go: (p) => { page = p; drawResults(true); } }));
    if (cut) kids.push(h("p", { class: "muted", textContent: SW.t("spools_cut") }));
    resultsBox.replaceChildren(...kids); if (focus) resultsBox.querySelector(".spools__row")?.focus();
  }

  const closeSheet = () => { if (sheet) { sheet.rec.popped = true; sheet.dlg.close(); } };
  const sheetCtx = {
    EDIT, co, ageText, onScale, readerOf, poll, getLastTag: () => lastTag,
    consumeLastKey: () => { const k = lastKey; lastKey = null; return k; },
    setChanged: () => { changed = true; },
    onPaintShell: () => { if (onPaintShell) onPaintShell(); },
    onSheetClose: (dlg) => { if (sheet && sheet.dlg === dlg) sheet = null; if (changed) { changed = false; if (shown && (asked || low || co.st.on)) find(lastQ); } if (onPaintShell) onPaintShell(); },
  };
  function openSheet(id, opener, how = "push") {
    if (sheet && sheet.id === id) return;
    closeSheet();
    sheet = openSpoolSheet(sheetCtx, id, opener, how);
    if (onPaintShell) onPaintShell();
  }

  const locsList = h("datalist", { id: "spools-locs" });
  const paintLocs = () => {
    const entries = placeEntries(), names = new Set(entries.map((e) => e.value));
    locsList.replaceChildren(...entries.map((e) => h("option", { value: e.value, label: e.detail || undefined })),
      ...PICKS.filter((p) => p && !names.has(p)).map((p) => h("option", { value: p })));
  };
  paintLocs(); storageWatchers.push(paintLocs);
  const firstRun = firstRunBox();
  const refreshSpools = SW.iconBtn("refresh", SW.t("common_refresh"), { action: "refresh-spools", run: () => { find(searchField._control.value.trim()); if (!low) loadLow(); if (!co.st.on) co.load(); } });
  const el = h("section", { class: "hidden" }, h("div", { class: "spools" },
    h("div", { class: "row spaced" }, h("p", { class: "muted", textContent: SW.t("spools_intro") }), refreshSpools), firstRun.box,
    group(SW.t("spools_last_tag"), tagBody, tagLine),
    h("div", { class: "spools__find" }, searchField, sealedBox, h("div", { class: "spools__chips" }, co.chip, lowBtn), findLine), resultsBox, locsList));
  return {
    el,
    enter() {
      shown = true; refreshStorage();
      firstRun.load();
      if (!tagLoad && tagAt == null && !tagFirst.dataset.state) {
        tagLoad = SW.loading(tagBody, { thing: SW.t("spools_last_tag"), items: 1 });
        const run = resultLine(); SW.result(run, "run", SW.t("spools_last_tag_loading")); tagBody.append(run);
      }
      if (!document.hidden) startPoll();
      find(asked ? lastQ : ""); if (!low) loadLow(); if (!co.st.on) co.load();
    },
    leave() { shown = false; stopPoll(); closeSheet(); },
    address(more, initial) {
      const id = /^\d+$/.test(more) ? Number(more) : null;
      if (more === "low") { closeSheet(); if (!low) setLow(true); } else if (id == null) closeSheet(); else openSheet(id, null, initial ? "direct" : "entry");
    },
    sheetTitle: () => (sheet ? SW.t("spool_title", { id: sheet.id }) : null),
  };
}
