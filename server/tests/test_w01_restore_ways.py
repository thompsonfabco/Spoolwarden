"""A restore that cannot work here is refused before anything is stopped, and the uploaded copy of a backup goes with
the restore that used it, or with a restore that was killed."""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import os
import uuid
from types import SimpleNamespace

import pytest

from spoolwarden import backup_io, datastore_mode as dm
from spoolwarden.backup import restore_flow
from spoolwarden.enterprise.store.restore import command, kept, leftovers
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_t08_3_pg import OTHER_KEY, PASSWORD, hub  # noqa: F401 - hub is a fixture

pytestmark = [pytest.mark.datastore_record,     # the hub fixture binds a record of its own
              pytest.mark.skipif(os.name == "nt", reason="needs os.geteuid: the Hub fixture names the test account as the trusted owner")]


def _uploaded(hub):
    """What the page's helper reads of a backup made here."""
    restore_flow.pending().parent.mkdir(parents=True, exist_ok=True)
    restore_flow.pending().write_bytes(hub.make(f"made-{uuid.uuid4().hex}").read_bytes())
    return restore_flow.unlock_pending(PASSWORD)[0]


def test_the_page_says_what_would_refuse_before_anything_is_stopped(hub, monkeypatch):
    found = _uploaded(hub)
    assert command.page_refusal(found) == ("", "")
    assert command.page_refusal(dataclasses.replace(found, enterprise_db=None)) == ("settings_restore_pg_older", "")

    with monkeypatch.context() as patch:
        patch.setenv("SPOOLWARDEN_SECRETS_KEY", OTHER_KEY)
        assert command.page_refusal(found) == ("settings_restore_pg_key", "")
    with monkeypatch.context() as patch:
        patch.setattr(command.conninfo, "load_config", lambda: SimpleNamespace(mode="remote"))
        assert command.page_refusal(found) == ("settings_restore_remote", "")
    record = dm.read_mode().record
    with dm.record_lock():
        dm.write_record(dataclasses.replace(record, cutover_id=uuid.uuid4().hex))
    assert command.page_refusal(found) == ("settings_restore_pg_other", "")


def test_a_kept_database_refuses_before_the_stop_and_the_printed_command_mends_it(hub, monkeypatch):
    path = hub.make()
    hub.change_since()
    rc, said = hub.restore(path)
    assert rc == 0, said
    found = _uploaded(hub)
    assert command.page_refusal(found) == ("settings_restore_pg_kept", "")
    with monkeypatch.context() as patch:
        patch.setattr(command.dm, "stop_units", lambda *a, **k: pytest.fail("nothing is stopped"))
        rc, said = hub.restore(path)
    assert rc == 1 and "restore --drop-kept" in said, said
    rc = command._reported(lambda: kept.drop(command.connect, yes=True, out=lambda _l: None, ask=lambda _p: ""),
                           lambda _l: None)
    assert rc == 0
    assert command.page_refusal(found) == ("", "")


@pytest.mark.skipif(os.name == "nt", reason="the copy of a running restore is told by its file lock")
def test_the_uploaded_copy_of_a_dead_restore_goes_and_no_other(hub, monkeypatch):
    folder = restore_flow.backups_dir()
    folder.mkdir(parents=True, exist_ok=True)

    def upload() -> None:
        restore_flow.pending().write_bytes(b"PK stand-in")
        (folder / restore_flow.CONFIRMED).write_text(hashlib.sha256(b"PK stand-in").hexdigest(), encoding="ascii")

    def left() -> list[str]:
        return sorted(p.name for p in folder.glob(".restore-*"))

    dead = [".restore-1.zip", ".restore-1.zip.password", ".restore-1.zip.import.xml", ".restore-2.zip.password"]
    for name in dead:
        (folder / name).write_bytes(b"x")
    upload()
    running = restore_flow.take_upload()      # taken by this run, so it is in use until the run ends
    leftovers.remove()                        # the run's own start: what dead runs left goes, not its copy
    assert left() == [running.name]

    for name in dead:
        (folder / name).write_bytes(b"x")
    with monkeypatch.context() as patch:       # an unfinished restore may be resumed: nothing goes
        patch.setattr(restore_journal, "path", lambda: folder / running.name)
        leftovers.drop_uploads()
    assert left() == sorted([running.name, *dead])
    leftovers.remove()                          # the end of --resume and --abandon
    assert left() == [running.name]

    for name in dead:
        (folder / name).write_bytes(b"x")
    dm._restore_leftovers()                     # the check at a start
    assert left() == [running.name]
    os.close(backup_io._HELD.pop())             # the run is killed: its lock goes with it
    leftovers.drop_uploads()
    assert left() == []


def test_the_backup_list_names_an_unfinished_restore(hub, monkeypatch):
    from spoolwarden.helper import ops_backup

    assert ops_backup._backup_list({})["restore_unfinished"] == ""
    monkeypatch.setattr(dm, "restore_held_text", lambda: "a database restore is not finished")
    assert ops_backup._backup_list({})["restore_unfinished"] == "a database restore is not finished"
