import { enterpriseOperations } from "./setup_enterprise_operations.js";
import { api, h, hubText, needCode, theCode } from "./setup_core.js";

export function workshopViews(month, zone, printer) {
  const { t, field, check, btn } = globalThis.SW;
  const make = (tag, text, attrs = {}) => h(tag, { ...attrs, textContent: text });
  const options = (keys, prefix) => keys.map(value => ({ value, label: t(prefix + value) }));
  const cadence = field({ label: t("workshop_digest"), type: "select", options: options(["off", "daily", "weekly"], "workshop_") });
  const digestZone = field({ label: t("report_time_zone"), value: zone() });
  const quiet = check({ label: t("workshop_quiet"), checked: false });
  const start = field({ label: t("workshop_start"), type: "time", value: "22:00" });
  const end = field({ label: t("workshop_end"), type: "time", value: "07:00" });
  const output = h("p", { role: "status" });
  async function digest(save) {
    try {
      const path = "analytics/digest";
      let data;
      if (save) {
        data = await api(path, { code: theCode(), cadence: cadence._control.value,
          quiet: { enabled: quiet._control.checked, start: start._control.value, end: end._control.value, zone: digestZone._control.value } });
      } else {
        const r = await fetch("/setup/api/" + path, { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
        if (!r.ok) { const d = await r.json(); throw new Error(globalThis.SW.unconfirmedText(d) || d.error); }
        data = await r.json();
      }
      cadence._control.value = data.cadence;
      if (data.quiet) {
        digestZone._control.value = data.quiet.zone;
        quiet._control.checked = data.quiet.enabled;
        start._control.value = data.quiet.start;
        end._control.value = data.quiet.end;
      }
      const summary = data.summary;
      if (!summary) { output.textContent = t("workshop_no_digest"); return; }
      const money = Object.entries(summary.costs).map(([code, value]) => code + " " + value).join(", ");
      output.textContent = t("workshop_digest_summary", { ...summary, grams: summary.grams ?? t("common_unknown"), costs: money || t("common_unknown") });
    } catch (err) { output.textContent = hubText(err.message); }
  }
  const cadencePane = h("details", {}, make("summary", t("workshop_digest")), cadence, digestZone, quiet, start, end,
    btn(t("common_save_group", { group: t("workshop_digest") }), { run: () => needCode(() => digest(true)) }),
    btn(t("workshop_read"), { run: () => needCode(() => digest(false)) }), output);

  const base = field({ label: t("workshop_denominator"), type: "select", options: options(["observed", "capacity"], "workshop_") });
  const grid = h("div", { role: "status", class: "an__hours" });
  async function load() {
    if (!printer()) { grid.textContent = t("workshop_select_printer"); return; }
    try {
      const q = new URLSearchParams({ month: month(), zone: zone(), printer: printer(), denominator: base._control.value });
      const data = await api("analytics/utilization?" + q);
      const fmt = n => (n / 60).toLocaleString(undefined, { maximumFractionDigits: 1 });
      const columns = ["hour", "busy", "idle", "offline", "online", "fault", "unknown", "utilization"];
      const table = h("table", {}, make("caption", t("workshop_caption")),
        h("thead", {}, h("tr", {}, ...columns.map(key => make("th", t("workshop_" + key), { scope: "col" })))));
      const body = h("tbody", {});
      for (const row of data.hours) {
        const value = row.utilization;
        body.append(h("tr", {}, make("th", row.hour, { scope: "row" }),
          ...columns.slice(1, -1).map(key => make("td", fmt(row[key]))),
          h("td", {}, value == null ? t("common_unknown") : h("meter", { min: 0, max: 1, value, "aria-label": t("workshop_utilization") }),
            value == null ? "" : " " + Math.round(100 * value) + "%")));
      }
      table.append(body); grid.replaceChildren(table);
    } catch (err) { grid.textContent = hubText(err.message); }
  }
  const heat = h("details", {}, make("summary", t("workshop_utilization")), base, btn(t("workshop_read"), { run: load }), grid);
  return h("div", {}, cadencePane, heat, enterpriseOperations());
}
