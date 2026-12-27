"""D694 (F77), the edges around writing a backup: the nightly's name is on the disk before it is called written, a
load that only says "active" is logged, a lost session is told as lost, a dump without its manifest is not kept, and
the working folder of a dead backup run is removed."""
from __future__ import annotations

import errno
import logging
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from test_backup import kit  # noqa: F401 - fixture
from test_enterprise_pg_backup_restore import _conninfo
from test_w01_dump_speed import (admin, backup_conn, load, remote, seeded, short_limit,  # noqa: F401 - fixtures
                                 _slow_load)
from spoolwarden import backup, backup_crypt, backup_io, datastore_mode
from spoolwarden import safe_fs
from spoolwarden.enterprise.store import migrate, restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.restore import stall

pytestmark = pytest.mark.datastore_legacy_split  # the PostgreSQL tests read a LEGACY_SPLIT record
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="shell stand-ins, flock and POSIX signals")  # not Windows
_MODULE = restore.pg_dump_restore  # the module that runs pg_dump
_SCRIPT = Path(__file__).resolve().parents[2] / "install" / "backup.sh"  # the nightly

# ---------------------------------------------------------------- (a) the nightly's name is on the disk


def _nightly(tmp_path: Path, *, encrypted: bool, fail: str, seed: dict[str, tuple[int, str]] | None = None) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    """Run backup.sh itself on a folder of the test's, with stand-ins for Python and `sync`; `fail` is the sync that
    fails: "", "file" or "folder"."""
    dest, tools, calls = tmp_path / "dest", tmp_path / "tools", tmp_path / "calls"
    dest.mkdir()
    tools.mkdir()
    (dest / "2000-01-01.tar.gz").write_text("yesterday\n")
    for name, (days, text) in (seed or {}).items():    # earlier files, each this many days old
        (dest / name).write_text(text)
        os.utime(dest / name, (time.time() - days * 86400,) * 2)
    python = tools / "python"
    python.write_text(f'''#!/bin/sh
shift 3
cmd=$1; shift
echo "$cmd" >> "{calls}"
case $cmd in
keep-days) echo 14;;
nightly-tar) echo data > "$1";;
encrypt) {'cp "$1" "$2"; exit 0' if encrypted else 'exit 2'};;
esac
''')
    pattern = {"": "none", "file": "*.tmp|*.tmp.enc", "folder": f'"{dest}"'}[fail]
    (tools / "sync").write_text(f'#!/bin/sh\necho "sync $2" >> "{calls}"\ncase "$2" in {pattern}) exit 1;; esac\n')
    for tool in (python, tools / "sync"):
        tool.chmod(0o700)
    text = _SCRIPT.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^DEST=.*$", f"DEST={dest}", text)
    text = re.sub(r"(?m)^PYTHON=.*$", f"PYTHON={python}", text)
    script = tools / "backup.sh"
    script.write_text(text, encoding="utf-8")
    done = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
    return done, dest, calls.read_text().splitlines()


@posix_only
@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_the_nightly_says_written_after_the_file_and_then_the_folder_are_synced(tmp_path, encrypted):
    done, dest, calls = _nightly(tmp_path, encrypted=encrypted, fail="")
    assert done.returncode == 0 and "backup written" in done.stdout, done.stderr
    syncs = [line.removeprefix("sync ") for line in calls if line.startswith("sync ")]
    assert syncs[0].endswith(".tmp.enc" if encrypted else ".tmp") and syncs[1:] == [str(dest)]
    assert calls.index(f"sync {dest}") < calls.index("event-finished")


@posix_only
@pytest.mark.parametrize("fail", ["file", "folder"])
@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_a_nightly_whose_sync_fails_is_not_called_written(tmp_path, encrypted, fail):
    done, dest, calls = _nightly(tmp_path, encrypted=encrypted, fail=fail)
    assert done.returncode != 0 and "backup written" not in done.stdout
    assert (dest / "2000-01-01.tar.gz").read_text() == "yesterday\n"
    assert "event-failed" in calls and "event-finished" not in calls
    new = [p.name for p in dest.iterdir() if p.name != "2000-01-01.tar.gz"]
    assert new == [] if fail == "file" else len(new) == 1     # an unsynced file never takes the final name


@posix_only
def test_the_restores_old_database_dumps_age_out_but_never_the_newest_good_one(tmp_path):
    old, older = "enterprise-restore-20250301-000000.dump.enc", "enterprise-restore-20250101-000000.dump"
    empty, young = "enterprise-restore-20250401-000000.dump", "enterprise-restore-20250201-000000.dump.enc"
    seed = {older: (90, "a"), older + ".manifest.xml": (90, "m"), old: (60, "b"), old + ".manifest.xml": (60, "m"),
            young: (1, "c"), empty: (60, "")}
    done, dest, _calls = _nightly(tmp_path, encrypted=False, fail="", seed=seed)
    assert done.returncode == 0, done.stderr
    left = sorted(p.name for p in dest.glob("enterprise-restore-*"))
    assert left == sorted([old, old + ".manifest.xml", young])    # `old` is the newest good one by its stamp


