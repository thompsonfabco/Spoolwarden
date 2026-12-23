"""F47, fourth round (D594): as root a process of its own lists and cleans the SQLite stores, the removal works on the
file it checked, and a process that does not end or does not answer is named."""
from __future__ import annotations

import errno
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import hostlayout, inventory_meta, safe_fs
from spoolwarden.enterprise.store import conversion_freeze, conversion_replay as replay, damaged_discard as dd
from spoolwarden.import_adapters import core

pytestmark = pytest.mark.skipif(os.name == "nt", reason="folder descriptors and record locks are POSIX")   # every test here
needs_root = pytest.mark.skipif(not (os.name == "posix" and os.geteuid() == 0), reason="needs root")    # real users

_SERVICE = 65534        # the folder's owner in the root tests
_OTHER = 1              # a third user
STORES = pytest.mark.parametrize("code", ["M19", "I02"])   # the two SQLite stores
not_root = pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="what a process that is not root does")  # own


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    (tmp_path / "inventory").mkdir()
    monkeypatch.setattr(dd, "KEEP", tmp_path / "kept")
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: False)
    if os.name != "nt" and os.geteuid() == 0:       # who reads below a folder of root's: the Hub's account
        monkeypatch.setattr(hostlayout, "HUB_USER", "nobody")
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory",
                       tmp_path / "backups")


def _make(path, code: str) -> None:
    """A store of `code` with one damaged record among sound ones."""
    with closing(sqlite3.connect(path)) as db, db:
        if code == "M19":
            db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
            db.execute("INSERT INTO preferences VALUES ('who', 'bad', 'not json')")
            db.executemany("INSERT INTO preferences VALUES ('w', ?, ?)",
                           [(f"{n:03}", '{"favorites": [], "searches": {}}') for n in range(50)])
        else:
            for statement in inventory_meta._SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
            db.execute("INSERT INTO setting VALUES ('bad', ?)", (b"\x00",))
            db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")


