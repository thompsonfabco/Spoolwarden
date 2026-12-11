"""MR-AT-X0394: the edit form of a Recently added record (13 fields) shows the error summary when two fields are invalid (RTA-X0394). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
No transport control."""
from __future__ import annotations

import pytest

from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

DRIVE_FORM_SUMMARY = """
location.hash = "#recent/__HID__";
await until(() => $('[data-action="edit"]'), "the Edit button");
$('[data-action="edit"]').click();
const nozzle = await until(() => $("input[name=nozzle_range]"), "the nozzle range field");
for (const name of ["nozzle_range", "bed_range"]) { const i = $("input[name=" + name + "]"); i.value = "abc"; i.dispatchEvent(new Event("input", { bubbles: true })); i.dispatchEvent(new Event("change", { bubbles: true })); }
$('[data-action="save"]').click();
await sleep(500);
const summary = $(".group__summary");
return { summary: summary ? text(summary) : null, links: summary ? [...summary.querySelectorAll("a")].length : 0 };
"""  # page script: Edit by hand, two invalid ranges, Save, reads back the error summary

@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_long_form_with_two_bad_fields_shows_the_error_summary(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_FORM_SUMMARY.replace("__HID__", served_web.hid))
    assert out["summary"] and out["links"] == 2, out

