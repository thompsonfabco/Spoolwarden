"""MR-AT-X0099 and MR-AT-X0250: the Work Orders view opened cold shows the automation arm/disarm bar, and the Tasks view gives a read-only
user no button the Hub refuses (RTA-X0099, RTA-X0250). Real Hub page. The Print management module and an Enterprise user are put on the
page the way test_print_management_stage4_6_ui.py does (the test Hub has no Enterprise sign-in); the transport controls answer the
production routes (they need PostgreSQL)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import PROD_ARM, PROD_USER, drive

DRIVE_COLD = PROD_USER + """
await pageUp();
asUser({ "production.fleet.view": 1, "production.jobs.view": 1, "production.automation.arm": 2, "production.automation.disarm": 2 });
location.hash = "#production?view=work_orders";
const bar = await maybe(() => $("[data-automation-bar]"), 40);
return { bar: !!bar };
"""  # page script: opens Work Orders cold (no status cached) and looks for the arm/disarm bar

DRIVE_TASKS = PROD_USER + """
await pageUp();
const names = ["complete-task", "escalate-task", "ack-handoff", "create-handoff"];
asUser({ "production.fleet.view": 1, "production.jobs.view": 1, "production.fleet.ready": 0 });
location.hash = "#production?view=tasks";
await until(() => $("[data-task-id]") && $("[data-handoff-id]"), "the task and the handoff");
const viewer = buttons(names).length;
asUser({ "production.fleet.view": 1, "production.jobs.view": 1, "production.fleet.ready": 2 });
location.hash = "#production?view=queue";
await sleep(300);
location.hash = "#production?view=tasks";
await until(() => $("[data-task-id]") && $("[data-handoff-id]"), "the task and the handoff again");
return { viewer, operator: buttons(names).length };
"""  # page script: the Tasks view as a read-only user, then as one who may change tasks; the change buttons counted


def test_work_orders_opened_cold_show_the_automation_bar(hub, tmp_path):
    out = drive(hub, tmp_path, "w3c_x0099", DRIVE_COLD, PROD_ARM)
    assert out["bar"], "the arm/disarm bar never appeared on a cold Work Orders view"


def test_a_read_only_user_gets_no_task_change_buttons(hub, tmp_path):
    out = drive(hub, tmp_path, "w3c_x0250", DRIVE_TASKS, PROD_ARM)
    assert out["operator"] == 4, "the control (a user who may change tasks) lost its buttons: " + str(out)
    assert out["viewer"] == 0, "a read-only user is offered buttons the Hub refuses: " + str(out)
