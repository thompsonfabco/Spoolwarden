// Constants, parsers, confidence summary, draft validation, and photo utilities for Add spools.
import { MAX_EDGE, QUALITY, SW, h, openHere, tt } from "./app-core.js";
import { sharing } from "./app-recent-helpers.js";

export const ADD_MAX_PHOTOS = 8, ADD_PAGE = 50, ADD_FIND_LIMIT = 60;
export const ADD_DRAFT = "spoolwarden.draft.add", ADD_NEW = "spoolwarden.draft.add-new";
export const ADD_SENT = "spoolwarden.draft.add-sent"; // the Add that was sent and has no answer yet, exactly as it was sent
export const ADD_ADDED = "spoolwarden.draft.added", ADD_ADDED_MAX = 1000; // the keys of the cards that were added, the newest last, and how many are kept
export const ADD_RATED = "vendor name material color_hex net tare density nozzle bed price_per_kg".split(" ");
export const COL = ADD_RATED[3];
export const ADD_LABEL = {
  vendor: "common_field_brand", name: "common_field_name", material: "common_field_material", color_hex: "common_field_colour",
  count: "common_field_spools", density: "common_field_density", net: "common_field_net_weight", tare: "common_field_empty_spool_weight",
  gross: "common_field_weight_with_spool", nozzle: "common_field_nozzle", bed: "common_field_bed", price_per_kg: "common_field_price_per_kg",
  lot: "common_field_lot", line: "common_field_line", note: "common_field_note", location: "common_field_location",
};
export const ADD_REQUIRED = ["vendor", "name", "material", "count", "net"];
export const ADD_NUMBER = new Set(["count", "net", "tare", "density", "nozzle", "bed", "gross", "price_per_kg"]);
export const ADD_HEX = /^#?([0-9a-f]{6}|[0-9a-f]{8})$/i;
export const addHexFull = (s) => { const m = ADD_HEX.exec(String(s || "")); return m ? "#" + m[1].toUpperCase() : ""; };
export const addHex = (s) => { const m = ADD_HEX.exec(String(s || "")); return m ? "#" + m[1].slice(0, 6).toUpperCase() : ""; };
export const ADD_GRAMS = new Set(["net", "tare", "gross"]), ADD_WHOLE = new Set(["count", "nozzle", "bed"]);
export const isObj = (v) => !!v && typeof v === "object" && !Array.isArray(v);
export const textOf = (it, k) => String(k in it._text ? it._text[k] : it[k] ?? "").trim();

// Reusable local defaults for future intake drafts; product fields take precedence.
export function intakeDefaults(raw) {
  const defaults = {};
  if (!isObj(raw)) return defaults;
  if (raw.material != null) {
    if (typeof raw.material !== "string" || raw.material.length > 100) throw new Error(SW.t("draft_defaults_invalid"));
    if (raw.material.trim()) defaults.material = raw.material.trim();
  }
  for (const key of ["net", "count"]) {
    if (raw[key] == null || raw[key] === "") continue;
    const value = Number(raw[key]);
    if (!(Number.isFinite(value) && value > 0) || (key === "count" && !Number.isSafeInteger(value)))
      throw new Error(SW.t("draft_defaults_invalid"));
    defaults[key] = value;
  }
  if (typeof raw.sealed === "boolean") defaults.sealed = raw.sealed;
  return defaults;
}

export function newIntakeItem(defaults, product = {}, sealedLocation = "") {
  const item = { vendor: "", name: "", material: "", count: 1, net: 1000, tare: null, density: null,
    color_hex: "", sealed: true, price_per_kg: "", photos: [], estimates: [], match: "new filament", hand: true,
    ...defaults };
  for (const [key, value] of Object.entries(product)) {
    if (value !== null && value !== undefined && value !== "") item[key] = value;
  }
  item.location = item.sealed ? sealedLocation : "";
  return item;
}

export function duplicateProduct(record) {
  const f = record.spool?.filament;
  if (!f || !Number.isInteger(f.id) || !record.inventory_authority) return null;
  return { vendor: f.vendor?.name, name: f.name, material: f.material, net: f.weight,
    tare: f.spool_weight ?? f.vendor?.empty_spool_weight, density: f.density, color_hex: f.color_hex,
    nozzle: f.settings_extruder_temp, bed: f.settings_bed_temp, existing_filament_id: f.id, match: "existing filament",
    duplicate_product: { id: f.id, authority: record.inventory_authority } };
}