# ---------------------------------------------------------------- (b), (g) what counts as a remote server's work


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == stall.__name__ and r.levelno == logging.WARNING]


def test_a_remote_load_that_only_says_active_is_logged_once(load, admin, remote, monkeypatch, caplog):
    monkeypatch.setattr(stall, "ACTIVE_ONLY_LOG_S", 2.0)
    _slow_load(admin)
    load.run()
    assert load.rows() == 1
    assert _warnings(caplog) == ["the restore's load: for 2 seconds the only sign of work has been that the server "
                                 "calls its session active"]


def test_copy_progress_alone_counts_as_work_and_is_not_logged(load, admin, remote, monkeypatch, caplog):
    monkeypatch.setattr(stall, "ACTIVE_ONLY_LOG_S", 2.0)
    monkeypatch.setattr(stall, "_LOAD_STATE",
                        "SELECT false, (extract(epoch FROM clock_timestamp()) * 1000)::bigint, 0 WHERE %s > 0")
    _slow_load(admin)
    load.run()
    assert load.rows() == 1 and _warnings(caplog) == []


@pytest.mark.parametrize("answer", ["SELECT NULL::boolean, NULL::bigint, NULL::bigint WHERE %s > 0",
                                    "SELECT true, 0, 0 WHERE %s < 0"], ids=["hidden", "never-seen"])
def test_a_session_the_server_never_shows_gets_the_long_limit(load, pg_role_conn, remote, monkeypatch, answer):
    monkeypatch.setattr(stall, "_LOAD_STATE", answer)
    monkeypatch.setattr(stall, "UNASKED_LIMIT_S", 6.0)
    holder = pg_role_conn("postgres")
    holder.execute("LOCK TABLE identity.app_user IN ACCESS EXCLUSIVE MODE")
    started = time.monotonic()
    with pytest.raises(StoreError, match=r"for 6 seconds .*it does not show the session to this role"):
        load.run()
    assert time.monotonic() - started >= 6
    holder.rollback()


# ---------------------------------------------------------------- (d) a session that is gone


class _Proxy:
    """Forwards to the server; once `silent` is set, the first connection gets nothing more back and stays open."""

    def __init__(self, info) -> None:
        self._target = (f"{info.host}/.s.PGSQL.{info.port}" if info.host.startswith("/")  # the real server
                        else (info.host, info.port))
        self.silent = threading.Event()  # set by the test
        self._done = threading.Event()  # set by close
        self._server = socket.create_server(("127.0.0.1", 0))  # the listener
        self.port = self._server.getsockname()[1]  # where the client connects
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        first = True  # the load's own connection comes first
        while not self._done.is_set():
            try:
                client, _addr = self._server.accept()
            except OSError:
                return
            unix = isinstance(self._target, str)  # the server listens on a socket file
            server = socket.socket(socket.AF_UNIX if unix else socket.AF_INET)
            server.connect(self._target)
            threading.Thread(target=self._pump, args=(client, server, first), daemon=True).start()
            first = False

    def _pump(self, client: socket.socket, server: socket.socket, first: bool) -> None:
        watched = [client, server]  # the ends still read
        with client, server:
            while not self._done.is_set() and client in watched:
                for end in select.select(watched, [], [], 0.1)[0]:
                    try:
                        data = end.recv(65536)
                        hushed = first and end is server and self.silent.is_set()  # nothing reaches the client
                        if data and not hushed:
                            (server if end is client else client).sendall(data)
                    except OSError:
                        data, hushed = b"", False
                    if not data:
                        watched.remove(end)
                        if not (first and self.silent.is_set()):
                            return

    def close(self) -> None:
        self._done.set()
        self._server.close()


@posix_only
def test_a_session_the_server_has_ended_behind_a_silent_link_is_told_as_gone(admin, monkeypatch, remote):
    import psycopg

    monkeypatch.setattr(stall, "LIMIT_S", 30.0)
    monkeypatch.setattr(stall, "UNASKED_LIMIT_S", 40.0)     # a session not known as gone ends here, much later
    proxy = _Proxy(admin.info)
    try:
        dsn = psycopg.conninfo.make_conninfo(admin.info.dsn, password=admin.info.password or None, host="127.0.0.1",
                                             port=proxy.port, sslmode="disable", gssencmode="disable")
        conn = psycopg.connect(dsn, autocommit=True)
        pid = conn.info.backend_pid

        def end_it() -> None:
            time.sleep(2.5)      # the asker has seen the session by now
            proxy.silent.set()
            admin.execute("SELECT pg_catalog.pg_terminate_backend(%s)", (pid,))

        ender = threading.Thread(target=end_it)
        ender.start()
        started = time.monotonic()
        with pytest.raises(StoreError, match="the load was ended: the server no longer has its session$"):
            with stall.watched_load(conn, lambda: 0, "the load"):
                conn.execute("SELECT pg_catalog.pg_sleep(120)")
        assert time.monotonic() - started < 20
        ender.join()
        conn.close()
    finally:
        proxy.close()


