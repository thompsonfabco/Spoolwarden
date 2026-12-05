// The Hub page's alerts, shared parts: stub texts and the banner host.
import { h, api, theCode } from "./setup_core.js";

const SW = globalThis.SW;

const AX_STUB = {
  alerts_notify_on: "Notifications are on in this browser.",
  alerts_notify_off: "Notifications are off in this browser.",
  alerts_low_foot: "Spools at or under {grams} g that are opened.",
  alerts_low_foot_link: "Change it in Settings",
  alerts_low_error: "Could not read what is running low.",
  alerts_storage_free: "{free} free of {total} ({percent} % used)",
  alerts_storage_empty: "Nothing to show.",
};
const axPlural = new Intl.PluralRules("en");

export function axt(key, vars) {
  const fixed = { product: SW.t("app_name"), ...vars };
  if (globalThis.SW_TEXT && globalThis.SW_TEXT[key] != null) return SW.t(key, fixed);
  let v = AX_STUB[key];
  if (v == null) return key;
  if (typeof v === "object") v = v[axPlural.select(fixed.count != null ? Number(fixed.count) : 0)] || v.other;
  return v.replace(/\{([a-z][a-z0-9_]*)\}/g, (m, n) => (fixed[n] != null ? String(fixed[n]) : m));
}

export const axSize = (n) => {
  const v = Number(n);
  if (!Number.isFinite(v)) return String(n);
  for (const [unit, step] of [["TB", 1e12], ["GB", 1e9], ["MB", 1e6], ["kB", 1e3]]) {
    if (v >= step) { const x = v / step; return (x >= 10 || step < 1e9 ? x.toFixed(0) : x.toFixed(1)) + " " + unit; }
  }
  return v.toFixed(0) + " B";
};

const AX_HREF = { "storage-use": "#overview/storage-use", storage: "#overview/storage-use", "running-low": "#overview/running-low", devices: "#devices" };
const alertHref = (a) => (a.place === "printer" ? "#printers" + (a.id ? "/" + encodeURIComponent(a.id) : "") : AX_HREF[a.place] || null);
let alertsHost = null;

export function mountAlerts(main) {
  const SW_ALERTS = globalThis.SW_ALERTS;
  if (!SW_ALERTS || alertsHost) return null;
  alertsHost = h("div", { class: "alert-host" });
  main.prepend(alertsHost);
  const first = SW_ALERTS.start({ host: alertsHost, interval: 10000, href: alertHref, api: (path) => api(path),
    saveSchedule: (schedule) => api("alerts/delivery", { schedule, code: theCode() }), onError: () => {} });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) SW_ALERTS.poll(); });
  return first;
}