export function addParse(text, key) {
  let t = String(text).trim();
  if (ADD_WHOLE.has(key) && t.includes(",")) return NaN;
  t = ADD_GRAMS.has(key) && /^[1-9]\d{0,2}(,\d{3})+(\.\d+)?$/.test(t) ? t.replace(/,/g, "") : t.replace(",", ".");
  if (key === "price_per_kg" && !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(t)) return NaN;
  const n = Number(t);
  return t !== "" && Number.isFinite(n) ? n : NaN;
}

export function addSummary(levelsList) {
  const out = { low: [], medium: [], not_on_label: [] };
  let unrated = false, any = false;
  for (const lv of levelsList) {
    for (const k of ADD_RATED) {
      const v = lv[k];
      if (!(k in lv)) continue;
      any = true;
      if (v == null) unrated = true;
      else if (v in out && !out[v].includes(k)) out[v].push(k);
    }
  }
  if (!any) return null;
  const level = out.low.length ? "low" : unrated ? "not_rated" : out.medium.length ? "medium" : out.not_on_label.length ? "not_on_label" : "high";
  return { level, ...out };
}

export function addSummaryLine(sum) {
  if (!sum) return null;
  const names = (keys) => keys.map((k) => SW.t(ADD_LABEL[k])).join(", ");
  const parts = [];
  if (sum.level === "high") parts.push(SW.status("high", { small: true }));
  if (sum.low.length) parts.push(SW.status("low", { small: true, text: SW.t("confidence_summary_low", { fields: names(sum.low) }) }));
  if (sum.level === "not_rated") parts.push(h("span", { class: "muted", textContent: SW.t("add_found_not_rated") }));
  if (sum.medium.length) parts.push(SW.status("medium", { small: true, text: SW.t("confidence_summary_medium", { fields: names(sum.medium) }) }));
  if (sum.not_on_label.length) parts.push(SW.status("not_on_label", { small: true, text: SW.t("confidence_summary_not_on_label", { fields: names(sum.not_on_label) }) }));
  const line = h("p", { class: "add__summary" });
  parts.forEach((p, i) => line.append(...(i ? [" · ", p] : [p])));
  return parts.length ? line : null;
}

export const missing = (it) => ADD_REQUIRED.filter((k) => textOf(it, k) === "");
export function wrong(it, k) {
  const t = textOf(it, k), n = ADD_NUMBER.has(k) ? addParse(t, k) : 0;
  if (k === COL) return t === "" || ADD_HEX.test(t) ? null : SW.t("add_card_colour_error");
  if (!ADD_NUMBER.has(k) || t === "") return null;
  if (k === "count") return Number.isInteger(n) && n >= 1 ? null : SW.t("add_card_spools_error");
  if (k === "density") return n > 0 ? null : SW.t("add_review_error_density");
  if (k === "nozzle" || k === "bed") return Number.isInteger(n) && n > 0 ? null : SW.t("add_review_error_degrees");
  if (k === "price_per_kg") return n >= 0 ? null : SW.t("add_card_price_error");
  if (ADD_GRAMS.has(k) && /^\d+\.\d{3}$|^\d+[.,]0{4,}$/.test(t)) return SW.t("add_card_grams_plain");
  return n > 0 ? null : SW.t(k === "gross" ? "field_error_grams" : "common_error_grams");
}
export const sentence = (it, k) => it._problems[k] || wrong(it, k);
export const invalid = (it) => [...ADD_REQUIRED, "density", "tare", "gross", "nozzle", "bed", "price_per_kg", COL]
  .filter((k) => (k === "gross" && (it.sealed || Number(it.count) > 1) ? false : wrong(it, k)));

export const wire = (it) => {
  const w = Object.fromEntries(Object.entries(it).filter(([k]) => k[0] !== "_"));
  if (Number(w.count) > 1 || w.sealed !== false) delete w.gross;
  if (w.price_per_kg === 0) delete w.price_per_kg; // Zero means no price, as in CSV imports.
  return w;
};

