"""A backup run as root opens no database by name in a folder of a service account (F65, D641). The `as_root` cases
need a user namespace with a range of uids: unshare --map-root-user --map-auto."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace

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
        for name in ("service", "secret", "scratch"):
            (base / name).mkdir()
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
MOMENTS = {"before the look": "now = os.lstat", "before the open": "own = tempfile.mkdtemp",
           "after the open": "        with closing(sqlite3.connect(copy))"}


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
