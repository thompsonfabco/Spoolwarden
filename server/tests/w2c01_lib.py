"""Shared driver of the wave 2 lane c01 page tests: the real Hub page app (fixture hub of test_hub_presets_ui: example data,
the real /setup/api routes, the code check) in a headless Chromium through tests/page_drive.mjs. The page's own controls are
pressed. Test controls are only on the transport (w2c01_init.js): watch the page's requests, hold a real answer, or put a
fault in place of an answer that this Hub cannot make; each row's test says which."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from test_hub_page_audit import _missing, _node
from test_setup_page import CODE

HERE = Path(__file__).resolve().parent                # this folder, where the drive helpers are
DRIVER = HERE.parents[1] / "tests" / "page_drive.mjs"    # the shared page driver


def drive(url: str, tmp_path: Path, name: str, script: str, arm: str = "", width: int = 1280, height: int = 800) -> dict:
    """Run `script` (the body of an async function; its return value is the result) in the page at `url` with the helpers
    of w2c01_lib.js in front; `arm` runs before the page's own scripts, after the transport wrapper."""
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    body = (HERE / "w2c01_lib.js").read_text("utf-8") + "\n" + script
    (tmp_path / f"{name}.js").write_text(body.replace("__CODE__", CODE), "utf-8")
    (tmp_path / f"{name}_init.js").write_text((HERE / "w2c01_init.js").read_text("utf-8") + "\n" + arm, "utf-8")
    run = subprocess.run([node, str(DRIVER), "--url", url, "--script", str(tmp_path / f"{name}.js"), "--init", str(tmp_path / f"{name}_init.js"),
                          "--width", str(width), "--height", str(height)], capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode in (2, 3) and ("no Chrome" in run.stderr or run.returncode == 3):
        _missing("page driver: " + run.stderr.strip())
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    print(name, json.dumps(out))
    return out
