"""MR-AT-X0256: a refused change of an alert rule or a voice slider goes back to the value last saved, not the value the screen was drawn with (RTA-X0256). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
The alert and voice routes are answered by the test (the first save of each is taken, the next refused)."""
from __future__ import annotations

import pytest

from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

ARM_SETTINGS = """
const alerts = { types: [], running_low_g: 200, storage_warn_percent: 85, storage_bad_percent: 95, humidity_high_pct: 55, last_spool_only: false };
const voice = { station: true, speech: true, voice: "v", speaker_range: [0, 3], speaker: 1, speed: 100, volume: 50, remote: false };
window.__fake["GET /intake/api/alerts"] = () => ({ json: alerts });
window.__fake["GET /intake/api/voice"] = () => ({ json: voice });
const patched = (state) => {
  let n = 0;
  return (call) => { n += 1; return n > 1 ? { status: 500, json: { error: "save boom" } } : { json: { ...state, ...JSON.parse(call.body) } }; };
};
window.__fake["PATCH /intake/api/alerts"] = patched(alerts);
window.__fake["PATCH /intake/api/voice"] = patched(voice);
"""  # transport controls: the alert rules and the voice as the Hub gives them; the first save of each is taken, the next refused

DRIVE_SETTINGS = """
location.hash = "#settings";
const low = await until(() => $('[data-alert-rule="running_low_g"]'), "the running-low field");
const speed = await until(() => $('[data-voice="speed"]'), "the speed slider");
const set = (el, v) => { el.value = v; el.dispatchEvent(new Event("change", { bubbles: true })); };
set(low, "300"); await sleep(400);               // saved
set(low, "900"); await sleep(400);               // refused: goes back to the saved 300
set(speed, "150"); await sleep(400);             // saved
set(speed, "170"); await sleep(400);             // refused: goes back to the saved 150
return { low: low.value, speed: speed.value };
"""  # page script: changes a rule and a slider twice each, reads back the values the controls hold

@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_refused_change_goes_back_to_the_saved_value_not_the_first_one(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_SETTINGS, ARM_SETTINGS)
    assert out == {"low": "300", "speed": "150"}, out

