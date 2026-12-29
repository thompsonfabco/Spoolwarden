"""A backup run as root opens no database by name in a folder of a service account (F65, D641). The `as_root` cases
need a user namespace with a range of uids: unshare --map-root-user --map-auto."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tracemalloc
from types import SimpleNamespace
import zipfile

import pytest

from spoolwarden import backup, backup_source, config, webhooks
import test_backup

LINUX = sys.platform.startswith("linux")  # the child and the accounts are Linux ones
as_root = pytest.mark.skipif(not LINUX or os.getuid() != 0, reason="Linux, as root in a user namespace")  # the cases with accounts
not_root = pytest.mark.skipif(not LINUX or os.getuid() == 0, reason="Linux, as an ordinary user")  # the in-process case

# Made-up service accounts, by number: the namespace has no such names.
ACCOUNTS = {config.KIT_USER: 1500, "spoolwarden-inventory": 1501}
OWNER = ACCOUNTS["spoolwarden-inventory"]  # the account whose database most cases copy
OTHER = 1600  # an account that owns none of the databases

_watched: list | None = None  # where this process's opens are written down while a case watches them


def _hook(event, args):
    if _watched is not None and event in ("sqlite3.connect", "open") and isinstance(args[0], (str, bytes, os.PathLike)):
        _watched.append((event, os.fsdecode(args[0])))


sys.addaudithook(_hook)


def _make(path: Path, rows=("kept",), wal=True):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (v TEXT)")
        db.executemany("INSERT INTO t VALUES (?)", [(v,) for v in rows])
        db.commit()


def _values(path: Path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        return [row[0] for row in db.execute("SELECT v FROM t ORDER BY rowid")]


def _own(uid: int, *paths):
    for path in paths:
        os.chown(path, uid, uid, follow_symlinks=False)


def _names(*folders):
    return {str(p) for folder in folders for p in Path(folder).rglob("*")}


@pytest.fixture
def box(monkeypatch):
    """A base every account can pass through (tmp_path is root's alone), the made-up accounts, and an interpreter
    they can run (the test environment's own lies below a folder closed to them)."""
    import pwd

    base = Path(tempfile.mkdtemp(prefix="f65-"))
    try:
        base.chmod(0o755)
        monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=ACCOUNTS[name], pw_gid=ACCOUNTS[name]))
        monkeypatch.setattr(sys, "executable", os.path.join(sys.base_prefix, "bin", "python3"))
        for name in ("service", "secret", "scratch", "tmp"):
            (base / name).mkdir()
        (base / "tmp").chmod(0o1777)
        monkeypatch.setattr(backup_source, "_TMP", str(base / "tmp"))  # the child's /tmp, this case's own
        (base / "service").chmod(0o755)
        _own(OWNER, base / "service")
        (base / "secret").chmod(0o700)
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _source(box, rows=("kept",), wal=True):
    path = box / "service" / "inventory.db"
    _make(path, rows, wal)
    _own(OWNER, path)
    return path


def _look(path):
    """What root saw of the source before it asked for the copy."""
    return path.lstat()


def _take(box, path, pinned=None):
    pinned = pinned or _look(path)
    copy = box / "scratch" / "copy.db"
    backup.archive._take_copy(path, pinned, "spoolwarden-inventory", copy)
    return copy


def _watch(monkeypatch):
    opened = []  # (event, path) of this process from here on
    monkeypatch.setattr(sys.modules[__name__], "_watched", opened)
    return opened


@as_root
def test_the_watch_sees_this_process_connect(box, monkeypatch):
    opened = _watch(monkeypatch)
    _make(box / "scratch" / "seen.db")
    assert ("sqlite3.connect", str(box / "scratch" / "seen.db")) in opened


def _installed(box, monkeypatch):
    """A kit whose inventory and webhook queue lie in folders of their service accounts."""
    folders = test_backup.kit.__wrapped__(box, monkeypatch)
    native, state = folders / "native", folders / "state"
    with closing(webhooks._db()) as db, db:
        db.execute("INSERT INTO rules VALUES ('r1',1,'','','[]',1,'',0,NULL)")
    _own(OWNER, native, *native.iterdir())
    _own(ACCOUNTS[config.KIT_USER], state, webhooks._path())
    return native, state


