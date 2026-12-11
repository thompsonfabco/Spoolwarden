"""MR-AT-X0315: a new preset line cannot be created before the template list has arrived, and the Orca parent is not forced to the first of the list (RTA-X0315). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
The presets and parents answers are given by the test; the parents answer is held."""
from __future__ import annotations

import pytest

from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

ARM_PRESETS = """
window.__hold["GET /intake/api/parents"] = [];
window.__fake["GET /intake/api/presets"] = () => ({ json: { last_build: "20260101", installed_build: "20260101", lines: 1, uncovered_filaments: [
  { id: 7, vendor: "Acme", name: "Acme Silk PLA", material: "PLA", lines_for_vendor: [] }] } });
window.__fake["GET /intake/api/parents"] = () => ({ json: { orca_parents: ["Generic ABS", "Bambu PETG"], bs_templates: ["Generic ABS"], note: "" } });
"""  # transport controls: the presets answer has one filament with no line; the parents answer is held and has no "Generic PLA"

DRIVE_PRESETS = """
location.hash = "#presets";
await until(() => $("details.disclosure"), "the filament card");
const details = $("details.disclosure");
details.open = true;
const create = await until(() => $('[data-action="create-line"]'), "the Create button");
await until(() => window.__hold["GET /intake/api/parents"].length, "the parents read");
const before = create.getAttribute("aria-disabled");
window.__hold["GET /intake/api/parents"][0]();
const hasParent = (s) => [...s.options].some((o) => o.value === "Bambu PETG");
await until(() => $$("select", details).some(hasParent), "the parent list");
const orca = $$("select", details).find(hasParent);
return { before, after: create.getAttribute("aria-disabled"), orca: orca.value };
"""  # page script: opens New line, reads Create before and after the parents arrive and the Orca parent chosen

@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_create_waits_for_the_templates_and_the_orca_parent_is_not_forced(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_PRESETS, ARM_PRESETS)
    assert out["before"] == "true", "Create was enabled before the template list arrived: " + str(out)
    assert out["after"] != "true" and out["orca"] == "", "the Orca parent was forced to the first of the list: " + str(out)

