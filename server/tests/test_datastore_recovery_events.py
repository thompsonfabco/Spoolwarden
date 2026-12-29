"""Journal and delivery guard ordering, including first use before a queue exists."""
import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden import event_sink, events, webhooks
from spoolwarden.enterprise.store.errors import Unreachable


@pytest.fixture
def queue(tmp_path, monkeypatch):
    path = tmp_path / "webhook-delivery.sqlite3"
    monkeypatch.setattr(webhooks, "_path", lambda: path)
    monkeypatch.setattr(webhooks.demo, "is_on", lambda: False)
    monkeypatch.setattr(dm, "windows", lambda: False)
    return path


@pytest.mark.parametrize("mode,reason", [(dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "recovery_required"),
                                         (dm.ENTERPRISE_PG, "sealed_source")])
def test_missing_queue_does_not_hide_refusal(queue, monkeypatch, mode, reason):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(mode))
    ev = {"kind": "hub.started", "id": 1, "at": "2026-12-15T00:00:00Z"}
    for code, call in (("O20", webhooks.view), ("O21", lambda: webhooks.enqueue(ev)), ("O21", webhooks.pump_one)):
        if mode == dm.ENTERPRISE_PG:
            # O20/O21 moved to PostgreSQL and fail closed with Unreachable when database.xml is absent.
            with pytest.raises(Unreachable):
                call()
        else:
            with pytest.raises(dm.DatastoreRefused) as err:
                call()
            assert err.value.reason == reason and code in err.value.detail
    assert not queue.exists()


@pytest.mark.parametrize("subject", ["hub", {"type": "hub"}])
def test_sealed_delivery_refuses_before_real_journal_append(queue, monkeypatch, tmp_path, subject):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.LEGACY_SPLIT))
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    store = events.EventStore(tmp_path / "events")
    sink = event_sink.StoreSink(store)
    first = event_sink._write("hub.started", subject, "hub", {}, {}, to=sink)
    assert first and store.get(first["id"])["kind"] == "hub.started"
    assert not queue.exists()
    webhooks._db().close()
    dm.seal_path(queue).write_text("c1", encoding="utf-8")
    with event_sink.capture() as captured, pytest.raises(dm.DatastoreRefused) as err:
        event_sink._write("hub.started", subject, "hub", {}, {}, to=sink)
    assert err.value.reason == "sealed_source" and "O21" in err.value.detail
    assert not captured
    assert store.last_id() == first["id"]
    assert store.get(first["id"] + 1) is None


def test_queue_sealed_during_append_keeps_capture_and_siem(queue, monkeypatch, tmp_path, caplog):
    from spoolwarden import enterprise
    from spoolwarden.enterprise import siem

    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.LEGACY_SPLIT))
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    store = events.EventStore(tmp_path / "events")
    write = store.write

    def append_then_seal(*args, **kwargs):
        ev = write(*args, **kwargs)
        dm.seal_path(queue).write_text("private-cutover", encoding="utf-8")
        return ev

    monkeypatch.setattr(store, "write", append_then_seal)
    forwarded = []
    monkeypatch.setattr(enterprise, "is_enabled", lambda: True)
    monkeypatch.setattr(enterprise.policy, "get_toggles", lambda: {"siem_forwarding": True})
    monkeypatch.setattr(siem, "enqueue", forwarded.append)
    with event_sink.capture() as captured:
        event = event_sink._write("hub.started", "hub", "hub", {}, {}, to=event_sink.StoreSink(store))
    assert event and store.last_id() == event["id"]
    assert captured == forwarded == [event]
    assert "sealed_source" in caplog.text
    assert str(queue) not in caplog.text and "private-cutover" not in caplog.text


@pytest.mark.parametrize("native", [True, False])
def test_lazy_actor_propagates_the_refusal(native):
    from spoolwarden.inventory_client import InventoryError

    refusal = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    error = InventoryError("offline", status=503, body=dm.refusal_fields(refusal)) if native else refusal

    def lookup():
        raise error

    with event_sink.acting({"type": "hub", "name": lookup}), pytest.raises(type(error)) as caught:
        event_sink.current_actor()
    assert caught.value is error


def test_ordinary_actor_lookup_error_keeps_the_anonymous_fallback():
    def lookup():
        raise OSError("offline")

    with event_sink.acting({"type": "hub", "name": lookup}):
        assert event_sink.current_actor()["name"] == ""


def test_reply_handoff_does_not_consult_the_local_queue(queue, monkeypatch):
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.MIGRATING))
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    handed = []
    sink = event_sink.ReplySink(lambda kind, *args: handed.append(kind))
    assert event_sink._write("hub.started", "hub", "hub", {}, {}, to=sink) is None
    assert handed == ["hub.started"]
    assert not queue.exists()
