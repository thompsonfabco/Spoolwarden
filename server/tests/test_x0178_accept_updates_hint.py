"""RTA-X0178: the Hub's own hints name the command that accepts updates as it is spelled now (`sudo spoolwarden
presets accept-updates`), not the old alias `profiles apply-updates`, which needs --line or --all and so failed as
written: the build problem for an existing preset that keeps another filament_id, and the log line for an accepted
updates file in the first format."""
from __future__ import annotations

import json

import test_builds as TB
from test_generate import SUNLU, build, read
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden.profiles import builds, generate as G, updates

HINT = "sudo spoolwarden presets accept-updates"  # the command as it is spelled now


def test_build_problem_names_accept_updates(tmp_path):
    m1, ls = build(tmp_path, SUNLU, out="o1")
    root = tmp_path / "live"
    (root / "base").mkdir(parents=True)
    for p in m1["presets"]:
        cfg = read(tmp_path, p["name"], "o1")
        cfg["filament_id"] = "P" + "9" * 7
        (root / "base" / f"{p['name']}.json").write_text(json.dumps(cfg), encoding="utf-8")
    m, _ls = build(tmp_path, SUNLU, line_set=ls, live=G.Live(root, "1234567890"), out="o2")
    keeps = [p for p in m["problems"] if "line keeps" in p]
    assert keeps, m["problems"]
    assert all(HINT in p and "apply-updates" not in p for p in keeps), keeps


def test_first_format_log_names_accept_updates(env, caplog):  # noqa: F811
    builds._write_json(TB.profiles_dir() / "updates.json", {"accepted": {"base": ["X"], "orca": []}})
    with caplog.at_level("WARNING"):
        updates.accepted(TB.profiles_dir())
    msgs = [r.getMessage() for r in caplog.records if "older format" in r.getMessage()]
    assert msgs and HINT in msgs[0] and "apply-updates" not in msgs[0]
