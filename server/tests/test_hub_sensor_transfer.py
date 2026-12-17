"""Exercise workshop sensor transfers through the Hub card and confirmation dialog."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


# Drive the real scope picker and dialog with sensor and enterprise responses supplied at fetch.
DRIVE = """
await pageUp();
await unlockWithCode();
const { environmentCard } = await import("/setup/setup_environment_monitoring.js");
const binding = {
  device: "bench", revision: 7, epoch: "ab947056-82aa-4684-ae50-dadb0d90ef81",
  firmware: "1.4", model: "BME280", location: "Dry box", reference: "Probe",
  calibration: { calibrated_at: "2026-01-10", temperature_offset_c: 0, humidity_offset_pct: 2 }
};
const target = "142842ff-d293-4108-8ebb-e01eeb93f724";
const sensors = "/setup/api/environment/sensors";
const users = "GET /setup/api/enterprise/users";
const posts = () => calls("POST " + sensors);
window.__fake[users] = () => ({ json: { users: [
  { id: target, username: "lin", active: true },
  { id: "7f6cf870-5657-48d8-ad38-e799fe08455b", username: "disabled", active: false }
] } });
window.__fake["GET " + sensors] = () => ({ json: {
  stations: [{ id: "bench", version: "1.4" }], bindings: posts().length ? [] : [binding]
} });
window.__fake["POST " + sensors + "/transfer"] = () => ({ json: { ok: true } });

async function openSensors(role, workshop) {
  S = { ...S, enterprise_user: { role } };
  const card = environmentCard();
  document.body.append(card);
  if (workshop) typeInto($("option[value=workshop]", card).closest("select"), "workshop");
  const summary = $$("summary", card).find(s => s.textContent === T("env_sensor_title"));
  const panel = summary.closest("details");
  summary.click();
  typeInto(await until(() => $("select", panel), "station selector"), "bench");
  await until(() => $("input[name=firmware]", panel), "loaded sensor");
  return card;
}
const recipient = "select[name=target_user_id]";
const transfer = "button[name=transfer]";
const hidden = [];
const initialReads = calls(users).length;
for (const role of ["operator", "administrator"]) {
  const personal = await openSensors(role, false);
  hidden.push(!$(recipient, personal) && !$(transfer, personal) &&
    (role === "administrator" || !$("option[value=workshop]", personal)));
  personal.remove();
}
const personalReads = calls(users).length - initialReads;
const workshop = await openSensors("administrator", true);
const select = await until(() => $(recipient, workshop), "workshop recipients");
const options = [...select.options].map(o => o.value);
const initial = select.value;
typeInto(select, target);
async function review() {
  $(transfer, workshop).click();
  return until(() => $("dialog[open]"), "transfer confirmation");
}
const dialog = await review();
const identified = dialog.textContent.includes("bench") && dialog.textContent.includes("lin");
btnIn(dialog, T("common_cancel")).click();
await until(() => !$("dialog[open]"), "cancelled dialog");
const cancelled = posts().length;
$("button[type=submit]", await review()).click();
await until(() => posts().length && !$("dialog[open]") && !$(transfer, workshop), "transfer completed");
return { hidden, personalReads, initial, options, identified, cancelled, writes: posts().map(call => {
  const { code, ...payload } = JSON.parse(call.body);
  return { url: call.url, unlocked: code === "__CODE__", payload };
}) };
"""


def test_workshop_sensor_transfer_requires_admin_scope_and_confirmation(hub, tmp_path):
    result = drive(hub, tmp_path, "sensor_transfer", DRIVE)
    assert result["hidden"] == [True, True]
    assert result["personalReads"] == 0
    assert result["initial"] == ""
    target = "142842ff-d293-4108-8ebb-e01eeb93f724"
    assert result["options"] == ["", target]
    assert result["identified"] is True
    assert result["cancelled"] == 0
    assert result["writes"] == [{
        "url": "/setup/api/environment/sensors/transfer?scope=workshop",
        "unlocked": True,
        "payload": {
            "device": "bench", "revision": 7, "epoch": "ab947056-82aa-4684-ae50-dadb0d90ef81",
            "target_user_id": target, "confirm": True,
        },
    }]
