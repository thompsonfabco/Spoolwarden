"""DB-01-T02 T02-5 G13: the webhook delivery database (webhooks.py _db, guard rows O20 rules and O21 deliveries) is
opened only when the database mode allows it; the delivery worker logs a refusal once, with its reason, and waits."""
from __future__ import annotations

import logging
import os
import threading

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden import webhooks

pytestmark = pytest.mark.datastore_record   # these tests write their own record (plan 4.9 opt-out)
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark

_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},                         # valid record fields per mode (tests below)
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
           dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2}}


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """Point the reader at a record in tmp_path; returns a writer: rec(mode)."""
    d = tmp_path / "authority"
    d.mkdir()
    path = d / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    monkeypatch.setattr(webhooks, "_path", lambda: tmp_path / "state" / "webhook-delivery.sqlite3")
    dm.forget_cache()

    def write(mode: str):
        path.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()
    yield write
    dm.forget_cache()


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_the_delivery_database_opens_in_home_and_legacy_split(rec, mode):
    rec(mode)
    webhooks._db().close()
    assert webhooks._path().is_file() and webhooks.view()["rules"] == []


@posix_only
@pytest.mark.parametrize("mode,reason", [(dm.RECOVERY_REQUIRED, "cutover_row"), (dm.ENTERPRISE_PG, "sealed_source")])
def test_a_refused_mode_creates_nothing_and_keeps_its_reason(rec, mode, reason):
    rec(mode)
    for code in ("O20", "O21"):
        with pytest.raises(dm.DatastoreRefused) as e:
            webhooks._db(code)
        assert e.value.reason == reason and e.value.action and code in e.value.detail
    assert not webhooks._path().exists() and not webhooks._path().parent.exists()


@posix_only
def test_a_sealed_queue_refuses_enqueue_and_view(rec):
    rec(dm.HOME)
    webhooks._db().close()
    dm.seal_path(webhooks._path()).write_text("c1", encoding="utf-8")
    ev = {"id": 9, "kind": "backup.finished", "at": "2026-12-04T01:02:03Z", "actor": {}, "subject": {}, "data": {}}
    for call in (lambda: webhooks.enqueue(ev), webhooks.view, webhooks.pump_one):
        with pytest.raises(dm.DatastoreRefused) as e:
            call()
        assert e.value.reason == "sealed_source"


@posix_only
def test_the_worker_logs_a_refusal_once_with_its_reason(rec, monkeypatch, caplog):
    rec(dm.HOME)
    calls = []

    def refuse():
        calls.append(1)
        raise dm.DatastoreRefused("cutover_row", mode=dm.RECOVERY_REQUIRED)
    monkeypatch.setattr(webhooks, "pump_one", refuse)
    real_wait = threading.Event.wait
    monkeypatch.setattr(threading.Event, "wait", lambda self, t=None: real_wait(self, min(t or 0.001, 0.001)))
    with caplog.at_level(logging.WARNING, logger="spoolwarden.webhooks"):
        stop = webhooks.start()
        assert _until(lambda: len(calls) >= 3)
        stop.set()
    lines = [r.getMessage() for r in caplog.records if "webhook delivery paused" in r.getMessage()]
    assert len(lines) == 1 and dm.REASONS["cutover_row"] in lines[0] and dm.ACTIONS["cutover_row"] in lines[0]



@posix_only
def test_the_worker_says_resumed_and_logs_the_same_reason_again_later(rec, monkeypatch, caplog):
    rec(dm.HOME)
    script = ["refuse", "refuse", "empty", "refuse"]      # refused, fixed with an empty queue, refused again
    done = []

    def step():
        what = script.pop(0) if script else "refuse"   # then refused for good: no fourth line
        done.append(what)
        if what == "refuse":
            raise dm.DatastoreRefused("cutover_row", mode=dm.RECOVERY_REQUIRED)
        return False
    monkeypatch.setattr(webhooks, "pump_one", step)
    real_wait = threading.Event.wait
    monkeypatch.setattr(threading.Event, "wait", lambda self, t=None: real_wait(self, min(t or 0.001, 0.001)))
    with caplog.at_level(logging.WARNING, logger="spoolwarden.webhooks"):
        stop = webhooks.start()
        assert _until(lambda: len(done) >= 5)
        stop.set()
    lines = [r.getMessage().split(":")[0] for r in caplog.records if "webhook delivery" in r.getMessage()]
    assert lines == ["webhook delivery paused", "webhook delivery resumed", "webhook delivery paused"]

def _until(cond, limit=5.0):
    import time
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False
