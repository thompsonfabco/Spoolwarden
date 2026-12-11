"""MR-AT-X0212: #production on a Hub whose Print management module is not on says so, not "You do not have access to this fleet."
(RTA-X0212). Real Hub page, no transport control."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

DRIVE_NOT_ON = """
await pageUp();
location.hash = "#production";
const text = await until(() => $("[data-production] p[role=status]"), "the production page");
return { text: text.textContent, modules: S.modules.map((m) => m.name + ":" + m.on) };
"""  # page script: opens Production on a Hub whose Print management module is not on


def test_production_on_a_hub_without_the_module_does_not_say_denied(hub, tmp_path):
    out = drive(hub, tmp_path, "w3c_x0212", DRIVE_NOT_ON)
    assert T("prod_denied") not in out["text"], out
    assert T("prod_not_on") in out["text"], out
