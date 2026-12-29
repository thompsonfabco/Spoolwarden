// The Slicer presets section.
import { h, api, S, hubError, needCode, theCode, say, working, card, boxFor, switchedOff, hubText } from "./setup_core.js";
import { later, fill, readRegion } from "./setup_regions.js";
import { change, asking } from "./setup_form_kit.js";
import { hubCanExport } from "./setup_history.js";

const SW = globalThis.SW;
let presetsBody = null;
const PRESETS = "presets";
const TARGET = { bambu: "presets_target_bambu", orca: "presets_target_orca" };
const LIST_KEYS = 6;
let pageHeadHook = () => {};
let refreshHook = async () => {};
let hubWebMenuItemHook = null;

export function registerPresetsHooks({ pageHead, refresh, hubWebMenuItem }) {
  if (pageHead) pageHeadHook = pageHead;
  if (refresh) refreshHook = refresh;
  if (hubWebMenuItem) hubWebMenuItemHook = hubWebMenuItem;
}

const once = (run) => { let on = false; return async (e) => { if (on) return; on = true; try { await run(e); } finally { on = false; } }; };

function updateLine(u) {
  const keys = u.keys.slice(0, LIST_KEYS).join(", ") + (u.keys.length > LIST_KEYS ? ", …" : "");
  return SW.t(u.file ? "presets_updates_line" : "presets_updates_line_nofile",
    { target: SW.t(TARGET[u.target === "orca" ? "orca" : "bambu"]), name: u.name, file: u.file, keys });
}

function updatesList(box, r) {
  if (!r.chosen.length) { say(box, SW.t("presets_updates_nothing"), "info"); return; }
  say(box, [h("p", {}, SW.t("presets_updates_would", { count: r.chosen.length })),
    h("ul", {}, ...r.chosen.map((u) => h("li", {}, updateLine(u)))),
    SW.btn(SW.t("presets_updates_accept"), { cls: "btn--primary", action: "accept", run: once(() => accept(box, r)) })], "info");
}

async function accept(box, shown) {
  await needCode(async () => {
    working(box, SW.t("common_saving"));
    let r;
    try { r = await api("presets/updates", { all: true, dry_run: false, stamp: shown.stamp, names: shown.chosen.map((u) => u.name), code: theCode() }); } catch (e) {
      if (e.locked) { SW.result(box, null); throw e; }
      if (e.status === 409 && /show them again/.test(e.message)) say(box, SW.t("presets_updates_stale"), "warn");
      else say(box, hubText(e.message), false);
      return;
    }
    await refreshHook(box);
    say(box, SW.t("presets_updates_accepted_result", { count: r.chosen.length }), true);
  });
}

async function setParent(line, target, box, opener) {
  const name = SW.t("presets_line_title", { vendor: line.vendor, line: line.product });
  working(box, SW.t("common_reading"));
  let p;
  try { p = await api(`presets/parents?material=${encodeURIComponent(line.material)}&target=${target}`); } catch (e) { say(box, e.message, false); return; }
  SW.result(box, null);
  const o = { title: SW.t("presets_parent_title", { line: name }), text: SW.t("presets_parent_subline", { target: SW.t(TARGET[target]), material: line.material }), opener };
  if (!p.parents.length) { await SW.ask({ ...o, kind: "info", text: SW.t("presets_parent_empty"), body: h("p", { class: "muted" }, o.text) }); return; }
  const now = target === "orca" ? line.orca_parent : line.bambu_parent;
  const pick = SW.field({ type: "select", name: "parent", label: SW.t("presets_parent_label"), options: p.parents.map((n) => ({ value: n, label: n })),
    value: p.parents.includes(now) ? now : undefined });
  await asking(box, `presets/lines/${encodeURIComponent(line.line_id)}/parent`, { ...o, kind: "entry", fields: [pick], confirm: SW.t("presets_parent_save") },
    (values) => ({ parent: values[0], target }), () => say(box, SW.t("presets_parent_saved"), true));
}

const PRESETS_STUB = { presets_download_csv: "Download as CSV", presets_csv_failed: "Could not download the file: {reason}" };
const presetsT = (key, vars) => {
  const v = SW.t(key, vars);
  return v !== key || !(key in PRESETS_STUB) ? v : PRESETS_STUB[key].replace(/\{([a-z]+)\}/g, (m, n) => (vars && vars[n] != null ? String(vars[n]) : m));
};