export const colourFact = (it) => {
  if (!it.color_name && !it.color_family) return "";
  const name = it.color_name && it.color_name !== "unknown" ? it.color_name : "";
  return !name ? SW.t("add_read_colour_none") : it.color_family ? SW.t("add_read_colour_family", { name, family: it.color_family }) : SW.t("add_read_colour_name", { name });
};

function tidy(it) {
  const out = { ...it }, typed = isObj(it._text) ? { ...it._text } : {};
  for (const k of ["vendor", "name", "material"]) out[k] = typeof it[k] === "string" ? it[k] : it[k] == null || typeof it[k] === "object" || typeof it[k] === "boolean" ? "" : String(it[k]);
  for (const k of ADD_NUMBER) {
    const v = out[k];
    if (v == null || v === "" || (typeof v === "number" && Number.isFinite(v))) continue;
    if (typeof v === "string") {
      if (!(k in typed)) typed[k] = v;
      const n = addParse(v, k);
      out[k] = Number.isFinite(n) ? n : null;
    } else out[k] = null;
  }
  out._text = typed;
  return out;
}

// The cards of a stored draft, each with a key; a draft of an older page has none, so its place in that draft is the key
export const keyed = (d) => (isObj(d) && Array.isArray(d.items) ? d.items.filter(isObj) : [])
  .map((it, i) => ({ ...it, _key: typeof it._key === "string" ? it._key : [d.tab, d.started, it._id, i].join(".") }));
// The keys an added card takes out of the drafts: its own and those it had before it was changed in a second tab
export const keysOf = (it) => [it._key, ...(Array.isArray(it._was) ? it._was : [])];

export function cleanDraft(d) {
  if (!isObj(d) || d.v !== 1 || !Array.isArray(d.items)) return null;
  const its = keyed(d).map(tidy), note = typeof d.note === "string" ? d.note : "";
  if (!its.length && !note.trim()) return null;
  const f = isObj(d.found) ? d.found : null, list = (v) => (Array.isArray(v) ? v : []), sum = f && isObj(f.summary) ? f.summary : null;
  return { ...d, items: its, note, readId: typeof d.readId === "string" ? d.readId : null, tag: isObj(d.tag) ? d.tag : null,
    found: f && { ...f, count: Number(f.count) || 0, photos: Number(f.photos) || 0, reader: String(f.reader || ""), model: String(f.model || ""), tier: String(f.tier || ""),
      note: typeof f.note === "string" ? f.note : "", questions: list(f.questions).filter((q) => typeof q === "string"), tag: isObj(f.tag) ? f.tag : null,
      scale: isObj(f.scale) ? f.scale : null, usage: isObj(f.usage) ? f.usage : null,
      summary: sum && ["low", "medium", "not_on_label"].every((k) => Array.isArray(sum[k])) ? sum : null } };
}

// The stored Add without an answer, or null
export const cleanSent = (d) => (isObj(d) && typeof d.id === "string" && isObj(d.body) && isObj(d.body.save_replay_v1)
  && d.body.save_replay_v1.save_id === d.id ? { ...d, keys: Array.isArray(d.keys) ? d.keys : [] } : null);

// A random UUID; `randomUUID` is missing on a page without TLS
export function newSaveId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 15) | 64; b[8] = (b[8] & 63) | 128;
  return [...b].map((x) => x.toString(16).padStart(2, "0")).join("").replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, "$1-$2-$3-$4-$5");
}

export function ageText(ms) {
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 3600) return SW.t("common_age_minutes", { count: Math.max(1, Math.round(s / 60)) });
  if (s < 86400) return SW.t("common_age_hours", { count: Math.round(s / 3600) });
  return s < 172800 ? SW.t("home_draft_yesterday") : new Date(ms).toLocaleDateString();
}

export async function shrinkPhoto(file) {
  const url = URL.createObjectURL(file);
  let c = null;
  try {
    const img = new Image(); img.src = url; await img.decode();
    const s = Math.min(1, MAX_EDGE / Math.max(img.naturalWidth, img.naturalHeight));
    c = document.createElement("canvas");
    c.width = Math.round(img.naturalWidth * s); c.height = Math.round(img.naturalHeight * s);
    c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
    return await new Promise((ok) => c.toBlob(ok, "image/jpeg", QUALITY));
  } finally {
    URL.revokeObjectURL(url);
    if (c) { c.width = 0; c.height = 0; }
  }
}

