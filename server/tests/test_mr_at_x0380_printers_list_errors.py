"""MR-AT-X0380: the phone web app's Printers screen says so when the list read fails (RTA-X0380). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
The row's claim ("no error") is not what the page does: these tests keep what it does (the first read fails: an error with Try again;
a later read fails: the line saying when the list was last read)."""
from __future__ import annotations

from test_web_app_audit import served_printers  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

ARM_PRINTERS_500 = """
window.__fake["GET /intake/api/printers"] = () => ({ status: 500, json: { error: "list boom" } });
window.__fake["GET /intake/api/printers/manage"] = () => ({ status: 500, json: { error: "list boom" } });
"""  # transport control: both printer list routes answer 500 from the first read

ARM_PRINTERS_LATER = """
window.__fake["GET /intake/api/printers"] = () => (window.__refuse ? { status: 500, json: { error: "list boom" } } : null);
"""  # transport control: the list answers for real until the test says the Hub has stopped answering, then 500

DRIVE_PRINTERS_500 = """
location.hash = "#printers";
await sleep(2500);
return { main: text($(".printers")) };
"""  # page script: opens Printers and reads back what the page says when the first read fails

DRIVE_PRINTERS_LATER = """
location.hash = "#printers";
await until(() => $$(".pcards > *").length, "the printer cards");
await sleep(1500);
window.__refuse = true;
const line = await until(() => $('.printers > [data-state="warn"]')?.textContent && $('.printers > [data-state="warn"]'), "the last-update line", 12000);
return { main: line.textContent, cards: $$(".pcards > *").length };
"""  # page script: opens Printers, waits for the next list read to fail, reads back what the page says

def test_the_printers_list_that_fails_says_so(served_printers, tmp_path):
    out = drive_web(served_printers, tmp_path, DRIVE_PRINTERS_500, ARM_PRINTERS_500)
    assert "Try again" in out["main"], out


def test_a_later_failing_list_read_says_when_the_list_was_last_read(served_printers, tmp_path):
    out = drive_web(served_printers, tmp_path, DRIVE_PRINTERS_LATER, ARM_PRINTERS_LATER)
    assert out["cards"] >= 1 and "Last update" in out["main"], out

