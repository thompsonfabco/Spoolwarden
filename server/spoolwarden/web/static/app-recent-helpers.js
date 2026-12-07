// Helpers, field definitions, formatters, and share-corrections reader for Recently Added.
import { SW, api, h } from "./app-core.js";

export const REC_FIELDS = [
  { key: "vendor", label: "common_field_brand", group: "identity", kind: "text", required: true },
  { key: "name", label: "common_field_name", group: "identity", kind: "text", required: true },
  { key: "material", label: "common_field_material", group: "identity", kind: "text", required: true },
  { key: "color_hex", label: "common_field_colour", group: "identity", kind: "colour" },
  { key: "line", label: "common_field_line", group: "other", kind: "text" },
  { key: "net", label: "common_field_net_weight", group: "weights", kind: "number", unit: "unit_g", bad: "field_error_grams" },
  { key: "tare", label: "common_field_empty_spool_weight", group: "weights", kind: "number", unit: "unit_g", bad: "field_error_grams" },
  { key: "density", label: "common_field_density", group: "weights", kind: "number", unit: "unit_g_cm3", bad: "add_review_error_density" },
  { key: "nozzle", label: "common_field_nozzle", group: "temperatures", kind: "whole", unit: "unit_c", example: "220" },
  { key: "bed", label: "common_field_bed", group: "temperatures", kind: "whole", unit: "unit_c", example: "60" },
  { key: "nozzle_range", label: "common_field_nozzle_range", group: "temperatures", kind: "range", unit: "unit_c", example: "190-230" },
  { key: "bed_range", label: "common_field_bed_range", group: "temperatures", kind: "range", unit: "unit_c", example: "50-60" },
  { key: "price_per_kg", label: "common_field_price_per_kg", group: "other", kind: "number", bad: "recent_error_number" },
];
export const REC_GROUPS = [["identity", "common_group_identity"], ["weights", "recent_group_weights"],
  ["temperatures", "common_group_temperatures"], ["other", "common_group_other"]];
export const REC_BY = Object.fromEntries(REC_FIELDS.map((f) => [f.key, f]));
export const recLabel = (k) => (REC_BY[k] ? SW.t(REC_BY[k].label) : k);
export const REC_LEVELS = ["low", "not_rated", "medium", "not_on_label"];
export const recToCheck = (r) => !!(r.confidence && ((r.confidence.low || []).length || (r.confidence.medium || []).length));

export function recSummary(r) {
  const c = r.confidence;
  if (!c) return null;
  const parts = c.level === "high" ? [SW.status("high", { small: true })] : REC_LEVELS.map((lv) => {
    if (lv === "not_rated") return c.level === "not_rated" || r.confidence_rated === false ? h("span", { class: "muted", textContent: SW.t("recent_confidence_not_rated") }) : null;
    const fields = (c[lv] || []).map(recLabel).join(", ");
    return fields ? SW.status(lv, { small: true, text: SW.t("confidence_summary_" + lv, { fields }) }) : null;
  }).filter(Boolean);
  if (!parts.length) return null;
  const line = h("p", { class: "add__summary recent__confidence" });
  parts.forEach((p, i) => line.append(...(i ? [" · ", p] : [p])));
  return line;
}

export function recShow(k, v) {
  if (v == null || v === "") return SW.t("common_field_empty_value");
  if (k === "color_hex") return "#" + String(v).replace("#", "").toUpperCase();
  return REC_BY[k] && REC_BY[k].unit ? `${v} ${SW.t(REC_BY[k].unit)}` : String(v);
}

export const recInput = (f, v) => (v == null ? "" : f.kind === "colour" ? "#" + String(v).replace("#", "").toUpperCase() : String(v));

export function recParse(f, text) {
  const t = String(text).trim();
  if (f.kind === "text") return t || !f.required ? [true, t || null] : [false, SW.t("recent_error_required")];
  if (!t) return [true, null];
  if (f.kind === "colour") { const m = /^#?([0-9a-fA-F]{6})$/.exec(t); return m ? [true, m[1].toUpperCase()] : [false, SW.t("add_card_colour_error")]; }
  if (f.kind === "range") return /^\d{1,3}\s*[-–]\s*\d{1,3}$/.test(t) ? [true, t] : [false, SW.t("common_error_range")];
  if (f.kind === "whole") { const n = /^\d{1,3}$/.test(t) ? Number(t) : 0; return n > 0 && n < 500 ? [true, n] : [false, SW.t("field_error_whole_number", { example: f.example })]; }
  const n = /^\d+([.,]\d+)?$/.test(t) ? Number(t.replace(",", ".")) : 0;
  return n > 0 ? [true, n] : [false, SW.t(f.bad)];
}

export function recSame(f, was, now) {
  if (f.kind === "colour") return String(was ?? "").replace("#", "").toUpperCase() === String(now ?? "");
  if (f.kind === "number" || f.kind === "whole") return was == null ? now == null : Number(was) === now;
  return (was || null) === (now || null);
}

export const recWhen = (at) => String(at || "").slice(0, 16).replace("T", " ");

export function recAge(at) {
  const s = Math.round((Date.now() - Date.parse(at)) / 1000);
  if (!(s >= 0)) return recWhen(at);
  if (s < 60) return SW.t("common_age_seconds", { count: s });
  if (s < 3600) return SW.t("common_age_minutes", { count: Math.floor(s / 60) });
  if (s < 86400) return SW.t("common_age_hours", { count: Math.floor(s / 3600) });
  return recWhen(at);
}

export function recSource(r) {
  const src = r.source === "cli" ? "hand" : (r.source === "web" || r.source === "phone" || r.source === "station") && !r.photos ? "hand" : r.source;
  const key = { phone: "recent_source_phone", web: "recent_source_phone", hand: "recent_source_hand", station: "recent_source_station" }[src];
  return key ? SW.t(key) : String(r.source || "");
}

export function recNames(spools) {
  const base = [...new Set(spools.map((s) => [s.vendor, s.name].filter(Boolean).join(" ")))].join(", ") || SW.t("recent_no_spools");
  return spools.length > 1 ? SW.t("recent_name_many", { name: base, count: spools.length }) : base;
}

export const recSpools = (ids) => (ids.length ? SW.t("recent_spool_label", { count: ids.length, ids: ids.join(", ") }) : SW.t("recent_no_spools"));

const HIST_WORD = { detected: "as_detected", revised_ai: "revised_ai", edited: "edited" };
export const histMark = (state) => (HIST_WORD[state] ? SW.status(HIST_WORD[state], { small: true }) : h("span", { textContent: state }));

export function recFilaments(what, rev) {
  const fl = rev.filaments || {};
  const use = (id, isNew) => SW.t(isNew ? "recent_result_filament_new" : "recent_now_use", isNew ? { filament: id } : { id });
  const left = (ids) => (ids && ids.length ? SW.t("recent_result_filament_empty", { ids: ids.join(", ") }) : "");
  if (what === "undo") return [fl.undo_to || fl.to !== fl.from ? use(fl.undo_to || fl.from, !!fl.undo_to) : "", left(fl.orphaned_by_undo)];
  return [fl.to !== fl.from ? use(fl.to, fl.created) : "", left(fl.orphaned)];
}

export const recChanges = (rev) => [...new Map((rev.changes || []).map((c) => [c.field, c])).values()];

let SHARE = null;
export async function readShare() {
  try { SHARE = await api("share-corrections"); } catch (e) { SHARE = null; }
  return SHARE;
}
export const sharing = () => !!(SHARE && SHARE.actual);
export const getShare = () => SHARE;
