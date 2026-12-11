"""Which server test files run in the browser lane: the one answer for tools/testenv.sh, tools/testenv.ps1, the CI
shards (sw_shard.py) and server/tests/conftest.py.

A browser lane file starts a headless browser through Node (a tests/*.mjs driver), or is as sensitive to load as one
(test_menu_ui.py drives a terminal through a pty). Each of its tests gets the `browser_audit` mark at collection, so
`-m browser_audit` runs them on the browser workers (SPOOLWARDEN_TESTENV_AUDIT_WORKERS) and `-m "not browser_audit"` leaves them
out of the big non-browser run. The two selections are complements, so together they still run every test once.
server/tests/test_testenv_lanes.py fails when a file drives a browser and is not listed here.
"""
from __future__ import annotations

from fnmatch import fnmatch

BROWSER_LANE = (
    "test_hub_*.py",
    "test_alerts_ui.py",
    "test_menu_ui.py",
    "test_web_app_audit.py",
    "test_webapp_offline_marks.py",
    "test_languages.py",
    "test_vodev_devices.py",
    "test_enterprise_ldap_live.py",
    "test_print_management_fleet_ui.py",
    "test_print_management_queue_ui.py",
    "test_print_management_stage4_6_ui.py",
    "test_mr_at_x0056_x0134_relock.py",
    "test_mr_at_x0001_enterprise_off_view.py",
    "test_mr_at_x0051_one_time_secrets.py",
    "test_mr_at_x0335_deep_link_gate.py",
    "test_mr_at_x0366_toast_in_dialog.py",
    "test_mr_at_x0374_failed_reads_say_so.py",
    "test_mr_at_x0383_enterprise_capacity.py",
    "test_mr_at_x0386_restore_preview_failure.py",
    "test_mr_at_x0392_changed_certificate.py",
)


def is_browser_file(name: str) -> bool:
    """`name` is a test file's base name (test_hub_recent.py)."""
    return any(fnmatch(name, pattern) for pattern in BROWSER_LANE)
