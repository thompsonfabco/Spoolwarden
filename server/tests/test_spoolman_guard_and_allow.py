"""A Spoolman this installer did not make is never removed (uninstall, apply); nothing installs or configures Spoolman any
more; the allow-list setting `spoolman.allow` is gone (access is the printer policy and the API client list); after an update the
new program installs the hardware data."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import apply, cli, config, modules, updates
from spoolwarden.helper import ops_storage
from spoolwarden.apply import executor as apply_executor, station_sync as apply_station_sync, systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]  # the repository root
needs_bash = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="a POSIX shell")  # marks tests that run shell code


def test_no_script_or_unit_installs_spoolman():
    assert not (ROOT / "install" / "spoolman.sh").exists()
    assert not (ROOT / "install" / "systemd" / "spoolman.service").exists()
    for unit in (ROOT / "install" / "systemd").iterdir():
        assert "spoolman.service" not in unit.read_text(encoding="utf-8"), unit.name


UNINSTALL = (ROOT / "install" / "uninstall.sh").read_text(encoding="utf-8")


def _uninstall_says(tmp_path, *, opt=True, marker=False, unit=None):
    block = UNINSTALL[UNINSTALL.index("# BEGIN foreign-spoolman check"):UNINSTALL.index("# END foreign-spoolman check")]
    o = tmp_path / "opt-spoolman"
    if opt:
        o.mkdir()
    if marker:
        (o / ".fk-installed").write_text("old\n")
    u = tmp_path / "spoolman.service"
    if unit:
        u.write_text(unit)
    script = tmp_path / "check.sh"
    script.write_text(f"""set -euo pipefail