# ---------------------------------------------------------------- (c) the lost snapshot, whatever the timing


def test_a_lost_snapshot_connection_is_named_though_nothing_used_it_since(backup_conn, admin, tmp_path, monkeypatch):
    pid = backup_conn.info.backend_pid
    monkeypatch.setattr(stall, "_poll_s", lambda: 60.0)     # the watch asks once and then not again

    def lose(cmd, **kw):
        time.sleep(0.5)
        admin.execute("SELECT pg_catalog.pg_terminate_backend(%s, 5000)", (pid,))
        return 1, "boom"

    monkeypatch.setattr(stall, "run_watched", lose)
    with pytest.raises(StoreError, match=r"connection that held the dump's snapshot was lost; pg_dump failed .*boom"):
        restore.dump_to_file(tmp_path / "x.dump", conn=backup_conn)


# ---------------------------------------------------------------- (e), (g) no dump without its manifest


def _disk_full(monkeypatch) -> None:
    def full(path, manifest):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(_MODULE, "write_dump_manifest", full)


@pytest.fixture
def own_dumps(pg_cluster, pg_db, seeded, monkeypatch):
    """Dumps that open their own connection take the test database's backup role."""
    conninfo = _conninfo(pg_cluster, pg_db, "sw_backup")

    def build(role):
        return conninfo, _MODULE._params_from_conninfo(conninfo), "sw_backup"

    monkeypatch.setattr(_MODULE, "_build_conninfo_for_role", build)


def test_disk_full_after_the_dump_keeps_no_dump(own_dumps, tmp_path, monkeypatch):
    _disk_full(monkeypatch)
    with pytest.raises(OSError, match="No space"):
        restore.dump_to_file(tmp_path / "out" / "x.dump")
    assert list((tmp_path / "out").iterdir()) == []


def test_disk_full_keeps_no_dump_before_a_migration(kit, own_dumps, monkeypatch):  # noqa: F811
    _disk_full(monkeypatch)
    with pytest.raises(OSError, match="No space"):
        migrate._take_pre_migrate_dump(1, 2)
    assert list(backup.backups_dir().iterdir()) == []


def test_disk_full_keeps_no_safety_dump(own_dumps, tmp_path, monkeypatch):
    _disk_full(monkeypatch)
    with pytest.raises(OSError, match="No space"):
        _MODULE._take_pre_restore_dump("", tmp_path / "out" / "pre.dump", from_config=True)
    assert list((tmp_path / "out").iterdir()) == []


def test_disk_full_keeps_nothing_of_a_backup(kit, own_dumps, monkeypatch):  # noqa: F811
    backup.write_password("a-long-backup-password")
    _disk_full(monkeypatch)
    with pytest.raises(backup.BackupError, match="No space"):
        backup.create(database=True)
    assert list(backup.backups_dir().iterdir()) == []


def test_a_folder_sync_that_fails_says_the_dump_was_not_saved(backup_conn, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    real = safe_fs.fsync_dir

    def fail(path):
        if Path(path) == out:
            raise OSError(errno.EIO, "Input/output error")
        real(path)

    monkeypatch.setattr(safe_fs, "fsync_dir", fail)
    if not safe_fs.supported():
        pytest.skip("the folder is synced on Linux only")
    with pytest.raises(StoreError, match="written but could not be saved to the disk"):
        restore.dump_to_file(out / "x.dump", conn=backup_conn)
    assert list(out.iterdir()) == []


# ---------------------------------------------------------------- (f) what a dead backup run left


_HOLD = """import sys, time
from pathlib import Path
from spoolwarden import backup_io
with backup_io.owned_scratch_dir(Path(sys.argv[1]), ".backup-") as folder:
    (folder / "plain.zip").write_text("unencrypted")
    print(folder, flush=True)
    time.sleep(600)
"""  # a backup run that stops in the middle


@pytest.fixture
def runs(kit):  # noqa: F811
    """Start backup runs that hold a working folder; each is killed at the end."""
    started: list[subprocess.Popen] = []

    def start() -> tuple[subprocess.Popen, Path]:
        dest = backup.backups_dir()
        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, "-c", _HOLD, str(dest)], stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        started.append(proc)
        folder = Path(proc.stdout.readline().strip())
        assert (folder / "plain.zip").is_file()
        return proc, folder

    yield start
    for proc in started:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def _lock(folder: Path) -> Path:
    return folder.with_name(folder.name + ".lock")


