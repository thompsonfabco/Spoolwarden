// Only shipped public check codes select instructions. Free-form diagnostic text never selects a command or URL.
const checks = new Map([
  ["hub.inventory", "guide_inventory"],
  ["spoolman.fields", "guide_fields"],
  ["hub.storage", "guide_storage"],
  ["hub.storage-locations", "guide_locations"],
  ["hub.certificate", "guide_certificate"],
  ["web.certificate", "guide_certificate"],
  ["label-reader.local", "guide_reader"],
  ["weigh-station.reader", "guide_reader"],
  ["weigh-station.answering", "guide_reader"],
  ["slicer-presets.build", "guide_presets"],
  ["slicer-presets.sync-failure", "guide_presets"],
]);

export function troubleshootingGuide(key, state, reportAvailable) {
  if (state !== "fail") return null;
  return {
    step: checks.get(key) || "guide_unknown",
    qualifier: key === "hub.storage",
    report: reportAvailable,
  };
}

export function guidedSteps(row, reportAvailable) {
  const guide = troubleshootingGuide(row.key, row.state, reportAvailable);
  if (!guide) return null;
  const { h, t } = globalThis.SW;
  const steps = h("ol", {}, h("li", {}, t(guide.step)));
  if (guide.qualifier) {
    steps.append(h("li", {}, t("guide_qualifier"),
      h("code", {}, "python3 tools/qualify-telemetry.py --directory /path/to/test-directory --samples 2000 --batch-size 16")));
  }
  if (guide.report) {
    steps.append(h("li", {}, h("a", { href: "#logs" }, t("guide_report"))));
  } else {
    steps.append(h("li", {}, t("guide_report_unavailable")));
  }
  return h("details", { class: "overview__guide" }, h("summary", {}, t("guide_title")), steps);
}