async function presetsDownloadCsv(set, fallback) {
  const sent = SW.heldGrant();
  const r = await fetch(`/setup/api/export/${set}.csv`, { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
  const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(await r.blob());
  const a = h("a", { href: url, download: m ? m[1] : fallback });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

function presetsHeadMore() {
  const canCsv = hubCanExport("lines"), canWeb = !!S?.passphrase?.web;
  if (!canCsv && !canWeb) return null;
  const more = SW.iconBtn("more", SW.t("common_more_actions_for", { name: SW.t("presets_lines_title") }), { cls: "presets-headmore" });
  more.dataset.pageMenu = "1";
  SW.menu(more, () => {
    const items = [];
    if (hubCanExport("lines")) items.push({ label: presetsT("presets_download_csv"), icon: "download", action: "download-csv",
      run: () => needCode(async () => { try { await presetsDownloadCsv("lines", "lines.csv"); } catch (e) { if (e.locked) throw e; SW.toast(presetsT("presets_csv_failed", { reason: hubText(e.message) }), "bad"); } }) });
    if (S?.passphrase?.web && hubWebMenuItemHook) {
      if (items.length) items.push({ separator: true });
      items.push(hubWebMenuItemHook());
    }
    return items;
  }, { label: SW.t("common_actions_for", { name: SW.t("presets_lines_title") }) });
  return more;
}

const buildNow = () => { const box = boxFor("presets"); return change(box, "presets/build", {}, () => say(box, SW.t("presets_build_asked"), true)); };

// the sync PC's name and the time of its last upload (ISO 8601 UTC), whichever the Hub has
function pcWho(pc) {
  const d = typeof pc?.last_upload === "string" ? new Date(pc.last_upload) : null, ok = d && !Number.isNaN(d.getTime());
  return [pc?.name || null, ok ? h("time", { datetime: pc.last_upload, textContent: d.toLocaleString() }) : null]
    .filter(Boolean).flatMap((part, i) => [i ? ", " : " ", part]);
}

function drawHead(v) {
  if (!v.on) { pageHeadHook(); return; }
  const b = v.build, orca = v.orca_presets;
  pageHeadHook(h("p", { class: "page-head__meta" },
    h("span", { class: "mono" }, b ? (orca == null ? SW.t("presets_meta_build_plain", { stamp: b.stamp, count: v.presets })
      : SW.t("presets_meta_build", { stamp: b.stamp, count: v.presets, orca })) : SW.t("presets_build_none")),
    v.pc ? SW.status("ok", { text: SW.t("presets_meta_sync") }) : null, ...pcWho(v.pc)),
  h("div", { class: "page-head__actions" },
    SW.btn(SW.t("presets_build_now"), { cls: "btn--primary", action: "build", run: once(() => buildNow()) }), presetsHeadMore()));
}

function lineageControl(box) {
  const target = SW.field({ label: SW.t("presets_lineage_target"), type: "select",
    options: [["bambu_studio", SW.t(TARGET.bambu)], ["orca", SW.t(TARGET.orca)], ["prusa", "PrusaSlicer"], ["superslicer", "SuperSlicer"]]
      .map(([value, label]) => ({ value, label })) });
  let turn = 0;     // the newest Lineage press owns the result box: an older answer arriving later is dropped
  const choose = async () => {
    const mine = ++turn;
    try {
      const selected = target._control.value;
      const data = await api(PRESETS + "/lineage", { code: theCode(), target: selected });
      if (mine !== turn) return;
      if (!data.presets.length) { say(box, SW.t("presets_lineage_empty"), "info"); return; }
      const preset = SW.field({ label: SW.t("presets_lineage_title"), type: "select",
        options: data.presets.map(p => ({ value: p.name, label: p.name })) });
      const detail = h("div", {});
      const show = async () => {
        const name = preset._control.value;
        try {
          const r = await api(PRESETS + "/lineage", { code: theCode(), target: selected, name });
          if (name !== preset._control.value || mine !== turn) return;
          const row = r.presets[0], trace = row?.lineage;
          detail.replaceChildren(h("p", {}, r.build_id || "—", " · ", SW.t("presets_lineage_" + (row?.state || "unconfirmed"))),
            ...(trace ? [h("dl", {}, ...Object.entries(trace).filter(([k]) => !["version", "fields"].includes(k)).flatMap(([k, v]) =>
              [h("dt", {}, k), h("dd", {}, v == null ? "—" : String(v))])),
              h("dl", {}, ...Object.entries(trace.fields || {}).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]))]
              : [h("p", {}, SW.t("presets_lineage_empty"))]));
        } catch (e) { if (mine === turn) say(box, hubText(e.message), false); }
      };
      preset._control.addEventListener("change", show);
      say(box, [preset, detail], "info");
      await show();
    } catch (e) { if (e.locked) throw e; if (mine === turn) say(box, hubText(e.message), false); }
  };
  return h("div", { class: "row" }, target, SW.btn(SW.t("presets_lineage_title"), { run: () => needCode(choose) }));
}

// RTA-X0158: the sync PC's failure, `pc.failure` {class, text, at}: the Hub's sentence as is (any class), with the time of
// the PC's report (ISO 8601 UTC) when there is one; `at` null is the Hub's own flag, said without a time
function pcFailureLine(pc) {
  const f = pc && pc.failure;
  if (!f || typeof f.text !== "string" || !f.text) return null;
  const d = typeof f.at === "string" ? new Date(f.at) : null, ok = d && !Number.isNaN(d.getTime());
  return h("p", { "data-pc-failure": String(f.class || "") }, SW.status("failed", { text: SW.t("presets_pc_problem", { text: f.text }) }),
    ok ? [" ", h("time", { datetime: f.at, textContent: SW.t("presets_pc_problem_at", { when: d.toLocaleString() }) })] : null);
}

// The date of the sync PC's last sync in a wait that names it; empty for every other wait.
const waitDate = (since) => since ? new Date(since).toLocaleDateString() : "";

function buildCard(v) {
  const box = boxFor("presets"), a = v.last_attempt, b = v.build;
  return card(SW.t("presets_build_title"),
    h("p", {}, b ? (v.orca_presets == null ? SW.t("presets_build_summary_plain", { stamp: b.stamp, presets: v.presets, count: b.problems || 0 })
      : SW.t("presets_build_summary", { stamp: b.stamp, presets: v.presets, orca: v.orca_presets, count: b.problems || 0 })) : SW.t("presets_build_none")),
    a && a.wait ? h("p", {}, SW.status("note", { text: SW.t(a.wait, { pc: a.wait_pc, date: waitDate(a.wait_since) }) })) : null,
    a && !a.ok && !a.wait ? h("p", {}, SW.status("failed", { text: SW.t("presets_build_failed", { error: a.error }) })) : null,
    v.waiting_text ? h("p", {}, SW.status("note", { text: v.waiting_text })) : null,
    v.orca_guidance ? h("p", {}, SW.status("note", { text: SW.t("presets_orca_guidance") })) : null,
    pcFailureLine(v.pc),
    v.pc ? h("p", {}, SW.status("ok"), " ", SW.t("presets_sync_ok"), ...pcWho(v.pc))
      : h("p", {}, SW.status("note", { text: SW.t("status_not_configured") }), " ", SW.t("presets_sync_not_set"), " ", h("a", { href: "#devices" }, SW.t("presets_sync_link"))),
    v.problems.length ? h("ul", { class: "problems" }, ...v.problems.map((p) => h("li", {}, SW.status("failed", { text: p === v.orca_no_bambu ? SW.t("presets_orca_no_bambu") : p })))) : null,
    v.stale.length || v.orca_stale.length ? h("h3", { class: "detail__heading" }, SW.t("presets_stale_title")) : null,
    ...v.stale.map((n) => h("p", { class: "muted" }, SW.t("presets_stale_bambu", { name: n }))),
    ...v.orca_stale.map((n) => h("p", { class: "muted" }, SW.t("presets_stale_orca", { name: n }))),
    h("div", { class: "row" },
      SW.btn(SW.t("presets_restore_deleted"), { cls: "btn--ghost", action: "restore-deleted", run: once(() => change(box, "presets/restore_deleted", {}, () => say(box, SW.t("presets_restore_asked"), true))) })),
    b ? lineageControl(box) : null, box);
}

function updatesCard(v) {
  const up = v.updates, box = boxFor("presetUpdates");
  const el = card(SW.t("presets_updates_title"),
    h("p", {}, up.count ? SW.t("presets_updates_summary", { count: up.count, lines: up.lines,
      accepted: up.accepted ? SW.t("presets_updates_accepted", { count: up.accepted }) : "" }) : SW.t("presets_updates_none")),
    up.yours ? h("p", { class: "muted" }, SW.t("presets_updates_yours", { count: up.yours })) : null,
    up.count ? h("div", { class: "row" }, SW.btn(SW.t("presets_updates_show"), { action: "show-updates",
      run: once(() => change(box, "presets/updates", { all: true, dry_run: true }, (r) => updatesList(box, r))) })) : null,
    box);
  el.id = "presets-updates";
  return el;
}

const sortHead = (col, label) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "aria-sort": col === "title" ? "ascending" : undefined },
  h("button", { class: "coll__sort", type: "button", "data-sort": col }, label, SW.icon("chevron", "icon--s")));
