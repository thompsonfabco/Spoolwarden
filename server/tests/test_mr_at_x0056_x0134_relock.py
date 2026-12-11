"""MR-AT-X0056 / MR-AT-X0134: the Hub page's Overview after Lock.

The real Hub page app (fixture hub of test_hub_presets_ui: example data, real /setup/api/overview, the code check of the
fixture) in a headless Chromium through tests/page_drive.mjs. The page's controls are pressed (lock chip, unlock dialog
with the setup code, Lock now). The only test control is timing: one real Hub answer is held back in the page before it
reaches the page's code (hold_init.js). Oracle (product contract, plan MR-C01 WEB-PRIVATE): once Lock is pressed, the
Overview's text and attributes hold no word that only the whole (code) answer has, at once and after any late answer."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from spoolwarden import config

from test_hub_page_audit import _missing, _node, hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from test_setup_page import CODE

HERE = Path(__file__).resolve().parent                # this folder, where the drive scripts are
ROOT = HERE.parents[1]                                # the repository root
DRIVER = ROOT / "tests" / "page_drive.mjs"           # the shared page driver


STATION = "http://127.0.0.2:7"      # a Weigh Station address nothing answers on: its Overview row names it, redaction hides it


@pytest.fixture
def station_seed(hub_app):  # noqa: F811
    """Sensitive Overview content: a Weigh Station address in the config, so the whole answer has a row the redacted one
    hides ("Weigh Station not answering at <address>"). Without it the fixture's two answers are the same."""
    cfg = config.load()
    cfg["station"] = {**(cfg.get("station") or {}), "url": STATION}
    config.save(cfg)


def _drive(url: str, tmp_path: Path, name: str) -> dict:
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    file = tmp_path / name
    file.write_text(((HERE / "relock_lib.js").read_text("utf-8") + "\n" + (HERE / name).read_text("utf-8")).replace("__CODE__", CODE), "utf-8")
    run = subprocess.run([node, str(DRIVER), "--url", url, "--script", str(file), "--init", str(HERE / "hold_init.js"), "--width", "1280"],
                         capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode in (2, 3) and ("no Chrome" in run.stderr or run.returncode == 3):
        _missing("page driver: " + run.stderr.strip())
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    print(name, json.dumps(out))
    return out


def test_x0056_lock_hides_the_whole_overview_at_once(station_seed, hub, tmp_path):
    out = _drive(hub, tmp_path, "x0056_drive.js")
    assert out["state_after_click"] == "locked"
    assert out["leaked_0ms"] == [], "right after Lock the Overview still shows code-only words"
    assert out["leaked_1500ms_read_out"] == [], "while the redacted read is out the Overview still shows code-only words"
    assert out["leaked_after_redacted_read"] == []


def test_x0134_a_late_whole_answer_does_not_repaint_after_relock(station_seed, hub, tmp_path):
    out = _drive(hub, tmp_path, "x0134_drive.js")
    assert out["held_reads"] == 1 and out["state_at_end"] == "locked"
    assert out["leaked_after_late_answer"] == [], "the whole answer that landed after Lock was painted on the locked page"