export function openPhotoSheet(photos, i, opener, onRemove) {
  let n = i;
  const img = h("img", { class: "add__big", src: photos[n].url, alt: "" });
  const prev = SW.btn(SW.t("common_previous"), { action: "previous", run: () => move(-1) });
  const next = SW.btn(SW.t("common_next"), { action: "next", run: () => move(1) });
  const dlg = SW.sheet({ title: SW.t("photo_position", { number: n + 1, total: photos.length }), body: img,
    foot: [prev, next, SW.btn(SW.t("add_photo_remove_this"), { cls: "btn--danger", run: () => { dlg.close(); onRemove(n); } }),
      SW.btn(SW.t("common_close"), { run: () => dlg.close() })] });
  function paint() {
    const pos = SW.t("photo_position", { number: n + 1, total: photos.length });
    img.src = photos[n].url;
    dlg.querySelector(".sheet__title").textContent = pos;
    prev.setAttribute("aria-disabled", String(n === 0));
    next.setAttribute("aria-disabled", String(n >= photos.length - 1));
  }
  function move(by) { if (n + by >= 0 && n + by < photos.length) { n += by; paint(); } }
  paint(); openHere(dlg, opener);
}

export function drawFoundSummary(foundBox, found, line, group) {
  if (!found) { foundBox.replaceChildren(); return; }
  const f = found, kids = [line(f.count ? "ok" : "warn", f.count ? SW.t("add_found_result", { count: f.count, photos: f.photos }) : SW.t("add_found_none"))];
  const tier = String(f.tier || "").toLowerCase(), cpuGpu = tier === "cpu" ? SW.t("add_found_tier_cpu") : tier === "gpu" ? SW.t("add_found_tier_gpu") : "";
  const engine = f.reader === "local" ? SW.t("add_found_engine_local") : SW.t("add_found_engine_cloud"), model = f.reader === "local" ? cpuGpu : f.model;
  kids.push(h("p", { class: "muted", textContent: model ? SW.t("add_found_reader", { engine, model }) : SW.t("add_found_reader_only", { engine }) }));
  const sum = addSummaryLine(f.summary);
  if (sum) kids.push(sum);
  if (f.count && !f.rated) kids.push(h("p", { class: "muted", textContent: SW.t("add_found_not_rated_hint") }));
  if ((f.questions || []).length) kids.push(h("div", { class: "add__asks" }, h("h3", { class: "add__asks-title", textContent: SW.t("add_found_questions") }),
    h("ul", {}, ...(f.questions || []).map((q) => h("li", { textContent: q })))));
  if (f.tag) kids.push(SW.banner({ kind: "info", inline: true, text: SW.t("add_found_tag_notice", { tag: f.tag.nfc_id, seconds: f.tag.age_seconds,
    reader: SW.t(/^station$/.test(f.tag.reader) ? "common_reader_the_weigh_station" : "common_reader_the_tag_reader") }) }));
  if (f.scale) kids.push(SW.banner({ kind: "info", inline: true, text: SW.t(f.filled ? "add_found_scale_used" : "add_found_scale_unused", { grams: f.scale.grams, seconds: f.scale.age_seconds }) }));
  if (f.note) kids.push(h("p", { class: "muted", textContent: f.note }));
  const u = f.usage, used = u && u.input_tokens != null ? SW.t("add_found_usage", { tokens_in: u.input_tokens, tokens_cached: u.cached || 0, tokens_out: u.output_tokens || 0 })
    : u && u.ms != null ? SW.t("add_found_usage_time", { seconds: (u.ms / 1000).toFixed(1) }) : "";
  if (used) kids.push(h("details", { class: "add__details" }, h("summary", { textContent: SW.t("common_details") }), h("p", { class: "mono", textContent: used })));
  if (f.count && sharing()) kids.push(h("p", { class: "muted add__share" }, SW.icon("info", "icon--s"), " ", tt("corr_add_on")));
  foundBox.replaceChildren(group(SW.t("add_found_title"), ...kids));
}