@as_root
def test_a_whole_backup_opens_no_source_by_name_and_restores(box, monkeypatch):
    native, state = _installed(box, monkeypatch)
    # the event queued after the archive is written is not one of the backup's copies
    monkeypatch.setattr(backup.archive, "_emit_event", lambda *a: None)
    sources = (native / "inventory.db", native / "inventory-meta.db", webhooks._path())
    before = _names(native)
    opened = _watch(monkeypatch)
    archive = backup.create()
    monkeypatch.setattr(sys.modules[__name__], "_watched", None)
    assert [path for event, path in opened if event == "sqlite3.connect"]  # the scratch copies
    for source in sources:
        assert not [path for _, path in opened if str(source) in path], source
    assert _names(native) == before and not list(state.glob("webhook-delivery.sqlite3-*"))
    with closing(sqlite3.connect(native / "inventory.db")) as db, db:
        counted = db.execute("SELECT count(*) FROM spool").fetchone()[0]
        db.execute("DELETE FROM spool")
    assert backup.restore(archive, yes=True, run=test_backup.Runner()) == 0
    with closing(sqlite3.connect(native / "inventory.db")) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert counted and db.execute("SELECT count(*) FROM spool").fetchone()[0] == counted
    with closing(sqlite3.connect(webhooks._path())) as db:
        assert db.execute("SELECT id, enabled FROM rules").fetchall() == [("r1", 0)]


@as_root
def test_another_owners_database_is_refused(box, monkeypatch):
    native, _ = _installed(box, monkeypatch)
    _own(OTHER, native / "inventory.db")
    before = _names(native)
    with pytest.raises(backup.BackupError, match="owned by another user"):
        backup.create()
    assert _names(native) == before


