"""Public journal writes without a local outbox, and seals on the audit buffer."""
import os

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden import event_sink, webhooks
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store.errors import Unreachable
from spoolwarden.events import sink as journal


@pytest.mark.parametrize("kind", ["hub.started", "backup.finished"])
def test_postgres_journal_without_local_delivery_file(tmp_path, monkeypatch, caplog, kind):
    queue = tmp_path / "webhook-delivery.sqlite3"
    monkeypatch.setattr(webhooks, "_path", lambda: queue)
    monkeypatch.setattr(webhooks.demo, "is_on", lambda: False)
    monkeypatch.setattr(dm, "windows", lambda: False)
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))  # no database.xml: the queue in the database is away
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    writes = []

    def commit(self, event):
        writes.append(event["kind"])
        return dict(event, id=len(writes))

    monkeypatch.setattr(journal, "_USE_PG_LAST", [])
    monkeypatch.setattr(journal.PgEventStore, "_pg_commit", commit)
    sink = event_sink.StoreSink()
    with event_sink.capture() as captured:
        event = event_sink._write(kind, "hub", "hub", {}, {}, to=sink)
    assert event and captured == [event]
    assert not queue.exists()
    assert "Webhook queue unavailable for event " + kind in caplog.text  # the real enqueue asked the database
    with pytest.raises(Unreachable):
        webhooks.enqueue(event)
    queue.write_bytes(b"old queue")
    caplog.clear()
    assert event_sink._write(kind, "hub", "hub", {}, {}, to=sink)
    assert "Webhook queue unavailable for event " + kind in caplog.text
    assert queue.read_bytes() == b"old queue"
    assert writes == [kind, kind]


@pytest.mark.skipif(os.name == "nt", reason="Windows does not use migration seals")
@pytest.mark.parametrize("seal_alias", [True, False])
def test_spool_checks_configured_and_resolved_seals(tmp_path, monkeypatch, seal_alias):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.ENTERPRISE_PG))
    spool = tmp_path / "spool"
    spool.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(spool, target_is_directory=True)
    assert audit_spool.guard_spool_buffer("E10", alias).mode == dm.ENTERPRISE_PG
    dm.seal_path(alias if seal_alias else spool).write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as refused:
        audit_spool.guard_spool_buffer("E10", alias)
    assert refused.value.reason == "sealed_source"
