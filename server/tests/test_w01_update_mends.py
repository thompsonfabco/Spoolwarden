"""Mends to the updater from the full review of 7772180ae: findings S2, B4, C8 and C9."""
from __future__ import annotations

import os
import stat
import threading
from fnmatch import fnmatch

import pytest

import test_w01_install_durable as durable
from spoolwarden import datastore_mode, hostlayout, updates
from test_updates import Runner, _cfg, env, key, srv  # noqa: F401  (fixtures)

host = durable.host    # the fixture that skips where install.sh cannot run in a namespace
POSIX = pytest.mark.skipif(os.name == "nt", reason="flock and Unix file modes")    # the Linux-only cases
ROOT_READS_ALL = pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0,
                                    reason="root opens a file whatever its mode")    # needs an ordinary account


@pytest.fixture
def releases(tmp_path, monkeypatch):
    """A Hub's kept releases folder, with no installer unit or process looked for."""
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    monkeypatch.setattr(updates, "_installer_runs", lambda: False)    # other installs may run on the test host
    updates.store().mkdir(parents=True)
    return updates.store()


def _mark_in_time() -> bool:
    """Take and drop the updater's mark on another thread; False when it is still waiting after 5 seconds."""
    done = threading.Event()    # set once the mark was taken and dropped

    def mark():
        with updates._marked_under_way():
            pass
        done.set()
    threading.Thread(target=mark, daemon=True).start()
    return done.wait(5)


# ---------------------------------------------------------------- S2: the lock an update is marked with

@POSIX
def test_a_lock_on_the_releases_folder_neither_holds_up_an_update_nor_hides_the_rows(releases):
    import fcntl
    fd = os.open(releases, os.O_RDONLY)    # what any account that can read the folder can do
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        assert not updates.under_way()
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert _mark_in_time()
    finally:
        os.close(fd)


@POSIX
def test_the_mark_is_a_file_only_its_owner_can_open(releases):
    with updates._marked_under_way():
        assert updates.under_way()
    assert not updates.under_way()
    assert stat.S_IMODE((releases / ".lock").stat().st_mode) == 0o600


@POSIX
def test_a_held_mark_is_waited_for_a_limited_time_and_named(releases, monkeypatch, capsys):
    import fcntl
    monkeypatch.setattr(updates, "LOCK_WAIT", 0.2, raising=False)
    fd = os.open(releases / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert _mark_in_time()
    finally:
        os.close(fd)
    assert "lslocks" in capsys.readouterr().err


@POSIX
@ROOT_READS_ALL
def test_an_account_that_cannot_open_the_mark_still_sees_an_update_at_work(releases):
    with updates._marked_under_way():
        (releases / ".lock").chmod(0)
        assert updates.under_way()
    assert not updates.under_way()


# ---------------------------------------------------------------- B4: an update that meets a `features apply`

@POSIX
@pytest.mark.parametrize("scheduled", [False, True])
def test_an_update_during_a_features_apply_records_no_failure(env, srv, key, capsys, scheduled):    # noqa: F811
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    updates._write_state(previous="0.9.0")
    run = Runner()
    lock = datastore_mode.apply_transition_lock()    # what `features apply` holds while it works
    try:
        assert updates.update(cfg, scheduled=scheduled, fetcher=srv.fetcher(), run=run, now=50.0) == 1
    finally:
        lock.release()
    state = updates._read_state()
    assert state.get("failed") is None and state["previous"] == "0.9.0" and run.cmds == []
    assert "was not installed" in capsys.readouterr().err
    assert updates.update(cfg, scheduled=scheduled, fetcher=srv.fetcher(), run=run, now=1e6) == 0    # tried again
    assert run.installed == ["spoolwarden-1.1.0"]


# ---------------------------------------------------------------- C8: a good install by hand after a failed update

@pytest.mark.parametrize(("mark", "cleared"), [("1", True), (None, False)])    # no mark: the updater's own install
def test_an_install_by_hand_ends_the_record_of_a_failed_update(releases, monkeypatch, mark, cleared):
    from spoolwarden import apply, config
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_plan_after_migration", lambda: (config.load(), []))
    monkeypatch.setattr(apply, "execute", lambda *a, **k: None)
    monkeypatch.setattr(apply, "finish", lambda *a, **k: None)
    monkeypatch.setattr(context, "_remember_network_lkg", lambda: None)
    for name in ("SPOOLWARDEN_HAND_INSTALL", "SPOOLWARDEN_REPAIR"):
        monkeypatch.delenv(name, raising=False)
    if mark:
        monkeypatch.setenv("SPOOLWARDEN_HAND_INSTALL", mark)
    updates._write_state(failed=updates.current_version())    # this version's update failed earlier
    assert context._run_apply(pairing=False) == 0
    assert updates.cut_short() is not cleared


@POSIX
@pytest.mark.parametrize(("where", "mark"), [("by hand", "1"), ("the updater's", "0")])
def test_install_tells_its_setup_whether_a_person_runs_it(host, tmp_path, monkeypatch, where, mark):
    opt = tmp_path / "kept"
    run_in = opt / "releases" / ".work" if where == "the updater's" else tmp_path / "unpacked"
    run_in.mkdir(parents=True)
    python = durable.VENV_PYTHON.replace("'#!/bin/bash\\nexit 0\\n'",
                                         "'#!/bin/bash\\necho \"- setup ${{SPOOLWARDEN_HAND_INSTALL:-0}} $*\""
                                         " >> \"$TRACE\"\\n'")
    assert python != durable.VENV_PYTHON
    monkeypatch.setattr(durable, "VENV_PYTHON", python)
    done, trace = durable._install(run_in, "old", SPOOLWARDEN_OPT=str(opt))
    assert done.returncode == 0, done.stdout + done.stderr
    setup = [command for _marker, command in trace if command.startswith("setup ") and "modules" in command]
    assert setup and all(command.startswith(f"setup {mark} ") for command in setup), (trace, done.stdout)


# ---------------------------------------------------------------- C9: the new units under an older program

@pytest.mark.parametrize("unit", [hostlayout.DATASTORE_CHECK_UNIT, "spoolwarden-archive-expire.service"])
def test_a_unit_an_older_program_does_not_ship_is_skipped_under_it(unit):
    """install.sh of an older release empties resources/ and copies its own units there, and leaves this one in
    /etc/systemd/system: the condition asks for this release's copy, so the unit is skipped instead of failing."""
    lines = (durable.ROOT / "install" / "systemd" / unit).read_text(encoding="utf-8").splitlines()
    section = lines[lines.index("[Unit]") + 1:lines.index("[Service]")]
    wanted = [line.partition("=")[2] for line in section if line.startswith("ConditionPathExistsGlob=")]
    assert len(wanted) == 1 and fnmatch(f"{hostlayout.OPT_DIR}/resources/systemd/{unit}", wanted[0])
