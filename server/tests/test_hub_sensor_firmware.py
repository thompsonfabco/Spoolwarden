"""Unchanged saves from the real sensor form with an older binding in the Hub response."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


# Exercise the actual form with the Hub request boundary held under test control.
DRIVE = """
await pageUp();
await unlockWithCode();
const { environmentSensors } = await import("/setup/setup_environment_sensors.js");
const binding = {
  device: "bench", revision: 7, firmware: "1.0.0", model: "BME280", location: "Dry box",
  reference: "Probe 4", contact: "door", battery: { policy: "low", fresh_s: 7200 },
  calibration: { calibrated_at: "2026-01-10", temperature_offset_c: -0.5, humidity_offset_pct: 2,
                 min_c: 5, max_c: 45, min_rh: 10, max_rh: 90 }
};
async function save(station) {
  let saved;
  const panel = environmentSensors(async (path, body) => {
    if (body) {
      const { code, ...fields } = body;
      saved = { path, ...fields };
    }
    return { stations: [station], bindings: [binding] };
  });
  document.body.append(panel);
  $("summary", panel).click();
  const pick = await until(() => $("select", panel), "station selector");
  typeInto(pick, station.id);
  const firmware = await until(() => $("input[name=firmware]", panel), "firmware input");
  const displayed = firmware.value;
  $("button[type=submit]", panel).click();
  await until(() => saved, "sensor save");
  panel.remove();
  return { displayed, readOnly: firmware.readOnly, saved };
}
return { current: await save({ id: "bench", version: "2.0.0" }), fallback: await save({ id: "bench" }) };
"""


def test_sensor_form_prefers_current_station_firmware_and_keeps_calibration(hub, tmp_path):
    result = drive(hub, tmp_path, "sensor_firmware", DRIVE)
    for case, version in (("fallback", "1.0.0"), ("current", "2.0.0")):
        assert result[case]["displayed"] == version
        assert result[case]["readOnly"] is True
        assert result[case]["saved"] == {
            "path": "environment/sensors", "device": "bench", "revision": 7, "reenroll": False,
            "firmware": version, "model": "BME280", "location": "Dry box", "reference": "Probe 4",
            "contact": "door", "battery_policy": "low", "battery_fresh_s": 7200,
            "calibrated_at": "2026-01-10", "temperature_offset_c": -0.5, "humidity_offset_pct": 2,
            "min_c": 5, "max_c": 45, "min_rh": 10, "max_rh": 90,
        }