@as_root
def test_a_writer_at_work_gives_a_whole_copy_with_the_logs_content(box):
    path = _source(box)
    stop, wrote = threading.Event(), threading.Event()
    with closing(sqlite3.connect(path, check_same_thread=False, timeout=30)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO t VALUES ('in the log')")
        writer.commit()

        def write():
            while not stop.is_set():
                writer.execute("INSERT INTO t VALUES ('later')")
                writer.commit()
                wrote.set()

        thread = threading.Thread(target=write)
        thread.start()
        try:
            assert wrote.wait(10)
            assert _values(_take(box, path))[:2] == ["kept", "in the log"]
        finally:
            stop.set()
            thread.join()
    assert _names(box / "service") == {str(path)}


_KILLED = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("PRAGMA cache_size=1")
db.execute("INSERT INTO t VALUES ('committed')")
db.commit()
if sys.argv[2] == "journal":
    db.executemany("INSERT INTO t VALUES (?)", [("x" * 2000,)] * 200)
os._exit(0)
"""  # a writer that dies: a hot log, or a hot rollback journal


@as_root
@pytest.mark.parametrize("kind", ["wal", "journal"])
def test_what_a_killed_writer_left_is_read_and_cleared(box, kind):
    path = _source(box, wal=kind == "wal")
    subprocess.run([sys.executable, "-I", "-c", _KILLED, str(path), kind], check=True, user=OWNER, group=OWNER,
                   extra_groups=[])
    assert (box / "service" / f"inventory.db-{kind}").stat().st_size
    assert _values(_take(box, path)) == ["kept", "committed"]
    assert _names(box / "service") == {str(path)}


@as_root
def test_a_wal_database_at_rest_keeps_no_file_beside_it(box):
    path = _source(box)
    assert _values(_take(box, path)) == ["kept"]
    assert _names(box / "service") == {str(path)}


@as_root
def test_a_read_only_folder_still_gives_the_copy(box):
    path = _source(box, wal=False)
    (box / "service").chmod(0o500)
    assert _values(_take(box, path)) == ["kept"]
    assert _names(box / "service") == {str(path)}


@as_root
def test_a_database_without_a_log_is_left_to_sqlite_and_its_locks(box, monkeypatch):
    path = _source(box, wal=False)
    (box / "service").chmod(0o500)  # as the nightly's unit shows another service's folder: not writable, yet in use
    _inject(monkeypatch, "        ends = [end for end in found if end != \"-shm\"]", "raise SystemExit('copied byte for byte')")
    assert _values(_take(box, path)) == ["kept"]


def _put(kind, path: Path, box: Path):
    """The statements that put `kind` in the source's place: run by the test, or inside the child."""
    moved, secret, own = f"{path}.moved", box / "secret" / "other.db", box / "own" / "other.db"
    swap = f"import os; os.rename({str(path)!r}, {moved!r}); "
    return {"link to root's": swap + f"os.symlink({str(secret)!r}, {str(path)!r})",
            "link to its own": swap + f"os.symlink({str(own)!r}, {str(path)!r})",
            "link to itself": swap + f"os.symlink({moved!r}, {str(path)!r})",
            "hard link": f"import os; os.link({str(path)!r}, {f'{path}.second'!r})",
            "another file": swap + f"os.rename({str(path.with_name('spare.db'))!r}, {str(path)!r})"}[kind]


def _others(box):
    """Databases the source's name can be pointed at."""
    _make(box / "secret" / "other.db", ["secret"])
    (box / "own").mkdir()
    (box / "own").chmod(0o755)
    _make(box / "own" / "other.db", ["not this one"])
    _own(OWNER, box / "own", box / "own" / "other.db")
    _make(box / "service" / "spare.db", ["spare"])
    _own(OWNER, box / "service" / "spare.db")


KINDS = ["link to root's", "link to its own", "link to itself", "hard link", "another file"]  # what takes its place
# Where in the child's run it happens: before this line of its code.
MOMENTS = {"before the look": "now = os.lstat", "before the open": "found = files()",
           "after the open": "            own = folder(size * pages)"}


@as_root
@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_source_swapped_during_the_child(box, monkeypatch, kind, moment):
    path = _source(box)
    _others(box)
    line = MOMENTS[moment]
    assert backup_source._COPY.count(line) == 1
    indent = line[:len(line) - len(line.lstrip())]
    monkeypatch.setattr(backup_source, "_COPY", backup_source._COPY.replace(line, f"{indent}{_put(kind, path, box)}\n{line}"))
    before = _names(box / "secret", box / "own")
    try:
        got = _values(_take(box, path))
    except backup.BackupError as exc:
        assert "\n" not in str(exc) and "no backup was written" in str(exc)
        assert moment != "after the open"  # the right file was already open
    else:
        assert got == ["kept"]
    assert _names(box / "secret", box / "own") == before
    # A source renamed while it is open keeps the -wal and -shm files made for it under its old name: nothing in them
    left = [Path(p) for p in _names(box / "service") if p.endswith(("-wal", "-shm", "-journal"))]
    assert moment == "after the open" or not left
    assert all(p.name.startswith("inventory.db-") and (p.name.endswith("-shm") or not p.stat().st_size)
               for p in left)


@as_root
@pytest.mark.parametrize("kind", KINDS)
def test_a_source_swapped_after_roots_look(box, kind):
    path = _source(box)
    _others(box)
    pinned = _look(path)
    subprocess.run([sys.executable, "-I", "-c", _put(kind, path, box)], check=True, user=OWNER, group=OWNER,
                   extra_groups=[])
    before = _names(box / "secret", box / "own", box / "service")
    with pytest.raises(backup.BackupError, match="no backup was written"):
        _take(box, path, pinned)
    assert _names(box / "secret", box / "own", box / "service") == before


@as_root
def test_the_source_folder_swapped_after_roots_look(box):
    (box / "service" / "data").mkdir()
    path = box / "service" / "data" / "inventory.db"
    _make(path)
    _own(OWNER, path.parent, path)
    (box / "secret" / "inventory.db").touch()
    pinned = _look(path)
    path.parent.rename(box / "service" / "moved")
    (box / "service" / "data").symlink_to(box / "secret")
    before = _names(box / "secret", box / "service")
    with pytest.raises(backup.BackupError, match="no backup was written"):
        _take(box, path, pinned)
    assert _names(box / "secret", box / "service") == before


@as_root
@pytest.mark.parametrize("uid,word", [(None, "is missing"), (0, "rights of root")])
def test_without_a_usable_account_nothing_is_opened(box, monkeypatch, uid, word):
    path = _source(box)
    pinned = _look(path)
    monkeypatch.setattr(config, "uid_of", lambda name: uid)
    opened = _watch(monkeypatch)
    with pytest.raises(backup.BackupError, match=word):
        _take(box, path, pinned)
    assert not [p for _, p in opened if str(path) in p]


@as_root
def test_which_folders_another_account_can_change(box):
    assert backup_source.others_can_change(box / "service")
    assert not backup_source.others_can_change(box / "secret")
    (box / "service" / "below").mkdir()
    assert backup_source.others_can_change(box / "service" / "below")  # its parent is the service's
    (box / "secret" / "link").symlink_to(box / "service" / "below")
    assert backup_source.others_can_change(box / "secret" / "link")
    (box / "secret").chmod(0o770)
    assert not backup_source.others_can_change(box / "secret")  # root's group only
    os.chown(box / "secret", 0, OTHER)
    assert backup_source.others_can_change(box / "secret")
    os.chown(box / "secret", 0, 0)
    (box / "secret").chmod(0o1777)
    assert backup_source.others_can_change(box / "secret")  # sticky keeps another's name, not this folder's new ones
    assert not backup_source.others_can_change(box / "scratch")  # below the sticky /tmp


@not_root
def test_an_ordinary_user_copies_in_this_process_with_the_logs_content(tmp_path, monkeypatch):
    path = tmp_path / "inventory.db"
    _make(path)
    monkeypatch.setattr(backup_source, "copy_as", lambda *a: pytest.fail("no child for an ordinary user"))
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO t VALUES ('in the log')")
        writer.commit()
        copy = tmp_path / "copy.db"
        backup.archive._take_copy(path, _look(path),
                                  "spoolwarden-inventory", copy)
    assert _values(copy) == ["kept", "in the log"]


@as_root
def test_the_child_has_the_service_accounts_rights_and_no_others(box, monkeypatch):
    say = "raise SystemExit(f'ran as {os.getuid()} {os.geteuid()} {os.getgid()} {os.getgroups()}')\n"  # in the child
    line = "changed = "
    monkeypatch.setattr(backup_source, "_COPY", backup_source._COPY.replace(line, "import os\n" + say + line, 1))
    with pytest.raises(backup.BackupError, match=rf"ran as {OWNER} {OWNER} {OWNER} \[\]"):
        _take(box, _source(box))


def _inject(monkeypatch, line, code):
    """`code` run by the child before `line` of its own, at that line's depth."""
    whole = f"\n{line}"  # from the line's start: a shallower line is also the end of a deeper one
    assert backup_source._COPY.count(whole) == 1, line
    indent = line[:len(line) - len(line.lstrip())]
    monkeypatch.setattr(backup_source, "_COPY", backup_source._COPY.replace(whole, f"\n{indent}{code}{whole}"))


def _leftovers(box):
    return sorted(p for place in ("tmp", "service") for p in (box / place).glob(backup_source.LEFTOVER + "*"))


@pytest.fixture
def mount():
    """Mount a small memory file system on a folder, for this case (needs a mount namespace: unshare --mount)."""
    made = []  # the folders mounted on

    def small(folder, mb):
        done = subprocess.run(["mount", "-t", "tmpfs", "-o", f"size={mb}m,mode=1777", "tmpfs", str(folder)])
        if done.returncode:
            pytest.skip("no mount namespace")
        made.append(folder)

    yield small
    for folder in reversed(made):
        subprocess.run(["umount", str(folder)], check=True)


def _big(box, monkeypatch, mount, tmp_mb, service_mb, mb=24):
    """A database of `mb` MB in a service folder of `service_mb` MB, with a child's /tmp of `tmp_mb` MB."""
    mount(box / "tmp", tmp_mb)
    mount(box / "service", service_mb)
    _own(OWNER, box / "service")
    return _source(box, rows=["x" * 1024 * 1024] * mb)


@as_root
@pytest.mark.parametrize("tmp_mb,place", [(64, "tmp"), (4, "service"), (36, "service")])  # 36: no room for the reserve
def test_the_childs_copy_goes_where_there_is_room(box, monkeypatch, mount, tmp_mb, place):
    path = _big(box, monkeypatch, mount, tmp_mb, 100)
    assert len(_values(_take(box, path))) == 24
    assert _names(box / "service") == {str(path)} and not _leftovers(box)
    _inject(monkeypatch, "            copy = os.path.join(own, \"copy.db\")", "raise SystemExit(f'in {own}')")
    (box / "scratch" / "copy.db").unlink()
    with pytest.raises(backup.BackupError, match=f"in {box / place}/"):
        _take(box, path)


@as_root
def test_no_room_in_either_place_is_one_line_before_anything_is_copied(box, monkeypatch, mount):
    path = _big(box, monkeypatch, mount, 4, 60)  # 60: the database is written through its log, 36 stay free
    _inject(monkeypatch, "    while True:", "raise SystemExit('a place was taken')")
    with pytest.raises(backup.BackupError) as told:
        _take(box, path)
    assert "no room for the copy: 41 MB free are needed in" in str(told.value) and "\n" not in str(told.value)
    assert _names(box / "service") == {str(path)} and not _leftovers(box)
    assert not (box / "scratch" / "copy.db").stat().st_size


# The child's steps at which something of its copy exists: (the source's state, the line it is stopped before).
STEPS = {
    "folder made": ("plain", "            copy = os.path.join(own, \"copy.db\")"),
    "file named": ("plain", "                    dest.execute(\"PRAGMA journal_mode=OFF\")"),
    "name gone": ("plain", "                    source.backup(dest)"),
    "copy made": ("plain", "                send(made)"),
    "bytes, folder made": ("locked", "        copy = os.path.join(own, \"copy.db\")"),
    "bytes, copied": ("locked", "        if state(files()) != state(found):"),
    "bytes, ready": ("locked", "            send(made)"),
}


def _stop_at(box, monkeypatch, mount, step, place, how):
    kind, line = STEPS[step]
    path = _big(box, monkeypatch, mount, 64 if place == "tmp" else 4, 100, mb=8)
    if kind == "locked":
        _killed_writer(path)
        _roots(Path(f"{path}-shm"))
    if how == "killed":
        _inject(monkeypatch, line, "os.kill(os.getpid(), 9)")
    else:
        _inject(monkeypatch, line, "__import__('time').sleep(60)")
    if how == "time limit":
        monkeypatch.setattr(backup_source.progress, "LIMIT_S", 3)
    return path


@as_root
@pytest.mark.parametrize("how", ["killed", "time limit", "ctrl-c"])
@pytest.mark.parametrize("place", ["tmp", "service"])
@pytest.mark.parametrize("step", STEPS)
def test_a_stopped_copy_leaves_nothing(box, monkeypatch, mount, step, place, how):
    path = _stop_at(box, monkeypatch, mount, step, place, how)

    def interrupt(*_):
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGALRM, interrupt)
    try:
        if how == "ctrl-c":
            signal.alarm(3)
        said = {"killed": "ended with status -9", "time limit": "no progress for 3 s", "ctrl-c": ""}[how]
        with pytest.raises(KeyboardInterrupt if how == "ctrl-c" else backup.BackupError, match=said):
            _take(box, path)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    # no copy in either place; a killed child may leave SQLite's own two files of the source, with nothing in the log
    assert not _leftovers(box)
    assert _names(box / "service") - {f"{path}-shm", f"{path}-wal"} == {str(path)}