const plainHead = (col, label, prio) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio }, label);
const cell = (col, prio, key, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": prio },
  key ? h("span", { class: "coll__key", "aria-hidden": "true" }, key) : null, ...kids);

let openLineId = null;
function lineItem(line, canOrca, cols) {
  const box = boxFor(`line:${line.line_id}`), id = "preset-line-" + line.line_id;
  const name = SW.t("presets_line_title", { vendor: line.vendor, line: line.product });
  const parentText = (p, source) => (p ? SW.t("presets_parent_value", { name: p, source }) : SW.t("common_none"));
  const bambu = parentText(line.bambu_parent, line.parent_source), orca = parentText(line.orca_parent, line.orca_parent_source);
  const expand = SW.iconBtn("chevron", SW.t("detail_for", { name }), { cls: "coll__expand" });
  expand.setAttribute("aria-expanded", "false"); expand.setAttribute("aria-controls", id);
  const parentBtn = () => {
    if (!canOrca) return SW.btn(SW.t("presets_set_parent"), { name: SW.t("presets_set_parent_for", { name }), action: "set-parent", run: (e) => setParent(line, "bambu", box, e.currentTarget) });
    const b = SW.btn(SW.t("presets_set_parent"), { name: SW.t("presets_set_parent_for", { name }), icon: "chevron", action: "set-parent" });
    SW.menu(b, [["bambu", true], ["orca", canOrca]].filter((t) => t[1]).map(([target]) => ({ label: SW.t(TARGET[target]), run: () => setParent(line, target, box, b) })), { label: SW.t("presets_set_parent") });
    return b;
  };
  const facts = h("dl", { class: "kv" },
    h("div", { class: "kv__row panes-only" }, h("dt", { class: "kv__key" }, SW.t("common_field_material")), h("dd", { class: "kv__value" }, line.material)),
    h("div", { class: "kv__row" }, h("dt", { class: "kv__key" }, SW.t("common_field_bambu_parent")), h("dd", { class: "kv__value" }, bambu)),
    canOrca ? h("div", { class: "kv__row" }, h("dt", { class: "kv__key" }, SW.t("presets_col_orca_parent")), h("dd", { class: "kv__value" }, orca)) : null);
  return h("div", { class: "coll__item", role: "rowgroup", "data-key": line.line_id, "data-id": line.line_id },
    h("div", { class: "coll__row", role: "row" },
      cell("expand", undefined, null, expand), cell("title", 1, null, h("span", { class: "coll__title" }, name)),
      cell("material", 2, SW.t("common_field_material"), line.material), cell("presets", 1, SW.t("presets_col_presets"), String(line.presets)),
      cell("bambu_parent", 3, SW.t("common_field_bambu_parent"), bambu), canOrca ? cell("orca_parent", 3, SW.t("presets_col_orca_parent"), orca) : null,
      cell("actions", 1, null, h("div", { class: "actions" }, parentBtn()))),
    h("div", { class: "coll__row coll__row--result", role: "row", hidden: !box.dataset.state }, h("div", { class: "coll__cell", role: "cell", "aria-colspan": cols }, box)),
    h("div", { class: "coll__row coll__row--detail", role: "row", hidden: true }, h("div", { class: "coll__cell", role: "cell", "aria-colspan": cols },
      h("section", { class: "detail", id, hidden: true, "aria-labelledby": id + "-title" },
        h("header", { class: "detail__head" },
          SW.iconBtn("chevron", SW.t("detail_back", { name: SW.t("presets_lines_title") }), { cls: "detail__back" }),
          h("h2", { class: "detail__title", id: id + "-title", tabindex: "-1" }, name),
          SW.iconBtn("close", SW.t("detail_close", { name }), { cls: "detail__close" })),
        facts, h("div", { class: "actions panes-only" }, parentBtn())))));
}

