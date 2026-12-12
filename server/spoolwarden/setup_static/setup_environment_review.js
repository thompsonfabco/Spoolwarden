import { api, hubText, needCode, theCode } from "./setup_core.js";

export function environmentReview(request = api) {
  const { h, t, field } = globalThis.SW;
  const box = h("div"), output = h("div", { role: "status" });
  const panel = h("details", { class: "environment__history" }, h("summary", {}, t("env_review_title")), box, output);
  let generation = 0;

  async function load() {
    const mine = ++generation;
    try {
      const [sensors, policy] = await Promise.all([request("environment/sensors"), request("environment/policies")]);
      if (mine !== generation) return;
      const devices = [...new Set(sensors.bindings.map(row => row.device))];
      const materials = [...new Set(policy.thresholds.map(row => row.material))];
      const select = (key, options) => field({ label: t(key), type: "select", options });
      const device = select("env_station", [{ value: "", label: t("env_by_spool") }, ...devices.map(value => ({ value, label: value }))]);
      const material = select("env_material", [{ value: "", label: t("env_by_spool") }, ...materials.map(value => ({ value, label: value }))]);
      const variant = field({ label: t("env_variant"), optional: true });
      const spool = field({ label: t("env_review_spool"), type: "number", optional: true });
      const days = select("env_review_window", [1, 7, 30].map(n => ({ value: String(n), label: t("env_days", { n }) })));
      const form = h("form", {}, device, material, variant, spool, days, h("button", { type: "submit", class: "btn" }, t("env_review_run")));
      form.addEventListener("submit", async event => {
        event.preventDefault();
        const params = new URLSearchParams({ authority: policy.authority, device: device._control.value,
          material: material._control.value, variant: variant._control.value.trim(), spool_id: spool._control.value.trim(), days: days._control.value });
        try {
          const result = await request("environment/review?" + params);
          if (mine !== generation) return;
          const children = [h("p", {}, t("env_coverage", { pct: result.coverage_pct, known: result.observed_seconds,
            unknown: result.unknown_seconds, above: result.above_seconds })),
          h("p", {}, result.score == null ? t("env_score_unknown") : t("env_score", { score: result.score })),
          h("p", {}, t("env_used_revisions", { revisions: result.policy_revisions.join(", ") || "—", algorithm: result.algorithm }))];
          for (const band of result.band_exposure) children.push(h("p", {}, t("env_band_duration", {
            location: band.location, device: band.receiver, binding: band.binding_revision, version: band.revision,
            rh: t("env_band_" + band.rh_band), temp: t("env_band_" + band.temp_band), seconds: band.seconds })));
          children.push(h("p", {}, t("env_band_unknown", { seconds: result.band_unknown_seconds })));
          for (const gap of result.band_gaps) children.push(h("p", {}, t("env_band_gap", gap)));
          for (const e of result.excursions) children.push(h("p", {}, t("env_crossing", { location: e.location,
            from: e.from, until: e.until, peak: e.max_rh, seconds: e.seconds })));
          for (const gap of result.gaps) children.push(h("p", {}, t("env_gap", { from: gap.from, to: gap.to })));
          for (const door of result.door_events) children.push(h("p", {}, door.confidence === "contact"
            ? t("env_contact_" + door.status, { at: door.at, location: door.location, reference: door.reference }) : t("env_opening", {
            at: door.at, location: door.location, reason: t("env_door_" + door.confidence) })));
          for (const location of result.inspect_desiccant) children.push(h("p", {}, t("env_sustained_reminder", { location })));
          if (result.drying_reminder) children.push(h("p", {}, t("env_advice_" + result.drying_reminder)));
          if (result.drying_reminder === "inspect_spool") {
            children.push(h("button", { type: "button", class: "btn", on: { click: () => needCode(async () => {
              try {
                await request("environment/policies", { action: "ack_drying", spool_id: Number(params.get("spool_id")),
                  authority: policy.authority, revision: policy.revision, code: theCode() });
                await load(); output.replaceChildren(h("p", {}, t("env_advice_acknowledged")));
              } catch (e) { if (e.locked) throw e; output.textContent = hubText(e.message); }
            }) } }, t("inventory_health_ack")));
          }
          output.replaceChildren(...children);
        } catch (e) { output.textContent = hubText(e.message); }
      });
      box.replaceChildren(form); output.replaceChildren();
    } catch (e) { box.replaceChildren(); output.textContent = hubText(e.message); }
  }
  panel.addEventListener("toggle", () => { if (panel.open) load(); });
  return panel;
}