@as_root
@pytest.mark.parametrize("step", ["name gone", "copy made"])
def test_the_online_copy_has_no_name_to_leave_behind(box, monkeypatch, mount, step):
    path = _stop_at(box, monkeypatch, mount, step, "tmp", "killed")
    monkeypatch.setattr(backup_source, "_COPY", backup_source._COPY.replace('["sweep"]', '["sweep"] or False')
                        .replace("shutil.rmtree(os.path.join(place, name), ignore_errors=True)", "pass"))
    with pytest.raises(backup.BackupError):
        _take(box, path)
    assert not _leftovers(box)


@as_root
def test_the_next_backup_removes_leftovers_and_keeps_a_running_childs(box):
    import fcntl

    path = _source(box)
    stale = [box / place / f"{backup_source.LEFTOVER}old" for place in ("tmp", "service")]
    running = box / "tmp" / f"{backup_source.LEFTOVER}running"
    for folder in (*stale, running):
        folder.mkdir(mode=0o700)
        (folder / "copy.db").write_bytes(b"left")
        _own(OWNER, folder, folder / "copy.db")
    held = os.open(running, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _values(_take(box, path)) == ["kept"]
    finally:
        os.close(held)
    assert _leftovers(box) == [running]


@as_root
def test_another_backups_sweep_leaves_a_childs_folder_in_use(box, monkeypatch):
    path = _source(box)
    _inject(monkeypatch, "            copy = os.path.join(own, \"copy.db\")", "__import__('time').sleep(4)")
    got = []  # what the slow copy holds, once it is made
    thread = threading.Thread(target=lambda: got.extend(_values(_take(box, path))))
    thread.start()
    try:
        for _ in range(200):
            if _leftovers(box):
                break
            thread.join(0.02)
        assert _leftovers(box)
        subprocess.run([sys.executable, "-I", "-c", backup_source._COPY, str(path), "0", "0", "x", str(box / "tmp"),
                        backup_source.LEFTOVER, "0:0:x", "sweep"], check=True, user=OWNER, group=OWNER, extra_groups=[])
        assert _leftovers(box)
    finally:
        thread.join()
    assert got == ["kept"]


@as_root
def test_a_leftover_in_the_state_folder_is_in_no_backup(box, monkeypatch):
    import fcntl

    _, state = _installed(box, monkeypatch)
    folder = state / f"{backup_source.LEFTOVER}running"
    folder.mkdir(mode=0o700)
    (folder / "copy.db").write_bytes(b"left")
    _own(ACCOUNTS[config.KIT_USER], folder, folder / "copy.db")
    held = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)  # as its child holds it, so the backup's own copy keeps it
        archive = backup.create()
    finally:
        os.close(held)
    with zipfile.ZipFile(archive) as made:
        assert not [n for n in made.namelist() if backup_source.LEFTOVER in n]


