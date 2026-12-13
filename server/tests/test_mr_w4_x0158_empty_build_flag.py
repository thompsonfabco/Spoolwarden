"""RTA-X0158: a build that holds no presets for the slicers the PC sync installs is refused by the PC on every run (code
`empty_build`), while the Hub went on showing a healthy Slicer Sync. The Hub now flags it on the sync PC with its own
class and words (`pc.failure`, class `empty_build`, no time: the Hub did not see a run), which `spoolwarden status` and
`presets status` show. Orca Slicer presets count only while the Orca target is configured and the sync PC uploaded
its Orca Slicer folder (the PC installs the Orca tree only then); a build with presets for the PC, a PC's own
reported failure, and no build at all keep what they showed before."""
from __future__ import annotations

import test_builds as TB
import test_generate as TG
from test_cli_presets import run, sm  # noqa: F401  (sm is the fixture)
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden import cli, config, modules
from spoolwarden.bridge import registry
from spoolwarden.profiles import builds

ORCA_CFG = {"bambu": True, "slicer": [], "nozzles": None}  # what _orca_config gives with Orca presets turned on


def _no_printers():
    for pid in list(registry.load()):
        registry.remove(pid)


def _empty_bambu_build(env):  # noqa: F811
    _no_printers()
    TB.synced(env)
    assert builds.run_build(env, now=TG.NOW)["ok"] is True and builds.current()["presets"] == 0


def _with_orca(monkeypatch, *, presets: int, target: bool, pc_uploaded: bool):
    cur, meta = builds.current(), builds._meta
    monkeypatch.setattr(builds, "current", lambda: {**cur, "orca_presets": presets})
    monkeypatch.setattr(builds, "_orca_config", lambda: ORCA_CFG if target else None)
    monkeypatch.setattr(builds, "_meta", lambda: {**meta(), **({"orca_live_hash": "f" * 64} if pc_uploaded else {})})


def test_a_build_with_no_presets_is_flagged_on_the_sync_pc(env):  # noqa: F811
    _empty_bambu_build(env)
    failure = builds.status()["pc"]["failure"]
    assert failure == {"class": "empty_build", "text": builds.PC_FAILURES["empty_build"], "at": None}
    assert "no presets" in failure["text"]


def test_a_build_with_presets_is_not_flagged(env):  # noqa: F811
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    assert builds.current()["presets"] > 0
    assert "failure" not in builds.status()["pc"]


def test_orca_only_build_with_orca_presets_turned_off_is_flagged(env, monkeypatch):  # noqa: F811
    _empty_bambu_build(env)
    _with_orca(monkeypatch, presets=3, target=False, pc_uploaded=True)
    assert builds.status()["pc"]["failure"]["class"] == "empty_build"


def test_orca_presets_for_a_pc_without_orca_slicer_are_flagged(env, monkeypatch):  # noqa: F811
    _empty_bambu_build(env)
    _with_orca(monkeypatch, presets=3, target=True, pc_uploaded=False)
    assert builds.status()["pc"]["failure"]["class"] == "empty_build"


def test_orca_presets_the_pc_installs_are_presets(env, monkeypatch):  # noqa: F811
    _empty_bambu_build(env)
    _with_orca(monkeypatch, presets=3, target=True, pc_uploaded=True)
    assert "failure" not in builds.status()["pc"]


def test_the_pcs_own_reported_failure_comes_first(env):  # noqa: F811
    _empty_bambu_build(env)
    builds.record_heartbeat("a", "error_crash", None, None)
    assert builds.status()["pc"]["failure"]["class"] == "error_crash"


def test_a_heartbeat_with_the_class_shows_the_same_words(env):  # noqa: F811
    TB.synced(env)
    builds.record_heartbeat("a", "empty_build", None, None)
    failure = builds.status()["pc"]["failure"]
    assert failure["class"] == "empty_build" and failure["text"] == builds.PC_FAILURES["empty_build"]


def test_status_prints_it_without_a_time(env, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    c = config.load()
    c["modules"] = {n: n in {"presets", "library"} for n in modules.MODULES}
    config.save(c)
    _empty_bambu_build(env)
    cli.main(["status"])
    flat = " ".join(capsys.readouterr().out.split())
    assert "Slicer Sync: " + builds.PC_FAILURES["empty_build"] in flat
    assert "Slicer Sync at" not in flat and "at never" not in flat


def test_presets_status_prints_it(env, capsys):  # noqa: F811
    _empty_bambu_build(env)
    rc, out, _ = run(capsys, "presets", "status")
    assert rc == 0 and builds.PC_FAILURES["empty_build"] in " ".join(out.split())
