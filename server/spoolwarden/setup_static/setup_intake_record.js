// Recently added record detail: photos, viewer, editable fields, Label Reader ask, revisions, and facts.
import { h, api, S, coded, theCode, say, working, card, boxFor } from "./setup_core.js";
import { fill } from "./setup_regions.js";
import { kvRow } from "./setup_form_kit.js";
import { corrAfter, corrNote } from "./setup_corrections.js";

const SW = globalThis.SW;
export const REC_FIELDS = [
  ["vendor", "common_field_brand", "identity", "vendor", "brand"], ["name", "common_field_name", "identity", "name", "name"],
  ["material", "common_field_material", "identity", "material", "material"], ["color_hex", "common_field_colour", "identity", "colour", "colour"],
  ["net", "common_field_net_weight", "weights", "net_weight", "g"], ["tare", "common_field_empty_spool_weight", "weights", "empty_weight", "g"],
  ["density", "common_field_density", "weights", "density", "density"],
  ["nozzle", "common_field_nozzle", "temps", "nozzle", "c"], ["bed", "common_field_bed", "temps", "bed", "c"],
  ["nozzle_range", "common_field_nozzle_range", "temps", "nozzle_range", "range"], ["bed_range", "common_field_bed_range", "temps", "bed_range", "range"],
  ["price_per_kg", "common_field_price_per_kg", "other", "price_per_kg", "price"], ["line", "common_field_line", "other", "line", "line"],
];
const REC_GROUPS = [["identity", "common_group_identity"], ["weights", "recent_group_weights"], ["temps", "common_group_temperatures"], ["other", "common_group_other"]];
const REC_UNIT = { g: "unit_g", density: "unit_g_cm3", c: "unit_c", range: "unit_c" };
export const REC_STATE = { detected: "as_detected", revised_ai: "revised_ai", edited: "edited" };
export const REC_FIELD = Object.fromEntries(REC_FIELDS.map((f) => [f[0], f]));

export const histPath = (id, what) => `intake/history/${encodeURIComponent(id)}${what ? "/" + what : ""}`;
export const recPhoto = (id, n) => "/setup/api/" + histPath(id, `photos/${n}`);
// the time as this browser's clock shows it, like the rest of the page; a time with no zone (or none that reads) is shown as it came
const recTwo = (n) => String(n).padStart(2, "0");     // a number as two digits
export const recTime = (at) => {
  const d = new Date(at || "");
  if (Number.isNaN(d.getTime()) || !/(Z|[+-]\d\d:?\d\d)$/.test(at)) return (at || "").slice(0, 16).replace("T", " ");
  return `${d.getFullYear()}-${recTwo(d.getMonth() + 1)}-${recTwo(d.getDate())} ${recTwo(d.getHours())}:${recTwo(d.getMinutes())}`;
};
export const recLabel = (k) => SW.t(REC_FIELD[k] ? REC_FIELD[k][1] : k);
export const recNames = (spools) => [...new Set(spools.map((s) => `${s.vendor} ${s.name}`))].join(", ");
const REC_FROM = { phone: "recent_source_phone", web: "recent_source_phone", station: "recent_source_station" };
export const recByHand = (r) => REC_FROM[r.source] !== "recent_source_station" && !r.photos;
export const recSource = (r) => (recByHand(r) || r.source === "cli" ? SW.t("recent_source_hand") : REC_FROM[r.source] ? SW.t(REC_FROM[r.source]) : r.source);

const recFlight = new Set();
let recentViewRef = { current: null };
export function setRecentViewRef(ref) { recentViewRef = ref; }

export function recDataChanged(view, n) {
  view.maxOk = Math.max(view.maxOk || 0, n);
  if (view.proposal && n > view.proposal._asked) view.proposal = null;
}

