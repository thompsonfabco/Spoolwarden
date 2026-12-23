"""The restore run's refusals (T08-2). The databases are stand-ins: nothing here reaches PostgreSQL."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.enterprise.store.restore import bound_run, marks, situation

RECORD = SimpleNamespace(mode=dm.ENTERPRISE_PG, cutover_id="c1", generation=2, database_name="spool", reason="")  # the Hub's


@pytest.fixture(autouse=True)
def installation(monkeypatch, tmp_path):
    monkeypatch.setattr(restore_journal, "path", lambda: tmp_path / "restore-journal.xml")
    monkeypatch.setattr(dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(dm, "read_mode", lambda *a: SimpleNamespace(mode=RECORD.mode, record=RECORD))
    monkeypatch.setattr(restore_journal, "_move", lambda *a, **k: None)    # the record is a stand-in: nothing to hold


def test_a_running_service_is_refused(monkeypatch):
    monkeypatch.setattr(dm, "freeze_units", lambda: ("spoolwarden.service",))
    monkeypatch.setattr(bound_run.conversion_freeze, "_is_active", lambda unit: unit == "spoolwarden.service")
    with pytest.raises(restore_journal.Refused) as refused:
        bound_run._services_stopped()
    assert refused.value.code == "services" and "spoolwarden.service" in refused.value.message


def _unreached(*_args):
    raise AssertionError("no database is opened")


def test_an_archive_of_another_installation_is_refused_before_anything(tmp_path):
    manifest = SimpleNamespace(cutover_id="c2", sha256="s")
    with pytest.raises(restore_journal.Refused) as refused:
        bound_run.start(_unreached, tmp_path / "dump", manifest, tmp_path)
    assert refused.value.code == "binding" and restore_journal.load() is None


def test_a_restore_that_stopped_while_loading_is_not_resumed():
    restore_journal.save(restore_journal.Journal("s", "c1", dm.ENTERPRISE_PG, "c1", 2, "spool", "spool_restore",
                                                 "spool_before_restore", "loaded"))
    with pytest.raises(restore_journal.Refused) as refused:
        bound_run.resume(_unreached)
    assert refused.value.code == "load" and restore_journal.load() is not None


def test_a_bound_restore_is_not_abandoned_and_keeps_its_files(monkeypatch):
    restore_journal.save(restore_journal.Journal("s", "c1", dm.ENTERPRISE_PG, "c1", 2, "spool", "spool_restore",
                                                 "spool_before_restore", "rebound", True))
    undone = []
    monkeypatch.setattr(bound_run.files, "give_back", undone.append)
    monkeypatch.setattr(bound_run, "_services_stopped", lambda: None)
    monkeypatch.setattr(situation, "look", lambda connect: None)    # the databases say bound
    monkeypatch.setattr(situation, "decide", lambda seen: situation.Decision((situation.RESUME,), bound=True))
    monkeypatch.setattr(bound_run.swap, "database_names", lambda admin: {"spool", "spool_before_restore"})
    with pytest.raises(restore_journal.Refused) as refused:
        bound_run.abandon(lambda *_a: SimpleNamespace(close=lambda: None))
    assert refused.value.code == "bound" and undone == []


@pytest.mark.parametrize("comment,bound", [
    (None, False), ("spoolwarden-restore 1 r1 live loaded", False), ("spoolwarden-restore 1 r1 live bound", True),
    ("spoolwarden-restore 1 r1 live done", True), ("spoolwarden-restore 1 r2 live bound", False),
    ("spoolwarden-restore 1 r1 kept bound", False), ("another comment", False)])
def test_bound_means_the_databases_mark_says_so(comment, bound):
    admin = SimpleNamespace(execute=lambda _query: SimpleNamespace(fetchall=lambda: [("spool", comment)]))
    assert marks.is_bound(admin, "spool", "r1") is bound


def test_a_database_left_closed_by_a_stop_is_opened_before_the_re_bind(monkeypatch):
    done = []
    monkeypatch.setattr(bound_run.swap, "open_database", lambda admin, name: done.append(name))
    monkeypatch.setattr(bound_run.files, "apply", lambda journal, **_k: None)
    monkeypatch.setattr(marks, "is_bound", lambda *_a: False)
    monkeypatch.setattr(marks, "put", lambda *_a: None)
    monkeypatch.setattr(situation, "row", lambda *_a: None)
    monkeypatch.setattr(bound_run, "_proven_swapped", lambda *_a: None)
    monkeypatch.setattr(bound_run, "_proven_bound", lambda *_a: None)
    monkeypatch.setattr(bound_run.files, "finish", lambda journal: None)
    monkeypatch.setattr(bound_run.datastore_rebind, "bind_above", lambda name, *a, **k: done.append("bind " + name))
    journal = restore_journal.Journal("s", "c1", dm.ENTERPRISE_PG, "c1", 2, "spool", "spool_restore",
                                      "spool_before_restore", "swapped", True)
    bound_run._forward(None, journal)
    assert done == ["spool", "bind spool"]
