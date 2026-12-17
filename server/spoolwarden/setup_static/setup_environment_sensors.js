import { api, hubText, needCode, theCode } from "./setup_core.js";

export function environmentSensors(request = api) {
  const { h, t, field } = globalThis.SW;
  const panel = h("details", { class: "environment__history" }, h("summary", {}, t("env_sensor_title")));
  const body = h("div"), message = h("p", { role: "status" });
  panel.append(body, message);
  let generation = 0;

  async function load(device = "") {
    const mine = ++generation;
    try {
      const result = await request("environment/sensors" + (device ? "?device=" + encodeURIComponent(device) : ""));
      if (mine !== generation) return;
      render(result, device);
      message.textContent = "";
    } catch (e) {
      if (mine !== generation) return;
      body.replaceChildren(); message.textContent = hubText(e.message);
    }
  }

  function render(data, selected) {
    const latest = new Map(data.bindings.map(row => [row.device, row]));
    const choices = new Map(data.stations.map(s => [s.id, s.name || s.id]));
    for (const id of latest.keys()) if (!choices.has(id)) choices.set(id, id);
    if (!choices.size) { body.replaceChildren(h("p", {}, t("env_no_station"))); return; }
    const pick = field({ label: t("env_station"), type: "select", value: selected || "",
      options: [{ value: "", label: t("env_select_station") }, ...[...choices].map(([value, label]) => ({ value, label }))] });
    pick._control.addEventListener("change", () => {
      const value = pick._control.value;
      if (value && latest.has(value)) load(value); else render(data, value);
    });
    body.replaceChildren(pick);
    if (!selected) return;
    const binding = latest.get(selected);
    const version = binding?.revision || 0;
    if (binding) {
      for (const row of data.bindings.filter(r => r.device === selected).reverse()) {
        body.append(h("p", {}, t("env_cal_history", { revision: row.revision, location: row.location,
          date: row.calibration.calibrated_at.slice(0, 10), reference: row.reference,
          degrees: row.calibration.temperature_offset_c, humidity: row.calibration.humidity_offset_pct })));
      }
      const battery = data.battery;
      if (battery && binding.battery) {
        const at = value => value == null ? t("env_battery_unknown") : new Date(value * 1000).toLocaleString();
        body.append(h("p", {}, t("env_battery_summary", { status: t("env_battery_" + battery.status),
          date: at(battery.reported_at), low: at(battery.last_low_at), policy: binding.battery.policy })));
      }
      for (const day of data.daily || []) {
        body.append(h("p", {}, t("env_daily_samples", { day: new Date(day.utc_day * 86400000).toISOString().slice(0, 10),
          count: day.samples, valid: day.valid, min: day.minimum ?? "—", max: day.maximum ?? "—" })));
      }
      const samples = data.observations || [];
      const last = samples.at(-1);
      if (last) {
        body.append(h("p", {}, t("env_obs_summary", { count: samples.length,
          from: new Date(samples[0].received_at * 1000).toLocaleString(), to: new Date(last.received_at * 1000).toLocaleString() })),
          h("p", {}, t("env_raw_pair", { degrees: last.raw_temperature_c, humidity: last.raw_humidity_pct,
            source: last.sensor_model, quality: t("env_quality_" + last.quality) })));
        if (last.dewpoint_c != null) body.append(h("p", {}, t("env_derived_pair",
          { dew: last.dewpoint_c, absolute: last.absolute_humidity_g_m3 })));
      } else { body.append(h("p", {}, t("env_no_observations"))); }
    }
    const station = data.stations.find(s => s.id === selected);
    if (!station) return;
    const form = h("form");
    function control(name, type, label, value, options, required = true) {
      const f = field({ name, type, label: t(label), value: value == null ? "" : String(value), options, decimal: type === "number" });
      f._control.required = required;
      form.append(f);
      return f._control;
    }
    control("model", "select", "env_sensor_model", binding?.model || "", [
      { value: "", label: t("env_select_model") }, ...["AHT20", "BME280"].map(value => ({ value, label: value }))]);
    control("location", "text", "env_location", binding?.location);
    const firmware = control("firmware", "text", "env_station_version", station.version || binding?.firmware);
    firmware.readOnly = !!binding;
    control("contact", "text", "env_contact_reference", binding?.contact, undefined, false);
    control("battery_policy", "text", "env_battery_policy", binding?.battery?.policy, undefined, false);
    control("battery_fresh_s", "number", "env_battery_fresh", binding?.battery?.fresh_s ?? 3600);
    control("reference", "text", "env_cal_reference", binding?.reference);
    control("calibrated_at", "date", "env_cal_date", binding?.calibration.calibrated_at.slice(0, 10));
    for (const key of ["temperature_offset_c", "humidity_offset_pct", "min_c", "max_c", "min_rh", "max_rh"]) {
      control(key, "number", "env_cal_" + key, binding?.calibration[key]);
    }
    const renew = globalThis.SW.check({ label: t("env_renew"), checked: false });
    if (binding) form.append(renew);
    form.append(h("button", { type: "submit", class: "btn" }, t("env_cal_save")));
    form.addEventListener("submit", event => {
      event.preventDefault();
      const changes = Object.fromEntries(new FormData(form));
      for (const key of ["temperature_offset_c", "humidity_offset_pct", "min_c", "max_c", "min_rh", "max_rh"]) {
        changes[key] = Number(changes[key]);
      }
      changes.battery_fresh_s = Number(changes.battery_fresh_s);
      needCode(async () => {
        try {
          await request("environment/sensors", { ...changes, device: selected, revision: version, reenroll: renew._control.checked, code: theCode() });
          await load(selected);
        } catch (e) { if (e.locked) throw e; message.textContent = hubText(e.message); }
      });
    });
    body.append(form);
  }
  panel.addEventListener("toggle", () => { if (panel.open) load(); });
  return panel;
}