SPOOLMAN_OPT={o.as_posix()}
SPOOLMAN_UNIT={u.as_posix()}
{block}
echo "kit=$KIT_SPOOLMAN"
""", newline="\n")
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False).stdout.strip()


@needs_bash
@pytest.mark.parametrize("kw,want", [({"opt": False}, "kit=1"), ({"marker": True}, "kit=1"), ({}, "kit=0"),
                                     ({"unit": "Description=Spoolman\n"}, "kit=0"),
                                     ({"opt": False, "unit": "Description=Spoolman\n"}, "kit=0"),
                                     ({"opt": False, "unit": "Description=Spoolman filament inventory (v0.27.0)\n"}, "kit=0"),
                                     ({"unit": "Description=Spoolman filament inventory (v0.27.0)\n"}, "kit=0"),
                                     ({"marker": True, "unit": "Description=Spoolman\n"}, "kit=1")])
def test_uninstall_tells_the_same_way_whose_spoolman_it_is(tmp_path, kw, want):
    assert _uninstall_says(tmp_path, **kw) == want


def test_uninstall_leaves_a_foreign_spoolman_whole_and_says_so():
    assert 'rm -rf /opt/spoolman' in UNINSTALL.split('if [ "$KIT_SPOOLMAN" -eq 1 ]; then', 1)[1]
    for piece in ("Left the Spoolman the kit did not install", '[ "$u" = spoolman.service ] && [ "$KIT_SPOOLMAN" -eq 0 ]',
                  'KIT_USERS="$KIT_USERS spoolman"'):
        assert piece in UNINSTALL, piece
    assert "/var/lib/filament-kit-web /var/lib/spoolman" not in UNINSTALL.split("--purge")[-1].split("Kept:")[0]


def test_uninstalls_last_lines_name_what_really_went():
    """Only the part from the choice on: the rest removes real things."""
    part = UNINSTALL[UNINSTALL.index('if [ "$KIT_SPOOLMAN" -eq 1 ]; then\n    rm -rf /opt/spoolman'):]
    assert "rm -rf /opt/spoolman /opt/spoolman.new /opt/spoolman.old /etc/systemd/system/spoolman.service.d" in part
    assert part.index("service.d") < part.index("else")     # someone else's Spoolman keeps its own settings
    assert "filament-kit and Spoolman removed" not in part and '"$REMOVED removed' in part
    assert "web$KEPT_SPOOLMAN /var/backups" in part and "/var/lib/spoolman /var/backups" not in part


# ---------- the allow-list is gone: access to 7912 is the printer policy and the API client list only (B-S2) ----------

def test_the_spoolman_allow_setting_and_its_reader_are_gone():
    assert not hasattr(apply_systemd_units, "spoolman_allow")
    assert not hasattr(apply_station_sync, "spoolman_allow")
    assert "spoolman.allow" not in ops_storage.GENERAL
    assert 'key="spoolman.allow"' not in (ROOT / "server" / "spoolwarden" / "security_table.xml").read_text(encoding="utf-8")
    assert "spoolman.allow" not in (ROOT / "server" / "spoolwarden" / "shared_static" / "security_table.js").read_text(encoding="utf-8")
    assert "spoolman.allow" not in (ROOT / "server" / "spoolwarden" / "setup_static" / "setup_settings_system.js").read_text(encoding="utf-8")
    assert "spoolman.allow" not in next((ROOT / "android" / "app" / "src" / "main" / "java").rglob("SecurityTable.kt")).read_text(encoding="utf-8")
    for lang in ("en", "de", "ru"):
        keys = json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))
        assert not [k for k in keys if "spoolman_allow" in k], lang


def test_the_retired_actions_and_their_helpers_are_gone(tmp_path):
    for name in ("spoolman_dropin", "spoolman_host", "_spoolman_local", "SPOOLMAN_INFO", "SPOOLMAN_EXEC"):
        assert not hasattr(apply_systemd_units, name), name
    for kind in ("spoolman_fetch", "spoolman_allow"):
        with pytest.raises(apply.ApplyError):
            apply.execute([apply.Action(kind, "x")], run=lambda cmd: None, resources=ROOT / "install", root=tmp_path)


@pytest.mark.parametrize("on,stale", [({"server"}, False), ({"station"}, False), ({"server"}, True)])  # Hub, Weigh Station alone, Hub with a stale off entry
def test_the_plan_never_names_spoolman_whatever_the_settings_hold(on, stale):
    native = {"spoolman_url": "http://127.0.0.1:7913", "modules": {n: n in on for n in modules.MODULES}}
    if "server" in on:
        native["inventory_backend"] = "native"
    else:
        native["station"] = {"allow": ["192.168.1.5"]}  # a Weigh Station alone has no inventory of its own, and names its Hub
    if stale:
        native["modules"]["spoolman"] = False  # an old settings file names it as off
    kinds = {a.kind for a in apply.plan(native)}
    assert not kinds & {"spoolman_fetch", "spoolman_allow"}
    assert all("spoolman.service" not in str(a.arg) or a.kind == "retire_spoolman" for a in apply.plan(native))


def test_uninstall_removes_it():
    assert "spoolman.service.d" in (ROOT / "install" / "uninstall.sh").read_text(encoding="utf-8")


# ---------- the feed after an update ----------

class Fetcher:
    def release(self, repo, version=None):
        return {"version": "0.6.0", "assets": {}}


def _exe():
    exe = config.paths().opt / "venv" / "bin" / "filament-kit"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    return exe


@pytest.mark.parametrize("rc,want", [(0, 0), (1, 1), (7, 1)])
def test_after_an_install_the_new_program_runs_the_feed(monkeypatch, rc, want):
    exe = _exe()
    seen = []
    monkeypatch.setattr(updates, "_feed", lambda f, r: pytest.fail("ran in the old process"))
    assert updates._feed_after_install({}, Fetcher(), {}, lambda cmd: seen.append(cmd) or rc) == want
    assert seen == [[str(exe), "update", "--feed"]]


def test_a_new_program_that_will_not_start_is_said_not_raised(capsys):
    _exe()

    def boom(cmd):
        raise OSError("exec format error")
    assert updates._feed_after_install({}, Fetcher(), {}, boom) == 1
    assert "cannot run the new program" in capsys.readouterr().err


def test_with_no_installed_program_it_runs_here(monkeypatch):
    monkeypatch.setattr(updates, "_feed", lambda f, r: 5)
    assert updates._feed_after_install({}, Fetcher(), {}, lambda c: pytest.fail("ran")) == 5


def test_update_feed_runs_the_feed_alone(monkeypatch):
    called = []
    monkeypatch.setattr(updates, "feed_now", lambda cfg: called.append(1) or 3)
    monkeypatch.setattr(updates, "update", lambda *a, **k: pytest.fail("updated"))
    assert cli.main(["update", "--feed"]) == 3 and called == [1]


def test_feed_now_says_a_release_it_cannot_read(capsys):
    class Down:
        def release(self, repo, version=None):
            raise updates.ReleaseError("cannot reach api.github.com")
    assert updates.feed_now({}, fetcher=Down()) == 1
    assert "hardware data: cannot reach" in capsys.readouterr().err


# ---------- apply: the native files, and the retirement of the installer's own Spoolman (D16) ----------

class _Cmds:
    """A run that records the commands apply would run."""

    def __init__(self):
        self.cmds = []  # every command, in order

    def __call__(self, cmd):
        self.cmds.append(list(cmd))


def _native_file(tmp_path, name):
    folder = tmp_path / "var/lib/spoolwarden-inventory"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / name


def test_native_init_makes_a_missing_store_as_the_service_user_and_takes_no_lease(tmp_path):
    run = _Cmds()
    store, meta = "/var/lib/spoolwarden-inventory/inventory.db", "/var/lib/spoolwarden-inventory/inventory-meta.db"
    apply.execute([apply.Action("native_init", store), apply.Action("native_meta_init", meta)], run=run,
                  resources=ROOT / "install", root=tmp_path)
    inits = [c for c in run.cmds if "--init-empty" in c]
    assert [c[-4:] for c in inits] == [["--db", store, "--meta", meta]] * 2     # both paths every time
    assert all(c[:4] == ["runuser", "-u", "spoolwarden-inventory", "--"] for c in inits)
    assert not any("flock" in " ".join(c) or "lock" in " ".join(c) for c in run.cmds)    # no inventory lease


@pytest.mark.parametrize("kind,name", [("native_init", "inventory.db"), ("native_meta_init", "inventory-meta.db")])
def test_native_init_never_touches_an_existing_file(tmp_path, kind, name):
    present = _native_file(tmp_path, name)
    present.write_bytes(b"whatever is there")
    run = _Cmds()
    apply.execute([apply.Action(kind, f"/var/lib/spoolwarden-inventory/{name}")], run=run,
                  resources=ROOT / "install", root=tmp_path)
    assert run.cmds == [] and present.read_bytes() == b"whatever is there"


@pytest.fixture
def lock_folder(tmp_path, monkeypatch):
    """The service's state folder with real files (a lock, a symbolic link, a hard link) and the owner checks aimed at the
    test user: `ROOT_UID` is the user running the test, `fchown` is recorded by inode (a real change of owner needs root)."""
    import os

    folder = _native_file(tmp_path, "inventory.db").parent
    seen: list[int] = []  # inode of every file handed over
    real = os.fchown
    monkeypatch.setattr(apply_executor, "ROOT_UID", os.getuid())
    monkeypatch.setattr(apply_executor, "_native_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(apply_executor.os, "fchown", lambda fd, uid, gid: (seen.append(os.fstat(fd).st_ino), real(fd, uid, gid))[1])
    return folder, seen


def _repair(tmp_path):
    run = _Cmds()
    apply.execute([apply.Action("native_init", "/var/lib/spoolwarden-inventory/inventory.db")], run=run,
                  resources=ROOT / "install", root=tmp_path)
    return run


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and ownership")
def test_native_init_hands_a_root_owned_admission_lock_to_the_service_user_by_descriptor(tmp_path, lock_folder):
    """F-06: a Hub migrated by an affected build has the lock root's; `modules apply` repairs it."""
    folder, seen = lock_folder
    (folder / "inventory.db").write_bytes(b"the store")
    lock = folder / "inventory.db.admission-lock"
    lock.write_bytes(b"")
    other = folder / "inventory.db.not-a-lock"
    other.write_bytes(b"")
    run = _repair(tmp_path)
    assert seen == [lock.stat().st_ino] and run.cmds == []        # that file only, with no command run by path


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and ownership")
def test_the_repair_never_follows_a_symbolic_link_or_takes_a_hard_link(tmp_path, lock_folder):
    """U-A2: the service user owns the folder and may swap a lock for a link to a file of root's."""
    folder, seen = lock_folder
    (folder / "inventory.db").write_bytes(b"the store")
    victim = tmp_path / "victim"
    victim.write_bytes(b"root's file")
    (folder / "a.admission-lock").symlink_to(victim)
    (tmp_path / "second-name").write_bytes(b"")
    (folder / "b.admission-lock").hardlink_to(tmp_path / "second-name")
    (folder / "c.admission-lock").mkdir()
    _repair(tmp_path)
    assert seen == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and ownership")