function linesCard(v) {
  const canOrca = v.orca_presets != null, cols = canOrca ? 7 : 6;
  if (v.lines_error) return card(SW.t("presets_lines_title"), SW.errorState({ title: SW.t(PRESETS + "_lines_error", { reason: "" }).trim(), text: hubText(v.lines_error), level: 3, onTry: loadPresets }));
  if (!v.lines.length) return card(SW.t("presets_lines_title"), h("p", { class: "muted" }, SW.t("presets_lines_none")));
  const table = h("div", { class: "coll coll--lines" + (canOrca ? "" : " coll--lines-one"), role: "table", "aria-label": SW.t("presets_lines_title") },
    h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" },
      h("div", { class: "coll__cell", role: "columnheader", "data-col": "expand" }, h("span", { class: "sr" }, SW.t("common_details"))),
      sortHead("title", SW.t("common_field_line")), sortHead("material", SW.t("common_field_material")), sortHead("presets", SW.t("presets_col_presets")),
      plainHead("bambu_parent", SW.t("common_field_bambu_parent"), 3), canOrca ? plainHead("orca_parent", SW.t("presets_col_orca_parent"), 3) : null,
      h("div", { class: "coll__cell", role: "columnheader", "data-col": "actions" }, h("span", { class: "sr" }, SW.t("common_actions"))))),
    ...v.lines.map((l) => lineItem(l, canOrca, cols)));
  const emptyFiltered = SW.empty({ title: SW.t("spools_empty_filtered") });
  emptyFiltered.hidden = true;
  const search = SW.field({ type: "search", label: SW.t("common_search"), placeholder: SW.t("common_search_placeholder"), onSearch: (q) => {
    const needle = String(q || "").trim().toLowerCase();
    let shown = 0;
    for (const item of table.querySelectorAll(".coll__item")) {
      const match = !needle || item.textContent.toLowerCase().includes(needle);
      item.hidden = !match;
      if (match) shown++;
    }
    table.hidden = shown === 0;
    emptyFiltered.hidden = shown > 0;
  } });
  SW.collection(table, { name: "presets-lines", sort: "title:ascending", emptyPane: SW.t("presets_pane_empty") });
  table.addEventListener("click", (e) => {
    const x = e.target.closest(".coll__expand");
    if (x) openLineId = x.getAttribute("aria-expanded") === "true" ? x.closest(".coll__item").dataset.id : null;
  });
  table.addEventListener("sw:detail-close", (e) => { const it = e.target.closest(".coll__item"); if (it && it.dataset.id === openLineId) openLineId = null; });
  if (openLineId && SW.profile().detail === "pane") {
    const reg = table.querySelector(`.coll__item[data-id="${CSS.escape(openLineId)}"] .detail`);
    if (reg) setTimeout(() => SW.openDetail(reg, { focusTitle: false }), 0);
  }
  return card(SW.t("presets_lines_title"), h("div", { class: "coll__toolbar" }, search), table, emptyFiltered);
}

let scrolled = false;
globalThis.addEventListener("hashchange", () => { scrolled = false; });

function drawPresets(body, v) {
  if (!body.isConnected) return;
  drawHead(v);
  if (!v.on) { fill(body, switchedOff(PRESETS)); return; }
  fill(body, h("div", { class: "presets-pair" }, buildCard(v), updatesCard(v)), linesCard(v));
  if (!scrolled && location.hash === "#presets/updates") { scrolled = true; document.getElementById("presets-updates").scrollIntoView(); }
}

function loadPresets(body = presetsBody) {
  return readRegion(body, PRESETS, () => api("presets"), (v) => drawPresets(body, v));
}

export function presetsTab() {
  const body = presetsBody = h("div");
  later(loadPresets(body));
  return [body];
}
