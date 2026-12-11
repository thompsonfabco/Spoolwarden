// Spool review/edit card builder for Add spools.
import { SEALED, SW, densityFor, getStorage, h, placeEntries, storageWatchers } from "./app-core.js";
import { ADD_LABEL, ADD_NUMBER, COL, addHex, addHexFull, addParse, addSummary, addSummaryLine, missing, sentence, textOf } from "./app-add-helpers.js";

function hintBase(it, key) {
  if (it._fill[key]) return it._fill[key] === "brand" ? SW.t("add_hint_from_brand_list") : SW.t("add_hint_typical_for", { material: it._fill[key] });
  if (it._est.includes(key)) return SW.t("add_hint_estimated");
  if (it._levels[key] === "medium" || it._levels[key] === "low") return SW.t("confidence_unsure_hint");
  if (key === "name") return SW.t("add_card_name_help");
  if (key === "line") return SW.t("add_card_line_help");
  if (key === "note") return SW.t("add_card_note_help");
  if (key === "price_per_kg") return it.price_line ? SW.t("add_card_price_help", { price_line: it.price_line.replace(/^Price: /, "") }) : "";
  if (key === "gross") return Number(it.count) > 1 ? SW.t("add_card_gross_single") : SW.t("common_hint_leave_empty_full");
  return "";
}

function setupLocationSelect(mk, it) {
  const location = mk("location", { type: "select", value: it.location || "", hint: "", options: [{ value: "", label: SW.t("storage_automatic") }] });
  const placeNote = location.querySelector(".field__hint");
  location._control.addEventListener("change", () => { placeNote.textContent = ""; });
  const locationOptions = () => {
    const list = placeEntries().map((e) => ({ value: e.value, label: e.label }));
    if (!getStorage() && SEALED && !list.some((e) => e.value === SEALED)) list.push({ value: SEALED, label: SEALED });
    const at = location._control.value;
    if (at && !list.some((e) => e.value === at)) list.push({ value: at, label: at });
    return [{ value: "", label: SW.t("storage_automatic") }, ...list];
  };
  const paintOptions = () => {
    const at = location._control.value || it.location || "";
    location._control.replaceChildren(...locationOptions().map((o) => h("option", { value: o.value, text: o.label })));
    location._control.value = at;
  };
  location._control.value = it.location || ""; paintOptions();
  const watcher = () => { if (location._control.isConnected || !location._wasConnected) { if (location._control.isConnected) location._wasConnected = true; paintOptions(); } };
  // a card is repainted when the places change while it is on the screen; one that is removed stops listening (until Undo brings it back)
  const watch = () => { if (!storageWatchers.includes(watcher)) storageWatchers.push(watcher); };
  const unwatch = () => { const at = storageWatchers.indexOf(watcher); if (at >= 0) storageWatchers.splice(at, 1); };
  watch();
  location._control.setAttribute("aria-required", "false");
  return { location, placeNote, watch, unwatch };
}

function buildColourField(mk, id, it, edit) {
  const colourField = mk(COL, { optional: true, mono: true, unit: "#", placeholder: SW.t("add_card_colour_placeholder"), value: it.color_hex ? addHexFull(it.color_hex) : "" });
  const toolSw = SW.swatch("");
  const picker = h("input", { class: "add__picker", type: "color", value: addHex(it.color_hex).toLowerCase() || "#808080", "aria-labelledby": id + "-pick",
    on: { input: (e) => { colourField._control.value = e.target.value.toUpperCase(); edit(COL, colourField._control.value); SW.fieldError(colourField, sentence(it, COL)); } } });
  const box = colourField.querySelector(".field__box");
  box.querySelector(".field__unit").remove();
  box.append(h("span", { class: "add__colour-tools" }, toolSw, h("span", { class: "sr", id: id + "-pick", textContent: SW.t("add_card_colour_pick") }), picker));
  colourField.classList.add("add__colour");
  return { colourField, toolSw };
}