def _killed_writer(path, kind="wal"):
    subprocess.run([sys.executable, "-I", "-c", _KILLED, str(path), kind], check=True, user=OWNER, group=OWNER,
                   extra_groups=[])


def _roots(*paths):
    for path in paths:
        os.chown(path, 0, 0)
        path.chmod(0o600)


@as_root
@pytest.mark.parametrize("case", ["ro folder, at rest", "ro folder, log", "ro folder, log and index", "root's database",
                                  "root's log and index", "root's index", "root's journal"])
def test_what_root_could_copy_is_still_copied(box, case):
    path = _source(box, wal=case != "root's journal")
    log, index = Path(f"{path}-wal"), Path(f"{path}-shm")
    rows = ["kept"]
    if case not in ("ro folder, at rest", "root's database"):
        _killed_writer(path, "journal" if case == "root's journal" else "wal")
        rows.append("committed")
    if case.startswith("ro folder"):
        if case == "ro folder, log":
            index.unlink()
        (box / "service").chmod(0o500)
    elif case == "root's database":
        _roots(path)
    elif case == "root's log and index":
        _roots(log, index)
    elif case == "root's index":
        _roots(index)
    else:
        _roots(Path(f"{path}-journal"))
    before = path.read_bytes()
    assert _values(_take(box, path)) == rows
    assert not _leftovers(box)
    if case != "ro folder, log and index":  # SQLite itself reads that one, and may move the log into the database
        assert path.read_bytes() == before


