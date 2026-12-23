"""A root process has the webhook queue written by a child with the database owner's rights; the rows are the same."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

import pytest

from spoolwarden import webhooks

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
