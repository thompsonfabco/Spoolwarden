"""D562, D574: root never replays a journal in its own process, the child that does is limited in time and rights, and
every wait for a unit ordered after the datastore check is longer than that unit's limit, a timeout meaning "still
starting"."""
from __future__ import annotations

import ctypes
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import cli, hostlayout, inventory_migration as mig, output, safe_fs
from spoolwarden.cli import cmd_datastore, cmd_enterprise, reader_usb
from spoolwarden.enterprise.store import admin_ops
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_replay as replay
from spoolwarden.import_adapters import core
from spoolwarden.inventory import look_copy

ROOT = Path(__file__).resolve().parents[2]      # the repository
_NOBODY = 65534                                 # the service user of the root-only tests
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX: users and descriptors")   # fake-root tests
needs_root = pytest.mark.skipif(not (os.name == "posix" and os.geteuid() == 0), reason="needs root")    # real users


def _source(root: Path) -> core.Source:
    folders = [root / name for name in ("etc", "state", "web", "inventory")]    # the source folders
    for folder in folders:
        folder.mkdir(parents=True)
    return core.Source(*folders)


def _name_super(journal: Path, target: Path) -> None:
    """Append a super-journal record (pager.c writeSuperJournal): page, name, length, checksum, magic."""
    name = os.fsencode(target)
    with open(journal, "ab") as out:
        out.write(b"\0" * (-out.tell() % 512))
        out.write((0x40000000 // 1024 + 1).to_bytes(4, "big") + name + len(name).to_bytes(4, "big")
                  + (sum(name) & 0xffffffff).to_bytes(4, "big") + bytes.fromhex("d9d505f920a163d7"))


def _planted(db: Path, victim: Path) -> None:
    """A database and its hot journal, copied in mid-transaction, the journal naming `victim`."""
    seed = db.with_name("seed.db")
    with closing(sqlite3.connect(seed, isolation_level=None)) as conn:
        conn.execute("PRAGMA page_size=1024")
        conn.execute("PRAGMA cache_size=2")
        conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("BEGIN")
        conn.executemany("INSERT INTO t(v) VALUES(?)", [("q" * 60,)] * 600)
        conn.execute("COMMIT")
        conn.execute("BEGIN")
        conn.execute("UPDATE t SET v = v || 'x'")
        for suffix in ("", "-journal"):
            shutil.copyfile(f"{seed}{suffix}", f"{db}{suffix}")
    seed.unlink()
    _name_super(Path(f"{db}-journal"), victim)


def _give(live: core.Source) -> None:
    for folder in (live.etc, live.state, live.web, live.inventory):
        for path in (folder, *folder.iterdir()):
            os.chown(path, _NOBODY, _NOBODY)


@pytest.fixture
def victim() -> Iterator[Path]:
    """A root-owned file in a folder the service user can read but not write."""
    folder = Path(tempfile.mkdtemp(dir="/var/tmp"))
    folder.chmod(0o755)
    target = folder / "outside.txt"
    target.write_text("precious\n")
    target.chmod(0o644)
    yield target
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def child_python() -> None:
    try:
        subprocess.run([sys.executable, "-I", "-c", "import sqlite3"], user=_NOBODY, group=_NOBODY, extra_groups=[],
                       cwd="/", check=True, capture_output=True,
                       env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    except (OSError, subprocess.SubprocessError):
        pytest.skip("this Python cannot be run by the unprivileged user")


@needs_root
def test_the_planted_journal_does_delete_when_root_replays_it(tmp_path: Path, victim: Path) -> None:
    """The control for the tests below: a writable open by root does delete."""
    db = tmp_path / "j.db"
    _planted(db, victim)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA quick_check").fetchone()
    assert not victim.exists()


@needs_root
def test_the_check_leaves_a_file_a_journal_names(tmp_path: Path, victim: Path, child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)
    _give(live)
    (tmp_path / "run").mkdir(mode=0o700)
    try:
        recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
    except (OSError, sqlite3.Error):
        pass                    # the child may not delete it: the file was not checked
    assert victim.read_text() == "precious\n"


@needs_root
def test_the_freeze_leaves_a_file_a_journal_names(tmp_path: Path, victim: Path, child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)
    _give(live)
    (tmp_path / "run").mkdir(mode=0o700)
    try:
        freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")
    except safe_fs.Refused as exc:
        assert "j.db" in str(exc)
    assert victim.read_text() == "precious\n"


@needs_root
def test_abandon_leaves_a_file_a_journal_names(tmp_path: Path, victim: Path, child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)
    _give(live)
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    root = ET.Element("snapshot", version="1")
    ET.SubElement(root, "entry", name="state/j.db", source=str(live.state / "j.db"), kind="database")
    ET.ElementTree(root).write(run / freezer.MANIFEST)
    unchecked: list[str] = []       # what abandon leaves as it is
    recovery._lost(run, ["state/j.db"], live, unchecked)
    assert victim.read_text() == "precious\n"


@needs_root
def test_the_child_has_no_root_rights(tmp_path: Path, monkeypatch, child_python) -> None:
    live = _source(tmp_path / "live")
    (live.state / "j.db").write_bytes(b"")
    (live.state / "j.db-wal").write_bytes(b"x")
    _give(live)
    monkeypatch.setattr(replay, "_CHILD", f"""
import json, os
ids = os.getresuid() + os.getresgid()
extra = [fd for fd in range(3, 256) if os.path.exists(f"/proc/self/fd/{{fd}}")]
alone = os.getsid(0) == os.getpid()     # its own session: not root's terminal
print(json.dumps({{"ok": set(ids) == {{{_NOBODY}}} and os.getgroups() == [] and not extra and alone}}))
""")
    (tmp_path / "run").mkdir(mode=0o700)
    assert recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True) is True


@needs_root
@pytest.mark.parametrize("call", ["check", "freeze"])
def test_a_root_folders_journal_is_replayed_as_the_hub_account(tmp_path: Path, victim: Path, monkeypatch, call: str,
                                                               child_python) -> None:
    live = _source(tmp_path / "live")
    _planted(live.state / "j.db", victim)       # everything stays root's
    monkeypatch.setattr(hostlayout, "HUB_USER", "nobody")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("this process opened the database"))
    (tmp_path / "run").mkdir(mode=0o700)
    try:
        if call == "check":
            recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
        else:
            freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")
    except (OSError, safe_fs.Refused, sqlite3.Error):
        pass                    # the child may not delete it
    assert victim.read_text() == "precious\n"


