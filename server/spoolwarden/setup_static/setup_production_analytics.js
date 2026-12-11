// Production analytics KPI cards, energy conservation, advisory environment correlation, CSV export, and maintenance schedules.
import { api, h, hubText, S } from "./setup_core.js";
import { later } from "./setup_regions.js";

const SW = globalThis.SW; // The Hub's active theme, language and accessible status components.
const CSV_COLUMNS = [
  "rollup_id",
  "report_kind",
  "period_start",
  "period_end",
  "period_zone",
  "status",
  "version",
  "metric_version",
  "currency",
  "units",
  "coverage",
  "accepted_units",
  "cost_per_good_unit",
  "measured_energy_wh",
  "modeled_energy_wh",
]; // Canonical CSV export columns matching analytics_api.EXPORT_COLUMNS.

function environmentEnabled() {
  const st = S?.production?.status || S?.print_management?.status;
  if (st?.environment_enabled === true) return true;
  const caps = st?.capabilities;
  return Array.isArray(caps) ? caps.includes("environment") : Boolean(caps?.environment === true);
}

function csvCell(value) {
  const s = value === null || value === undefined ? "" : String(value);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function formatExportCsv(rows) {
  const lines = [CSV_COLUMNS.join(",")];
  for (const r of rows) {
    const metrics = r.metrics || {};
    const cov = r.coverage || {};
    const record = {
      rollup_id: r.rollup_id ?? "",
      report_kind: r.report_kind ?? "",
      period_start: r.period_start ?? "",
      period_end: r.period_end ?? "",
      period_zone: r.period_zone || r.iana_timezone || "UTC",
      status: r.status ?? "",
      version: r.version ?? "",
      metric_version: r.metric_version || r.calc_version || "",
      currency: r.currency || "unavailable",
      units: "units,Wh",
      coverage: cov.energy_coverage_pct ?? "N/A",
      accepted_units: metrics.accepted_units ?? 0,
      cost_per_good_unit: metrics.cost_per_good_unit ?? "unavailable",
      measured_energy_wh: metrics.measured_energy_wh ?? "0",
      modeled_energy_wh: metrics.modeled_energy_wh ?? "0",
    };
    lines.push(CSV_COLUMNS.map(col => csvCell(record[col])).join(","));
  }
  return lines.join("\n") + "\n";
}

function permLevel(action) {
  const enterprise = S?.enterprise, user = enterprise?.user;
  if (!S?.modules?.some(m => m.name === "print_management" && m.on === true) || !user?.id ||
      user.restrictions?.length || user.must_change_password || user.mfa_enroll_required) return 0;
  if (enterprise.rbac === false) {
    return user.role === "administrator" ? Number(user.permissions?.[action] || 0) : 0;
  }
  return Number(enterprise.permissions?.[action] || 0);
}

function permNote(cap) {
  return h("p", { class: "muted", role: "status" }, SW.t("prod_perm_missing", { cap }));
}

function stamp(value) {
  return value ? h("time", { dateTime: value }, new Date(value).toLocaleString(document.documentElement.lang))
    : SW.t("common_unknown");
}

function unavailableSpan(label) {
  return h("span", { class: "muted mono", "data-unavailable": "true" }, label || SW.t("prod_analytics_na"));
}

function formatMetric(value, unit = "") {
  if (value === null || value === undefined || value === "" || value === "unavailable" || value === "N/A") {
    return unavailableSpan(value === "unavailable" ? SW.t("prod_analytics_unavailable") : SW.t("prod_analytics_na"));
  }
  return h("span", { class: "mono" }, unit ? `${value} ${unit}` : String(value));
}

function statusBadge(status) {
  const s = String(status || "provisional").toLowerCase();
  const word = s === "final" ? "ok" : s === "corrected" ? "needs_look" : "note";
  const key = ["provisional", "final", "corrected"].includes(s) ? "prod_analytics_status_" + s : "prod_analytics_status_provisional";
  return SW.status(word, { small: true, text: SW.t(key) });
}

export function renderAnalyticsView(root) {
  if (permLevel("production.analytics.view") < 1) {
    root.append(permNote("production.analytics.view"));
    return;
  }

  const kpiSlot = h("div", { class: "stack", "aria-live": "polite", "aria-busy": "true" });
  const envSlot = h("div", { class: "card stack", "aria-live": "polite" });

  async function loadReports() {
    kpiSlot.setAttribute("aria-busy", "true");
    try {
      const res = await api("production/reports");
      if (!root.isConnected) return;
      const reports = Array.isArray(res.reports) ? res.reports : [];
      if (!reports.length) {
        kpiSlot.replaceChildren(h("p", {}, SW.t("prod_analytics_empty")));
        return;
      }
      kpiSlot.replaceChildren(...reports.map(r => {
        const metrics = r.metrics || {};
        const cov = r.coverage || {};
        const currency = r.currency && r.currency !== "unavailable" ? r.currency : null;
        const costText = metrics.cost_per_good_unit != null && metrics.cost_per_good_unit !== "unavailable" && currency
          ? `${metrics.cost_per_good_unit} ${currency}`
          : metrics.cost_per_good_unit;

        const attributedEnergy = metrics.attributed_energy_wh != null
          ? metrics.attributed_energy_wh
          : (metrics.measured_energy_wh != null || metrics.modeled_energy_wh != null
            ? Number(metrics.measured_energy_wh || 0) + Number(metrics.modeled_energy_wh || 0)
            : null);

        return h("div", { class: "card stack", "data-analytics-rollup": r.rollup_id || "" },
          h("div", { class: "actions" },
            h("h3", {}, r.report_kind || SW.t("prod_nav_analytics")),
            statusBadge(r.status),
            h("span", { class: "mono muted" }, r.calc_version || "v1")),
          h("dl", {},
            h("dt", {}, SW.t("prod_analytics_measured_energy")), h("dd", {}, formatMetric(metrics.measured_energy_wh, "Wh")),
            h("dt", {}, SW.t("prod_analytics_estimated_energy")), h("dd", {}, formatMetric(metrics.modeled_energy_wh ?? metrics.estimated_energy_wh, "Wh")),
            h("dt", {}, SW.t("prod_analytics_coverage")), h("dd", {}, formatMetric(cov.energy_coverage_pct, "%")),
            h("dt", {}, SW.t("prod_analytics_currency")), h("dd", {}, currency ? h("span", { class: "mono" }, currency) : unavailableSpan(SW.t("prod_analytics_unavailable"))),
            h("dt", {}, SW.t("prod_analytics_cost_per_unit")), h("dd", {}, formatMetric(costText)),
            h("dt", {}, SW.t("prod_analytics_accepted_units")), h("dd", {}, formatMetric(metrics.accepted_units))),
          h("div", { class: "card", "data-energy-conservation": "" },
            h("h4", {}, SW.t("prod_analytics_conservation_title")),
            h("dl", {},
              h("dt", {}, SW.t("prod_analytics_source_total")), h("dd", {}, formatMetric(metrics.source_total_wh, "Wh")),
              h("dt", {}, SW.t("prod_analytics_attributed")), h("dd", {}, formatMetric(attributedEnergy, "Wh")),
              h("dt", {}, SW.t("prod_analytics_unattributed")), h("dd", {}, formatMetric(metrics.unattributed_energy_wh, "Wh")))));
      }));
    } catch (e) {
      if (!root.isConnected) return;
      kpiSlot.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      kpiSlot.setAttribute("aria-busy", "false");
    }
  }

  async function loadEnvironment() {
    try {
      const env = await api("production/environment-correlation");
      if (!root.isConnected) return;
      const rows = Array.isArray(env.cohorts) ? env.cohorts : [];
      envSlot.replaceChildren(
        h("h3", {}, SW.t("prod_env_title")),
        h("p", { class: "muted", role: "note" }, SW.t("prod_env_advisory_notice")),
        rows.length
          ? h("ul", {}, rows.map(c => h("li", {}, `${c.metric || SW.t("common_unknown")}: ${c.correlation ?? SW.t("prod_analytics_na")} (${c.paired_attempts ?? 0})`)))
          : h("p", { class: "muted" }, SW.t("prod_env_no_data")),
      );
    } catch (e) {
      if (!root.isConnected) return;
      envSlot.replaceChildren(
        h("h3", {}, SW.t("prod_env_title")),
        h("p", { class: "muted" }, SW.t("prod_env_advisory_notice")),
        h("p", { role: "status" }, hubText(e.message)),
      );
    }
  }

  const exportBtn = permLevel("production.analytics.export") >= 2
    ? SW.btn(SW.t("prod_analytics_export_csv"), {
      cls: "btn--primary",
      action: "export-csv",
      run: async () => {
        try {
          const ownerId = S?.enterprise?.user?.id || "unknown";
          const res = await api("production/exports", {
            format: "json",
            owner_id: ownerId,
            project_key: "",
            report_kind: "production_summary",
            filters: {},
          });
          const csvText = typeof res === "string"
            ? res
            : (typeof res?.csv === "string" ? res.csv : formatExportCsv(Array.isArray(res?.data?.rows) ? res.data.rows : []));
          const blob = new Blob([csvText], { type: "text/csv;charset=utf-8" });
          const url = URL.createObjectURL(blob);
          const anchor = document.createElement("a");
          anchor.href = url;
          anchor.download = "production_summary.csv";
          document.body.append(anchor);
          anchor.click();
          anchor.remove();
          URL.revokeObjectURL(url);
          SW.toast(SW.t("prod_analytics_export_done"), "ok");
        } catch (e) { SW.toast(hubText(e.message), "bad"); }     // a refused or failed export is said, not left as an unhandled rejection
      },
    })
    : permNote("production.analytics.export");

  function syncEnvironment() {
    if (!environmentEnabled()) {
      envSlot.replaceChildren();
      return;
    }
    later(loadEnvironment());
  }

  root.append(
    h("div", { class: "actions" }, h("h2", {}, SW.t("prod_nav_analytics")), exportBtn),
    kpiSlot,
    envSlot,
  );
  root.addEventListener("prod-status-updated", syncEnvironment);
  later(loadReports());
  syncEnvironment();
}

export function renderMaintenanceView(root) {
  if (permLevel("production.fleet.view") < 1 && permLevel("production.maintenance.manage") < 1) {
    root.append(permNote("production.fleet.view"));
    return;
  }

  const list = h("div", { class: "stack", "aria-live": "polite", "aria-busy": "true" });
  const canManage = permLevel("production.maintenance.manage") >= 2;

  async function load() {
    list.setAttribute("aria-busy", "true");
    try {
      const res = await api("production/maintenance/schedules");
      if (!root.isConnected) return;
      const items = Array.isArray(res.schedules) ? res.schedules : [];
      const counters = Array.isArray(res.counters) ? res.counters : [];
      const serviceLogs = Array.isArray(res.service_logs) ? res.service_logs : [];
      if (!items.length) {
        list.replaceChildren(h("p", {}, SW.t("prod_maint_empty")));
        return;
      }
      list.replaceChildren(h("ul", { class: "stack" }, items.map(m => {
        const activeDue = m.active_due && typeof m.active_due === "object" ? m.active_due : null;
        const dueState = activeDue?.state || null;
        const locked = dueState === "locked";
        const isDue = dueState === "due" || dueState === "overridden";
        const printerCounters = counters.filter(c => c.printer_id === m.printer_id);
        const hoursCounter = printerCounters.find(c => c.counter_kind === "hours")?.total_value;
        const cyclesCounter = printerCounters.find(c => c.counter_kind === "cycles")?.total_value;
        const history = serviceLogs.filter(l => !l.schedule_id || l.schedule_id === m.schedule_id);
        const card = h("li", { class: "card", "data-maintenance-id": m.schedule_id || activeDue?.due_id || m.id || "" },
          h("div", { class: "actions" },
            h("strong", {}, m.name || m.printer_id || SW.t("prod_nav_maintenance")),
            SW.status(locked ? "offline" : isDue ? "needs_look" : "ok", {
              small: true,
              text: SW.t(locked ? "prod_maint_locked" : isDue ? "prod_maint_due" : "prod_maint_ok"),
            })),
          h("dl", {},
            h("dt", {}, SW.t("prod_printer")), h("dd", { class: "mono" }, m.printer_id || SW.t("common_unknown")),
            h("dt", {}, SW.t("prod_maint_counters")), h("dd", {}, SW.t("prod_maint_counter_summary", {
              hours: hoursCounter ?? m.last_service_counter ?? 0,
              cycles: cyclesCounter ?? 0,
              interval: m.interval_value ?? SW.t("common_unknown"),
            })),
            activeDue?.override_reason ? [h("dt", {}, SW.t("prod_maint_lock_reason")), h("dd", {}, activeDue.override_reason)] : null,
            dueState ? [h("dt", {}, SW.t("prod_state")), h("dd", { class: "mono" }, dueState)] : null),
          history.length
            ? h("ul", {}, history.map(entry => h("li", {}, `${entry.calibration_ref || entry.actor || SW.t("prod_maint_ok")} · `, stamp(entry.recorded_at || entry.completed_at))))
            : null,
        );
        if (canManage && activeDue?.due_id) {
          const dueId = activeDue.due_id;
          const btns = h("div", { class: "actions" },
            SW.btn(SW.t("prod_maint_complete_btn"), {
              cls: "btn--primary",
              action: "complete-maintenance",
              run: async e => {
                const calRef = SW.field({ name: "calibration_ref", label: SW.t("prod_maint_calibration"), optional: true });
                await SW.ask({
                  kind: "entry",
                  title: SW.t("prod_maint_complete_title"),
                  text: SW.t("prod_maint_complete_text"),
                  fields: [calRef],
                  confirm: SW.t("prod_maint_complete_btn"),
                  opener: e.currentTarget,
                  run: async ([cal]) => {
                    await api("production/maintenance/complete", {
                      due_id: dueId,
                      checklist_result: { passed: true },
                      ...(cal.trim() ? { calibration_ref: cal.trim() } : {}),
                    });
                    SW.toast(SW.t("prod_maint_completed_toast"), "ok");
                    await load();
                  },
                });
              },
            }),
            SW.btn(SW.t("prod_maint_override_btn"), {
              action: "override-maintenance",
              run: async e => {
                const expDefault = new Date(Date.now() + 24 * 3600 * 1000).toISOString();
                const reasonF = SW.field({
                  type: "textarea",
                  name: "reason",
                  label: SW.t("prod_maint_override_reason"),
                  check: v => (v.trim() ? null : SW.t("prod_reason_required")),
                });
                const expF = SW.field({
                  name: "expires_at",
                  label: SW.t("prod_maint_override_expires"),
                  value: expDefault,
                  mono: true,
                });
                await SW.ask({
                  kind: "entry",
                  title: SW.t("prod_maint_override_title"),
                  text: SW.t("prod_maint_override_text"),
                  fields: [reasonF, expF],
                  confirm: SW.t("prod_maint_override_btn"),
                  opener: e.currentTarget,
                  run: async ([rsn, exp]) => {
                    await api("production/maintenance/override", {
                      due_id: dueId,
                      reason: rsn.trim(),
                      expires_at: exp.trim(),
                    });
                    SW.toast(SW.t("prod_maint_overridden_toast"), "ok");
                    await load();
                  },
                });
              },
            }),
          );
          card.append(btns);
        }
        return card;
      })));
    } catch (e) {
      if (!root.isConnected) return;
      list.replaceChildren(h("p", { role: "status" }, hubText(e.message)));
    } finally {
      list.setAttribute("aria-busy", "false");
    }
  }

  root.append(h("h2", {}, SW.t("prod_nav_maintenance")), list);
  later(load());
}