def _kill(proc: subprocess.Popen) -> None:
    proc.send_signal(signal.SIGKILL)
    proc.wait()


@posix_only
def test_the_next_backup_removes_what_a_killed_run_left_and_leaves_a_living_one(runs):
    dead_proc, dead = runs()
    _living_proc, living = runs()
    _kill(dead_proc)
    assert dead.is_dir()
    backup.create()
    assert not dead.exists() and not _lock(dead).exists()
    assert (living / "plain.zip").read_text() == "unencrypted" and _lock(living).is_file()


@posix_only
def test_the_nightly_removes_what_a_killed_run_left(runs, tmp_path):
    proc, dead = runs()
    _kill(proc)
    out = tmp_path / "n.tar.gz"
    out.write_bytes(b"")
    backup.nightly_tar(out, tmp_path, backup.backups_dir() / "2030-01-01.tar.gz.enc")
    assert not dead.exists() and not _lock(dead).exists()


@posix_only
def test_a_folder_that_cannot_be_proved_dead_is_left(runs):
    proc, other_account = runs()
    _kill(proc)
    _lock(other_account).chmod(0)      # as a lock of another account: it cannot be opened
    if os.access(_lock(other_account), os.R_OK):
        pytest.skip("runs as root")
    older = backup.backups_dir() / ".backup-older"      # no lock file: made by an earlier release
    older.mkdir()
    os.utime(older, (0, 0))
    backup.create()
    assert other_account.is_dir() and older.is_dir()


@posix_only
def test_two_backups_at_once_leave_each_others_folder(kit, monkeypatch):  # noqa: F811
    inside, go = threading.Event(), threading.Event()
    real = backup.archive._capture_inventory_and_state
    held: list[Path] = []  # the first run's working folder

    def capture(w, scratch, step, archive_path):
        if not held:
            held.append(scratch)
            inside.set()
            assert go.wait(60)
        real(w, scratch, step, archive_path)

    monkeypatch.setattr(backup.archive, "_capture_inventory_and_state", capture)
    made: list[Path] = []  # the first run's backup
    first = threading.Thread(target=lambda: made.append(backup.create()))
    first.start()
    try:
        assert inside.wait(60)
        second = backup.create(now=time.time() + 3600)      # another minute: both would take one file name
        assert held[0].is_dir()
    finally:
        go.set()
        first.join(60)
    assert backup.verify(made[0]) and backup.verify(second)
    assert [p.name for p in backup.backups_dir().iterdir() if p.name.startswith(".")] == []


# ---------------------------------------------------------------- only what a backup run made, however it fails

_DEAD = ".backup-0123456789ab"  # a working folder's name as a run makes it


def _plant(dest: Path, name: str) -> Path:
    """A folder with a file in it and a free lock beside it."""
    folder = dest / name
    (folder / "2025").mkdir(parents=True)
    (folder / "2025" / "a.jpg").write_text("a photo")
    (dest / f"{name}.lock").write_text("")
    return folder


@posix_only
def test_a_folder_that_only_looks_like_a_leftover_is_left(kit, tmp_path):  # noqa: F811
    dest = tmp_path / "out"
    dest.mkdir(mode=0o700)
    photos = _plant(dest, ".backup-photos")
    dead = _plant(dest, _DEAD)
    backup.create(dest)
    assert (photos / "2025" / "a.jpg").is_file() and (dest / ".backup-photos.lock").is_file()
    assert not dead.exists() and not (dest / f"{_DEAD}.lock").exists()      # a real leftover still goes


@posix_only
@pytest.mark.parametrize("foreign", ["folder-and-lock", "folder", "lock"])
def test_a_leftover_of_another_account_is_left(tmp_path, monkeypatch, foreign):
    dead = _plant(tmp_path, _DEAD)
    if foreign == "lock":
        real_fstat = os.fstat

        def fstat(fd):
            st = real_fstat(fd)
            if os.readlink(f"/proc/self/fd/{fd}").endswith(".lock"):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid + 1, *st[5:10]))
            return st

        monkeypatch.setattr(os, "fstat", fstat)
    elif foreign == "folder":
        real = backup_io.lstat

        def lstat(path):
            st = real(path)
            if Path(path) == dead:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid + 1, *st[5:10]))
            return st

        monkeypatch.setattr(backup_io, "lstat", lstat)
    else:
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    backup_io.remove_dead_scratch(tmp_path, ".backup-")
    assert (dead / "2025" / "a.jpg").is_file() and (tmp_path / f"{_DEAD}.lock").is_file()


