"""F47, third round: the discard command reads its SQLite stores through the checked folder, and the database copies
end with a named refusal."""
from __future__ import annotations

import errno
import io
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from spoolwarden import hostlayout, inventory_meta
from spoolwarden.enterprise.store import conversion_freeze, damaged_discard as dd
from spoolwarden.import_adapters import core

pytestmark = pytest.mark.skipif(os.name == "nt", reason="folder descriptors and record locks are POSIX")   # every test here

AS_ROOT = os.name != "nt" and os.geteuid() == 0     # root's listing runs in a process of its own
SECRET = "outside-secret"       # a key only the database outside the source folders holds
HOLD = ("import fcntl, sys, time\n"
        "f = open(sys.argv[1], 'r+b')\n"
        "fcntl.lockf(f, fcntl.LOCK_EX, int(sys.argv[3]), int(sys.argv[2]))\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n")     # another process holding some of SQLite's lock bytes


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    (tmp_path / "inventory").mkdir()
    (tmp_path / "outside").mkdir()
    monkeypatch.setattr(dd, "KEEP", tmp_path / "kept")
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: False)
    if os.name != "nt" and os.geteuid() == 0:       # who reads below a folder of root's: the Hub's account
        monkeypatch.setattr(hostlayout, "HUB_USER", "nobody")
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory",
                       tmp_path / "backups")


def _make(path, code: str, key: str) -> None:
    """A store of `code` with one damaged record named `key`."""
    with closing(sqlite3.connect(path)) as db, db:
        if code == "M19":
            db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
            db.execute("INSERT INTO preferences VALUES ('who', ?, 'not json')", (key,))
        else:
            for statement in inventory_meta._SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
            db.execute("INSERT INTO setting VALUES (?, ?)", (key, b"\x00"))
            db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")


def _hand_over(path, tmp) -> None:
    """The store and its folder to an unprivileged user who passes through to them."""
    for folder in (tmp, *tmp.parents):
        if folder.stat().st_uid == 0 and not folder.stat().st_mode & 0o001:
            folder.chmod(folder.stat().st_mode | 0o011)
    for name in (path, path.parent):
        os.chown(name, 65534, 65534)


def _stores(source, tmp_path, code: str):
    """(the store of `code`, a database of the same kind outside the source folders)."""
    path = dd._file(source, code)
    outside = tmp_path / "outside" / path.name
    _make(path, code, "inside")
    _make(outside, code, SECRET)
    if os.name == "posix" and os.geteuid() == 0:       # as root the folder's owner does the work (D594)
        _hand_over(path, tmp_path)
    return path, outside


def _link(path, outside) -> None:
    path.unlink()
    path.symlink_to(outside)


def _second_name(path, outside) -> None:
    path.unlink()
    os.link(outside, path)


PLANTS = pytest.mark.parametrize("plant", [_link, _second_name], ids=["link", "second name"])   # ways to stand another file there
STORES = pytest.mark.parametrize("code", ["M19", "I02"])   # the two SQLite stores


def _list_here(source, code: str) -> None:
    """The list of one store in this process, where a test's hooks are: as root, what the process root starts runs."""
    path = dd._file(source, code)
    dd._plans_here(source, code, path, dd._copy_image if AS_ROOT else None)


def _why(call, path) -> str:
    """The refusal of `call`: raised, or for a listing the one line of the store `path`, which is not looked into (D633)."""
    try:
        found = call()
    except dd.Refused as refused:
        return str(refused)
    plan = next(p for p in found if p.path == path)
    assert plan.unread and not plan.records
    return plan.blocked[0]


def _refused(call, path) -> None:
    said = _why(call, path)
    assert str(path) in said and SECRET not in said


@STORES
@PLANTS
def test_the_list_reads_no_outside_database(source, tmp_path, code, plant):
    path, outside = _stores(source, tmp_path, code)
    plant(path, outside)
    if plant is _second_name:
        plan, = dd.survey(source)
        assert not plan.records and "has a second name" in plan.fix and SECRET not in str(plan.shown) + plan.fix
        return
    plan, = dd.survey(source)       # a link that stands there already: listed, with nothing to remove
    assert not plan.records and plan.blocked and SECRET not in str(plan.shown)


@STORES
@PLANTS
def test_a_store_swapped_between_its_check_and_its_read_is_not_followed(source, tmp_path, monkeypatch, code, plant):
    path, outside = _stores(source, tmp_path, code)
    name = "_copy_image" if AS_ROOT else "_image"       # root's listing reads in its process, the Hub's here
    real = getattr(dd, name)

    def swapped(*args):
        plant(path, outside)
        return real(*args)

    monkeypatch.setattr(dd, name, swapped)
    _refused(lambda: _list_here(source, code), path)


@STORES
@PLANTS
def test_the_removal_reads_no_store_swapped_after_roots_check(source, tmp_path, monkeypatch, code, plant):
    path, outside = _stores(source, tmp_path, code)
    outside.write_bytes(path.read_bytes())      # the same records: only the way it is reached tells them apart
    plan, = dd.survey(source)
    before = outside.read_bytes()
    real = dd._as_owner

    def swapped(*args):             # called after root's look at the file, before the removal's process starts
        plant(path, outside)
        return real(*args)

    monkeypatch.setattr(dd, "_as_owner", swapped)
    with pytest.raises(dd.Refused, match="cannot be read: a "):
        dd.discard(plan, source)
    assert outside.read_bytes() == before and not dd.KEEP.exists()


