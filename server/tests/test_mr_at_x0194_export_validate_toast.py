"""MR-AT-X0194: Export CSV and Validate say a refusal of the Hub in a toast, not as an unhandled promise rejection (RTA-X0194). Real Hub
page. The Print management module and an Enterprise user are put on the page the way test_print_management_stage4_6_ui.py does; the
transport controls answer the production routes (they need PostgreSQL) and refuse the export and validate routes."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import PROD_ARM, PROD_USER, drive

DRIVE_EXPORT = PROD_USER + """
await pageUp();
asUser({ "production.fleet.view": 1, "production.jobs.view": 1, "production.jobs.manage": 2, "production.analytics.view": 1, "production.analytics.export": 2 });
location.hash = "#production?view=analytics";
const exportBtn = await until(() => $('[data-action="export-csv"]'), "the Export button");
exportBtn.click();
await sleep(800);
const out = { exportToast: $$(".toast").map((t) => t.textContent).join("|"), exportRejected: window.__rejected.slice() };
location.hash = "#production?view=job&id=J1";
const validate = await until(() => $('[data-action="validate"]'), "the Validate button");
window.__rejected.length = 0;
validate.click();
await sleep(800);
out.validateToast = $$(".toast").map((t) => t.textContent).join("|");
out.validateRejected = window.__rejected.slice();
return out;
"""  # page script: presses Export CSV and Validate where the Hub refuses, reads back the toasts and the unhandled rejections


def test_export_and_validate_say_a_refusal_in_a_toast(hub, tmp_path):
    out = drive(hub, tmp_path, "w3c_x0194", DRIVE_EXPORT, PROD_ARM)
    assert "export boom" in out["exportToast"].lower() and out["exportRejected"] == [], out
    assert "validate boom" in out["validateToast"].lower() and out["validateRejected"] == [], out
