"""MR-AT-X0096 and MR-AT-X0367: the saved-reports drawer of a printer reads its list and downloads a report with the POST (and the
setup code) the Hub's routes take, and says in words, never in catalogue keys, what it shows (RTA-X0096, RTA-X0367). Real Hub
page. Transport controls: the answers of the two printer-report routes (the test Hub has no saved report to list)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

ARM_LIST = """
window.__fake["POST /setup/api/printers/S1/reports"] = () => ({ json: { reports: [{ name: "report-1.xml", at: "2026-01-02T03:04:05", size: 2048 }], never: [] } });
window.__fake["POST /setup/api/printers/S1/reports/report-1.xml"] = () => ({ json: { saved: true } });
"""  # transport answers set before the page's own scripts: one saved report and its download
ARM_FAIL = """
window.__fake["POST /setup/api/printers/S1/reports"] = () => ({ status: 500, json: { error: "disk boom" } });
"""  # transport answer: the list route fails

# the page script: opens the drawer of the printer's reports and reads back what the page shows
OPEN = """
location.hash = "#printers";
await pageUp();
await unlockWithCode();
const m = await import("/setup/setup_printers_actions.js");
m.openReports({ serial: "S1", name: "Test printer" });
const drawer = await until(() => $(".drawer__body"), "the reports drawer");
"""  # page script start: opens the reports drawer of printer S1
DRIVE_LIST = OPEN + """
await until(() => $(".coll--reports") || $(".error-state"), "the list or its error");
const out = { text: drawer.textContent, rows: $$(".coll--reports .coll__item").length };
const down = $$(".drawer__body button").find((b) => b.textContent.trim() === T("common_download"));
if (down) down.click();
await sleep(800);
out.calls = window.__calls.filter((c) => c.key.includes("/printers/S1/reports")).map((c) => c.key + " " + c.body);
return out;
"""  # page script: lists, presses Download, reads back the requests
DRIVE_FAIL = OPEN + """
await until(() => $(".error-state"), "the error state");
return { text: drawer.textContent };
"""  # page script: reads back the error state


def test_the_list_and_the_download_are_posts_with_the_code(hub, tmp_path):
    out = drive(hub, tmp_path, "x0096", DRIVE_LIST, ARM_LIST)
    assert out["rows"] == 1, "the saved report was not listed: " + out["text"]
    posts = [c for c in out["calls"] if c.startswith("POST /setup/api/printers/S1/reports/report-1.xml")]
    assert len(posts) == 1 and '"code"' in posts[0], out["calls"]
    assert not [c for c in out["calls"] if c.startswith("GET ")], "a GET went to a POST-only route: " + str(out["calls"])
    assert any(c.startswith("POST /setup/api/printers/S1/reports ") and '"code"' in c for c in out["calls"]), out["calls"]


def test_the_report_list_has_words_for_its_columns_and_sizes(hub, tmp_path):
    out = drive(hub, tmp_path, "x0367a", DRIVE_LIST, ARM_LIST)
    assert "printers_" not in out["text"], "a catalogue key shows in the drawer: " + out["text"]
    assert "2 KiB" in out["text"] and T("common_col_size") in out["text"], out["text"]


def test_a_failed_report_list_says_so_in_words(hub, tmp_path):
    out = drive(hub, tmp_path, "x0367b", DRIVE_FAIL, ARM_FAIL)
    assert T("printers_reports_error") in out["text"], out["text"]
    assert "printers_reports_error" not in out["text"], "the raw key shows: " + out["text"]