@posix_only
@pytest.mark.parametrize("password", [None, "a-long-backup-password"], ids=["plain", "sealed"])
def test_a_folder_without_locks_is_backed_up_and_nothing_stays(kit, tmp_path, monkeypatch, password):  # noqa: F811
    import fcntl

    real, dest = fcntl.flock, tmp_path / "out"

    def flock(fd, how):
        if os.readlink(f"/proc/self/fd/{getattr(fd, 'fileno', lambda: fd)()}").startswith(str(dest)):
            raise OSError(errno.ENOLCK, "No locks available")
        real(fd, how)

    monkeypatch.setattr(fcntl, "flock", flock)
    if password:
        backup.write_password(password)
    made = backup.create(dest)
    assert [p.name for p in dest.iterdir()] == [made.name]


@posix_only
def test_a_planted_tree_too_deep_to_remove_ends_no_backup(kit, tmp_path, monkeypatch, caplog):  # noqa: F811
    dest = backup.backups_dir()
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = _plant(dest, _DEAD)
    levels = [folder]  # the planted folders, outermost first
    for _ in range(1500):
        levels.append(levels[-1] / "d")
        levels[-1].mkdir()
    real = shutil.rmtree

    def recursive(path):      # as shutil.rmtree of Python 3.12.3: one call per level
        with os.scandir(path) as found:
            entries = list(found)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                recursive(entry.path)
            else:
                os.unlink(entry.path)
        os.rmdir(path)

    def rmtree(path, *args, **kwargs):
        if Path(path) == folder:
            recursive(path)
        else:
            real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    try:
        assert backup.verify(backup.create())
        assert [r.getMessage() for r in caplog.records if r.name == backup_io.log.name] == [f"what a dead backup run left was not removed: {folder} (RecursionError)"]
        out = tmp_path / "n.tar.gz"
        out.write_bytes(b"")
        backup.nightly_tar(out, tmp_path, dest / "2030-01-01.tar.gz.enc")
        assert out.stat().st_size and folder.is_dir()
    finally:
        for level in reversed(levels):      # pytest's own removal of tmp_path would meet the same depth
            if level.is_dir():
                real(level, ignore_errors=True)


# ---------------------------------------------------------------- two backups in one minute


@pytest.mark.parametrize("password", [None, "a-long-backup-password"], ids=["plain", "sealed"])
@pytest.mark.parametrize("order", ["one-after-the-other", "second-inside-first", "first-ends-first",
                                   "both-named-before-either-writes"])
def test_two_backups_in_one_minute_give_two_files(kit, own_dumps, monkeypatch, order, password):  # noqa: F811
    database = password is not None      # the database is in a backup only when a password is set
    if password:
        backup.write_password(password)
    real = backup.archive._capture_inventory_and_state
    inside = {name: threading.Event() for name in ("A", "B")}  # that run has its file name and is at work
    go = {name: threading.Event() for name in ("A", "B")}      # that run may write and end

    def capture(w, scratch, step, archive_path):
        name = threading.current_thread().name
        inside[name].set()
        assert go[name].wait(60)
        real(w, scratch, step, archive_path)

    monkeypatch.setattr(backup.archive, "_capture_inventory_and_state", capture)
    made: dict[str, Path] = {}  # run -> the file it was told it had written

    def run():
        made[threading.current_thread().name] = backup.create(now=1_900_000_000, database=database)

    first, second = (threading.Thread(target=run, name=name) for name in ("A", "B"))
    try:
        if order == "one-after-the-other":
            go["A"].set()
            go["B"].set()
            first.start()
            first.join(60)
            second.start()
        else:
            first.start()
            assert inside["A"].wait(60)
            second.start()
            assert inside["B"].wait(60)
            leads, follows = (second, first) if order == "second-inside-first" else (first, second)
            go[leads.name].set()
            leads.join(60)
            go[follows.name].set()
    finally:
        for event in go.values():
            event.set()
        for thread in (first, second):
            if thread.ident:
                thread.join(60)
    assert sorted(made) == ["A", "B"] and made["A"] != made["B"]
    for path in made.values():
        if password:
            backup_crypt.decrypt_file(path, kit / "opened.zip", password)
            path = kit / "opened.zip"
        manifest = backup.verify(path)
        assert manifest and (manifest.enterprise_db is not None) == database
    assert sorted(p.name for p in backup.backups_dir().iterdir()) == sorted(p.name for p in made.values())


# ---------------------------------------------------------------- a dump that is not sealed, and a killed one


def _nothing_kept() -> None:
    assert list(backup.backups_dir().iterdir()) == []


@pytest.mark.parametrize("step", ["password-unreadable", "disk-full"])
def test_a_dump_that_cannot_be_sealed_is_not_kept(kit, own_dumps, monkeypatch, step):  # noqa: F811
    backup.write_password("a-long-backup-password")

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    if step == "disk-full":
        monkeypatch.setattr(backup_crypt, "encrypt_stream", fail)
        why = "No space left"
    else:
        monkeypatch.setattr(backup, "read_password", lambda: None)
        why = "password file cannot be read"
    with pytest.raises(StoreError, match=f"{why}.*no dump was kept"):
        migrate._take_pre_migrate_dump(1, 2)
    _nothing_kept()


