"""The five runners that start their own browser handle it alike: the page is asked for again until it is there, a closed
socket fails the waiting calls at once, and the browser is ended on exit and on SIGINT / SIGTERM, only the one they started.
The runtime check (a browser ended mid-run must not hang a call for 30 s) needs node and a browser; this reads the source."""
import re
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent     # the tests folder, where the runners live
RUNNERS = ["aut5_run.mjs", "hub_drive.mjs", "printers_flow_run.mjs", "flash_walk.mjs", "page_drive.mjs"]     # every runner that starts a browser


def test_every_runner_that_starts_a_browser_is_listed():
    started = sorted(p.name for p in TESTS.glob("*.mjs") if "remote-debugging-port" in p.read_text(encoding="utf-8"))
    assert started == sorted(RUNNERS)


@pytest.mark.parametrize("name", RUNNERS)
def test_the_runner_connects_ends_and_notices_a_closed_browser(name):
    text = (TESTS / name).read_text(encoding="utf-8")
    assert "connectToPage(" in text, "no retried page lookup"
    assert "/json/list" not in text or name == "aut5_run.mjs", "its own single /json/list request"
    assert "endOwnBrowser(proc)" in text and "proc.kill(" not in text, "ends the browser some other way"
    assert re.search(r'for \(const sig of \["SIGINT", "SIGTERM"\]\) process\.once\(sig, \(\) => \{ cleanup\(\); process\.exit\(2\); \}\)', text), "no signal cleanup"
    assert re.search(r"ws\.onclose\b", text), "no close handler"
    assert "announcedPort(proc," in text and "DevToolsActivePort" not in text, "reads the port file, which can block"
    assert "endRun(" in text or text.rstrip().endswith("process.exit(0);"), "waits for open handles at its end"
    assert re.search(r"ws\.readyState !== WebSocket\.OPEN", text), "send does not check the socket"
