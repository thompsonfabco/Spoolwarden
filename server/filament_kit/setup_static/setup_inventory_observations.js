import { api, hubText, needCode, theCode } from "./setup_core.js";

export function inventoryObservations(data, products) {
  const { h, t, field, check, btn } = globalThis.SW;
  const panel = title => h("details", { class: "inventory-health" }, h("summary", {}, t(title)));
  const text = (key, optional = false) => field({ label: t(key), optional });
  const num = (key, min, max, step) => field({ label: t(key), type: "number", decimal: true,
    attrs: { type: "number", min, max, step } });
  const result = () => h("div", { "aria-live": "polite" });
  function action(label, endpoint, payload, render, output, write = false) {
    const run = async () => {
      try {
        const response = await api("spools/advice/" + endpoint, { ...payload(), authority: data.authority,
          ...(write ? { code: theCode() } : {}) });
        render(response);
      } catch (err) {
        if (err.locked) throw err;
        output.replaceChildren(h("p", { role: "alert" }, hubText(err.message)));
      }
    };
    return btn(t(label), { run: write ? () => needCode(run) : run });
  }
  const tare = panel("obs_tare"), tareOut = result(), content = h("div", {});
  tare.append(content, tareOut);
  tare.addEventListener("toggle", async () => {
    if (!tare.open || content.childElementCount) return;
    try {
      const items = await api("spools/advice/samples", { authority: data.authority });
      const spool = field({ label: t("obs_spool"), type: "select",
        options: items.spools.map(s => ({ value: String(s.id), label: "#" + s.id + " " + (s.name || "") })) });
      const line = text("obs_line"), construction = text("obs_construction"), revision = text("obs_revision");
      const measured = num("obs_measured", 1, 5000, "any"), uncertainty = num("obs_uncertainty", 0, 100, "any");
      const empty = check({ label: t("obs_empty") });
      const payload = () => ({ spool_id: Number(spool._control.value), line: line._control.value,
        construction: construction._control.value, revision: revision._control.value, measured_g: measured._control.valueAsNumber,
        uncertainty_g: uncertainty._control.valueAsNumber, confirmed_empty: empty._control.checked });
      const show = r => tareOut.replaceChildren(h("p", {}, t("obs_summary", {
        accepted: r.accepted, total: r.samples, outliers: r.quarantined, low: r.min_g ?? "—", high: r.max_g ?? "—",
        uncertainty: r.scale_uncertainty_g ?? "—" })), h("p", {}, r.suggested_g == null ? t("obs_more") : t("obs_suggested", { grams: r.suggested_g })));
      content.replaceChildren(spool, line, construction, revision, action("obs_show", "tare", payload, show, tareOut),
        measured, uncertainty, empty, action("obs_weigh", "weigh-empty", payload, show, tareOut, true));
    } catch (err) { tareOut.replaceChildren(h("p", { role: "alert" }, hubText(err.message))); }
  });
  const ratings = panel("obs_ratings"), ratingOut = result();
  const product = field({ label: t("shopping_product"), type: "select", options: products });
  const printer = text("obs_printer"), preset = text("obs_profile"), nozzle = num("adv_nozzle", 0.1, 4, "any");
  const conditions = text("obs_conditions"), notes = text("obs_notes", true);
  const scores = Object.fromEntries(["adhesion", "stringing", "dimensions", "quality"].map(k => [k, num("obs_" + k, 1, 5, 1)]));
  let entry = null;
  const showRatings = r => ratingOut.replaceChildren(...(r.groups.length ? r.groups.map(group => h("section", {},
    h("h4", {}, [group.printer, group.preset, group.nozzle_mm + " mm", group.conditions].join(" · ")),
    h("p", {}, t("obs_count", { count: group.count })), ...Object.entries(group.scores).map(([k, v]) =>
      h("p", {}, t("obs_" + k) + " · " + v.median + " (" + v.range.join("–") + ")")),
    ...group.observations.map(obs => h("p", {}, obs.at, " · ", Object.entries(obs.scores).map(([k, v]) => t("obs_" + k) + " " + v).join(" · "),
      obs.notes ? " · " + obs.notes : "")))) : [h("p", {}, t("obs_none"))]));
  const productId = () => ({ filament_id: Number(product._control.value) });
  const payload = () => ({ ...productId(), printer: printer._control.value, preset: preset._control.value,
    nozzle_mm: nozzle._control.valueAsNumber, conditions: conditions._control.value, notes: notes._control.value || null,
    entry: entry ||= Array.from(crypto.getRandomValues(new Uint32Array(4)), v => v.toString(16).padStart(8, "0")).join(""),
    ...Object.fromEntries(Object.entries(scores).map(([k, f]) => [k, f._control.valueAsNumber])) });
  ratings.append(product, action("obs_list", "ratings", productId, showRatings, ratingOut),
    printer, preset, nozzle, conditions, notes, ...Object.values(scores),
    action("obs_rate", "rate", payload, r => { entry = null; showRatings(r); }, ratingOut, true), ratingOut);
  return [tare, ratings];
}
