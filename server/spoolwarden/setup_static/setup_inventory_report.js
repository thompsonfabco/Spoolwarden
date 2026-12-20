import { hubError, theCode } from "./setup_core.js";

// These column keys match the public projection in inventory_report_tab.py.
const publicFields = {
  id: "spools_col_number", filament_id: "inv_report_filament_id", vendor: "common_field_brand", name: "common_field_name",
  material: "common_field_material", location: "common_field_location", state: "common_field_state",
  remaining_g: "inv_report_remaining", net_g: "inv_report_net", tare_g: "inv_report_tare",
};
const defaults = new Set(["id", "vendor", "name", "material", "location", "remaining_g"]); // Initial columns.

function printSheet(data) {
  const { h, t } = globalThis.SW;
  document.querySelector(".inventory-sheet")?.remove();
  const cell = (tag, scope, value) => h(tag, scope ? { scope } : {}, String(value ?? t("common_unknown")));
  const sheet = h("section", { class: "inventory-sheet" }, h("h1", {}, t("inv_report_print")),
    h("p", {}, t("inv_report_generated", { time: data.generated_at, count: data.rows.length })),
    h("table", {}, h("caption", {}, t("inv_report_table")),
      h("thead", {}, h("tr", {}, ...data.columns.map(key => cell("th", "col", t(publicFields[key]))))),
      h("tbody", {}, ...data.rows.map(row => h("tr", {}, ...data.columns.map(key =>
        key === "id" ? cell("th", "row", row[key]) : cell("td", null, row[key])))))));
  document.body.append(sheet);
  window.addEventListener("afterprint", () => sheet.remove(), { once: true });
  try { window.print(); } catch (e) { sheet.remove(); throw e; }
}

function exportDialog(mode, current) {
  const { h, t, ask, check, field } = globalThis.SW;
  const filter = current(), sheet = mode === "sheet";
  const columns = Object.entries(publicFields).map(([key, label]) =>
    [key, check({ label: t(label), checked: defaults.has(key), disabled: sheet && ["id", "location"].includes(key) })]);
  const selected = filter.ids.length ? check({ label: t("inv_report_selected", { count: filter.ids.length }), checked: false }) : null;
  const format = sheet ? null : field({ label: t("analytics_orders_format"), type: "select",
    options: [{ value: "csv", label: t("inv_report_csv") }, { value: "json", label: t("inv_report_json") }], value: "csv" });
  return ask({ title: t(sheet ? "inv_report_print" : "inv_report_export"), kind: "confirm", write: true,
    confirm: t(sheet ? "report_print_button" : "common_download"),
    body: h("div", {}, h("fieldset", {}, h("legend", {}, t("inv_report_columns")), ...columns.map(pair => pair[1])), selected, format),
    run: async () => {
      const chosen = columns.filter(([, control]) => control._control.checked).map(([key]) => key);
      if (!chosen.length) throw new Error(t("inv_report_choose_column"));
      const type = sheet ? "sheet" : format._control.value;
      const sent = globalThis.SW.heldGrant();
      const r = await fetch("/setup/api/spools/export/report", { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Setup-Code": theCode() },
        body: JSON.stringify({ ...filter, ids: selected?._control.checked ? filter.ids : [], format: type, columns: chosen }) });
      if (!r.ok) throw hubError(r.status, await r.json().catch(() => ({})), sent);
      if (sheet) { printSheet(await r.json()); return; }
      const url = URL.createObjectURL(await r.blob());
      const link = h("a", { href: url, download: "inventory." + type });
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } });
}

export function inventoryReportItems(current) {
  const { t } = globalThis.SW;
  return [
    { action: "print-filtered-inventory", label: t("inv_report_print"), run: () => exportDialog("sheet", current) },
    { action: "export-filtered-inventory", label: t("inv_report_export"), run: () => exportDialog("csv", current) },
  ];
}
