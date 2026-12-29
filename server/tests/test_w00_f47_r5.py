"""F47, fifth round (D612): root opens no store whether or not its file is there, an answer of the reading process of
another form is one plain line, its texts are escaped, and every refusal names the next step."""
from __future__ import annotations

import errno
import io
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import hostlayout, inventory_meta, safe_fs
from spoolwarden.enterprise.store import conversion_freeze, conversion_replay as replay, damaged_discard as dd
from spoolwarden.import_adapters import core

pytestmark = pytest.mark.skipif(os.name == "nt", reason="folder descriptors and record locks are POSIX")   # every test here
AS_ROOT = os.name != "nt" and os.geteuid() == 0     # a root run: the folder's owner is a user of its own
needs_root = pytest.mark.skipif(not AS_ROOT, reason="needs root")       # real users
not_root = pytest.mark.skipif(AS_ROOT, reason="what a process that is not root does")    # its own files
STORES = pytest.mark.parametrize("code", ["M19", "I02"])   # the two SQLite stores
_SERVICE = 65534        # the folder's owner in the root tests
ESCAPE = "\x1b[2J\r\nforged\x07\udcff"      # a terminal control sequence, line ends, a bell, a lone surrogate


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    (tmp_path / "inventory").mkdir()
    monkeypatch.setattr(dd, "KEEP", tmp_path / "kept")
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: False)
    if AS_ROOT:
        monkeypatch.setattr(hostlayout, "HUB_USER", "nobody")       # who reads below a folder of root's
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory",
                       tmp_path / "backups")


def _store(source, code: str) -> Path:
    """The store of `code` with one damaged record; as root, it and its folder are the service user's."""
    path = dd._file(source, code)
    with closing(sqlite3.connect(path)) as db, db:
        if code == "M19":
            db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
            db.execute("INSERT INTO preferences VALUES ('who', 'bad', 'not json')")
            db.execute("""INSERT INTO preferences VALUES ('w', 'good', '{"favorites": [], "searches": {}}')""")
        else:
            for statement in inventory_meta._SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
            db.execute("INSERT INTO setting VALUES ('bad', ?)", (b"\x00",))
            db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")
    if AS_ROOT:
        for folder in path.parents:
            if folder.stat().st_uid == 0 and not folder.stat().st_mode & 0o001:
                folder.chmod(folder.stat().st_mode | 0o011)
        for name in (path, path.parent):
            os.chown(name, _SERVICE, _SERVICE)
    return path


def _copy(path: Path, to: Path) -> None:
    info = path.stat()
    shutil.copyfile(path, to)
    os.chown(to, info.st_uid, info.st_gid)


def _replace(path: Path) -> None:
    """An exact copy, another file, in the place of the store."""
    _copy(path, path.with_name("copy"))
    os.replace(path.with_name("copy"), path)


def _refused(call, path: Path, said: str) -> str:
    """The one plain line of the refusal of `call`, which names the store `path` and says `said`: raised, or for a
    listing the line of the store, which is not looked into (D633)."""
    try:
        found = call()
    except dd.Refused as refused:
        text = str(refused)
    else:
        plan = next(p for p in found if p.path == path)
        assert plan.unread and not plan.records
        text = plan.blocked[0]
    assert re.search(said, text) and str(path) in text and text.isprintable()
    return text


# ---- 1: root opens no store, whatever stands at the name

