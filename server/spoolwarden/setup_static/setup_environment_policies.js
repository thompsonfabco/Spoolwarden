import { api, hubText, needCode, theCode } from "./setup_core.js";

export function environmentPolicies(request = api) {
  const { h, t } = globalThis.SW;
  const rows = h("div"), message = h("p", { role: "status" });
  const panel = h("details", { class: "environment__history" }, h("summary", {}, t("env_policy_title")), rows, message);
  let data;
  function field(label, name, type, extra = {}) {
    const f = globalThis.SW.field({ label: t(label), name, type, optional: extra.required === false,
      decimal: type === "number", max: extra.maxLength });
    f._control.required = extra.required !== false;
    for (const key of ["min", "max", "step"]) if (extra[key] != null) f._control[key] = extra[key];
    return f;
  }
  function form(label, fields, submit) {
    const el = h("form", {}, h("h3", {}, t(label)), fields, h("button", { type: "submit", class: "btn" }, t("env_policy_save")));
    el.addEventListener("submit", e => { e.preventDefault(); submit(new FormData(el)); });
    return el;
  }
  const threshold = form("env_threshold", [
    field("env_material", "material", "text", { maxLength: 120 }),
    field("env_variant", "variant", "text", { required: false, maxLength: 120 }),
    field("env_policy_source", "source", "text", { maxLength: 120 }),
    field("env_warn_rh", "warn_rh", "number", { min: 0, max: 100, step: "any" }),
    field("env_clear_rh", "clear_rh", "number", { min: 0, max: 100, step: "any" }),
    ...["min_temp_c", "max_temp_c"].map(key =>
      field("env_" + key, key, "number", { required: false, min: -50, max: 150, step: "any" })),
    ...["max_gap_s", "sustained_s", "min_coverage_pct", "reminder_cooldown_days", "door_rise_per_min", "door_baseline_s"].map(key =>
      field("env_" + key, key, "number", { required: false })),
  ], f => {
    const body = { action: "threshold", ...Object.fromEntries(f) };
    for (const key of ["warn_rh", "clear_rh", "min_temp_c", "max_temp_c", "max_gap_s", "sustained_s", "min_coverage_pct", "reminder_cooldown_days", "door_rise_per_min", "door_baseline_s"]) {
      body[key] = f.get(key) ? Number(f.get(key)) : null;
    }
    save(body);
  });
  const replacement = form("env_replacement", [
    field("env_location", "location", "text", { maxLength: 120 }),
    field("env_last_replaced", "replaced_on", "date"),
    field("env_interval", "interval_days", "number", { min: 1, max: 3650, step: 1 }),
  ], f => save({ action: "desiccant", ...Object.fromEntries(f), interval_days: Number(f.get("interval_days")) }));
  panel.append(threshold, replacement);

  function paint(result) {
    data = result;
    const thresholds = h("ul"), reminders = h("ul");
    for (const row of [...result.thresholds].reverse()) {
      const item = h("li", {}, t("env_threshold_summary", { material: [row.material, row.variant].filter(Boolean).join(" "),
        version: row.revision, warn: row.warn_rh, clear: row.clear_rh, source: row.source, date: row.effective_at.slice(0, 10) }));
      if (row.min_temp_c != null) item.append(" · ", t("env_temp_range", { low: row.min_temp_c, high: row.max_temp_c }));
      thresholds.append(item);
    }
    for (const row of result.desiccant) {
      const line = h("li", {}, t(row.inspect ? "env_inspect_due" : "env_inspect_planned",
        { location: row.location, replaced: row.replaced_on, due: row.due_on }));
      line.append(" ", h("button", { type: "button", class: "btn", on: { click: () =>
        save({ action: "desiccant", location: row.location, interval_days: row.interval_days,
          replaced_on: new Date().toISOString().slice(0, 10) }) } }, t("env_replaced_today")));
      reminders.append(line);
    }
    rows.replaceChildren(thresholds, reminders);
  }

  async function load() {
    try { paint(await request("environment/policies")); message.textContent = ""; }
    catch (e) { data = null; rows.replaceChildren(); message.textContent = hubText(e.message); }
  }
  function save(body) {
    if (!data) return;
    needCode(async () => {
      panel.inert = true;
      try {
        paint(await request("environment/policies", { ...body, authority: data.authority, revision: data.revision, code: theCode() }));
        message.textContent = t("env_policy_saved");
      } catch (e) {
        if (e.locked) throw e;
        if (e.status === 409) await load();
        message.textContent = hubText(e.message);
      } finally { panel.inert = false; }
    });
  }
  panel.addEventListener("toggle", () => { if (panel.open) load(); });
  return panel;
}
