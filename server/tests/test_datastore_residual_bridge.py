"""Printer callers must not treat unavailable datastore access as a missing report."""
from contextlib import nullcontext
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.api import routes_printers
from spoolwarden.bridge import auto_slot, connection, manual
from spoolwarden.cli import printer_ops
from spoolwarden.setup_console import printers_tab


def test_registry_pause_does_not_prevent_manager_start(monkeypatch, caplog):
    manager = connection.Manager()
    refused = dm.DatastoreRefused("sealed_source", "private-location")
    monkeypatch.setattr(connection.demo, "is_on", lambda: False)
    monkeypatch.setattr(connection.registry, "load", Mock(side_effect=[refused, refused, {}]))
    thread = Mock()
    monkeypatch.setattr(connection, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.setattr(manager._stop, "wait", Mock(side_effect=[False, False, True]))
    old = Mock()
    manager._conns["serial"] = old
    with caplog.at_level(logging.INFO, logger=connection.__name__):
        manager.start()
        thread.return_value.start.assert_called_once()
        old.stop.assert_not_called()
        thread.call_args.kwargs["target"]()
    old.stop.assert_called_once()
    old.request_pushall.assert_not_called()
    assert caplog.text.count("sealed_source") == 1 and refused.action in caplog.text
    assert "sync resumed" in caplog.text and "private-location" not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize("method", ["skip", "stop", "expire"])
def test_close_refusal_leaves_manual_session_open(monkeypatch, method):
    maps = manual.ManualMaps(Mock())
    s = manual._Session("session", "serial", [{"id": x, "label": x} for x in ("A", "B")], False)
    s.answers["A"] = {"status": "confirmed"}
    maps._sessions[s.serial] = s
    if method == "expire":
        s.touched = 0
    monkeypatch.setattr(manual, "_offer_path", Mock(side_effect=dm.DatastoreRefused("sealed_source")))
    end = Mock()
    monkeypatch.setattr(manual.mapping, "manual_end", end)
    with pytest.raises(dm.DatastoreRefused):
        if method == "skip":
            maps.skip(s.serial, s.id, "B")
        elif method == "stop":
            maps.stop(s.serial, s.id)
        else:
            maps.expire(s.serial)
    end.assert_not_called()
    assert s.open and set(s.answers) == {"A"}


@pytest.mark.parametrize("path", ["adapter", "model", "summary", "status", "setup"])
def test_printer_views_propagate_refusals(path):
    p = SimpleNamespace(serial="serial", configured=True, family="klipper")
    manager = Mock()
    refused = dm.DatastoreRefused("sealed_source")
    manager.model.side_effect = refused
    manager.status.side_effect = refused
    if path == "summary":
        manager.summary.side_effect = refused
    with pytest.raises(dm.DatastoreRefused) as error:
        if path == "adapter":
            auto_slot._adapter_for(manager, p.serial, p)
        elif path == "model":
            routes_printers._klipper_model_name(p, manager)
        elif path == "setup":
            printers_tab.printer_states(SimpleNamespace(printers=manager), [vars(p)])
        else:
            routes_printers._printer_view(p, manager)
    assert error.value is refused


def test_printer_scan_refusal_is_not_an_empty_scan(monkeypatch):
    async def scan(request, body):
        raise dm.DatastoreRefused("sealed_source")

    hub = Mock()
    hub.route.return_value = scan
    monkeypatch.setattr(printer_ops.context, "_hub", lambda: hub)
    monkeypatch.setattr(printer_ops, "_addr_say", lambda key: key)
    monkeypatch.setattr(printer_ops.output, "wait", lambda text: nullcontext())
    monkeypatch.setattr(printer_ops.registry, "load", lambda: {})
    with pytest.raises(dm.DatastoreRefused):
        printer_ops._found_printers(True)


def test_auto_slot_does_not_guess_a_refused_sealed_location(monkeypatch):
    monkeypatch.setattr(auto_slot.storage, "current", Mock(side_effect=dm.DatastoreRefused("sealed_source")))
    with pytest.raises(dm.DatastoreRefused):
        auto_slot._sealed(None)


@pytest.mark.parametrize("stage", ["status", "load"])
def test_auto_slot_refusal_preserves_job_without_logging_detail(monkeypatch, caplog, stage):
    store = auto_slot.Store(clock=lambda: 10, start_thread=False)
    job = auto_slot.AutoJob(Mock(), Mock(), "serial", "Printer", 3, "PLA", {}, 10, "later")
    store._jobs[job.serial] = job
    exc = dm.DatastoreRefused("sealed_source", "private-location")
    if stage == "status":
        job.manager.status.side_effect = exc
        retry = store.tick
    else:
        monkeypatch.setattr(auto_slot, "_load_into_slot", Mock(side_effect=exc))
        retry = lambda: store._apply(job.serial, job, "A")
    retry()
    retry()
    assert store.jobs()[job.serial] is job and job.waiting == exc.reason
    assert caplog.text.count(exc.reason) == 1 and exc.action in caplog.text
    assert "private-location" not in caplog.text