export function buildAddCard(it, { getVendorTare, needsLook, line, saveSoon, changed, removeItem }) {
  const id = SW.uid("spool"), fields = {};
  const sw = SW.swatch(""), title = h("h3", { class: "add__title", id: id + "-title" }), chips = h("span", { class: "add__chips" });
  const sum = h("p", { class: "add__sum muted" }), att = h("div", { class: "add__att" }), body = h("div", { class: "add__body", id: id + "-body" });
  const expand = h("button", { class: "btn btn--ghost btn--icon add__expand", type: "button", "aria-controls": body.id, on: { click: () => open(body.hidden) } }, SW.icon("chevron"));
  const el = h("article", { class: "add__card", tabindex: "-1", "aria-labelledby": title.id }, h("header", { class: "add__head" }, sw,
    h("div", { class: "add__main" }, title, chips, sum, att), expand), body);
  function open(on) { it._open = on; body.hidden = !on; expand.setAttribute("aria-expanded", String(on)); el.classList.toggle("add__card--open", on); if (on) saveSoon(); }
  const mk = (key, o = {}) => {
    const f = SW.field({ label: SW.t(o.label || ADD_LABEL[key]), optional: o.optional, hint: "", mono: o.mono, unit: o.unit, decimal: o.decimal, type: o.type || "text",
      value: ADD_NUMBER.has(key) ? (key in it._text ? it._text[key] : it[key] ?? "") : o.value ?? it[key] ?? "", placeholder: o.placeholder, attrs: o.attrs, options: o.options, row: false });
    fields[key] = f;
    f._control.addEventListener("input", () => edit(key, f._control.value));
    f._control.addEventListener("change", () => SW.fieldError(f, sentence(it, key)));
    return f;
  };
  function fillDefault(key, value, why) {
    if (value == null || textOf(it, key) !== "") return;
    it[key] = value; fields[key]._control.value = String(value); it._fill[key] = why;
  }
  function paintGross() {
    const f = fields.gross; if (!f) return;
    f.hidden = !!it.sealed;
    const one = Number(it.count) > 1;
    f._control.readOnly = one; f._control.setAttribute("aria-disabled", String(one)); if (!one) f._control.removeAttribute("aria-disabled");
  }
  function edit(key, value) {
    if (ADD_NUMBER.has(key)) { it._text[key] = value; const n = addParse(value, key); it[key] = value.trim() === "" || Number.isNaN(n) ? null : n; }
    else if (key === COL) it.color_hex = value.trim().replace(/^#/, "");
    else it[key] = value;
    it._edited = true; delete it._levels[key]; delete it._fill[key]; delete it._problems[key];
    if (key === COL) it._fact = "";
    it._est = it._est.filter((x) => x !== key);
    if (key === "material") fillDefault("density", densityFor(it.material), it.material.trim());
    if (key === "vendor") fillDefault("tare", getVendorTare().get(it.vendor.trim().toLowerCase()), "brand");
    if (fields[key]._error && fields[key].dataset.state === "error") SW.fieldError(fields[key], sentence(it, key));
    if (key === "count") paintGross();
    paint(); changed(it);
  }
  const { colourField, toolSw } = buildColourField(mk, id, it, edit);
  const { location, placeNote, watch, unwatch } = setupLocationSelect(mk, it);
  const sealed = SW.toggle({ label: SW.t("common_still_sealed"), checked: !!it.sealed, hint: it.sealed_reason ? SW.t("add_review_reader_reason", { reason: it.sealed_reason }) : undefined });
  sealed._control.addEventListener("change", () => {
    it.sealed = sealed._control.checked; it.location = it.sealed ? SEALED : ""; location._control.value = it.location;
    it._edited = true; paintGross(); paint(); changed(it);
  });
  const gross = mk("gross", { optional: true, decimal: true, unit: "g" }); paintGross();
  const pair = (...kids) => h("div", { class: "add__pair" }, ...kids);
  const set = (name, ...kids) => h("fieldset", { class: "add__set" }, h("legend", { class: "add__legend", textContent: name }), ...kids);
  body.append(h("div", { class: "add__sets" },
    set(SW.t("common_group_identity"), mk("vendor", { attrs: { list: "addVendors", autocapitalize: "words" } }), mk("name"), mk("material"), colourField, mk("line", { optional: true })),
    set(SW.t("add_group_amount"), pair(mk("count", { type: "number" }), mk("density", { type: "number", optional: true, decimal: true, unit: "g/cm³" })),
      pair(mk("net", { type: "number", decimal: true, unit: "g" }), mk("tare", { type: "number", optional: true, decimal: true, unit: "g" }))),
    set(SW.t("add_group_state"), sealed, gross),
    set(SW.t("add_group_print"), pair(mk("nozzle", { type: "number", optional: true, unit: "°C" }), mk("bed", { type: "number", optional: true, unit: "°C" }))),
    set(SW.t("add_group_storage"), location),
    set(SW.t("common_group_other"), mk("lot", { optional: true, mono: true }), mk("price_per_kg", { type: "number", optional: true, decimal: true }), mk("note", { optional: true }))),
    h("div", { class: "add__foot" }, SW.btn(SW.t("common_remove"), { cls: "btn--ghost", icon: "trash", run: () => removeItem(it) })));

  function paint() {
    const name = `${it.vendor} ${it.name}`.trim() || SW.t("add_card_new_spool");
    title.textContent = name; expand.setAttribute("aria-label", SW.t("add_card_expand", { title: name })); expand.setAttribute("aria-expanded", String(!body.hidden));
    const hexS = addHex(it.color_hex);
    for (const s of [sw, toolSw]) { SW.paint(s, hexS); s.classList.toggle("swatch--none", !hexS); }
    chips.replaceChildren(h("span", { class: "add__chip", textContent: it.existing_filament_id ? SW.t("add_existing_filament", { id: SW.t("common_filament_number", { id: it.existing_filament_id }) }) : SW.t("add_new_filament") }),
      ...(Number(it.count) > 1 ? [h("span", { class: "add__chip mono", textContent: SW.t("add_card_chip_count", { count: it.count }) })] : []));
    const hex = addHexFull(it.color_hex);
    sum.textContent = [it.material, hex || SW.t("common_no_colour"), it.net != null ? SW.t("common_grams", { grams: it.net }) : "",
      it.sealed ? SW.t("common_sealed") : it.gross != null ? SW.t("add_card_opened", { grams: it.gross }) : SW.t("add_preview_opened"),
      it.location || SW.t("storage_automatic")].filter(Boolean).join(" · ");
    const miss = missing(it), kids = [];
    if (miss.length) kids.push(line("bad", SW.t("add_review_needs", { fields: miss.map((k) => SW.t(ADD_LABEL[k])).join(", ") })));
    const conf = addSummaryLine(addSummary([it._levels]));
    if (conf && Object.values(it._levels).some((v) => v === "low" || v === "medium" || v === "not_on_label")) kids.push(conf);
    for (const [k, msg] of Object.entries(it._problems)) if (!fields[k] || fields[k].closest("[hidden]")) kids.push(line("bad", msg));
    att.replaceChildren(...kids);
    for (const [key, f] of Object.entries(fields)) {
      const base = hintBase(it, key);
      f._hint.textContent = key === COL && it._fact ? [base, it._fact].filter(Boolean).join(" ") : base;
      const label = f.querySelector(".field__label"); label.querySelector(".add__mark")?.remove();
      const lv = it._levels[key]; if (lv === "medium" || lv === "low" || lv === "not_on_label") label.append(" ", SW.status(lv, { small: true, cls: "add__mark" }));
    }
  }
  open(it._open === undefined ? needsLook(it) : it._open); paint();
  return {
    el, open, paint, watch, unwatch, place: (text) => { placeNote.textContent = text || ""; }, control: (k) => (fields[k] ? fields[k]._control : null),
    problems(list) { it._problems = {}; for (const p of list) it._problems[p.field || "_"] = p.message; for (const [k, f] of Object.entries(fields)) SW.fieldError(f, sentence(it, k)); paint(); },
    showErrors() { for (const [k, f] of Object.entries(fields)) SW.fieldError(f, sentence(it, k)); },
    refill() { if (textOf(it, "tare") !== "") return false; const v = getVendorTare().get(it.vendor.trim().toLowerCase()); if (v == null) return false; fillDefault("tare", v, "brand"); paint(); return true; },
  };
}
