import { api, S, hubText, needCode, theCode } from "./setup_core.js";

export function assurancePanel() {
  const { h, t, btn } = globalThis.SW;
  const status = h("p", { role: "status" }), contents = h("div");
  const panel = h("details", { class: "overview__guide" }, h("summary", {}, t("ops_title")), contents, status);
  const at = v => new Date(v * 1000).toLocaleString();
  const unknown = () => t("ops_unknown");
  let generation = 0;
  async function load() {
    const mine = ++generation;
    const [ops, devices, pg] = await Promise.allSettled([api("operations/assurance"), api("operations/devices"),
      S.enterprise?.enabled || S.modules?.some(m => m.name === "enterprise" && m.on) ? api("operations/enterprise-capacity") : null]);
    if (generation !== mine || !panel.open) return;
    const children = [];
    if (ops.status === "fulfilled") {
      const v = ops.value;
      children.push(btn(t(v.enabled ? "ops_disable" : "ops_enable"), { cls: "btn--ghost", run: () => needCode(async () => {
        await api("operations/assurance", { action: "tracking", on: !v.enabled, code: theCode() }); await load();
      }) }), btn(t("ops_probe"), { cls: "btn--ghost", run: () => needCode(async () => {
        const res = await api("operations/assurance", { action: "probe", code: theCode() });
        status.textContent = t("ops_network_" + res.result);
      }) }));
      const rows = v.samples || [];
      if (rows.length) {
        const row = rows.at(-1);
        children.push(h("p", {}, t("ops_window", { count: rows.length, start: at(rows[0].at), end: at(row.at) })));
        for (const key of ["inventory", "telemetry"]) {
          const bounds = v[key + "_forecast"];
          children.push(h("p", {}, t("ops_measure", { type: t("ops_" + key), size: row[key + "_bytes"] ?? unknown(),
            free: (key === "inventory" ? row.inventory_free : row.state_free) ?? unknown(),
            forecast: bounds ? t("ops_days", { from: bounds.earliest_days, to: bounds.latest_days }) : unknown() })));
        }
      } else children.push(h("p", {}, t("ops_no_samples")));
    }
    if (pg.status === "fulfilled" && pg.value?.samples.length) {
      const row = pg.value.samples.at(-1), bounds = pg.value.forecast;
      children.push(h("p", {}, t("ops_measure", { type: "PostgreSQL", size: row.pg_bytes, free: row.pg_free ?? unknown(),
        forecast: bounds ? t("ops_days", { from: bounds.earliest_days, to: bounds.latest_days }) : unknown() })));
    }
    if (pg.status === "rejected" && !pg.reason.locked) children.push(h("p", { role: "status" }, t("ops_capacity_unreadable", { reason: hubText(pg.reason.message) })));
    if (devices.status === "fulfilled") {
      for (const row of [...(devices.value.samples || [])].reverse()) {
        if (!row.devices.length) continue;
        const list = h("ul");
        for (const d of row.devices) list.append(h("li", {}, t("ops_device", { id: d.id, version: d.version ?? unknown(),
          seen: at(d.last_seen) })));
        children.push(h("details", { class: "overview__guide" }, h("summary", {}, at(row.at)), list));
      }
    }
    if (ops.status === "rejected" && ops.reason.locked) children.push(btn(t("ops_title"),
      { cls: "btn--ghost", run: () => globalThis.SW.guard(true, load) }));     // the code is asked only to view
    contents.replaceChildren(...children);
    if (!children.length && ops.status === "rejected") status.textContent = hubText(ops.reason.message);
  }
  panel.addEventListener("toggle", () => { if (panel.open) load(); else generation++; });
  return panel;
}