@needs_root
def test_a_root_folder_without_the_hub_account_is_refused_by_name(tmp_path: Path, monkeypatch) -> None:
    live = _source(tmp_path / "live")
    for suffix in ("", "-wal"):
        (live.state / f"j.db{suffix}").write_bytes(b"x")
    monkeypatch.setattr(hostlayout, "HUB_USER", "no-such-account")
    with pytest.raises(safe_fs.Refused, match="j.db.*no-such-account"):
        recovery._source_readable(tmp_path, live, live.state / "j.db", True)


def _snapshot(run: Path, live: core.Source) -> None:
    """A manifest in `run` whose one entry is state/j.db."""
    root = ET.Element("snapshot", version="1")
    ET.SubElement(root, "entry", name="state/j.db", source=str(live.state / "j.db"), kind="database")
    ET.ElementTree(root).write(run / freezer.MANIFEST)


@needs_root
def test_abandon_replays_nothing_of_a_journal_in_the_snapshot(tmp_path: Path, victim: Path) -> None:
    live = _source(tmp_path / "live")
    (live.state / "j.db").write_bytes(b"SQLite format 3\0" + b"x" * 2000)       # damaged: the copy is judged
    run = tmp_path / "run"
    (run / "state").mkdir(parents=True, mode=0o700)
    _planted(run / "state" / "j.db", victim)
    _snapshot(run, live)
    before = (run / "state" / "j.db").read_bytes()
    recovery._lost(run, ["state/j.db"], live, [])
    assert victim.read_text() == "precious\n" and (run / "state" / "j.db").read_bytes() == before


