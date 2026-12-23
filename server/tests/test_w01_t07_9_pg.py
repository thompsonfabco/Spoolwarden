"""W01 T07-9: a removal whose journal cannot be read is recorded once in a real PostgreSQL."""
from __future__ import annotations

import hashlib
import os
import re
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.datastore_record,    # tests patch datastore_mode.record_path
              # Linux Hub only: a Windows Hub has no mode record (HOME, fixed in code) and never removes Enterprise
              pytest.mark.skipif(os.name == "nt", reason="writes the mode record under a flock: a Windows Hub never "
                                 "removes Enterprise")]

from spoolwarden import audit_read, backup, config, datastore_mode, enterprise_removal, events
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import audit_spool, cluster
from spoolwarden.events import sink


def _forget_store() -> None:
    sink._USE_PG_LAST.clear()
    sink._USE_PG_MODE.clear()


@pytest.fixture
def hub(pg_db, pg_cluster, tmp_path, monkeypatch):
    """A split Hub, as root's command sees it, with a removal whose two journal files are both unreadable."""
    psycopg = pytest.importorskip("psycopg")
    authority, backups = tmp_path / "authority", tmp_path / "bk"
    for name, file in (("record_path", datastore_mode.RECORD_NAME),
                       ("transition_lock_path", datastore_mode.TRANSITION_LOCK_NAME),
                       ("record_lock_path", datastore_mode.RECORD_LOCK_NAME)):
        monkeypatch.setattr(datastore_mode, name, lambda path=authority / file: path)
    monkeypatch.setattr(datastore_mode, "seal_roots", lambda: (config.paths().etc, config.paths().state))
    monkeypatch.setattr(backup, "backups_dir", lambda: backups)
    monkeypatch.setattr(sink, "_is_root", lambda: True)
    owner = {"host": pg_cluster.connect_host, "port": pg_cluster.port, "dbname": pg_db, "user": "sw_owner"}
    monkeypatch.setattr(cluster, "_owner_connect_kwargs", lambda db_cfg=None: dict(owner))
    datastore_mode.forget_cache()
    datastore_mode.ensure_folder()
    with datastore_mode.record_lock():
        datastore_mode.write_record(datastore_mode.transition(None, datastore_mode.LEGACY_SPLIT))
    journal = authority / datastore_mode._REMOVE_JOURNAL_NAME
    raw = cluster.database_xml_path().read_bytes()
    enterprise_removal.write(journal, dict(
        id="0123456789ab", stage="prepared", prior_mode=datastore_mode.LEGACY_SPLIT,
        prior_generation=str(datastore_mode.read_mode().record.generation),
        source_db_xml=str(cluster.database_xml_path()), dest_db_xml=str(backups / "database-removed-0123456789ab.xml"),
        db_xml_sha256=hashlib.sha256(raw).hexdigest(), backup_path=str(backups / "b.zip.enc"), backup_sha256="0" * 64))
    for file in (journal, *enterprise_removal._seconds()):
        file.write_bytes(b"<broken")

    def stored() -> int:
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as conn:
            events_in_db = conn.execute(
                "SELECT count(*) FROM audit.event WHERE kind='enterprise.removed'").fetchone()[0]
        files = events.EventStore(config.paths().state / "events").read(
            0, 100, [enterprise_removal.EVENT_KIND], audit=audit_read.token("cli"))["events"]
        return events_in_db + len(files)

    def enterprise(on: bool) -> None:
        cfg = config.load()
        cfg.setdefault("modules", {})["enterprise"] = on
        config.save(cfg)
        _forget_store()

    yield SimpleNamespace(journal=journal, stored=stored, enterprise=enterprise)
    datastore_mode.forget_cache()
    _forget_store()


@pytest.mark.parametrize("on", [True, False])
def test_an_unreadable_record_gives_one_event_and_nothing_stays_refused(hub, on):
    hub.enterprise(on)

    for _ in range(3):
        enterprise_removal.settle()
    datastore_mode.check_start()

    assert hub.stored() == 1 and not hub.journal.exists() and enterprise_removal.settle() == ""


def test_the_event_waits_for_a_database_that_does_not_answer(hub):
    hub.enterprise(True)
    xml = cluster.database_xml_path()
    answering = xml.read_bytes()
    xml.write_bytes(re.sub(rb'port="\d+"', b'port="1"', answering))    # nothing listens there
    assert xml.read_bytes() != answering

    datastore_mode.check_start()

    assert not hub.journal.exists() and enterprise_removal.settle() == ""
    xml.write_bytes(answering)
    store.reset_for_tests()    # as a new process: nothing keeps the address that did not answer
    assert hub.stored() == 0
    audit_spool.drain(source="root")
    assert hub.stored() == 1


def test_an_event_queued_twice_is_stored_once(hub, monkeypatch):
    hub.enterprise(True)
    real_replace = os.replace

    def cut(src, dest):
        if ".damaged-" in str(dest):
            raise KeyboardInterrupt
        return real_replace(src, dest)

    with monkeypatch.context() as m:    # stored, then stopped before the files are moved
        m.setattr(os, "replace", cut)
        with pytest.raises(KeyboardInterrupt):
            enterprise_removal.settle()
    assert hub.stored() == 1
    def silent(*_a, **_kw):
        raise OSError("no answer")

    with monkeypatch.context() as m:    # the next run cannot see that it is stored, and queues it again
        m.setattr(enterprise_removal, "_in_database", silent)
        m.setattr(audit_spool, "drain", silent)
        datastore_mode.check_start()

    audit_spool.drain(source="root")
    assert hub.stored() == 1 and not hub.journal.exists()
