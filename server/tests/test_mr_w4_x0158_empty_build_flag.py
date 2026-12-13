"""RTA-X0158: a build that holds no presets at all is refused by the PC sync on every run (code `empty_build`), while
the Hub went on showing a healthy Slicer Sync. The Hub now flags it on the sync PC with its own class and words
(`pc.failure`, class `empty_build`), which `spoolwarden status` and the pages show; a build with presets, a PC's own
reported failure, and no build at all keep what they showed before."""
from __future__ import annotations

import test_builds as TB
import test_generate as TG
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden import cli, config, modules
from spoolwarden.bridge import registry
from spoolwarden.profiles import builds


def _no_printers():
    for pid in list(registry.load()):
        registry.remove(pid)


def test_a_build_with_no_presets_is_flagged_on_the_sync_pc(env):  # noqa: F811
    _no_printers()
    TB.synced(env)
    r = builds.run_build(env, now=TG.NOW)
    assert r["ok"] is True and builds.current()["presets"] == 0
    failure = builds.status()["pc"]["failure"]
    assert failure == {"class": "empty_build", "text": builds.PC_FAILURES["empty_build"],
                       "at": builds.current()["created"]}
    assert "no presets" in failure["text"]


def test_a_build_with_presets_is_not_flagged(env):  # noqa: F811
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    assert builds.current()["presets"] > 0
    assert "failure" not in builds.status()["pc"]


def test_orca_presets_alone_are_presets(env, monkeypatch):  # noqa: F811
    _no_printers()
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    cur = builds.current()
    monkeypatch.setattr(builds, "current", lambda: {**cur, "orca_presets": 3})
    assert "failure" not in builds.status()["pc"]


def test_the_pcs_own_reported_failure_comes_first(env):  # noqa: F811
    _no_printers()
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    builds.record_heartbeat("a", "error_crash", None, None)
    assert builds.status()["pc"]["failure"]["class"] == "error_crash"


def test_a_heartbeat_with_the_class_shows_the_same_words(env):  # noqa: F811
    TB.synced(env)
    builds.record_heartbeat("a", "empty_build", None, None)
    failure = builds.status()["pc"]["failure"]
    assert failure["class"] == "empty_build" and failure["text"] == builds.PC_FAILURES["empty_build"]


def test_status_prints_it(env, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    c = config.load()
    c["modules"] = {n: n in {"presets", "library"} for n in modules.MODULES}
    config.save(c)
    _no_printers()
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    cli.main(["status"])
    assert builds.PC_FAILURES["empty_build"] in " ".join(capsys.readouterr().out.split())