@pytest.mark.parametrize("error", [datastore_mode.DatastoreRefused("stale_dataset"), StoreError("no record")],
                         ids=["refusal", "failure"])
@pytest.mark.skipif(os.name == "nt", reason="the epoch is recorded only in ENTERPRISE_PG, which a Windows Hub never is")
def test_a_dump_to_be_sealed_is_not_kept_when_the_epoch_record_fails(kit, own_dumps, monkeypatch, error):  # noqa: F811
    backup.write_password("a-long-backup-password")

    def fail(**kwargs):
        raise error

    monkeypatch.setattr(_MODULE.datastore_epoch, "record_epoch", fail)
    with pytest.raises(type(error), match="no dump was kept"):
        migrate._take_pre_migrate_dump(1, 2)
    _nothing_kept()


def _killed(monkeypatch, sig: int, owner, name: str, act, *, when=lambda args: True) -> None:
    """Run `act` in a child that sends itself `sig` right after the first call of `owner.name` that `when` takes."""
    real = getattr(owner, name)

    def stop(*args, **kwargs):
        result = real(*args, **kwargs)
        if when(args):
            os.kill(os.getpid(), sig)
        return result

    child = os.fork()
    if child == 0:
        try:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            setattr(owner, name, stop)
            act()
        finally:
            os._exit(7)
    status = os.waitpid(child, 0)[1]
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == sig, f"the step {name} was not reached"


_PLAIN = ".dump"  # ends a plain dump's name
_STEPS = {  # step of a kept dump -> (module, function, which call, what stays with a password, and without one)
    "marked-empty": ("backup_io", "_lock_new", None, "", ""),
    "marked": ("backup_io", "mark_dump", None, "", ""),
    "dumped": ("stall", "run_watched", None, "", ""),
    "manifest": ("module", "write_dump_manifest", None, "", ""),
    "named": ("safe_fs", "rename", "dump", "", "plain"),
    "epoch": ("epoch", "record_epoch", None, "", "plain"),
    "finished": ("module", "dump_to_file", None, "", "plain"),
    "sealed-manifest": ("module", "_atomic_write_bytes", None, "", None),
    "sealed": ("backup_crypt", "encrypt_file", None, "sealed", None),
    "plain-removed": ("module", "_unlink_path", "dump", "sealed", None),
    "plain-manifest-removed": ("module", "_unlink_path", "manifest", "sealed", None),
}


@posix_only
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGKILL"])
@pytest.mark.parametrize("password,step", [(password, step) for password in ("set", "none")
                                           for step, row in _STEPS.items()
                                           if password == "set" or row[4] is not None])
def test_the_next_backup_clears_what_a_killed_dump_left(kit, own_dumps, monkeypatch, sig, password,  # noqa: F811
                                                        step):
    if password == "set":
        backup.write_password("a-long-backup-password")
    modules = {"backup_io": backup_io, "stall": stall, "module": _MODULE, "safe_fs": safe_fs,
               "epoch": _MODULE.datastore_epoch, "backup_crypt": backup_crypt}
    module, name, which, with_password, without = _STEPS[step]
    ends = {None: "", "dump": _PLAIN, "manifest": ".dump.manifest.xml"}[which]  # the name the call is about
    when = (lambda args: str(args[-1]).endswith(ends)) if which else (lambda args: True)
    if step == "finished":      # dump_to_file is reached through the package, as migrate calls it
        modules["module"] = restore
    _killed(monkeypatch, getattr(signal, sig), modules[module], name,
            lambda: migrate._take_pre_migrate_dump(1, 2), when=when)
    made = backup.create()
    left = sorted(p.name for p in backup.backups_dir().iterdir() if p != made)
    stays = with_password if password == "set" else without
    ends = {"": [], "plain": [".dump", ".dump.manifest.xml"],
            "sealed": [".dump.enc", ".dump.enc.manifest.xml"]}[stays]
    assert len(left) == len(ends), left
    for name, end in zip(left, ends):
        assert name.startswith("pre-migrate-1-2-") and name.endswith(end), left


@posix_only
def test_a_living_dumps_files_are_left(tmp_path, monkeypatch):
    out = tmp_path / "pre-migrate-1-2-x.dump"
    backup_io.mark_dump(out, seal=True)
    out.write_text("PGDMP")
    with monkeypatch.context() as other:      # as another process sees it: only the lock tells
        other.setattr(backup_io, "_DUMPS", {})
        backup_io.remove_dead_dumps(tmp_path)
    assert out.is_file()
    backup_io.finish_dump(out)
    assert [p.name for p in tmp_path.iterdir()] == [out.name]