@STORES
def test_the_removal_stops_when_sqlite_opens_other_bytes_than_the_checked_ones(source, tmp_path, monkeypatch, code):
    path, outside = _stores(source, tmp_path, code)
    plan, = dd.survey(source)
    before, real = outside.read_bytes(), dd._sqlite

    def swapped(name, *, write):
        if write:
            _link(path, outside)    # after the checked read, before SQLite opens the name
        return real(name, write=write)

    monkeypatch.setattr(dd, "_sqlite", swapped)
    request = {"code": code, "path": str(path), "shown": plan.shown, "source": dd._folders(source)}
    with pytest.raises(dd.Refused, match="changed while it was read"):
        dd._remove_in_child(request, io.BytesIO(), io.BytesIO())
    assert outside.read_bytes() == before


def _holder(path, start: int, length: int) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", HOLD, str(path), str(start), str(length)], stdout=subprocess.PIPE)
    assert proc.stdout.readline() == b"held\n"
    return proc


def _end(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait()
    proc.stdout.close()


def test_a_store_a_writer_is_changing_is_not_copied(source, tmp_path):
    path, _outside = _stores(source, tmp_path, "M19")
    proc = _holder(path, dd.SHARED_FIRST, dd.SHARED_SIZE)
    try:
        plan, = dd.survey(source)
        assert plan.unread and not plan.records and "the Hub is writing" in plan.blocked[0]
    finally:
        _end(proc)


def test_the_journal_of_a_write_going_on_is_not_taken_for_a_left_one(source, tmp_path):
    path, _outside = _stores(source, tmp_path, "M19")
    whole = path.read_bytes()
    subprocess.run([sys.executable, "-c",
                    "import os, sqlite3, sys\n"
                    "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
                    "db.execute('PRAGMA cache_size=1')\n"
                    "db.execute('BEGIN')\n"
                    "db.executemany('INSERT INTO preferences VALUES (?, ?, ?)',\n"
                    "               [('w', str(n), ' ' * 900) for n in range(200)])\n"
                    "db.execute(\"UPDATE preferences SET data = 'x'\")\n"
                    "os._exit(0)\n", str(path)], check=True, timeout=60)
    assert os.path.getsize(f"{path}-journal") > 0
    path.write_bytes(whole)         # the file a writer that has not yet written to it leaves
    plan, = dd.survey(source)
    assert plan.unfinished          # with no writer the journal is one a power cut left
    proc = _holder(path, dd.RESERVED_BYTE, 1)
    try:
        plan, = dd.survey(source)
        assert not plan.unfinished and len(plan.records) == 1
    finally:
        _end(proc)


def test_the_copy_the_reader_reads_lies_with_the_backups(source, tmp_path, monkeypatch):
    _stores(source, tmp_path, "M19")
    read, folders = dd._read, []      # the folders the reader was given

    def seen(given, code, **kwargs):
        folders.append(given.state)
        return read(given, code, **kwargs)

    monkeypatch.setattr(dd, "_read", seen)
    _list_here(source, "M19")
    copies = [f for f in folders if f.name.startswith(core.SCRATCH)]
    assert copies and all(f.parent == source.backups for f in copies)
    assert not list(source.backups.iterdir())


# ---- the scratch folder

def _no_locks(monkeypatch) -> None:
    import fcntl

    def refuse(*_args):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", refuse)


def _other_owner(monkeypatch) -> None:
    uid = os.geteuid()
    monkeypatch.setattr(core.os, "geteuid", lambda: uid + 1)


@pytest.mark.parametrize("disk", [_no_locks, _other_owner], ids=["no locks", "another owner"])
def test_a_folder_that_cannot_be_locked_is_refused_after_a_few_tries(source, monkeypatch, disk):
    disk(monkeypatch)
    real, made = core.tempfile.mkdtemp, []      # the folders made

    def mkdtemp(**kwargs):
        assert len(made) < 10, "no end of new folders"
        made.append(real(**kwargs))
        return made[-1]

    monkeypatch.setattr(core.tempfile, "mkdtemp", mkdtemp)
    with pytest.raises(core.CopyFailed) as refused:
        with core.scratch(source.state / "a.db", source.backups):
            pass
    assert len(made) == 3 and not list(source.backups.iterdir())
    assert str(source.backups) in str(refused.value) and str(source.backups) in refused.value.advice


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root enters a closed folder")
def test_a_backups_folder_below_a_closed_folder_sends_the_copy_to_disk(tmp_path, monkeypatch):
    closed, disk = tmp_path / "closed", tmp_path / "disk"
    (closed / "backups").mkdir(parents=True)
    disk.mkdir()
    monkeypatch.setattr(core, "DISK_TMP", disk)
    closed.chmod(0)
    try:
        with core.scratch(tmp_path / "a.db", closed / "backups") as folder:
            assert folder.parent == disk
    finally:
        closed.chmod(0o700)


def test_a_read_error_of_the_source_names_the_source(source, monkeypatch):
    path = source.state / "a.db"
    path.write_bytes(b"bytes")

    class Bad(io.BytesIO):
        def read(self, *_args):
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(core, "open_binary", lambda _path: Bad())
    with core.anchored(source), pytest.raises(core.Unreadable, match="could not be read") as refused:
        with core.database_file(path):
            pass
    assert str(path) in str(refused.value) and not list(source.backups.iterdir())
