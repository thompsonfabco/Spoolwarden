"""RTA-X0233: the line `presets build` writes (the build unit's journal runs the same command) counted Bambu Studio
presets only, so a build with Orca Slicer presets only read "Presets built: 0". With an Orca target the line counts
every preset and names the two slicers; a build without one reads exactly as before."""
from __future__ import annotations

import json

from test_cli_presets import run, sm  # noqa: F401  (sm is the fixture)
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden.profiles import builds


def _built(monkeypatch, cur, problems=()):
    monkeypatch.setattr(builds, "run_build", lambda sm: {"ok": True, "stamp": "s1", "problems": list(problems)})
    monkeypatch.setattr(builds, "current", lambda: cur)


def test_orca_presets_are_counted(capsys, monkeypatch):
    _built(monkeypatch, {"presets": 0, "orca_presets": 14})
    rc, out, _ = run(capsys, "presets", "build")
    assert rc == 0
    assert " ".join(out.split()) == "● done Presets built: 14 (0 for Bambu Studio, 14 for Orca Slicer). Problems: none."


def test_both_slicers_with_problems(capsys, monkeypatch):
    _built(monkeypatch, {"presets": 48, "orca_presets": 12}, ["A: no parent"])
    out = run(capsys, "presets", "build")[1]
    assert " ".join(out.split()).startswith("● done Presets built: 60 (48 for Bambu Studio, 12 for Orca Slicer). "
                                            "Problems: 1: ▲ needs a look A: no parent")


def test_without_an_orca_target_the_line_is_as_before(capsys, monkeypatch):
    _built(monkeypatch, {"presets": 48})
    out = run(capsys, "presets", "build")[1]
    assert out == "  ● done          Presets built: 48. Problems: none.\n"


def test_json_carries_the_orca_count(capsys, monkeypatch):
    _built(monkeypatch, {"presets": 2, "orca_presets": 5})
    got = json.loads(run(capsys, "presets", "build", "--json")[1])
    assert got["presets"] == 2 and got["orca_presets"] == 5
    _built(monkeypatch, {"presets": 2})
    got = json.loads(run(capsys, "presets", "build", "--json")[1])
    assert got["presets"] == 2 and "orca_presets" not in got
