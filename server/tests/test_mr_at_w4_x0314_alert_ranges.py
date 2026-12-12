"""MR-AT-X0314: the alert fields of Settings > Alerts take the same ranges as the Hub (RTA-X0314): Storage bad at 2-100 and
Humidity high at 10-95 (alerts.py HUMIDITY_PCT_MIN/MAX, alerts_api.py _NUMBERS). Real Hub page of hub_alerts_stub.py in a
headless Chromium; the page's own controls are pressed."""
from __future__ import annotations

from hub_alerts_stub import T, drive, hub_app, hub_stub  # noqa: F401
from test_hub_alerts_settings import HELPERS

# page script: fills the two fields, presses Save, reads back the field errors and how many saves were sent
FILL = HELPERS + r"""
await open();
await unlockAll();
setField("storage_bad_percent", "__BAD__"); setField("humidity_high_pct", "__HUM__");
$("#set-alerts [type=submit]").click();
await sleep(600);
out.bad = err("storage_bad_percent"); out.hum = err("humidity_high_pct"); out.sent = (await calls("settings/alerts")).length;
"""


def test_the_hub_s_own_limits_are_taken_by_the_fields(hub_stub, tmp_path):
    page = drive(hub_stub, tmp_path, FILL.replace("__BAD__", "100").replace("__HUM__", "95"))
    assert (page["bad"], page["hum"], page["sent"]) == (None, None, 1), page


def test_a_humidity_over_the_hub_s_limit_is_refused_at_its_field(hub_stub, tmp_path):
    page = drive(hub_stub, tmp_path, FILL.replace("__BAD__", "96").replace("__HUM__", "96"))
    assert page["hum"] == T("alerts_error_whole", low=10, high=95) and page["sent"] == 0, page


def test_a_humidity_under_the_hub_s_limit_is_refused_at_its_field(hub_stub, tmp_path):
    page = drive(hub_stub, tmp_path, FILL.replace("__BAD__", "96").replace("__HUM__", "9"))
    assert page["hum"] == T("alerts_error_whole", low=10, high=95) and page["sent"] == 0, page