@posix_only
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGKILL"])
@pytest.mark.parametrize("password,module,name", [
    (None, "backup_io", "note_reserved"), (None, "backup_io", "sync_handle"),
    ("a-long-backup-password", "backup_crypt", "encrypt_stream"),
    ("a-long-backup-password", "backup_io", "encrypt_file"),
], ids=["named", "written", "encrypting", "encrypted"])
def test_the_next_backup_clears_what_a_killed_backup_left(kit, monkeypatch, sig, password, module,  # noqa: F811
                                                          name):
    if password:
        backup.write_password(password)
    _killed(monkeypatch, getattr(signal, sig), {"backup_io": backup_io, "backup_crypt": backup_crypt}[module], name,
            backup.create)
    assert any(p.name.endswith(".part") for p in backup.backups_dir().iterdir())
    made = backup.create(now=time.time() + 3600)
    assert [p.name for p in backup.backups_dir().iterdir()] == [made.name]


# ---------------------------------------------------------------- the zip goes through the descriptor that made it

_OTHER = 1000  # the other account's uid and gid inside the user namespace


def _as_namespace_root() -> None:
    if os.geteuid() != 0:
        pytest.skip("needs root (a user namespace) to give a folder to another account")


@posix_only
def test_a_file_put_in_the_part_s_place_gets_none_of_the_backup(kit, tmp_path, monkeypatch):  # noqa: F811
    _as_namespace_root()
    dest = tmp_path / "theirs"
    dest.mkdir(mode=0o700)
    os.chown(dest, _OTHER, _OTHER)
    real = backup_io.note_reserved
    theirs: list[int] = []  # the other account's open descriptor of its own file

    def swap(scratch, name):
        real(scratch, name)
        (dest / name).unlink()
        theirs.append(os.open(dest / name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666))
        os.fchown(theirs[0], _OTHER, _OTHER)

    monkeypatch.setattr(backup_io, "note_reserved", swap)
    with pytest.raises(backup.BackupError, match="its file was replaced"):
        backup.create(dest)
    try:
        assert os.fstat(theirs[0]).st_size == 0
    finally:
        os.close(theirs[0])


# ---------------------------------------------------------------- nothing is cleared where another account may write


def _leftovers(dest: Path) -> list[Path]:
    """A dead run's working folder and a dead dump that was to be sealed, both in `dest`."""
    folder = _plant(dest, _DEAD)
    dump = dest / "pre-migrate-1-2-x.dump"
    dump.write_text("PGDMP")
    (dest / f".{dump.name}.dump-run").write_text(f"seal\n{dump.name}")
    return [folder, dump]


def _cleared(dest: Path) -> None:
    backup_io.remove_dead_scratch(dest, ".backup-")
    backup_io.remove_dead_dumps(dest)


@posix_only
@pytest.mark.parametrize("mode", [0o700, 0o755, 0o770, 0o702, 0o1777])
def test_only_a_folder_that_no_other_account_may_write_is_cleared(tmp_path, caplog, mode):
    dest = tmp_path / "out"
    dest.mkdir(mode=0o700)
    made = _leftovers(dest)
    dest.chmod(mode)
    _cleared(dest)
    cleared = not mode & 0o022
    assert [p.exists() for p in made] == [not cleared] * 2
    said = [r for r in caplog.records if r.getMessage().startswith("nothing is cleared")]
    assert len(said) == (0 if cleared else 2)      # one line for the working folders, one for the dumps


@posix_only
@pytest.mark.parametrize("owner", [0, _OTHER], ids=["root", "other-account"])
def test_root_clears_only_its_own_folder(tmp_path, owner):
    _as_namespace_root()
    dest = tmp_path / "out"
    dest.mkdir(mode=0o700)
    made = _leftovers(dest)      # root's folder, lock, dump and mark, as if renamed there by the folder's owner
    os.chown(dest, owner, owner)
    _cleared(dest)
    assert [p.exists() for p in made] == [owner != 0] * 2


@posix_only
def test_an_account_clears_its_own_folder(tmp_path):
    _as_namespace_root()
    dest = tmp_path / "out"
    dest.mkdir(mode=0o700)
    os.chown(dest, _OTHER, _OTHER)
    closed = {p: p.stat().st_mode for p in (tmp_path, *tmp_path.parents)
              if not p.stat().st_mode & 0o001}  # folders on the way that the other account may not pass, and their modes
    for path, mode in closed.items():
        path.chmod(mode | 0o001)
    child = os.fork()
    if child == 0:
        status = 1  # the child's exit status: 0 when all it left was cleared
        try:
            os.setgroups([])      # or root's group, kept across setuid, decides what it may pass
            os.setgid(_OTHER)
            os.setuid(_OTHER)
            made = _leftovers(dest)
            _cleared(dest)
            status = int(any(p.exists() for p in made))
        finally:
            os._exit(status)
    status = os.waitpid(child, 0)[1]
    for path, mode in closed.items():
        path.chmod(mode)
    assert status == 0