@as_root
@pytest.mark.parametrize("end,owner,mode", [("", OTHER, 0o600), ("", OWNER, 0), ("-wal", OTHER, 0o600),
                                            ("", 0, 0o620)])
def test_a_file_the_account_may_not_read_is_named_in_one_line(box, end, owner, mode):
    path = _source(box)
    _killed_writer(path)
    at_fault = Path(f"{path}{end}")
    os.chown(at_fault, owner, 0)
    at_fault.chmod(mode)
    with pytest.raises(backup.BackupError) as told:
        _take(box, path)
    assert f"{at_fault} cannot be read; it should belong to spoolwarden-inventory, mode 0600" in str(told.value)
    assert "\n" not in str(told.value) and not _leftovers(box)


@as_root
def test_a_log_that_cannot_go_into_the_byte_copy_is_refused(box, monkeypatch, mount):
    mount(box / "tmp", 64)
    path = _source(box)
    grow = ("import os, sqlite3, sys\ndb = sqlite3.connect(sys.argv[1])\ndb.execute('PRAGMA wal_autocheckpoint=0')\n"
            "db.executemany('INSERT INTO t VALUES (?)', [('x' * 1048576,)] * 8)\ndb.commit()\nos._exit(0)")
    subprocess.run([sys.executable, "-I", "-c", grow, str(path)], check=True, user=OWNER, group=OWNER, extra_groups=[])
    Path(f"{path}-shm").unlink()
    (box / "service").chmod(0o500)
    fill = ("os.posix_fallocate(os.open(os.path.join(own, 'fill'), os.O_CREAT | os.O_WRONLY), 0, "
            "os.statvfs(own).f_bavail * os.statvfs(own).f_frsize)")  # the place filled up by someone else
    _inject(monkeypatch, "            dest.execute(\"PRAGMA wal_checkpoint(TRUNCATE)\")  # a failure here is reported; "
            "one at close is not", fill)
    with pytest.raises(backup.BackupError, match="full"):
        _take(box, path)
    assert not _leftovers(box)


@as_root
def test_a_change_during_a_byte_copy_is_refused(box, monkeypatch):
    path = _source(box)
    (box / "service").chmod(0o500)
    _inject(monkeypatch, "        if state(files()) != state(found):", "os.utime(path, (1, 1))")
    with pytest.raises(backup.BackupError, match="changed while it was being copied"):
        _take(box, path)
    assert not _leftovers(box)


@as_root
def test_the_child_takes_nothing_from_roots_environment(box, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_F65_MARK", "1")
    _inject(monkeypatch, "def sweep():", "raise SystemExit(f'{sys.flags.isolated} {sorted(os.environ)}')")
    with pytest.raises(backup.BackupError) as told:
        _take(box, _source(box))
    assert "(1 [" in str(told.value) and "SPOOLWARDEN_F65_MARK" not in str(told.value) and "HOME" not in str(told.value)


def _interrupted(box, path, after):
    """Take a copy with a Ctrl-C `after` seconds; True when it came before the copy was made."""
    def interrupt(*_):
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, after)
        _take(box, path)
    except KeyboardInterrupt:
        return True
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    return False


@as_root
def test_ctrl_c_waits_for_the_childs_end_before_the_removal(box, monkeypatch):
    path = _source(box)
    _inject(monkeypatch, "            copy = os.path.join(own, \"copy.db\")", "__import__('time').sleep(60)")
    real = subprocess.Popen.kill  # a child that takes a while to be gone, as one with much to give back
    monkeypatch.setattr(subprocess.Popen, "kill", lambda child: threading.Timer(1, real, [child]).start())
    assert _interrupted(box, path, 1)
    assert not _leftovers(box)


@as_root
def test_ctrl_c_while_the_child_really_copies_leaves_nothing(box):
    path = _source(box, rows=["x" * 1024 * 1024] * 96)
    _killed_writer(path)
    _roots(Path(f"{path}-shm"))  # copied byte for byte, so the folder holds a named file
    cut = 0  # tries in which Ctrl-C came before the copy was made
    for moment in range(1, 25):
        cut += _interrupted(box, path, moment * 0.04)
        end = time.monotonic() + 10     # a child stopped at its first step clears its folder just after
        while _leftovers(box) and time.monotonic() < end:
            time.sleep(0.05)
        assert not _leftovers(box), moment
        (box / "scratch" / "copy.db").unlink(missing_ok=True)
    assert cut > 3