def test_the_repair_shows_in_a_dry_run_plan_only_when_a_lock_needs_it(tmp_path, lock_folder, capsys):
    """RR-A2: no root-owned lock, no line; with one, its name."""
    folder, seen = lock_folder
    ex = apply_systemd_units._Exec(_Cmds(), ROOT / "install", tmp_path)
    ex.dry = True
    apply_executor._repair_locks(ex, "/var/lib/spoolwarden-inventory")
    assert capsys.readouterr().out == ""
    (folder / "inventory.db.admission-lock").write_bytes(b"")
    apply_executor._repair_locks(ex, "/var/lib/spoolwarden-inventory")
    assert capsys.readouterr().out == ("would give the root-owned admission lock "
                                       "/var/lib/spoolwarden-inventory/inventory.db.admission-lock to spoolwarden-inventory\n")
    assert seen == []                                                       # a dry run changes nothing


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and ownership")
def test_a_lock_the_repair_refuses_is_named_with_what_to_do(tmp_path, lock_folder, capsys):
    """RR-A1: a link, a hard link or a non-file is left as it is, and one line says which and what to do."""
    folder, seen = lock_folder
    (folder / "inventory.db").write_bytes(b"the store")
    (tmp_path / "victim").write_bytes(b"x")
    (folder / "a.admission-lock").symlink_to(tmp_path / "victim")
    (tmp_path / "second-name").write_bytes(b"")
    (folder / "b.admission-lock").hardlink_to(tmp_path / "second-name")
    (folder / "c.admission-lock").mkdir()
    _repair(tmp_path)
    lines = capsys.readouterr().out.splitlines()
    for name in ("a", "b", "c"):
        assert any(l.startswith(f"/var/lib/spoolwarden-inventory/{name}.admission-lock was left as it is")
                   and "Fix: remove it, then run sudo spoolwarden modules apply again." in l for l in lines), name
    assert seen == []