def _reach(tmp: Path) -> None:
    """As root: the service user can run this Python and passes through to the folders below `tmp`."""
    try:
        subprocess.run([sys.executable, "-I", "-c", "import sqlite3"], user=_SERVICE, group=_SERVICE, extra_groups=[],
                       cwd="/", check=True, capture_output=True,
                       env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    except (OSError, subprocess.SubprocessError):
        pytest.skip("this Python cannot be run by the unprivileged user")
    for folder in (tmp, *tmp.parents):
        if folder.stat().st_uid == 0 and not folder.stat().st_mode & 0o001:
            folder.chmod(folder.stat().st_mode | 0o011)


def _store(source, code: str) -> Path:
    """The store of `code`; as root, it and its folder are the service user's."""
    path = dd._file(source, code)
    _make(path, code)
    if os.geteuid() == 0:
        _reach(path.parent)
        for name in (path, path.parent):
            os.chown(name, _SERVICE, _SERVICE)
    return path


def _dump(path) -> set[str]:
    with closing(sqlite3.connect(path)) as db:
        return set(db.iterdump())


def _apart(monkeypatch) -> None:
    """The listing in a process of its own, as this test's user."""
    monkeypatch.setattr(dd, "_apart", lambda path: True)


def _why(call, path) -> str:
    """The refusal of `call`: raised, or for a listing the one line of the store `path`, which is not looked into (D633)."""
    try:
        found = call()
    except dd.Refused as refused:
        return str(refused)
    plan = next(p for p in found if p.path == path)
    assert plan.unread and not plan.records
    return plan.blocked[0]


def _as_root(monkeypatch) -> None:
    """Root's choices without root: the process of its own runs as this test's user."""
    monkeypatch.setattr(safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(replay, "_identity", lambda live, path: None)


def _no_database_here(monkeypatch) -> None:
    real = sqlite3.connect

    def memory_only(target, *args, **kwargs):
        assert target == ":memory:", f"this process opened {target}"
        return real(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", memory_only)


# ---- as root

@not_root
@STORES
def test_as_root_the_list_opens_no_store_here(source, monkeypatch, code):
    path = _store(source, code)
    _as_root(monkeypatch)
    _no_database_here(monkeypatch)
    plan, = dd.survey(source)
    assert plan.path == path and len(plan.records) == 1 and not plan.blocked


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


def _left_behind(path: Path, mode: str, victim: Path) -> None:
    """Leave beside the store what a writer that was stopped leaves: a write-ahead log, or a rollback journal that
    names `victim`."""
    seed = path.with_name("seed.db")
    shutil.copyfile(path, seed)
    with closing(sqlite3.connect(seed, isolation_level=None)) as db:
        db.execute("PRAGMA cache_size=1")
        if mode == "wal":
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE preferences SET data = data WHERE scope = 'w'")
        else:
            db.execute("BEGIN")
            db.execute("UPDATE preferences SET data = data || ? WHERE scope = 'w'", (" " * 900,))
        for suffix in ("", "-wal" if mode == "wal" else "-journal"):
            shutil.copyfile(f"{seed}{suffix}", f"{path}{suffix}")
    for left in path.parent.glob("seed.db*"):
        left.unlink()
    if mode == "journal":
        name = os.fsencode(victim)      # a super-journal record (pager.c writeSuperJournal)
        with open(f"{path}-journal", "ab") as out:
            out.write(b"\0" * (-out.tell() % 512))
            out.write((0x40000000 // 4096 + 1).to_bytes(4, "big") + name + len(name).to_bytes(4, "big")
                      + (sum(name) & 0xffffffff).to_bytes(4, "big") + bytes.fromhex("d9d505f920a163d7"))


@needs_root
@pytest.mark.parametrize("mode", ["wal", "journal"])
@pytest.mark.parametrize("owner", [0, _SERVICE, _OTHER], ids=["root", "service", "other"])
def test_root_has_the_folders_owner_list_and_remove(source, tmp_path, monkeypatch, victim, owner, mode):
    path = _store(source, "M19")
    _left_behind(path, mode, victim)
    for name in (path, *path.parent.glob(f"{path.name}-*")):
        os.chown(name, owner, owner)
        name.chmod(0o644)
    os.chown(path.parent, _SERVICE, _SERVICE)
    real, users = subprocess.Popen, []      # the user of each process made

    def popen(argv, **kwargs):
        users.append(kwargs.get("user"))
        return real(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    _no_database_here(monkeypatch)
    try:
        for plan in dd.survey(source):
            if plan.records and not plan.blocked:
                dd.discard(plan, source)
    except dd.Refused as refused:
        assert str(path) in str(refused)
    assert users and set(users) == {_SERVICE}
    assert victim.read_text() == "precious\n"


@needs_root
def test_a_root_folders_store_is_read_as_the_hub_account(source, tmp_path, monkeypatch):
    path = _store(source, "M19")
    os.chown(path.parent, 0, 0)
    monkeypatch.setattr(hostlayout, "HUB_USER", "nobody")
    assert dd._as_owner(source, path)["user"] == _SERVICE
    monkeypatch.setattr(hostlayout, "HUB_USER", "no-such-account")
    with pytest.raises(dd.Refused, match="no-such-account"):
        dd._as_owner(source, path)


# ---- the removal and the file it checked

@STORES
def test_only_the_shown_records_are_gone(source, code):
    path = _store(source, code)
    before = _dump(path)
    plan, = dd.survey(source)
    dd.discard(plan, source)
    after = _dump(path)
    assert not after - before and len(before - after) == 1 and "'bad'" in (before - after).pop()


def _copy_over(path: Path) -> Path:
    """Put an exact copy of the store in its place; a second name of the file that was there."""
    aside = path.with_name("aside")
    os.link(path, aside)
    copy = path.with_name("copy")
    shutil.copyfile(path, copy)
    os.chown(copy, path.stat().st_uid, path.stat().st_gid)
    os.replace(copy, path)
    return aside


@STORES
def test_a_store_replaced_before_the_copy_is_left_alone(source, monkeypatch, code):
    path = _store(source, code)
    before = _dump(path)
    plan, = dd.survey(source)
    real = dd._keep

    def swapped(*args):         # the removal's process holds its lock and waits for root's word
        _copy_over(path).unlink()
        return real(*args)

    monkeypatch.setattr(dd, "_keep", swapped)
    with pytest.raises(dd.Refused, match="changed while it was read"):
        dd.discard(plan, source)
    assert _dump(path) == before


@STORES
def test_a_store_replaced_after_the_removal_is_not_a_success(source, monkeypatch, code):
    path = _store(source, code)
    plan, = dd.survey(source)
    real, answers = dd._answer, []

    def swapped(*args):
        answers.append(real(*args))
        if len(answers) == 2:       # the removal said it is done
            _copy_over(path).unlink()
        return answers[-1]

    monkeypatch.setattr(dd, "_answer", swapped)
    with pytest.raises(dd.Refused, match="was replaced during the removal"):
        dd.discard(plan, source)


@STORES
def test_a_removal_that_reached_another_file_is_not_a_success(source, tmp_path, monkeypatch, code):
    """SQLite opens a byte-identical copy that stands at the name only for that moment."""
    path = _store(source, code)
    plan, = dd.survey(source)
    before, real = path.read_bytes(), dd._sqlite
    copy, aside = tmp_path / "copy", tmp_path / "aside"
    shutil.copyfile(path, copy)

    def swapped(name, *, write):
        if not write:
            return real(name, write=write)
        os.rename(path, aside)
        os.symlink(copy, path)
        db = real(name, write=write)
        os.remove(path)
        os.rename(aside, path)
        return db

    monkeypatch.setattr(dd, "_sqlite", swapped)
    request = {"code": code, "path": str(path), "shown": json.loads(json.dumps(plan.shown)), "source": dd._folders(source)}
    kept = io.BytesIO(b'{"kept": "there", "size": 0}\n')
    with pytest.raises(dd.Refused, match="not reported as done"):
        dd._remove_in_child(request, kept, io.BytesIO())
    assert path.read_bytes() == before


def test_the_copy_is_asked_for_only_while_the_checked_file_is_being_written(source):
    path = _store(source, "M19")
    with open(path, "rb") as held:
        with pytest.raises(dd.Refused, match="was replaced while it was read"):
            dd._written(held, path)
        writer = subprocess.Popen([sys.executable, "-c",
                                   "import sqlite3, sys, time\n"
                                   "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
                                   "db.execute('BEGIN IMMEDIATE')\n"
                                   "print('held', flush=True)\n"
                                   "time.sleep(60)\n", str(path)], stdout=subprocess.PIPE)
        try:
            assert writer.stdout.readline() == b"held\n"
            dd._written(held, path)
        finally:
            writer.kill()
            writer.wait()
            writer.stdout.close()


def test_a_store_written_all_the_time_is_cleaned_or_says_try_again(source):
    path = _store(source, "M19")
    writer = subprocess.Popen([sys.executable, "-c",
                               "import sqlite3, sys, time\n"
                               "db = sqlite3.connect(sys.argv[1], timeout=30, isolation_level=None)\n"
                               "n = 0\n"
                               "while True:\n"
                               "    n += 1\n"
                               "    db.execute('UPDATE preferences SET data = ? WHERE authority = ?',\n"
                               "               ('{\"favorites\": [], \"searches\": {}}' + ' ' * (n % 7), '000'))\n"
                               "    if n == 1: print('going', flush=True)\n"
                               "    time.sleep(0.001)\n", str(path)], stdout=subprocess.PIPE)
    try:
        assert writer.stdout.readline() == b"going\n"
        for _ in range(5):
            try:
                plan, = dd.survey(source)
                dd.discard(plan, source)
            except dd.Refused as refused:
                assert "try again" in str(refused)
                continue
            with closing(sqlite3.connect(path, timeout=30)) as db, db:
                db.execute("INSERT INTO preferences VALUES ('who', 'bad', 'not json')")
        assert writer.poll() is None
    finally:
        writer.kill()
        writer.wait()
        writer.stdout.close()


# ---- a process that does not end or does not answer

_ENDS = {       # what the process does -> what is said
    "hangs": ("import time; time.sleep(60)", "did not finish within 2 seconds"),
    "is killed": ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "ended before it answered"),
    "dies half-way": ("import sys; sys.stdout.write('{\"size\": 9}\\nabc')", "ended before it answered"),
}


@pytest.mark.parametrize("end", list(_ENDS))
@pytest.mark.parametrize("step", ["list", "removal"])
def test_a_process_that_does_not_answer_is_named_with_its_store(source, monkeypatch, step, end):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    script, said = _ENDS[end]
    monkeypatch.setattr(dd, "CHILD", script)
    monkeypatch.setattr(replay, "CHILD_TIMEOUT_S", 2)
    monkeypatch.setattr(dd, "LOCK_WAIT", 1.0)
    _apart(monkeypatch)
    text = _why(lambda: dd.survey(source) if step == "list" else dd.discard(plan, source), path)
    assert said in text and str(path) in text and "\n" not in text


def test_a_copy_from_a_process_that_holds_no_lock_is_not_taken(source, monkeypatch):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    before = path.read_bytes()
    monkeypatch.setattr(dd, "CHILD", "import sys; sys.stdin.readline(); print('{\"copy\": true, \"size\": 0}', flush=True)")
    _apart(monkeypatch)
    with pytest.raises(dd.Refused, match="replaced while it was read"):
        dd.discard(plan, source)
    assert path.read_bytes() == before


def test_a_process_that_cannot_be_started_is_named_with_its_store(source, monkeypatch):
    path = _store(source, "M19")
    _apart(monkeypatch)

    def full(*args, **kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(dd.subprocess, "Popen", full)
    text = _why(lambda: dd.survey(source), path)
    assert "could not be started" in text and str(path) in text


# ---- the Hub's Checks

@not_root
@STORES
def test_the_hubs_checks_make_no_process_for_their_own_store(source, monkeypatch, code):
    path = _store(source, code)
    monkeypatch.setattr(dd.subprocess, "Popen", lambda *a, **kw: pytest.fail("a process was made"))
    plan, = dd.check_plans(source)
    assert plan.path == path and len(plan.records) == 1


@not_root
@pytest.mark.parametrize("side", ["-wal", "-journal"])
def test_a_link_beside_the_hubs_own_store_is_refused(source, tmp_path, side):
    path = _store(source, "M19")
    os.symlink(tmp_path / "nothing", f"{path}{side}")
    text = _why(lambda: dd.survey(source), path)
    assert "a link stands there" in text
    assert str(path) in text
