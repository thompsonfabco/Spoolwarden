"""A root process has the webhook queue written by a child with the database owner's rights; the rows are the same."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace

import pytest

from spoolwarden import event_sink, webhooks

EVENT = {"id": 7, "at": "2026-01-02T03:04:05Z", "kind": "backup.finished", "data": {}, "subject": {"type": "hub"},
         "actor": {"type": "cli"}}  # a public event


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """A queue with one rule that wants the event and one that does not."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    with closing(webhooks._db()) as db, db:
        for ident, kind in (("r1", "backup.finished"), ("r2", "backup.failed")):
            db.execute("INSERT INTO rules VALUES (?,1,'','',?,1,'',0,NULL)", (ident, f'["{kind}"]'))


def _rows():
    with closing(sqlite3.connect(webhooks._path())) as db:
        return db.execute("SELECT id, rule, version, event_id, kind, stamp, fingerprint, state, attempts "
                          "FROM deliveries").fetchall()


@pytest.mark.skipif(os.name != "posix" or os.getuid() == 0, reason="Linux, not root: the child is this user")
def test_the_child_writes_the_rows_the_hub_writes(queue, monkeypatch):
    webhooks.enqueue(EVENT)
    direct = _rows()
    assert [row[1] for row in direct] == ["r1"]
    with closing(sqlite3.connect(webhooks._path())) as db, db:
        db.execute("DELETE FROM deliveries")
    webhooks._enqueue_as_owner(EVENT, webhooks._signature_facts(EVENT))
    assert _rows() == direct


def test_a_root_process_does_not_open_the_queue_itself(queue, monkeypatch):
    handed = []  # events handed to the child
    monkeypatch.setattr(webhooks.safe_fs, "really_root", lambda: True)
    monkeypatch.setattr(webhooks, "_enqueue_as_owner", lambda event, fp: handed.append(event["id"]))
    monkeypatch.setattr(webhooks, "_db", lambda: pytest.fail("opened in this process"))
    webhooks.enqueue(EVENT)
    assert handed == [7]


SERVICE = 1234  # the uid and gid that stand for the Hub's service account
OTHER = 4321  # the uid and gid of neither root nor the service account


def _service(monkeypatch):
    """Make the Hub's service account `SERVICE`, whether or not this machine has one."""
    import pwd

    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=SERVICE, pw_gid=SERVICE))


@pytest.mark.skipif(os.name != "posix", reason="POSIX accounts")
@pytest.mark.parametrize("owner,group,user,child_group", [(SERVICE, SERVICE, SERVICE, SERVICE),
                                                          (SERVICE, 0, SERVICE, 0), (OTHER, 0, OTHER, 0),
                                                          (OTHER, SERVICE, OTHER, SERVICE), (0, 0, SERVICE, SERVICE),
                                                          (0, OTHER, SERVICE, SERVICE)])
def test_the_child_gets_the_owners_rights_and_no_others(queue, monkeypatch, owner, group, user, child_group):
    _service(monkeypatch)
    monkeypatch.setattr(webhooks.safe_fs, "really_root", lambda: True)
    real = Path.stat  # the queue's owner is made up

    def stat(self, *args, **kwargs):
        if self == webhooks._path() and kwargs.get("follow_symlinks") is False:
            return SimpleNamespace(st_uid=owner, st_gid=group)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    calls = []  # what `subprocess.run` was asked for
    monkeypatch.setattr(webhooks.subprocess, "run", lambda args, **kwargs: calls.append(kwargs))
    webhooks.enqueue(EVENT)
    [kw] = calls
    assert (kw["user"], kw["group"], kw["extra_groups"]) == (user, child_group, [])
    assert set(kw["env"]) == {"LD_LIBRARY_PATH"}
    assert kw["timeout"] == webhooks._ENQUEUE_TIMEOUT_S and 0 < kw["timeout"] <= 60 and kw["check"] is True


@pytest.mark.skipif(os.name != "posix", reason="POSIX accounts")
@pytest.mark.parametrize("failure,reason", [
    (subprocess.CalledProcessError(1, ["x"], stderr="Traceback\nsqlite3.OperationalError: database is locked\n"),
     "sqlite3.OperationalError: database is locked"),
    (subprocess.CalledProcessError(3, ["x"], stderr=""), "the queue writer ended with status 3"),
    (subprocess.TimeoutExpired(["x"], 30), "the queue writer did not finish within 30 s"),
    (PermissionError("Operation not permitted"), "Operation not permitted")])
