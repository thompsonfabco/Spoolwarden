"""MR-AT-ML-X0158: the Slicer Presets page shows the sync PC's failure the Hub reports (RTA-X0158, page display). The Hub's
presets answer carries `pc.failure` {class, text, at}: `text` is the Hub's sentence (shown as is, also for a class the
page does not know), `at` the ISO 8601 UTC time of the PC's report, or null when the Hub flagged it itself (an empty
build: no time is shown). No `failure` key: nothing is shown. Before, the page showed none of it. Real Hub page and
routes; the transport patches the presets answer's `pc` only. The exact sentence is pinned (the catalogue texts with
their places filled), in English on the page and in every shipped language from the catalogue."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

AT = "2026-12-13T07:05:00Z"  # the time of the PC's report, in the Hub's form
ROOT = Path(__file__).resolve().parents[2]  # the repository root, where strings/ is
TEXT = "the PC sync's last run stopped on an error: see its log on the PC"  # a Hub sentence of class error_crash

# transport control: the presets answer's `pc` is %PC%
ARM = """
const pc = %PC%;
window.__patch["GET /setup/api/presets"] = (j) => ({ ...j, pc });
"""

# the page script: opens Slicer Presets and reads the failure line, its time and whether it is marked as a failure
DRIVE = """
location.hash = "#presets";
await pageUp();
await until(() => $("main .card") && $("main").textContent.includes(T("presets_build_title")), "the Build card");
const line = $("[data-pc-failure]");
if (!line) return { line: null };
const time = line.querySelector("time");
const at = time ? time.getAttribute("datetime") : null;
return { line: line.textContent, cls: line.dataset.pcFailure, time: at, timeText: time ? time.textContent : null,
         when: at ? new Date(at).toLocaleString() : null, said: line.firstElementChild.textContent,
         failed: !!line.querySelector("." + SW.status("failed").className.split(" ")[1]) };
"""


def _run(hub, tmp_path, name, pc):
    return drive(hub, tmp_path, name, DRIVE, ARM.replace("%PC%", json.dumps(pc)))


@pytest.mark.parametrize("cls", ["error_crash", "error_unknown_to_the_page"])
def test_a_reported_failure_is_shown_with_its_time(hub, tmp_path, cls):
    pc = {"last_upload": AT, "failure": {"class": cls, "text": TEXT, "at": AT}}
    out = _run(hub, tmp_path, "mlx0158at", pc)
    assert out["cls"] == cls and out["time"] == AT and out["failed"], out
    assert out["said"] == T("presets_pc_problem", text=TEXT), out
    assert out["timeText"] == T("presets_pc_problem_at", when=out["when"]), out
    assert out["line"] == out["said"] + " " + out["timeText"] and "{" not in out["line"], out


@pytest.mark.parametrize("at", [None, 1765609500])  # the Hub's own flag; a Hub that still sends epoch seconds
def test_the_hubs_own_flag_is_shown_without_a_time(hub, tmp_path, at):
    pc = {"last_upload": AT, "failure": {"class": "empty_build", "text": "the current build has no presets", "at": at}}
    out = _run(hub, tmp_path, "mlx0158null", pc)
    assert out["time"] is None, out
    assert out["line"] == out["said"] == T("presets_pc_problem", text="the current build has no presets"), out


def test_no_failure_shows_nothing(hub, tmp_path):
    out = _run(hub, tmp_path, "mlx0158none", {"last_upload": AT})
    assert out["line"] is None, out


@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_every_language_fills_the_sentence(lang):
    """The page's two texts exist in every shipped language and carry exactly the places the page fills."""
    pack = json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))
    for key, places in (("presets_pc_problem", {"text"}), ("presets_pc_problem_at", {"when"})):
        assert isinstance(pack.get(key), str) and pack[key], (lang, key)
        assert set(re.findall(r"\{([a-z][a-z0-9_]*)\}", pack[key])) == places, (lang, key, pack[key])
