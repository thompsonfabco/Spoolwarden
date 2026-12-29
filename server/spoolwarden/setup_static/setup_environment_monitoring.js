import { displayTemperature } from "./setup_display_units.js";
import { environmentReview } from "./setup_environment_review.js";
import { environmentSensors } from "./setup_environment_sensors.js";
import { environmentPolicies } from "./setup_environment_policies.js";
import { api, getState, hubText, needCode, theCode } from "./setup_core.js";

export function environmentCard() {
  const { h, t, field } = globalThis.SW;
  const panels = h("div");
  function render(workshop) {
    const request = (path, ...args) => api(workshop ? path + (path.includes("?") ? "&" : "?") + "scope=workshop" : path, ...args);
    panels.replaceChildren(environmentHistory(request), environmentPolicies(request), environmentSensors(request, owner && workshop), environmentReview(request));
  }
  const owner = getState()?.enterprise_user?.role === "administrator";
  const scope = owner ? field({ label: t("env_scope"), type: "select", options: [
    { value: "personal", label: t("env_scope_personal") }, { value: "workshop", label: t("env_scope_workshop") },
  ] }) : null;
  if (scope) scope._control.addEventListener("change", () => render(scope._control.value === "workshop"));
  render(false);
  return h("section", { class: "card", "data-widget": "environment" },
    h("h2", {}, t("layout_environment")), scope, panels,
    h("a", { class: "btn", href: "#features/environment_monitoring" }, t("layout_environment_settings")));
}

function environmentHistory(request) {
  const { h, t } = globalThis.SW;
  const list = h("div");
  const message = h("p", { role: "status" });
  const history = h("details", { class: "environment__history" }, h("summary", {}, t("env_drying_title")));
  let authority, offset = 0, requested = 0, session;
  const ids = globalThis.SW.field({ label: t("env_spool_ids"), name: "spool_ids" });
  ids._control.required = true;
  const dryer = globalThis.SW.field({ label: t("env_dryer_location"), name: "dryer_location", optional: true, max: 120 });
  const kind = globalThis.SW.field({ label: t("env_source"), name: "temperature_kind", type: "select",
    options: ["unknown", "setpoint", "measured"].map(value => ({ value, label: t("env_temp_" + value) })) });
  const temperature = globalThis.SW.field({ label: t("env_degrees"), name: "temperature_c", type: "number", decimal: true, disabled: true });
  kind.addEventListener("change", () => { temperature._control.disabled = kind._control.value === "unknown"; });
  const begin = h("button", { type: "submit", class: "btn" }, t("env_start"));
  const form = h("form", {}, ids, dryer, kind, temperature, begin);
  history.append(form, list, message);

  function uuid() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, v => v.toString(16).padStart(2, "0")).join("");
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
  }

  function submit(change) {
    needCode(async () => {
      history.inert = true;
      try {
        await request("environment/drying", { ...change, authority, code: theCode() });
        session = null;
        await load();
      } catch (e) {
        if (e.locked) throw e;
        message.textContent = hubText(e.message);
      } finally { history.inert = false; }
    });
  }
  form.addEventListener("submit", ev => {
    ev.preventDefault();
    const spools = ids._control.value.trim().split(/[,\s]+/).map(Number);
    if (!authority || !spools.length || spools.some(id => !Number.isSafeInteger(id) || id < 1) ||
        (kind._control.value !== "unknown" && (!temperature._control.value.trim() || !Number.isFinite(Number(temperature._control.value))))) {
      message.textContent = t("env_invalid"); return;
    }
    session ||= uuid();
    submit({ action: "start", id: session, spool_ids: spools, dryer_location: dryer._control.value.trim(), temperature_kind: kind._control.value,
      temperature_c: kind._control.value === "unknown" ? null : Number(temperature._control.value) });
  });
  form.addEventListener("change", () => { session = null; });

  function row(item) {
    const at = new Date(item.started_at).toLocaleString();
    const summary = t("env_session_summary", { ids: item.spool_ids.join(", "), time: at });
    const temp = item.temperature_c == null ? t("env_temp_unknown")
      : [t("env_temp_" + item.temperature_kind), displayTemperature(item.temperature_c)].join(" · ");
    const el = h("li", {}, h("strong", {}, summary), h("p", {}, t("env_state_" + item.state), " · ", temp));
    if (item.state !== "in_progress") {
      el.append(h("p", {}, t("env_elapsed", { time: new Date(item.ended_at).toLocaleString(),
        minutes: Math.round(item.duration_seconds / 60) }), item.outcome ? " · " + item.outcome : ""));
      return el;
    }
    const outcome = globalThis.SW.field({ label: t("env_outcome"), name: "outcome", optional: true, max: 400 });
    el.append(outcome);
    for (const state of ["completed", "interrupted"]) {
      const action = h("button", { type: "button", class: "btn" }, t("env_end_" + state));
      action.addEventListener("click", () => submit({ action: "end", id: item.id, state,
        outcome: outcome._control.value, confirmed: state === "completed" }));
      el.append(action);
    }
    return el;
  }

  async function load() {
    const mine = ++requested;
    try {
      const result = await request("environment/drying?offset=" + offset);
      if (mine !== requested) return;
      authority = result.authority;
      begin.disabled = false;
      list.replaceChildren(result.sessions.length ? h("ul", {}, result.sessions.map(row)) : h("p", {}, t("env_empty")));
      for (const [enable, label, next] of [[offset > 0, "env_newer", Math.max(0, offset - 50)],
        [offset + result.sessions.length < result.total, "env_older", offset + result.sessions.length]]) {
        if (enable) list.append(h("button", { type: "button", class: "btn",
          on: { click: () => { offset = next; load(); } } }, t(label)));
      }
      message.textContent = "";
    } catch (e) {
      if (mine !== requested) return;
      authority = null; begin.disabled = true;
      list.replaceChildren(); message.textContent = hubText(e.message);
    }
  }
  begin.disabled = true;
  history.addEventListener("toggle", () => { if (history.open) load(); });
  return history;
}