# ---------------------------------------------------------------- the smaller edges of the clearing


@posix_only
def test_the_folder_is_synced_after_a_dump_s_mark_goes(tmp_path, monkeypatch):
    dump = tmp_path / "pre-migrate-1-2-x.dump"
    mark = tmp_path / f".{dump.name}.dump-run"
    backup_io.mark_dump(dump, seal=True)
    synced: list[tuple[Path, bool]] = []  # each folder synced, and whether the mark was still there
    monkeypatch.setattr(safe_fs, "fsync_dir", lambda path: synced.append((Path(path), mark.exists())))
    backup_io.finish_dump(dump)
    assert synced == [(tmp_path, False)]


@posix_only
def test_an_enc_beside_a_plain_dump_does_not_count_as_its_sealed_copy(tmp_path):
    dump = tmp_path / "pre-migrate-1-2-x.dump"
    kept = [dump, tmp_path / f"{dump.name}.manifest.xml", tmp_path / f"{dump.name}.enc"]
    for path in kept:
        path.write_text("kept")
    mark = tmp_path / f".{dump.name}.dump-run"
    mark.write_text(f"plain\n{dump.name}")
    backup_io.remove_dead_dumps(tmp_path)
    assert all(path.exists() for path in kept) and not mark.exists()


@posix_only
def test_a_clearing_that_is_killed_leaves_no_lock_that_names_a_part(tmp_path, monkeypatch):
    folder = _plant(tmp_path, _DEAD)
    part = tmp_path / "x.zip.part"
    part.write_text("half")
    (tmp_path / f"{_DEAD}.lock").write_text(part.name)

    def killed(folder, lock):
        raise KeyboardInterrupt

    with monkeypatch.context() as once:
        once.setattr(backup_io, "_remove_scratch", killed)
        with pytest.raises(KeyboardInterrupt):
            backup_io.remove_dead_scratch(tmp_path, ".backup-")
    assert not part.exists()
    part.write_text("another run's")      # that run took the same name
    backup_io.remove_dead_scratch(tmp_path, ".backup-")
    assert part.read_text() == "another run's" and not folder.exists()


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
def test_a_disk_full_from_the_start_still_says_no_dump_was_kept(kit, own_dumps, monkeypatch):  # noqa: F811
    backup.write_password("a-long-backup-password")

    def full(path):
        path.write_bytes(b"")
        return open("/dev/full", "wb")      # takes the text, then fails at the flush and again at the close

    monkeypatch.setattr(backup_io, "_lock_new", full)
    with pytest.raises(StoreError, match="No space left.*no dump was kept"):
        migrate._take_pre_migrate_dump(1, 2)
    _nothing_kept()


# ---------------------------------------------------------------- the name must still lead to what was written

_PWD = "a-long-backup-password"  # the backup password of the sealed cases


def _swapped(monkeypatch, dest: Path, password: str | None, change) -> None:
    """Run `change(part)` on the `.part` once its content is written, before it gets the final name."""
    if password:
        real_encrypt = backup_crypt.encrypt_file

        def encrypt(src, dst, *args, **kwargs):
            result = real_encrypt(src, dst, *args, **kwargs)
            change(Path(dst))
            return result

        monkeypatch.setattr(backup_crypt, "encrypt_file", encrypt)
    else:
        real_sync = backup_io.sync_handle

        def sync(fh):
            real_sync(fh)
            change(next(dest.glob("*.part")))

        monkeypatch.setattr(backup_io, "sync_handle", sync)


@posix_only
@pytest.mark.parametrize("password", [None, _PWD], ids=["plain", "sealed"])
@pytest.mark.parametrize("how", ["another-file", "a-second-name", "gone"])
def test_a_part_that_is_no_longer_the_written_file_fails_the_backup(kit, tmp_path, monkeypatch, password,  # noqa: F811
                                                                    how):
    dest = tmp_path / "out"
    dest.mkdir(mode=0o700)
    if password:
        backup.write_password(password)

    def change(part: Path) -> None:
        if how == "a-second-name":
            os.link(part, tmp_path / "second-name")
            return
        part.unlink()
        if how == "another-file":
            part.write_text("theirs")

    _swapped(monkeypatch, dest, password, change)
    with pytest.raises(backup.BackupError, match="its file was replaced while it was being written"):
        backup.create(dest)
    left = sorted(dest.iterdir())      # no finished backup; a file that is not the run's stays as it was
    assert [p.suffix for p in left] == ([] if how == "gone" else [".part"])
    if how == "another-file":
        assert left[0].read_text() == "theirs"