MARK = b"f65-roots-own-bytes"  # what the planted file of root's holds

# run by the child at a step of its own: everything it has open or can open, but never more than it may
_SCAN = ("[raise_(p) for p in __import__('glob').glob('/proc/self/fd/*') + __import__('glob').glob(tmp + '/**', "
         "recursive=True) + __import__('glob').glob(beside + '/**', recursive=True) if readable(p)]")
# what the scan needs, put before the child's first own name
_SCAN_DEFS = """def raise_(p):
    raise SystemExit('read ' + p)
def readable(p):
    try:
        number = p.rpartition("/")[2]  # an open descriptor is read as it is: its file may not be opened anew
        fd = os.dup(int(number)) if p.startswith("/proc/") else os.open(p, os.O_RDONLY | os.O_NONBLOCK)
        try:
            return stat.S_ISREG(os.fstat(fd).st_mode) and %r in os.pread(fd, 1 << 20, 0)
        finally:
            os.close(fd)
    except OSError:
        return False
""" % MARK


@as_root
@pytest.mark.parametrize("end", ["", "-wal", "-journal", "-shm"])
def test_the_account_reads_no_byte_of_a_file_of_roots_under_a_name_of_the_set(box, monkeypatch, end):
    path = _source(box)
    planted = Path(f"{path}{end}")
    if end:
        planted.write_bytes(MARK * 200)
    else:
        planted.unlink()
        _make(planted, [MARK.decode()])
    _roots(planted)
    line = "changed = "
    monkeypatch.setattr(backup_source, "_COPY", backup_source._COPY.replace(line, _SCAN_DEFS + line, 1))
    for step in ("found = files()", "    if own:"):
        _inject(monkeypatch, step, _SCAN)
    seen = []  # files of the two places that the account could read, at each of root's copies
    real = shutil.copyfileobj

    def watched(*args):
        real(*args)
        for found in (*(box / "tmp").rglob("*"), *(box / "service").rglob("*")):
            if found.is_file() and MARK in found.read_bytes():
                got = found.stat()
                if got.st_uid or got.st_mode & 0o077:
                    seen.append(found)

    monkeypatch.setattr(backup_source.shutil, "copyfileobj", watched)
    assert _values(_take(box, path)) == ([MARK.decode()] if not end else ["kept"])
    assert not seen and not _leftovers(box)


@as_root
def test_a_journal_that_names_a_second_journal_is_not_recovered_as_root(box):
    path = _source(box, wal=False)
    _roots(path)
    Path(f"{path}-journal").write_bytes(b"x" * 512 + bytes.fromhex("d9d505f920a163d7"))
    _own(OWNER, Path(f"{path}-journal"))
    with pytest.raises(backup.BackupError, match="names a second journal"):
        _take(box, path)


@as_root
def test_roots_own_database_is_backed_up_by_command_page_job_and_nightly(box, monkeypatch):
    native, _ = _installed(box, monkeypatch)
    monkeypatch.setattr(backup.archive, "_emit_event", lambda *a: None)
    _roots(native / "inventory.db")
    with closing(sqlite3.connect(native / "inventory.db")) as db:
        counted = db.execute("SELECT count(*) FROM spool").fetchone()[0]
    night = box / "scratch" / "night.tar.gz"
    night.touch()
    backup.archive.nightly_tar(night, box / "scratch")
    made = [backup.create(), backup.create(step=lambda text: None, actor="page")]
    held = []  # the inventory database out of each archive
    for archive in made:
        with zipfile.ZipFile(archive) as z:
            held.append(z.read(backup.archive.NATIVE_MEMBER))
    with tarfile.open(night) as tar:
        held.append(tar.extractfile(backup.archive.NATIVE_MEMBER).read())
    for number, content in enumerate(held):
        out = box / "scratch" / f"held-{number}.db"
        out.write_bytes(content)
        with closing(sqlite3.connect(out)) as db:
            assert counted and db.execute("SELECT count(*) FROM spool").fetchone()[0] == counted