export function recAnswer(view, box, p, asked) {
  if ([...(view.out || [])].some((n) => n > asked)) { view.held = { p, asked, box }; return; }
  if (box.dataset.state === "run" || box.dataset.state === "neutral") SW.result(box, null);
  if (recentViewRef.current !== view || (view.maxOk || 0) > asked) {
    const now = recentViewRef.current && recentViewRef.current.id === view.id ? recentViewRef.current : view;
    if (now.dropped) now.dropped();
    return;
  }
  p._asked = asked; view.proposal = p;
  if (view.late) view.late(p);
}

function recRelease(view) {
  const held = view.held;
  if (!held || [...view.out].some((n) => n > held.asked)) return;
  view.held = null;
  recAnswer(view, held.box, held.p, held.asked);
}

function recSpoolLinks(ids) {
  const parts = SW.t("recent_spool_label", { count: ids.length, ids: "\u0001" }).split("\u0001"), out = [parts[0]];
  ids.forEach((id, i) => { if (i) out.push(", "); out.push(Number.isInteger(id) ? h("a", { href: "#spools/" + id }, String(id)) : String(id)); });
  if (parts[1]) out.push(parts[1]);
  return h("span", {}, ...out);
}

function recShow(kind, v) {
  if (v == null || v === "") return null;
  if (kind === "colour") return "#" + String(v).replace(/^#/, "").toUpperCase();
  return REC_UNIT[kind] ? SW.t("recent_value_unit", { value: v, unit: SW.t(REC_UNIT[kind]) }) : String(v);
}

function recParse(kind, text) {
  const t = text.trim(), n = Number(t.replace(",", "."));
  if (kind === "brand" || kind === "name" || kind === "material") return t ? { value: t } : { error: SW.t({ brand: "recent_error_brand", name: "common_error_name", material: "recent_error_material" }[kind]) };
  if (!t) return { value: null };
  if (kind === "colour") return /^#?[0-9a-f]{6}$/i.test(t) ? { value: t.replace(/^#/, "").toUpperCase() } : { error: SW.t("recent_error_colour") };
  if (kind === "range") return /^\d{2,3}\s*[-–]\s*\d{2,3}$/.test(t) ? { value: t } : { error: SW.t("common_error_range") };
  if (kind === "line") return { value: t };
  if (kind === "c") return Number.isInteger(n) && n > 0 && n < 500 ? { value: n } : { error: SW.t(n >= 500 ? "recent_error_degrees_max" : "add_review_error_degrees") };
  if (Number.isFinite(n) && n > 0) return { value: n };
  return { error: SW.t({ g: "common_error_grams", density: "add_review_error_density", price: "recent_error_price" }[kind]) };
}

function recReading(rec, item) {
  const read = rec.read && Array.isArray(rec.read.items) ? rec.read.items[item] : null;
  if (!read || !read.confidence_levels) return null;
  const rated = rec.read.confidence_rated !== false, levels = {};
  for (const [k, v] of Object.entries(read.confidence_levels)) levels[k] = v === "high" && !rated ? null : v;
  return { levels, rated, filled: read.confidence_filled || [], sure: typeof read.confidence === "number" ? Math.round(read.confidence * 100) : null };
}

function recMark(reading, field, changed) {
  const lv = reading && !changed.has(field) ? reading.levels[field] : null;
  if (!lv || lv === "high") return null;
  if (lv === "medium" && reading.filled.includes(field)) return SW.status("medium", { small: true, text: SW.t("recent_mark_filled") });
  return SW.status(lv, { small: true });
}
const recChanged = (rec) => new Set((rec.revisions || []).filter((v) => !v.undone).flatMap((v) => v.changes.map((c) => c.field)));

// `url(number)`: where photo `number` (from 1) is, when it is not a photo of the record `id`
export function recViewer(id, n, start, name, opener, url = (number) => recPhoto(id, number)) {
  let i = start, dlg = null;
  const img = h("img", { class: "recent__viewer-img" }), again = SW.btn(SW.t("common_try_again"), { run: () => show(i) });
  const area = h("div", { class: "recent__viewer" }, img, h("p", { class: "recent__viewer-error" }, SW.icon("warning", "icon--s"), SW.t("photo_load_failed"), " ", again));
  const down = h("a", { class: "btn", download: "" }, SW.icon("download", "icon--s"), SW.t("common_download"));
  const prev = SW.btn(SW.t("common_previous"), { run: () => show(i - 1) }), next = SW.btn(SW.t("common_next"), { run: () => show(i + 1) });
  const show = (to) => {
    if (to < 0 || to >= n) return;
    i = to; img.src = down.href = url(i + 1); img.alt = SW.t("photo_viewer_alt", { number: i + 1, total: n, name });
    delete area.dataset.state; prev.disabled = i === 0; next.disabled = i === n - 1;
    if (dlg) { dlg.querySelector(".dialog__title").textContent = SW.t("photo_position", { number: i + 1, total: n }); SW.announce(SW.t("photo_position", { number: i + 1, total: n })); }
  };
  img.addEventListener("error", () => { area.dataset.state = "failed"; img.alt = SW.t("photo_load_failed"); });
  SW.ask({ kind: "info", wide: true, title: SW.t("photo_position", { number: i + 1, total: n }), body: area, extra: [prev, next, down], opener,
    open: (d, o) => {
      dlg = d; d.classList.add("viewer");
      d.addEventListener("keydown", (e) => { const to = { ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: n - 1 }[e.key]; if (to != null) { e.preventDefault(); show(to); } });
      show(i); SW.openModal(d, o);
    } });
}

function recPhotos(rec, id, name) {
  const n = rec.photos, open = (i, opener) => recViewer(id, n, i, name, opener);
  return h("section", { class: "card", "aria-labelledby": "recent-photos" },
    h("h3", { class: "detail__heading", id: "recent-photos" }, SW.t("recent_photos_title", { count: n })),
    n ? h("div", { class: "recent__photos" }, Array.from({ length: n }, (_, i) => {
      const b = h("button", { class: "thumb thumb--m", type: "button", "aria-label": SW.t("photo_enlarge", { number: i + 1, total: n }), on: { click: () => open(i, b) } },
        h("img", { class: "thumb__img", src: recPhoto(id, i + 1), alt: "", width: 96, height: 96, loading: "lazy" }));
      b.firstChild.addEventListener("error", () => b.replaceChildren(SW.icon("warning", "icon--s"), h("span", { class: "sr" }, SW.t("photo_load_failed"))));
      return b;
    })) : h("p", { class: "muted" }, SW.t(recByHand(rec) ? "recent_no_photo_hand" : "recent_photos_none")));
}

function recChanged1(rec, sent) {
  const v = (rec.revisions || [])[(rec.revisions || []).length - 1], f = [...new Set(((v && v.changes) || []).map((c) => c.field))];
  return f.length ? f : sent || [];
}
function recFilament(rec) {
  const v = (rec.revisions || [])[(rec.revisions || []).length - 1], fl = (v && v.filaments) || {}, out = [];
  if (fl.to != null && fl.to !== fl.from) out.push(SW.t(fl.created ? "recent_result_filament_new" : "recent_now_use", { filament: fl.to, id: fl.to }));
  if (fl.orphaned && fl.orphaned.length) out.push(SW.t("recent_result_filament_empty", { ids: fl.orphaned.join(", ") }));
  return out;
}
const recSaved = (rec, sent) => {
  const f = recChanged1(rec, sent);
  return [SW.t("recent_saved", { count: f.length, fields: f.map(recLabel).join(", ") }), ...recFilament(rec)].join(" ");
};

function recPost(box, path, body, done, view, fail) {
  if (recFlight.has(path)) return Promise.resolve();
  recFlight.add(path);
  return coded(box, async () => {
    working(box, SW.t(path.endsWith("/revise") ? "changes_asking" : "common_saving"));
    let r, n = 0;
    if (view) { n = view.sent = (view.sent || 0) + 1; (view.out = view.out || new Set()).add(n); }
    try { r = await api(path, { ...body, code: theCode() }); } catch (e) {
      if (e.locked) SW.result(box, null);
      if (e.data && (e.data.reason === "stale" || e.data.reason === "not_found") && body.proposal) e.message = SW.t("recent_answer_dropped");
      if (fail) fail(e);
      if (e.data && e.data.reason === "no_photo") e.message = SW.t("recent_error_no_photo");
      throw e;
    } finally { if (view) view.out.delete(n); }
    if (view) recDataChanged(view, n);
    done(r);
  }).finally(() => { recFlight.delete(path); if (view) recRelease(view); });
}

function recFields(rec, s, view, box, redraw, corrOn) {
  const reading = s ? recReading(rec, s.item) : null, changed = recChanged(rec), shared = boxFor(`record:${view.id}:share`);
  const group = (_key, name, rows) => h("div", { class: "recent__group" }, h("h4", { class: "kv__heading" }, SW.t(name)), rows);
  const wrap = (actions, ...kids) => h("section", { class: "card", "aria-labelledby": "recent-fields" },
    h("div", { class: "recent__cardhead" }, h("h3", { class: "detail__heading", id: "recent-fields" }, SW.t("recent_fields_title")), actions), ...kids);
  if (!s) return wrap(null, h("p", { class: "muted" }, SW.t("recent_edit_gone")), box);
  const note = reading ? h("p", { class: "muted" }, SW.t(reading.rated ? "confidence_note" : "recent_confidence_note_unrated")) : null;
  if (!view.editing) {
    const edit = SW.btn(SW.t("recent_edit"), { icon: "pencil", run: () => coded(box, async () => { view.editing = true; redraw(rec); }) });
    const rows = (g) => h("dl", { class: "kv" }, REC_FIELDS.filter((f) => f[2] === g).map(([k, name, , , kind]) => {
      const text = recShow(kind, s.values[k]), mark = recMark(reading, k, changed);
      return kvRow(SW.t(name), kind === "colour" && text ? [SW.swatch(s.values[k]), " "] : null,
        text == null ? h("span", { class: "muted" }, SW.t("common_field_empty_value")) : h("span", { class: kind === "brand" || kind === "name" || kind === "material" || kind === "line" ? "" : "mono" }, text),
        mark ? [" ", mark] : null);
    }));
    return wrap(edit, note, h("div", { class: "kv kv--groups" }, REC_GROUPS.map(([g, name]) => group(g, name, rows(g)))), box, shared);
  }
  const fields = {};
  const form = h("form", { class: "recent__form", novalidate: true, on: { submit: (e) => { e.preventDefault(); save(); } } },
    h("div", { class: "kv kv--groups" }, REC_GROUPS.map(([g, name]) => group(g, name, REC_FIELDS.filter((f) => f[2] === g).map(([k, label, , formName, kind]) => {
      const v = s.values[k], text = v == null ? "" : kind === "colour" ? recShow("colour", v) : String(v);
      const required = kind === "brand" || kind === "name" || kind === "material";
      const f = fields[k] = SW.field({ type: ["g", "density", "price"].includes(kind) ? "number" : "text", decimal: kind === "density" || kind === "price" || kind === "g",
        label: SW.t(label), name: formName, value: text, unit: REC_UNIT[kind] ? SW.t(REC_UNIT[kind]) : null, mono: !["brand", "name", "material", "line"].includes(kind),
        attrs: { ...(required ? {} : { "aria-required": "false" }), ...(kind === "colour" ? { autocapitalize: "off", spellcheck: "false" } : {}) },
        hint: kind === "colour" ? SW.t("common_field_colour_hint") : null, check: (x) => recParse(kind, x).error || null });
      f._was = text;
      const mark = recMark(reading, k, changed);
      if (mark) f.querySelector(".field__label").append(" ", mark);
      return f;
    })))),
    corrOn ? corrNote("recent_corr_on") : null,
    h("div", { class: "recent__foot" }, box, h("div", { class: "actions" }, SW.btn(SW.t("common_cancel"), { action: "recent-cancel" }), SW.btn(SW.t("common_save_changes"), { type: "submit", cls: "btn--primary" }))));
  const syncDirty = () => { if (REC_FIELDS.some(([k]) => fields[k]._control.value.trim() !== fields[k]._was.trim())) form.dataset.state = "dirty"; else delete form.dataset.state; };
  for (const ev of ["input", "change"]) form.addEventListener(ev, syncDirty);
  const cancelBtn = form.querySelector('[data-action="recent-cancel"]');
  if (cancelBtn) cancelBtn.addEventListener("click", () => { view.editing = false; SW.result(box, null); redraw(rec); });
  const save = () => {
    const values = {}, bad = [];
    for (const [k, , , , kind] of REC_FIELDS) {
      const f = fields[k], now = f._control.value;
      if (now.trim() === f._was.trim()) { SW.fieldError(f, null); continue; }
      const p = recParse(kind, now); SW.fieldError(f, p.error || null);
      if (p.error) bad.push(f); else values[k] = p.value;
    }
    if (bad.length) { bad[0]._control.focus(); return; }
    if (!Object.keys(values).length) { say(box, SW.t("common_nothing_changed"), "neutral"); return; }
    recPost(box, histPath(view.id, "apply"), { item: s.item, values }, (r) => {
      view.editing = false; redraw(r); say(box, recSaved(r, Object.keys(values)), true); corrAfter(view.id, shared);
    }, view);
  };
  return wrap(null, note, form, shared);
}

const recEngine = (p) => {
  const e = p.engine || {}, name = SW.t(e.reader === "local" || p.reader === "local" ? "settings_reader_badge_local" : "settings_reader_engine_cloud");
  return e.model ? SW.t("recent_engine", { engine: name, model: e.model }) : name;
};
const recReread = (p) => h("p", { class: "muted" }, SW.t(typeof p.confidence === "number" ? "recent_reread_sure" : "recent_reread", { engine: recEngine(p), percent: Math.round((p.confidence || 0) * 100) }));

export const recValue = (k, v) => `${recLabel(k)}: ${recShow(REC_FIELD[k] ? REC_FIELD[k][4] : "line", v) ?? SW.t("common_field_empty_value")}`;
export function recChange(k, before, after) {
  const f = REC_FIELD[k], kind = f ? f[4] : "line", old = recShow(kind, before), now = recShow(kind, after);
  return h("li", { class: "changes__item" }, h("span", { class: "changes__key" }, recLabel(k)),
    h("span", { class: "changes__old mono" }, h("span", { class: "sr" }, SW.t("changes_was")), old == null ? SW.t("common_field_empty_value") : old),
    h("span", { "aria-hidden": "true" }, SW.t("recent_arrow")),
    h("span", { class: "changes__new mono" }, h("span", { class: "sr" }, SW.t("changes_becomes")), now == null ? SW.t("common_field_empty_value") : now));
}

function recAsk(rec, s, view, box, redraw, corrOn) {
  const wrap = (...kids) => h("section", { class: "card", "aria-labelledby": "recent-ask" }, h("h3", { class: "detail__heading", id: "recent-ask" }, SW.t("recent_ask_title")), ...kids);
  if (!view.d.ai) return wrap(h("p", { class: "muted" }, SW.t("recent_reader_off")), h("div", { class: "actions" }, h("a", { class: "btn", href: "#features" }, SW.t("nav_features"))), box);
  if (!s) return null;
  const note = SW.field({ type: "textarea", id: "recent-ask-note", label: SW.t("recent_ask_label"), name: "note", placeholder: SW.t("recent_ask_placeholder"), hint: SW.t("recent_ask_hint"), max: 500, value: view.note || "" });
  const sug = h("div", { class: "recent__suggestion", role: "status" }), shared = boxFor(`record:${view.id}:ask-share`);
  const ask = SW.btn(SW.t("recent_ask_button"), { run: () => {
    if (!note._control.value.trim()) { SW.fieldError(note, SW.t("recent_error_note")); note._control.focus(); return; }
    SW.fieldError(note, null);
    if (recFlight.has(histPath(view.id, "revise"))) { say(box, SW.t("common_busy_wait"), "neutral"); return; }
    view.note = note._control.value; view.held = null;
    const asked = view.sent || 0;
    recPost(box, histPath(view.id, "revise"), { item: s.item, note: note._control.value }, (p) => recAnswer(view, box, p, asked));
  } });
  note._control.addEventListener("change", () => { view.note = note._control.value; });
  const showProposal = (p, focus) => {
    if (!p.changes.length) { fill(sug); say(box, SW.t("changes_none"), "neutral"); return; }
    const title = h("h4", { class: "changes__title", id: "recent-suggest", tabindex: "-1" }, SW.t("recent_suggest_title", { count: p.changes.length, engine: recEngine(p) }));
    const accept = SW.btn(SW.t("common_accept"), { cls: "btn--primary", run: () => {
      if (view.editing) return;
      SW.busy(accept, SW.t("common_accepting")); discard.disabled = true;
      recPost(box, histPath(view.id, "apply"), { proposal: p.proposal }, (r) => {
        redraw(r); say(box, [SW.t("changes_accepted", { count: recChanged1(r, p.changes).length, number: r.revisions.length }), ...recFilament(r)].join(" "), true);
        corrAfter(view.id, shared); const t = document.getElementById("recent-ask-note"); if (t) t.focus();
      }, view, (e) => { if (e.data && (e.data.reason === "stale" || e.data.reason === "not_found")) { view.proposal = null; fill(sug); const t = document.getElementById("recent-ask-note"); if (t) t.focus(); } }).finally(() => { if (accept.isConnected) { SW.idle(accept); discard.disabled = false; } });
    } });
    const discard = SW.btn(SW.t("common_discard"), { run: () => { view.proposal = null; fill(sug); say(box, SW.t("recent_result_discarded"), "neutral"); } });
    fill(sug, h("section", { class: "changes", "aria-labelledby": "recent-suggest", "data-proposal": p.proposal }, title,
      p.no_photo ? h("p", { class: "muted" }, SW.t("recent_ask_no_photo")) : null,
      recReread(p), p.note ? h("p", { class: "muted" }, p.note) : null, h("ul", { class: "changes__list" }, p.changes.map((k) => recChange(k, p.before[k], p.after[k]))),
      h("p", { class: "changes__note" }, SW.t("changes_note")), corrOn ? corrNote("recent_corr_on") : null, h("div", { class: "actions" }, discard, accept)));
    if (view.editing) SW.disable(accept, SW.t("recent_accept_while_editing"));
    if (focus) accept.focus();
  };
  view.dropped = () => { if (!view.proposal) fill(sug, h("p", { class: "muted" }, SW.t("recent_answer_dropped"))); };
  view.late = (p) => { const a = document.activeElement; showProposal(p, !a || a === document.body || card_el.contains(a)); };
  const card_el = wrap(note, h("div", { class: "actions" }, ask), sug, box, shared);
  if (view.proposal) showProposal(view.proposal);
  return card_el;
}

function recRevisions(rec, view, box, redraw) {
  const revs = rec.revisions || [], live = revs.filter((v) => !v.undone), last = live[live.length - 1];
  const list = h("ol", { class: "revisions__list", reversed: true, "aria-labelledby": "recent-revisions" }, [...revs].reverse().map((v) => {
    const seen = new Set(), changes = (v.changes || []).filter((c) => !seen.has(c.field) && seen.add(c.field));
    const empty = v.filaments ? (v.undone ? v.filaments.orphaned_by_undo : v.filaments.orphaned) || [] : [];
    return h("li", { class: "revisions__item", "data-state": v.undone ? "undone" : null },
      h("p", {}, h("b", {}, SW.t("revision_title", { number: v.n })), ", ", h("span", { class: "mono" }, recTime(v.at)), ", ", SW.t(v.by === "ai" ? "revision_by_reader" : "revision_by_hand"),
        v.undone ? [" ", SW.t("recent_revision_undone")] : null),
      changes.length ? h("ul", { class: "changes changes--compact" }, changes.map((c) => recChange(c.field, c.old, c.new))) : null,
      v.note ? h("p", { class: "muted" }, SW.t("recent_revision_note", { note: v.note })) : null,
      v.device ? h("p", { class: "muted" }, SW.t("recent_revision_device", { device: v.device })) : null,
      empty.length ? h("p", { class: "muted" }, SW.t("recent_revision_no_spools", { ids: empty.join(", ") })) : null,
      last && v.n === last.n ? SW.btn(SW.t("revision_undo", { number: v.n }), { icon: "undo", run: () => recPost(box, histPath(view.id, "undo"), { revision: v.n }, (r) => {
        redraw(r);
        const gone = ((r.revisions.find((x) => x.n === v.n) || {}).filaments || {}).orphaned_by_undo || [];
        const undoneParts = changes.map((c) => SW.t("revision_undone_result", { number: v.n, field: recLabel(c.field), value: recShow((REC_FIELD[c.field] || [])[4], c.old) || SW.t("common_field_empty_value") }));
        say(box, [...(undoneParts.length ? undoneParts : [SW.t("recent_result_undone", { number: v.n })]), ...(gone.length ? [SW.t("recent_result_filament_empty", { ids: gone.join(", ") })] : [])].join(" "), true);
        const t = document.getElementById("recent-revisions"); if (t) t.focus();
      }, view) }) : null);
  }));
  return h("section", { class: "card revisions", "aria-labelledby": "recent-revisions" },
    h("h3", { class: "detail__heading revisions__title", id: "recent-revisions", tabindex: "-1" }, SW.t("recent_revisions_title", { count: revs.length })),
    revs.length ? list : h("p", { class: "muted" }, SW.t("revision_empty")), box);
}

function recFacts(rec, s, ids) {
  const reading = s ? recReading(rec, s.item) : null, lines = [];
  if (reading) {
    const least = Object.keys(reading.levels).filter((k) => reading.levels[k] === "low" || reading.levels[k] === "medium");
    const bits = [reading.sure != null ? SW.t("recent_read_sure", { percent: reading.sure }) : null, least.length ? SW.t("recent_read_least_sure", { fields: least.map(recLabel).join(", ") }) : null].filter(Boolean);
    if (bits.length) lines.push(SW.t("recent_when_read", { details: bits.join(" · ") }));
  }
  const weighed = [rec.weight != null ? SW.t("recent_weighed", { weight: recShow("g", rec.weight) }) : null, rec.tag ? SW.t("recent_tag_read") : null].filter(Boolean);
  if (weighed.length) lines.push(weighed.join(" · "));
  return h("section", { class: "card", "aria-labelledby": "recent-record" }, h("h3", { class: "detail__heading", id: "recent-record" }, SW.t("recent_record_title")),
    h("dl", { class: "kv" }, kvRow(SW.t("recent_col_added"), h("span", { class: "mono" }, recTime(rec.at))), kvRow(SW.t("recent_record_source"), recSource(rec)),
      kvRow(SW.t("common_field_state"), SW.status(REC_STATE[rec.state] || "as_detected", { small: true, text: REC_STATE[rec.state] ? null : rec.state })),
      kvRow(SW.t("recent_record_spools", { count: ids.length }), ids.length ? h("span", { class: "mono" }, ids.join(", ")) : h("span", { class: "muted" }, SW.t("common_none"))),
      kvRow(SW.t("recent_record_photos"), h("span", { class: "mono" }, rec.photos))),
    ...lines.map((t) => h("p", { class: "muted" }, t)));
}

function recItems(items, view, again, confirmLeave) {
  const s = items.find((x) => x.item === view.item);
  const seg = SW.segmented({ legend: SW.t("recent_items_legend"), legendSr: true, name: "recent-item", value: String(view.item),
    options: items.map((x) => ({ value: String(x.item), label: SW.t("recent_item", { number: x.item + 1 }) })) });
  seg.addEventListener("change", async (e) => {
    const nextItem = Number(e.target.value);
    if (confirmLeave && !(await confirmLeave())) { const prev = seg.querySelector(`input[value="${view.item}"]`); if (prev) prev.checked = true; return; }
    view.item = nextItem; view.editing = false; recDataChanged(view, view.sent = (view.sent || 0) + 1); again();
  });
  return h("div", { class: "recent__items" }, seg, s ? h("p", { class: "muted" }, SW.t("recent_item_line", { ids: s.spool_ids.join(", "), filament: s.filament_id })) : null);
}

export function recDraw(host, view, rec, first, { recSizePicker, recPrintAt, recT, corrOn, pageTitle }) {
  const items = rec.saved || [], box = (k) => boxFor(`record:${view.id}:${k}`);
  if (!items.some((s) => s.item === view.item)) view.item = items.length ? items[0].item : null;
  const s = items.find((x) => x.item === view.item) || null, redraw = (r) => recDraw(host, view, r, false, { recSizePicker, recPrintAt, recT, corrOn, pageTitle });
  view.rec = rec;
  const names = recNames(rec.spools), ids = rec.spools.map((x) => x.spool_id), printIds = ids.filter((n) => Number.isInteger(n));
  const confirmLeaveDirty = async () => { const f = host.querySelector('.recent__form[data-state="dirty"]'); return !f || await SW.leaveAsk(SW.t("recent_fields_title")); };
  const at = view.d.records.findIndex((r) => r.id === view.id);
  const go = async (to) => { if (!(await confirmLeaveDirty())) return; location.hash = "#recent/" + encodeURIComponent(to.id); };
  const newer = at > 0 ? view.d.records[at - 1] : null, older = at >= 0 && at < view.d.records.length - 1 ? view.d.records[at + 1] : null;
  const step = (name, icon, other, cls) => { const b = SW.iconBtn(icon, SW.t(name), { cls, run: () => go(other) }); b.disabled = !other; return b; };
  const title = h("h2", { class: "detail__title", tabindex: "-1" }, names || SW.t("recent_no_spools"),
    rec.spools.length > 1 ? [" ", h("span", { class: "mono" }, SW.t("recent_times", { count: rec.spools.length }))] : null);
  const head = h("header", { class: "recent__head" },
    h("p", { class: "page-head__crumbs" }, h("a", { href: "#recent" }, SW.t("nav_recently_added")), " / ", ids.length ? recSpoolLinks(ids) : SW.t("recent_no_spools")),
    h("div", { class: "recent__bar" }, title, h("div", { class: "actions" }, h("a", { class: "btn btn--ghost", href: "#recent" }, SW.t("common_back")),
      printIds.length ? [recSizePicker(), h("button", { class: "btn btn--ghost recent__print", type: "button", on: { click: () => recPrintAt(printIds) } }, recT("recent_print_labels"))] : null,
      step("detail_newer", "chevron", newer, "recent__newer"), step("detail_older", "chevron", older, "recent__older"))),
    h("p", { class: "page-head__meta" }, h("span", { class: "mono" }, recTime(rec.at)), h("span", {}, recSource(rec)),
      SW.status(REC_STATE[rec.state] || "as_detected", { small: true, text: REC_STATE[rec.state] ? null : rec.state }),
      ids.length ? recSpoolLinks(ids) : h("span", {}, SW.t("recent_no_spools"))));
  const side = h("div", { class: "recent__side" }, recPhotos(rec, view.id, names), recRevisions(rec, view, box("undo"), redraw), recFacts(rec, s, ids));
  const main = h("div", { class: "recent__main" },
    items.length > 1 ? recItems(items, view, () => redraw(rec), confirmLeaveDirty) : null,
    recFields(rec, s, view, box("fields"), redraw, corrOn), recAsk(rec, s, view, box("ask"), redraw, corrOn));
  const had = host.contains(document.activeElement);
  fill(host, head, h("div", { class: "recent__grid" }, main, side));
  if (first && !had && (document.activeElement === document.body || document.activeElement === pageTitle)) title.focus({ preventScroll: true });
}