def _no_database_here(monkeypatch) -> None:
    real = sqlite3.connect

    def memory_only(target, *args, **kwargs):
        assert target == ":memory:", f"this process opened {target}"
        return real(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", memory_only)


@pytest.mark.parametrize("change", ["missing", "back again", "replaced"])
@pytest.mark.parametrize("step", ["_apart", "_as_owner", "_process", "_send", "_answer"])
@STORES
def test_as_root_no_step_of_a_list_opens_the_store_here(source, monkeypatch, code, step, change):
    path = _store(source, code)
    if not AS_ROOT:             # root's choices without root: the process of its own runs as this test's user
        monkeypatch.setattr(safe_fs, "really_root", lambda: True)
        monkeypatch.setattr(replay, "_identity", lambda live, path: None)
    real, done, aside = getattr(dd, step), [], path.with_name("aside")

    def changed(*args):
        mine = path in args or (step == "_send" and args[1].get("plans") == code)
        if not mine or done:
            return real(*args)
        done.append(step)
        if change == "replaced":
            _replace(path)
            return real(*args)
        os.rename(path, aside)
        try:
            return real(*args)
        finally:
            if change == "back again":
                os.rename(aside, path)

    monkeypatch.setattr(dd, step, changed)
    _no_database_here(monkeypatch)
    plans = dd.survey(source)
    assert done and all(p.path == path for p in plans)


def test_a_folder_that_is_not_there_holds_no_store(source, monkeypatch):
    path = _store(source, "M19")
    monkeypatch.setattr(safe_fs, "really_root", lambda: True)

    def identity(live, store):          # the real one looks into the folder first
        with dd.files.folder(live, store.parent):
            return None

    monkeypatch.setattr(replay, "_identity", identity)
    shutil.rmtree(source.inventory)
    plan, = dd.survey(source)
    assert plan.path == path


# ---- 3: an answer of another form

_PLAN = {"code": "M19", "path": "p", "records": [], "blocked": [], "unfinished": False}  # one plan as it is sent
_ODD = {        # what the process answers -> the bytes it writes
    "no value": '{"size": 0}',
    "plans not a list": '{"plans": 5, "size": 0}',
    "a plan not an object": '{"plans": [5], "size": 0}',
    "a plan with a part missing": '{"plans": [{}], "size": 0}',
    "a record of another form": json.dumps({"plans": [{**_PLAN, "records": [{"line": 1, "key": []}]}], "size": 0}),
    "a blocked text not a text": json.dumps({"plans": [{**_PLAN, "blocked": [1]}], "size": 0}),
    "refused not a text": '{"refused": 5, "size": 0}',
    "not an object": "[1]",
    "not JSON": "nonsense",
    "a huge size": '{"size": %d}' % 10 ** 30,
    "a size beyond the memory": '{"size": %d}' % 10 ** 15,
    "a size not a number": '{"size": "x"}',
    "deep nesting": "[" * 100000,     # one argument of a command holds no more
}


def _answers(monkeypatch, *lines: str) -> None:
    """A process of its own that writes `lines`, reading one message before each."""
    script = "import sys\n" + "".join(f"sys.stdin.buffer.readline(); sys.stdout.write({line + chr(10)!r}); "
                                      "sys.stdout.flush()\n" for line in lines)
    monkeypatch.setattr(dd, "CHILD", script)
    monkeypatch.setattr(dd, "_apart", lambda path: True)


@pytest.mark.parametrize("odd", list(_ODD))
@pytest.mark.parametrize("step", ["list", "copy", "done"])
def test_an_answer_of_another_form_is_one_line_with_the_store(source, monkeypatch, step, odd):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    before = path.read_bytes()
    monkeypatch.setattr(dd, "_written", lambda held, path: None)        # the process here holds no lock
    _answers(monkeypatch, *(['{"copy": true, "size": 0}'] if step == "done" else []), _ODD[odd])
    call = (lambda: dd.survey(source)) if step == "list" else (lambda: dd.discard(plan, source))
    _refused(call, path, "gave an answer that cannot be used|ended before it answered")
    assert path.read_bytes() == before


# ---- 4: the texts are escaped

def test_every_text_of_a_listing_is_escaped(source, monkeypatch):
    path = _store(source, "M19")
    sent = {**_PLAN, "code": ESCAPE, "path": ESCAPE, "records": [{"line": "a" + ESCAPE, "key": ["preferences", 1]}],
            "blocked": ["b" + ESCAPE]}
    _answers(monkeypatch, json.dumps({"plans": [sent], "size": 0}))
    plan = next(p for p in dd.survey(source) if p.path == path)
    texts = (plan.records[0].line, plan.blocked[0], plan.advice)
    assert all(t.isprintable() for t in texts) and "\\x1b[2J\\r\\nforged" in texts[0] and texts[1].startswith("b\\x1b")


@pytest.mark.parametrize("step", ["list", "removal"])
def test_the_text_of_a_refusal_is_escaped(source, monkeypatch, step):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    _answers(monkeypatch, json.dumps({"refused": f"{path}: {ESCAPE}", "size": 0}))
    call = (lambda: dd.survey(source)) if step == "list" else (lambda: dd.discard(plan, source))
    assert "\\x1b[2J\\r\\nforged" in _refused(call, path, "forged")


def test_a_removal_takes_the_escaped_list_for_the_same_one(source, monkeypatch):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    real = dd._sqlite_plan

    def odd(*args):
        found = real(*args)
        found.records[:] = [dd.Record(r.line + ESCAPE, r.key) for r in found.records]
        return found

    monkeypatch.setattr(dd, "_sqlite_plan", odd)
    shown = [[dd._clean(plan.records[0].line + ESCAPE)], []]
    request = {"code": "M19", "path": str(path), "shown": shown, "source": dd._folders(source)}
    sent = io.BytesIO()
    with pytest.raises(EOFError):       # past the comparison: the copy is sent and root's word is waited for
        dd._remove_in_child(request, io.BytesIO(), sent)
    assert sent.getvalue().startswith(b'{"copy": true')


# ---- 5: each refusal names the next step

def _blocked(source, path: Path, *said: str) -> str:
    """The list shows the store as not removable, saying `said`; nothing is kept. Root's line for it."""
    plan, = dd.survey(source)
    assert not plan.records and len(plan.blocked) == 1 and all(text in plan.fix for text in said), plan.fix
    with pytest.raises(dd.Refused, match="is not changed by this command"):
        dd.discard(plan, source)
    assert not dd.KEEP.exists()
    return plan.fix


@STORES
def test_a_store_that_may_not_be_written_is_blocked_in_words(source, code):
    path = _store(source, code)
    path.chmod(0o400)
    assert "chmod" not in _blocked(source, path, f"{path} has mode 0400, its owner needs at least 0600")
    path.chmod(0o600)
    plan, = dd.survey(source)
    dd.discard(plan, source)
    assert dd.survey(source) == []


@STORES
def test_a_store_in_a_folder_that_may_not_be_written_is_blocked_in_words(source, code):
    path = _store(source, code)
    path.parent.chmod(0o500)
    try:
        assert "chmod" not in _blocked(source, path, f"{path.parent} has mode 0500, its owner needs at least 0700")
    finally:
        path.parent.chmod(0o700)


@needs_root
@pytest.mark.parametrize("owner", [0, 1], ids=["root", "other"])
def test_a_store_of_the_wrong_owner_is_blocked_in_words(source, owner):
    path = _store(source, "M19")
    os.chown(path, owner, owner)
    path.chmod(0o644)
    assert "chown" not in _blocked(source, path, f"{path} belongs to uid {owner}, it should belong to nobody")


@needs_root
def test_a_store_in_a_folder_of_roots_is_blocked_in_words(source):
    path = _store(source, "M19")
    os.chown(path.parent, 0, 0)
    path.parent.chmod(0o755)
    assert "chown" not in _blocked(source, path, f"{path.parent} belongs to uid 0, it should belong to nobody")


@pytest.mark.parametrize("part", ["file", "folder"])
def test_the_removals_process_keeps_no_copy_of_what_it_may_not_write(source, monkeypatch, part):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    monkeypatch.setattr(dd, "_look", lambda source, code, path: dd.Look())    # it changed after root's look
    target = path if part == "file" else path.parent
    target.chmod(0o400 if part == "file" else 0o500)
    try:
        said = _refused(lambda: dd.discard(plan, source), path, "may not be written.*run this command again")
        assert "`" not in said and not dd.KEEP.exists()
    finally:
        target.chmod(0o600 if part == "file" else 0o700)


def test_a_store_gone_between_the_look_and_the_open_says_what_to_do(source, monkeypatch):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    real = dd.files.read

    def gone(dir_fd, name, where):
        path.unlink()
        return real(dir_fd, name, where)

    monkeypatch.setattr(dd.files, "read", gone)
    _refused(lambda: dd.discard(plan, source), path, "could not be opened.*run the command again")
    assert not dd.KEEP.exists()


# ---- 6: each guard

def test_the_hubs_own_read_looks_at_the_name_again(source, monkeypatch):
    path = _store(source, "M19")
    real = dd._sqlite_image

    def swapped(*args, **kwargs):
        image = real(*args, **kwargs)
        _replace(path)
        return image

    monkeypatch.setattr(dd, "_sqlite_image", swapped)
    _refused(lambda: dd._image(source, path), path, "was replaced while it was read")


def _request(source, path: Path) -> dict:
    plan, = dd.survey(source)
    return {"code": "M19", "path": str(path), "shown": json.loads(json.dumps(plan.shown)),
            "source": dd._folders(source)}


def test_a_store_replaced_before_the_commit_is_not_changed(source, monkeypatch):
    path = _store(source, "M19")
    request, before, aside = _request(source, path), path.read_bytes(), path.with_name("aside")
    real = dd._remove_rows

    def swapped(*args):
        real(*args)
        os.rename(path, aside)
        shutil.copyfile(aside, path)

    monkeypatch.setattr(dd, "_remove_rows", swapped)
    with pytest.raises(dd.Refused, match="changed while it was read"):
        dd._remove_in_child(request, io.BytesIO(b'{"kept": "there", "size": 0}\n'), io.BytesIO())
    assert aside.read_bytes() == before


def test_the_process_takes_only_the_file_root_holds(source):
    path = _store(source, "M19")
    request = {**_request(source, path), "file": [0, 0]}
    sent = io.BytesIO()
    with pytest.raises(dd.Refused, match="changed while it was read"):
        dd._remove_in_child(request, io.BytesIO(), sent)
    assert not sent.getvalue()


def test_root_tells_the_process_which_file_it_holds(source, monkeypatch):
    path = _store(source, "M19")
    plan, = dd.survey(source)
    real = dd._process

    def swapped(*args):         # after root opened the file, before the removal's process does
        _replace(path)
        return real(*args)

    monkeypatch.setattr(dd, "_process", swapped)
    _refused(lambda: dd.discard(plan, source), path, "changed while it was read")


@not_root
def test_a_file_of_another_user_gets_a_process_of_its_own(source, monkeypatch):
    path = _store(source, "M19")
    assert not dd._apart(path)
    other = os.geteuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: other)
    assert dd._apart(path)


def test_a_listings_os_error_is_named_with_its_store(source, monkeypatch):
    path = _store(source, "M19")
    monkeypatch.setattr(dd, "_apart", lambda path: True)

    def broken(*args):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(dd, "_send", broken)
    _refused(lambda: dd.survey(source), path, "could not be read \\(Input/output error\\)")