@as_root
@pytest.mark.parametrize("case", ["one disk", "backups' disk", "root's database"])
def test_too_little_room_is_the_plain_line_first_and_no_write_is_lost(box, monkeypatch, mount, case):
    mount(box / "tmp", 4)
    if case == "one disk":  # database and backups: 44 MB stay free, the two copies need 56
        mount(box / "service", 64)
        disk, kept = box / "service", box / "service" / "backups"
        _own(OWNER, disk)
        path = _source(box, rows=["x" * 1024 * 1024] * 20)
        kept.mkdir(mode=0o700)
    else:  # the backups' own disk holds less than the database and the reserve
        path = _source(box, rows=["x" * 1024 * 1024] * 20)
        mount(box / "scratch", 30)
        disk = kept = box / "scratch"
        if case == "root's database":
            _roots(path)
    hub, stop, failed, wrote = disk / "hub.db", threading.Event(), [], threading.Event()
    _make(hub)

    def write():
        with closing(sqlite3.connect(hub, timeout=30)) as db:
            while not stop.is_set():
                try:
                    with db:
                        db.execute("INSERT INTO t VALUES (?)", ("y" * 4096,))
                        db.execute("DELETE FROM t")
                except sqlite3.Error as exc:
                    failed.append(str(exc))
                wrote.set()

    thread = threading.Thread(target=write)
    thread.start()
    try:
        assert wrote.wait(10)
        with pytest.raises(backup.BackupError, match=r"no room for the copy: \d+ MB free are needed in") as told:
            backup.archive._take_copy(path, _look(path), "spoolwarden-inventory", kept / "copy.db")
        assert "\n" not in str(told.value)
    finally:
        stop.set()
        thread.join()
    assert not failed and not _leftovers(box)
    assert not (kept / "copy.db").exists() or not (kept / "copy.db").stat().st_size


def _live(box):
    """A database in use that is root's, so root copies the set itself; and the open writer."""
    path = _source(box)
    writer = sqlite3.connect(path, check_same_thread=False)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO t VALUES ('in the log')")
    writer.commit()
    _own(OWNER, Path(f"{path}-wal"))
    _roots(path)
    return path, writer


def _at_each_copy(monkeypatch, before):
    """`before()` run ahead of each file root copies itself; the bytes each copy took are written down."""
    took = []  # size of each copy
    real = shutil.copyfileobj

    def copy(source, out, *rest):
        before()
        real(source, out, *rest)
        took.append(out.tell())

    monkeypatch.setattr(backup_source.shutil, "copyfileobj", copy)
    return took


@as_root
def test_a_log_that_grows_under_roots_copy_still_gives_a_whole_copy(box, monkeypatch):
    path, writer = _live(box)
    rows = ["later"]  # committed once, during the first copy

    def commit():
        if rows:
            writer.execute("INSERT INTO t VALUES (?)", (rows.pop(),))
            writer.commit()

    _at_each_copy(monkeypatch, commit)
    with closing(writer):
        assert _values(_take(box, path)) == ["kept", "in the log", "later"]


@as_root
def test_a_log_without_end_is_copied_to_the_size_seen_and_refused(box, monkeypatch):
    path, writer = _live(box)
    log = Path(f"{path}-wal")
    seen = []  # the log's size before it grows, at each of its copies
    turn = []  # one item for each file copied: the database, then its log

    def grow():
        turn.append(None)
        if not len(turn) % 2:
            seen.append(log.stat().st_size)
            with log.open("ab") as more:
                more.write(b"x" * (1 << 20))

    took = _at_each_copy(monkeypatch, grow)
    monkeypatch.setattr(backup_source, "_LOOK_WAIT_S", 0)
    with closing(writer), pytest.raises(backup.BackupError) as told:
        _take(box, path)
    assert "changed while it was being copied" in str(told.value) and "\n" not in str(told.value)
    assert len(seen) == backup_source._LOOKS and took[1::2] == seen
    assert not list((box / "scratch").iterdir())


@as_root
@pytest.mark.parametrize("instead", ["another log", "nothing"])
def test_a_log_swapped_for_one_open_and_given_back_loses_no_rows(box, monkeypatch, instead):
    path, writer = _live(box)
    log, aside = Path(f"{path}-wal"), box / "secret" / "true-log"
    real = backup_source.bio.open_read_at
    swapped = []  # filled at the one swap

    def open_read_at(folder, name, where):
        if not name.endswith("-wal") or swapped:
            return real(folder, name, where)
        swapped.append(name)
        os.rename(log, aside)
        try:
            if instead == "another log":
                log.write_bytes(b"")
                _own(OWNER, log)
            return real(folder, name, where)
        finally:
            os.replace(aside, log)

    monkeypatch.setattr(backup_source.bio, "open_read_at", open_read_at)
    with closing(writer):
        assert _values(_take(box, path)) == ["kept", "in the log"]
    assert swapped


@as_root
def test_a_large_journal_is_not_held_in_memory(box):
    path = _source(box, wal=False)
    _roots(path)
    journal = Path(f"{path}-journal")
    with journal.open("wb") as out:
        out.truncate(64 << 20)
    _own(OWNER, journal)
    tracemalloc.start()
    try:
        _take(box, path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 << 20