@pytest.mark.parametrize("owner", [SERVICE, OTHER, 0])
def test_a_child_that_fails_gives_its_reason_or_the_row_is_written_here(queue, monkeypatch, failure, reason, owner):
    _service(monkeypatch)
    monkeypatch.setattr(webhooks, "_as_owner", lambda uid, gid: {})
    real = Path.stat  # the queue's owner is made up

    def stat(self, *args, **kwargs):
        if self == webhooks._path() and kwargs.get("follow_symlinks") is False:
            return SimpleNamespace(st_uid=owner, st_gid=owner)
        return real(self, *args, **kwargs)

    def run(*args, **kwargs):
        raise failure

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(webhooks.subprocess, "run", run)
    if owner == SERVICE:
        with pytest.raises(RuntimeError) as err:
            webhooks._enqueue_as_owner(EVENT, "fp")
        assert str(err.value) == reason and _rows() == []
    else:
        webhooks._enqueue_as_owner(EVENT, "fp")
        assert [row[1] for row in _rows()] == ["r1"]


def test_a_lost_event_is_logged_with_its_reason(monkeypatch, caplog):
    def fail(event):
        raise RuntimeError("the queue writer ended with status 3")

    monkeypatch.setattr(webhooks, "enqueue", fail)
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    sink = SimpleNamespace(write=lambda *args, **kwargs: dict(EVENT))  # stands for the event journal
    event_sink._write("backup.finished", None, None, {}, {}, to=sink)
    assert "backup.finished: the queue writer ended with status 3" in caplog.text


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
@pytest.mark.parametrize("owner,group,mode", [(o, g, 0o600) for o in (0, SERVICE, OTHER) for g in (0, SERVICE, OTHER)]
                         + [(0, SERVICE, 0o660)])
def test_as_root_no_mix_of_owner_and_group_loses_the_event(monkeypatch, owner, group, mode):
    _service(monkeypatch)
    monkeypatch.setattr(webhooks.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    top = Path(tempfile.mkdtemp(dir="/var/tmp"))
    try:
        for name in ("etc", "state"):
            (top / name).mkdir()
            monkeypatch.setenv(f"FK_{name.upper()}", str(top / name))
            monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(top / name))
        top.chmod(0o755)
        path = top / "state" / "queue.sqlite3"
        monkeypatch.setattr(webhooks, "_path", lambda: path)
        with closing(sqlite3.connect(path)) as db, db:
            webhooks._schema(db)
            db.execute("INSERT INTO rules VALUES ('r1',1,'','',?,1,'',0,NULL)", ('["backup.finished"]',))
        os.chown(top / "state", SERVICE, SERVICE)
        (top / "state").chmod(0o700)
        os.chown(path, owner, group)
        path.chmod(mode)
        here = []  # events this process wrote itself
        real = webhooks._insert
        monkeypatch.setattr(webhooks, "_insert", lambda event, fp: (here.append(event["id"]), real(event, fp)))
        webhooks.enqueue(EVENT)
        assert [row[1] for row in _rows()] == ["r1"]
        assert (path.stat().st_uid, path.stat().st_gid) == (owner, group)
        # the child writes it whenever the account it runs as may open the file
        assert here == ([] if owner == SERVICE or mode == 0o660 else [7])
    finally:
        shutil.rmtree(top, ignore_errors=True)


@pytest.mark.skipif(getattr(os, "getuid", lambda: -1)() != 0, reason="needs root")
def test_as_root_the_queue_is_written_with_the_owners_rights(monkeypatch):
    # the test venv lies in a private home
    monkeypatch.setattr(webhooks.sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(webhooks, "_public_event", lambda event: True)
    top = Path(tempfile.mkdtemp(dir="/var/tmp"))
    try:
        top.chmod(0o755)
        path = top / "queue.sqlite3"
        monkeypatch.setattr(webhooks, "_path", lambda: path)
        with closing(sqlite3.connect(path)) as db, db:
            webhooks._schema(db)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO rules VALUES ('r1',1,'','',?,1,'',0,NULL)", ('["backup.finished"]',))
        for item in (top, path):
            os.chown(item, 1234, 1234)
        reader = sqlite3.connect(path)  # keeps the -wal file in place to look at
        try:
            reader.execute("SELECT count(*) FROM rules").fetchone()
            for item in top.iterdir():
                os.chown(item, 1234, 1234)
            webhooks.enqueue(EVENT)
            assert {item.stat().st_uid for item in top.iterdir()} == {1234}
            assert reader.execute("SELECT event_id FROM deliveries").fetchall() == [(7,)]
        finally:
            reader.close()
    finally:
        shutil.rmtree(top, ignore_errors=True)