@posix_only
@pytest.mark.parametrize("suffix", ["-journal", "-wal"])
def test_as_root_the_snapshot_is_opened_by_itself(tmp_path: Path, monkeypatch, suffix: str) -> None:
    live = _source(tmp_path / "live")
    (live.state / "j.db").write_bytes(b"SQLite format 3\0" + b"x" * 2000)       # damaged: the copy is judged
    run = tmp_path / "run"
    (run / "state").mkdir(parents=True)
    with closing(sqlite3.connect(run / "state" / "j.db")) as conn:
        conn.execute("CREATE TABLE t(v)")
    (run / "state" / f"j.db{suffix}").write_bytes(b"x" * 600)
    _snapshot(run, live)
    seen: list[str] = []        # what this process opened
    real = sqlite3.connect      # the unpatched open
    monkeypatch.setattr(safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(sqlite3, "connect", lambda target, **kw: seen.append(str(target)) or real(target, **kw))
    assert recovery._lost(run, ["state/j.db"], live, []) == ["state/j.db"]
    assert len(seen) == 2 and all(uri.endswith("?mode=ro&immutable=1") for uri in seen)


def test_the_looks_copy_of_the_snapshot_has_no_journals(tmp_path: Path) -> None:
    live = _source(tmp_path / "live")
    for name in ("j.db", "j.db-journal", "j.db-wal", "j.db-shm", "old-journal"):
        (live.state / name).write_bytes(b"x")
    copy = look_copy.copy_tree(live, tmp_path / "tree")
    assert sorted(p.name for p in copy.state.iterdir()) == ["j.db", "old-journal"]


def _wal(live: core.Source) -> None:
    """A database of the service user's with a log beside it."""
    for suffix in ("", "-wal"):
        (live.state / f"j.db{suffix}").write_bytes(b"x")
    _give(live)


@needs_root
@pytest.mark.parametrize("call", ["check", "freeze"])
def test_a_child_past_its_limit_is_stopped_and_refused_by_name(tmp_path: Path, monkeypatch, call: str,
                                                               child_python) -> None:
    live = _source(tmp_path / "live")
    _wal(live)
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setattr(replay, "CHILD_TIMEOUT_S", 5)
    monkeypatch.setattr(replay, "_CHILD", f"""
import os, signal
os.kill(os.getpid(), signal.SIGSTOP)
""")
    ran: list[subprocess.Popen] = []      # the children started
    real = subprocess.Popen     # the unpatched start

    def popen(*args, **kwargs):
        ran.append(real(*args, **kwargs))
        return ran[-1]

    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(safe_fs.Refused, match="j.db.*did not finish within 5 seconds"):
        if call == "check":
            recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
        else:
            freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")
    assert [p.returncode for p in ran] == [-9]


@needs_root
def test_a_result_that_is_gone_is_refused_by_name(tmp_path: Path, monkeypatch, child_python) -> None:
    live = _source(tmp_path / "live")
    _wal(live)
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setattr(replay, "_CHILD", """
import json, os, sys
os.unlink(sys.argv[2])
print(json.dumps({"ok": True}))
""")
    with pytest.raises(safe_fs.Refused, match="j.db.*is gone"):
        freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")


@needs_root
@pytest.mark.parametrize("call", ["check", "freeze"])
def test_a_file_the_replaying_user_cannot_read_is_not_handed_over(tmp_path: Path, call: str) -> None:
    live = _source(tmp_path / "live")
    _wal(live)
    os.chown(live.state / "j.db-wal", 0, 0)
    (live.state / "j.db-wal").chmod(0o600)
    (tmp_path / "run").mkdir(mode=0o700)
    with pytest.raises(safe_fs.Refused, match="j.db-wal.*may not read it"):
        if call == "check":
            recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
        else:
            freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")


@posix_only
def test_the_folder_of_a_killed_run_is_removed_and_one_in_use_stays(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(replay, "_WORK", str(tmp_path))
    who = (os.getuid(), os.getgid())    # this user's own: no hand-over is made
    left = tmp_path / f"{replay._PREFIX}left"     # as a killed run leaves it: nobody holds its lock
    (left / "copy").mkdir(parents=True)
    running = replay.Stage(tmp_path / "j.db", tmp_path, who)
    assert not left.exists()
    other = replay.Stage(tmp_path / "j.db", tmp_path, who)
    assert running.path.is_dir()
    for made in (running, other):
        made.close()
    assert not list(tmp_path.iterdir())


@needs_root
def test_a_traced_child_is_given_up_on_at_the_limit(tmp_path: Path, monkeypatch, child_python) -> None:
    """A tracer that never collects the killed child holds back the parent's wait; here it gives up after 40 s."""
    live = _source(tmp_path / "live")
    _wal(live)
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setattr(replay, "CHILD_TIMEOUT_S", 5)
    monkeypatch.setattr(replay, "_CHILD", "import time; time.sleep(120)")
    libc = ctypes.CDLL(None, use_errno=True)    # for ptrace
    ran: list[subprocess.Popen] = []            # the child
    tracers: list[int] = []                     # the process that traces it
    real = subprocess.Popen                     # the unpatched start

    def popen(*args, **kwargs):
        ran.append(real(*args, **kwargs))
        ready, told = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.write(told, b"y" if libc.ptrace(16, ran[0].pid, 0, 0) == 0 else b"n")    # PTRACE_ATTACH
            time.sleep(40)
            os._exit(0)
        tracers.append(pid)
        os.close(told)
        attached = os.read(ready, 1)
        os.close(ready)
        assert attached == b"y"
        return ran[0]

    monkeypatch.setattr(subprocess, "Popen", popen)
    began = time.monotonic()
    try:
        with pytest.raises(safe_fs.Refused, match="j.db.*did not finish within 5 seconds"):
            recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
        assert time.monotonic() - began < 25
    finally:
        for pid in tracers:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        for child in ran:
            child.wait(timeout=10)


@posix_only
def test_a_deeply_nested_working_folder_and_an_old_empty_one_are_removed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(replay, "_WORK", str(tmp_path))
    deep = tmp_path / f"{replay._PREFIX}deep"
    (deep / "copy").mkdir(parents=True)
    (tmp_path / "kept.txt").write_text("stays")
    fd = os.open(deep / "copy", os.O_RDONLY)
    for _ in range(3000):               # deeper than the interpreter's recursion limit and the open files limit
        os.mkdir("d", dir_fd=fd)
        inner = os.open("d", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = inner
    os.symlink(tmp_path / "kept.txt", "link", dir_fd=fd)
    os.close(fd)
    empty = tmp_path / f"{replay._PREFIX}empty"
    empty.mkdir()
    os.utime(empty, (0, 0))
    new = tmp_path / f"{replay._PREFIX}new"     # may be a run's that has not locked it yet
    new.mkdir()
    replay._sweep()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["kept.txt", new.name]


@posix_only
def test_a_run_leaves_no_folder_however_deep_its_child_nested(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(replay, "_WORK", str(tmp_path))
    made = replay.Stage(tmp_path / "j.db", tmp_path, (os.getuid(), os.getgid()))
    path = made.path
    for _ in range(1500):
        path = path / "d"
        os.mkdir(path)
    made.close()
    assert not list(tmp_path.iterdir())


@posix_only
@pytest.mark.parametrize("frozen", [True, False])
def test_a_replay_refusal_in_an_abandon_names_the_next_command(tmp_path: Path, monkeypatch, capsys, frozen: bool) -> None:
    live = _source(tmp_path / "live")
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    _snapshot(run, live)
    conversion = SimpleNamespace(source=SimpleNamespace(state=run / "state"), earlier="legacy_split",
                                 run_id="r", cutover_id="c", hashes_complete=True)
    monkeypatch.setattr(recovery, "_unfinished_run", lambda: conversion)
    monkeypatch.setattr(recovery, "_require_before_cutover", lambda probe: None)
    monkeypatch.setattr(recovery, "_connections", lambda: nullcontext((None, None)))
    monkeypatch.setattr(recovery.conversion_import, "drop", lambda *a: None)
    monkeypatch.setattr(recovery.dm, "transition_lock", lambda: nullcontext(None))
    monkeypatch.setattr(recovery.dm, "read_mode", lambda: SimpleNamespace(
        mode=recovery.dm.MIGRATING if frozen else "legacy_split", reason=""))
    monkeypatch.setattr(recovery.dm, "stop_units", lambda *a: [])

    def refuse(*args):
        raise safe_fs.Refused(1, "j.db: replaying its journal did not finish", "j.db")

    monkeypatch.setattr(recovery, "_drop_pending", lambda *a: None)
    monkeypatch.setattr(recovery, "_unlike", refuse)
    monkeypatch.setattr(recovery, "_lost", refuse)
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.abandon(live)
    message = refused.value.message
    assert "`sudo spoolwarden datastore migrate --abandon` again" in message and refused.value.says_next
    if frozen:
        assert "still stopped" in message and all(u in message for u in recovery.dm.freeze_units())
    else:
        assert "stopped no service" in message


@posix_only
def test_a_working_folder_swept_before_it_is_locked_is_refused_by_name(tmp_path: Path, monkeypatch) -> None:
    import fcntl

    monkeypatch.setattr(replay, "_WORK", str(tmp_path))
    flock = fcntl.flock

    def late(fd, how):
        if how == fcntl.LOCK_EX:        # the run's own lock: another run's sweep came first
            for made in tmp_path.glob(f"{replay._PREFIX}*"):
                made.rmdir()
        flock(fd, how)

    monkeypatch.setattr(fcntl, "flock", late)
    with pytest.raises(safe_fs.Refused, match="removed before it could be locked"):
        replay.Stage(tmp_path / "j.db", tmp_path, (os.getuid(), os.getgid()))


@pytest.mark.parametrize("says_next", [True, False])
def test_no_resume_is_offered_beside_a_refusal_that_says_what_comes_next(tmp_path: Path, monkeypatch, capsys,
                                                                         says_next: bool) -> None:
    refusal = freezer.FreezeRefused("link", "j.db was not replayed")
    refusal.says_next = says_next

    def refuse():
        raise refusal

    (tmp_path / "run.json").write_text("{}")
    monkeypatch.setattr(recovery, "abandon", refuse)
    monkeypatch.setattr(freezer, "run_file", lambda: tmp_path / "run.json")
    monkeypatch.setattr(cmd_datastore.demo, "stop", lambda: None)
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(cmd_datastore.datastore_mode, "read_mode", lambda: SimpleNamespace(mode="migrating"))
    monkeypatch.setattr(cli.context, "_confirm", lambda *a, **kw: None)
    args = SimpleNamespace(abandon=True, resume=False, resolve=None, keep=None, row=None, yes=True)
    assert cmd_datastore._handle_migrate(args) == 1
    assert ("--resume` goes on" in capsys.readouterr().err) is not says_next


def test_a_key_rotation_whose_web_restart_is_late_ends_with_a_failure(monkeypatch) -> None:
    from spoolwarden.enterprise import secrets_store
    from spoolwarden.enterprise import store

    monkeypatch.setattr(cli.context, "_confirm", lambda *a, **kw: None)
    monkeypatch.setattr(store, "get", lambda role: SimpleNamespace(
        write=SimpleNamespace(helper=lambda: nullcontext(None))))
    monkeypatch.setattr(secrets_store, "finish_key_rotation", lambda committed: None)
    monkeypatch.setattr(cmd_enterprise, "_queue_enterprise_event", lambda *a: None)
    users = SimpleNamespace(rotate_secrets_master_key=lambda tx: 1)
    for late, code in ((True, output.FAILED), (False, 0)):
        monkeypatch.setattr(cmd_enterprise, "_restart_web_for_its_key", lambda: late)
        assert cmd_enterprise._rotate_master_key(SimpleNamespace(yes=True), users) == code


def test_a_stop_that_times_out_does_not_say_starting(monkeypatch, capsys) -> None:
    monkeypatch.setattr(freezer.subprocess, "run", _timing_out([]))
    freezer._systemctl(["systemctl", "stop", "a.service"])
    assert capsys.readouterr().out == "a.service is still stopping.\n"


def test_a_web_restart_for_a_new_key_outwaits_the_check(monkeypatch, capsys) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(cmd_enterprise.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cmd_enterprise.shutil, "which", lambda name: name)
    monkeypatch.setattr(cmd_enterprise.subprocess, "run", _timing_out(waits))
    assert cmd_enterprise._restart_web_for_its_key() is True
    assert waits[0] > _limit() and "still starting" in capsys.readouterr().err


def test_a_station_start_after_flashing_outwaits_the_check(monkeypatch, capsys) -> None:
    waits: list[float] = []     # the timeout of the start

    def run(command, **kwargs):
        if command[1] == "start":
            _timing_out(waits)(command, **kwargs)
        return SimpleNamespace(returncode=0, stdout="active")

    monkeypatch.setattr(reader_usb, "_owed", [])
    monkeypatch.setattr(reader_usb, "_failed", [])
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    with reader_usb._station_stopped(run) as late:
        pass
    assert late and waits[0] > _limit() and "still starting" in capsys.readouterr().err


@posix_only
@pytest.mark.parametrize("call", ["check", "freeze"])
def test_as_root_sqlite_runs_only_in_the_owners_child(tmp_path: Path, monkeypatch, call: str) -> None:
    """Without root: root is faked, so the hand-over is to the test's own user and the child is recorded, not run."""
    if os.getuid() == 0:
        pytest.skip("covered by the root tests")
    live = _source(tmp_path / "live")
    for suffix in ("", "-journal"):
        (live.state / f"j.db{suffix}").write_bytes(b"x")
    (tmp_path / "run").mkdir()
    seen: list[dict] = []       # the arguments of each child
    monkeypatch.setattr(safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(replay.subprocess, "Popen", lambda cmd, **kw: seen.append(kw) or SimpleNamespace(
        returncode=1, communicate=lambda timeout: ("", None), stdout=SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("this process opened the database"))
    with pytest.raises(safe_fs.Refused, match="j.db"):
        if call == "check":
            recovery._source_readable(tmp_path / "run", live, live.state / "j.db", True)
        else:
            freezer._checkpoint(live, live.state / "j.db", tmp_path / "run")
    assert [(k["user"], k["extra_groups"]) for k in seen] == [(os.getuid(), [])]
    assert seen[0]["group"] != 0 and "pass_fds" not in seen[0]
    assert not list((tmp_path / "run").iterdir())


def _limit() -> int:
    text = (ROOT / "install" / "systemd" / hostlayout.DATASTORE_CHECK_UNIT).read_text(encoding="utf-8")
    return int(next(ln.split("=")[1] for ln in text.splitlines() if ln.startswith("TimeoutStartSec=")))


def _timing_out(waits: list[float]):
    """A subprocess.run that records the wait and lets it run out."""
    def run(command, **kwargs):
        waits.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    return run


def test_the_freeze_outwaits_the_check_and_says_still_starting(monkeypatch, capsys) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(freezer.subprocess, "run", _timing_out(waits))
    freezer._systemctl(["systemctl", "start", "a.service"])
    assert waits[0] > _limit() and "a.service is still starting" in capsys.readouterr().out


def test_the_upgrade_outwaits_the_check_and_starts_every_unit() -> None:
    waits: list[float] = []     # the timeout of each call
    said: list[str] = []        # the lines to the owner
    admin_ops._start_hub_units([hostlayout.HUB_UNIT, hostlayout.WEB_UNIT], _timing_out(waits), said.append)
    assert len(waits) == 2 and min(waits) > _limit()
    assert sum("is still starting" in line for line in said) == 2


def test_a_restart_after_a_setting_outwaits_the_check(monkeypatch, capsys) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    monkeypatch.setattr(cli.context.subprocess, "run", _timing_out(waits))
    assert cli.context._restart_service() is False
    said = capsys.readouterr()
    assert waits[0] > _limit() and "still starting" in said.err and "could not" not in said.out + said.err


@pytest.mark.parametrize("args", [("start", "a.service"), ("restart", "a.service"), ("enable", "--now", "a.service")])
def test_a_migration_start_outwaits_the_check(monkeypatch, args: tuple) -> None:
    waits: list[float] = []     # the timeout of each call
    monkeypatch.setattr(mig.subprocess, "run", _timing_out(waits))
    with pytest.raises(mig.StillStarting, match="a.service is still starting"):
        mig._systemctl(*args)
    assert waits[0] > _limit()


def test_a_slow_native_start_is_not_reverted(monkeypatch, capsys) -> None:
    calls: list[tuple] = []     # the systemctl calls

    def systemctl(*args: str) -> str:
        calls.append(args)
        if args[0] in ("enable", "start"):
            raise mig.StillStarting(hostlayout.still_starting(args[-1]))
        return ""

    def not_yet() -> None:
        raise mig.MigrationError("no answer")

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    monkeypatch.setattr(mig, "_wait_native", not_yet)
    monkeypatch.setattr(mig, "_revert", lambda *a, **kw: pytest.fail("reverted"))
    mig.finish({}, [hostlayout.HUB_UNIT], None, lambda text: None)
    assert [c[0] for c in calls] == ["enable", "start"]
    assert "still starting" in capsys.readouterr().out


def test_a_slow_start_of_the_hub_units_is_not_a_failure(monkeypatch, capsys) -> None:
    def systemctl(*args: str) -> str:
        if args[0] == "start":
            raise mig.StillStarting(hostlayout.still_starting(args[-1]))
        return ""

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    monkeypatch.setattr(mig, "_wait_native", lambda: None)
    mig.finish({}, [hostlayout.HUB_UNIT], None, lambda text: None)
    mig._revert({}, {}, [hostlayout.HUB_UNIT], saved=False, moved=[], stopped=True, source_stopped=False,
                reenable_source=False)
    assert capsys.readouterr().out.count("still starting") == 2