def _kit_spoolman(tmp_path, *, marker=True, data=True):
    """A Spoolman as the 0.7 installer left it, under a root folder."""
    opt = tmp_path / "opt/spoolman"
    (opt / "venv").mkdir(parents=True)
    if marker:
        (opt / ".fk-installed").write_text("v0.27.0 3.12\n")
    unit = tmp_path / "etc/systemd/system/spoolman.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\nDescription=Spoolman filament inventory (v0.27.0)\n")
    (unit.parent / "spoolman.service.d").mkdir()
    (unit.parent / "spoolman.service.d/kit.conf").write_text("[Service]\n")
    if data:
        (tmp_path / "var/lib/spoolman").mkdir(parents=True)
        (tmp_path / "var/lib/spoolman/spoolman.db").write_text("the old data")
    return opt, unit


def test_retire_spoolman_removes_the_kits_program_and_unit_and_keeps_its_data(tmp_path, capsys):
    opt, unit = _kit_spoolman(tmp_path)
    run = _Cmds()
    apply.execute([apply.Action("retire_spoolman", "spoolman.service")], run=run, resources=ROOT / "install", root=tmp_path)
    assert not opt.exists() and not unit.exists() and not (unit.parent / "spoolman.service.d").exists()
    assert (tmp_path / "var/lib/spoolman/spoolman.db").read_text() == "the old data"        # D16: the data stays
    assert ["systemctl", "disable", "--now", "spoolman.service"] in run.cmds and ["systemctl", "daemon-reload"] in run.cmds
    assert "stays" in capsys.readouterr().out


def test_retire_spoolman_leaves_one_without_the_marker_whatever_its_unit_says(tmp_path, capsys):
    opt, unit = _kit_spoolman(tmp_path, marker=False)           # the unit's description is no longer proof
    run = _Cmds()
    apply.execute([apply.Action("retire_spoolman", "spoolman.service")], run=run, resources=ROOT / "install", root=tmp_path)
    assert opt.is_dir() and unit.is_file() and run.cmds == []
    assert "Retained the independently installed Spoolman service" in capsys.readouterr().out


def test_retire_spoolman_on_a_machine_without_one_does_nothing(tmp_path):
    run = _Cmds()
    apply.execute([apply.Action("retire_spoolman", "spoolman.service")], run=run, resources=ROOT / "install", root=tmp_path)
    assert run.cmds == []
