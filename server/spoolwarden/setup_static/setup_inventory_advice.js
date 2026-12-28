import { inventoryObservations } from "./setup_inventory_observations.js";
import { api, hubText, needCode, theCode } from "./setup_core.js";

export function inventoryAdvice() {
  const { h, t, field, check, btn } = globalThis.SW;
  const body = h("div", {});
  const panel = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_title")), body);
  const num = (key, initial, optional = false) => field({ label: t(key), type: "number", decimal: true,
    optional, value: initial, attrs: { type: "number", min: "0", step: "any" } });
  const value = f => f._control.value === "" ? null : f._control.valueAsNumber;
  const warn = (where, e) => where.replaceChildren(h("p", { role: "alert" }, hubText(e.message)));
  function draw(data) {
    const options = data.products.map(f => ({ value: String(f.id), label: [f.vendor, f.name, f.material, "#" + f.id].filter(Boolean).join(" · ") }));
    if (!options.length) { body.replaceChildren(h("p", {}, t("shopping_empty"))); return; }
    const sku = field({ label: t("shopping_product"), type: "select", options });
    const grams = num("adv_demand", "250"), temp = num("adv_temp", "", true), nozzle = num("adv_nozzle", "", true);
    const hardened = field({ label: t("adv_hardened"), type: "select", options: [
      { value: "", label: t("common_unknown") }, { value: "yes", label: t("common_yes") }, { value: "no", label: t("adv_no") }] });
    const place = field({ label: t("adv_preferred"), optional: true });
    const finish = check({ label: t("adv_finish"), checked: true }), swap = check({ label: t("adv_swap") });
    const results = h("div", { "aria-live": "polite" });
    const rounded = n => Math.round(n * 1000) / 1000; // a subtraction of grams leaves binary fractions
    const held = s => s.committed_g > 0 ? " · " + t("adv_reserved", { grams: rounded(s.committed_g) }) : "";
    const basis = res => h("p", {}, t(res.reserved === "net" ? "adv_stock_net" : "adv_stock"));
    const description = r => h("li", {}, h("a", { href: "#spools/" + r.id }, "#" + r.id), " · ", t("adv_" + r.reason),
      " · ", r.reason === r.match ? "" : t("adv_" + r.match) + " · ", r.usable_g == null ? t("common_unknown") : rounded(r.usable_g) + " g",
      held(r),
      " · ", t(r.state === "opened" ? "adv_opened" : "common_sealed"), " · ", r.location || t("common_unknown"),
      " · ", t("adv_dates", { expiry: r.expiry || t("common_unknown"), age: r.age_date || t("common_unknown") }));
    const rank = btn(t("adv_rank"), { run: async () => {
      try {
        const result = await api("spools/advice/rank", { authority: data.authority, filament_id: Number(sku._control.value),
          grams: value(grams), temperature_c: value(temp), nozzle_mm: value(nozzle),
          hardened: hardened._control.value ? hardened._control.value === "yes" : null,
          location: place._control.value, finish_partials: finish._control.checked, manual_swap: swap._control.checked });
        results.replaceChildren(basis(result), h("p", {}, t("adv_order")),
          h("ol", {}, ...result.eligible.map(description)), h("ul", {}, ...result.excluded.map(description)));
        if (result.manual_swap.length) results.append(h("p", {}, t("adv_combined", { grams: result.combined_g })),
          h("ol", {}, ...result.manual_swap.map(description)));
      } catch (e) { warn(results, e); }
    } });
    const name = field({ label: t("adv_group_name") }), choices = field({ label: t("adv_members"), type: "select", options, attrs: { multiple: "multiple" } });
    const tol = num("adv_tolerance", 0), min = num("adv_nozzle_min", "0.4");
    const reinforced = check({ label: t("adv_requires_hardened") });
    const message = h("div", { "aria-live": "polite" });
    const review = (label, form) => btn(t(label), { run: () => needCode(async () => {
      try { draw(await api("spools/advice/groups", { code: theCode(), authority: data.authority, revision: data.revision, ...form() })); }
      catch (e) { if (e.locked) throw e; warn(message, e); }
    }) });
    const groups = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_groups")),
      ...Object.entries(data.groups).map(([n, ids]) => h("p", {}, n + " · " + ids.join(", "), review("adv_remove", () => ({ name: n, remove: true })))),
      name, choices, tol, min, reinforced, review("adv_approve", () => ({ name: name._control.value,
        ids: [...choices._control.selectedOptions].map(o => Number(o.value)), color_delta: value(tol), nozzle_min_mm: value(min),
        hardened: reinforced._control.checked })), message);
    const coverage = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_coverage")));
    const tools = h("div", {}), capacity = h("div", { "aria-live": "polite" }), margin = num("adv_margin", 0);
    const printer = field({ label: t("adv_printer"), type: "select", options: [{ value: "", label: t("common_unknown") }] });
    const printerMessage = h("p", { "aria-live": "polite" });
    coverage.addEventListener("toggle", async () => {
      if (!coverage.open || printer._control.options.length > 1) return;
      try {
        const list = await api("spools/advice/printers");
        for (const p of list.printers) printer._control.append(h("option", { value: p.id }, p.name));
      } catch (e) { printerMessage.textContent = hubText(e.message); }
    });
    const inputs = new Map();
    function addTool() {
      const fil = field({ label: t("shopping_product"), type: "select", options });
      const part = num("adv_part", ""), units = field({ label: t("shopping_unit"), type: "select",
        options: [{ value: "part_g", label: "g" }, { value: "part_mm", label: "mm" }] });
      const fixed = num("adv_fixed", ""), purge = num("adv_purge", ""), support = num("adv_support", "");
      const profile = check({ label: t("adv_profile") }), loaded = check({ label: t("adv_loaded_only") });
      const slot = field({ label: t("adv_slot_label"), optional: true });
      const alloc = field({ label: t("adv_allocate"), optional: true });
      const row = h("fieldset", {}, h("legend", {}, t("adv_tool")), fil, part, units, fixed, purge, support, profile, loaded, slot, alloc,
        btn(t("adv_remove_tool"), { run: () => { inputs.delete(row); row.remove(); } }));
      inputs.set(row, () => ({ filament_id: Number(fil._control.value), [units._control.value]: value(part),
        fixed_purge_g: value(fixed), purge_per_copy_g: value(purge), support_per_copy_g: value(support),
        manual_swap: swap._control.checked, profile_confirmed: profile._control.checked, require_loaded: loaded._control.checked, slot: slot._control.value.trim(),
        temperature_c: value(temp), nozzle_mm: value(nozzle), hardened: hardened._control.value ? hardened._control.value === "yes" : null,
        ...(alloc._control.value.trim() ? { spool_ids: alloc._control.value.split(",").map(n => Number(n.trim())) } : {}) }));
      tools.append(row);
    }
    addTool();
    const compute = btn(t("adv_calculate"), { run: async () => {
      try {
        const report = await api("spools/advice/coverage", { authority: data.authority, margin_pct: value(margin), printer: printer._control.value,
          tools: [...inputs.values()].map(make => make()) });
        capacity.replaceChildren(h("p", {}, t("adv_copies", { copies: report.copies ?? t("common_unknown") })),
          ...(printer._control.value ? [h("p", {}, t(report.slot_source === "reported" ? "adv_reported_slots" : "adv_unknown_slots"))] : []),
          basis(report), ...report.tools.map(r => h("p", {}, t("adv_breakdown", {
            tool: r.tool, grams: rounded(r.available_g), per: r.per_copy_g ?? t("common_unknown"), fixed: r.fixed_g ?? t("common_unknown"),
            spools: r.allocation.map(s => "#" + s.id + " (" + rounded(s.grams) + " g" + held(s) + ")").join(", ") || "—" }),
            ...r.issues.map(issue => " · " + t("adv_" + issue)))));
      } catch (e) { warn(capacity, e); }
    } });
    coverage.append(printer, printerMessage, tools, btn(t("adv_add_tool"), { run: addTool }), margin, compute, capacity);
    const history = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_history")));
    const days = num("adv_idle_days", 180), excluded = field({ label: t("adv_exclude"), type: "select", optional: true, options,
      attrs: { multiple: "multiple" } }), observations = h("div", { "aria-live": "polite" });
    history.append(days, excluded, btn(t("adv_show_history"), { run: async () => {
      try {
        const res = await api("spools/advice/history", { authority: data.authority, days: value(days),
          exclude: [...excluded._control.selectedOptions].map(o => Number(o.value)) });
        observations.replaceChildren(h("p", {}, t("adv_since", { at: res.history_since })), h("h3", {}, t("adv_recent")),
          h("ol", {}, ...res.recent.map(r => h("li", {}, options.find(o => o.value === String(r.filament_id))?.label || "#" + r.filament_id, " · ", r.at))),
          h("h3", {}, t("adv_age")), h("ul", {}, ...res.age.map(r => h("li", {}, h("a", { href: "#spools/" + r.id }, "#" + r.id),
            " · ", t("adv_age_" + r.status), " · ", t("adv_age_" + r.source), " · ", r.at || t("common_unknown"),
            r.sealed ? " · " + t("common_sealed") : "", r.before_retention ? " · " + t("adv_before_window") : ""))));
      } catch (e) { warn(observations, e); }
    } }), observations);
    const palette = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_palette")));
    const material = field({ label: t("common_field_material"), optional: true }), finishFilter = field({ label: t("adv_filter_finish"), optional: true });
    const locFilter = field({ label: t("common_field_location"), optional: true }), swatches = h("div", { "aria-live": "polite" });
    palette.append(material, finishFilter, locFilter, btn(t("adv_show_palette"), { run: async () => {
      try {
        const res = await api("spools/advice/palette", { authority: data.authority, material: material._control.value,
          finish: finishFilter._control.value, location: locFilter._control.value });
        const groups = res.palette.map(group => {
          const marks = group.colors.flatMap(c => c ? [globalThis.SW.swatch("#" + c.slice(0, 6)), " #" + c + " "] : [t("common_unknown")]);
          const spools = group.spools.map(v => h("li", {}, h("a", { href: "#spools/" + v.id }, "#" + v.id + " " + (v.name || "")),
            " · ", [v.material, v.finish, v.location].filter(Boolean).join(" · ")));
          return h("li", {}, ...marks, group.direction || "", h("ul", {}, ...spools));
        });
        swatches.replaceChildren(h("p", {}, t("adv_recorded_color")), h("ul", {}, ...groups));
      } catch (e) { warn(swatches, e); }
    } }), swatches);
    const notices = h("div", {}), recalls = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_recalls")), notices);
    async function recallList() {
      try {
        const record = await api("spools/advice/recalls", { authority: data.authority });
        const prod = field({ label: t("shopping_product"), type: "select", options });
        const scope = field({ label: t("adv_recall_scope"), type: "select", options: [
          { value: "product", label: t("shopping_product") }, { value: "vendor", label: t("common_field_brand") }] });
        const lot = field({ label: t("adv_lot"), optional: true }), source = field({ label: t("adv_source") });
        const date = field({ label: t("adv_date"), type: "date" }), error = h("p", { role: "alert" });
        const save = (label, values) => btn(t(label), { run: () => needCode(async () => {
          try { await api("spools/advice/notice", { ...values(), revision: record.revision, authority: data.authority, code: theCode() }); await recallList(); }
          catch (e) { if (e.locked) throw e; error.textContent = hubText(e.message); }
        }) });
        const entries = record.rules.map(rule => {
          const resolution = field({ label: t("adv_resolution") });
          return h("li", {}, h("p", {}, [rule.date, rule.source, rule.scope === "vendor" ? rule.vendor_name : rule.product[2], rule.lot].filter(Boolean).join(" · ")),
            h("ul", {}, ...rule.matches.map(m => h("li", {}, h("a", { href: "#spools/" + m.id }, "#" + m.id), " · ", t("adv_recall_" + m.status)))),
            rule.resolution ? h("p", {}, rule.resolved_on + " · " + rule.resolution) : h("div", {}, resolution,
              save("adv_resolve", () => ({ resolve: rule.id, resolution: resolution._control.value }))));
        });
        notices.replaceChildren(h("p", {}, t("adv_local_recall")), h("ul", {}, ...entries), prod, scope, lot, source, date, error,
          save("adv_add_notice", () => ({ filament_id: Number(prod._control.value), scope: scope._control.value, lot: lot._control.value || null,
            source: source._control.value, date: date._control.value })));
      } catch (e) { warn(notices, e); }
    }
    recalls.addEventListener("toggle", () => { if (recalls.open) recallList(); });
    const places = h("div", { "aria-live": "polite" }), sealed = check({ label: t("common_sealed") });
    const storage = h("details", { class: "inventory-health" }, h("summary", {}, t("adv_storage")), sealed,
      btn(t("adv_show_places"), { run: async () => {
        try {
          const res = await api("spools/advice/placement", { authority: data.authority, filament_id: Number(sku._control.value),
            preferred: place._control.value, sealed: sealed._control.checked });
          places.replaceChildren(h("ol", {}, ...res.places.map(p => h("li", {}, p.target, " · ", t("adv_place_facts", {
            free: p.free ?? t("adv_no_limit"), count: p.same_material, rule: p.rule_position }),
            p.id ? h("a", { class: "btn", href: "/setup/api/labels?storage=" + encodeURIComponent(p.id), target: "_blank", rel: "noopener" }, t("adv_storage_label")) : null))));
        } catch (e) { warn(places, e); }
      } }), places);
    body.replaceChildren(sku, grams, temp, nozzle, hardened, place, finish, swap, rank, results, groups, coverage, history, palette, recalls, storage, ...inventoryObservations(data, options));
  }
  panel.addEventListener("toggle", async () => {
    if (panel.open) { try { draw(await api("spools/advice")); } catch (e) { warn(body, e); } }
  });
  return panel;
}
