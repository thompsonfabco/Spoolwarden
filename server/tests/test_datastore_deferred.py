"""Refusal details survive background work and optional views without exposing a private path."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import analytics, csv_io, datastore_mode as dm, library
from spoolwarden.bridge.klipper import loads
from spoolwarden.cli import config_menu
from spoolwarden.inventory_client import InventoryError


@pytest.fixture(params=["direct", "native"])
def refused(request):
    refusal = dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME)
    if request.param == "native":
        return InventoryError("/private/store", 503, dm.refusal_fields(refusal))
    return refusal


def test_klipper_workers_report_recovery_without_traceback(caplog, refused):
    worker = loads.LoadsMixin()
    worker._record_job = Mock(side_effect=refused)
    worker._follow_q = Mock()
    worker._follow_q.get.side_effect = ["first", "second", None]
    worker._follow_q.empty.return_value = True
    worker._follow_check = Mock(side_effect=[refused, None])
    worker._conn = Mock(return_value=None)      # no connection: no number waits to be cleared
    with caplog.at_level(logging.WARNING, logger=loads.__name__):
        worker._record_job_safe("first")
        worker._follow_run()
    assert worker._follow_check.call_count == 2
    messages = [r for r in caplog.records if r.name == loads.__name__]
    assert len(messages) == 2
    assert all(not r.exc_info and "sealed_source" in r.message and dm.ACTIONS["sealed_source"] in r.message
               for r in messages)
    assert "/private/store" not in caplog.text


def _clearing_worker():
    """A follow worker of a connected printer with two numbers still to be cleared."""
    worker = loads.LoadsMixin()
    worker.add_listener = Mock()
    worker._loads_init()
    worker._follow_clock = lambda: 10.0
    worker._follow_q = Mock()
    worker._follow_q.get.side_effect = ["p", None]
    worker._follow_q.empty.return_value = True
    worker._conn = Mock(return_value=Mock(state="connected"))
    worker._reused["p"] = {"T0": 7, "T1": 8}
    worker._uncleared["p"] = {"T0": (0.0, 0.0), "T1": (0.0, 0.0)}
    return worker


@pytest.mark.parametrize("in_follow", [True, False])
def test_a_refusal_is_logged_once_per_printer_with_numbers_to_clear(caplog, refused, in_follow):
    worker = _clearing_worker()
    worker._target = Mock(side_effect=refused)
    worker._follow_move = Mock(side_effect=refused)
    worker._follow_check = (lambda pid: worker._follow_slot(pid, "T2", 9)) if in_follow else Mock()
    with caplog.at_level(logging.DEBUG, logger=loads.__name__):
        worker._follow_run()
    messages = [r.getMessage() for r in caplog.records if r.name == loads.__name__ and r.levelno >= logging.WARNING]
    assert len(messages) == 1 and "sealed_source" in messages[0]
    assert "/private/store" not in caplog.text
    assert set(worker._uncleared["p"]) == {"T0", "T1"}       # both are tried again later


def test_follow_refusal_retains_backoff_and_skips_failure_detail(caplog, refused):
    worker = loads.LoadsMixin()
    worker._follow_fail = {}
    worker._follow_clock = lambda: 10.0
    worker._follow_move = Mock(side_effect=refused)
    with caplog.at_level(logging.DEBUG, logger=loads.__name__):
        assert worker._follow_slot("p", "s", 2) is False
    assert worker._follow_fail["p"][0] > 10
    assert "sealed_source" in caplog.text and dm.ACTIONS["sealed_source"] in caplog.text
    assert "/private/store" not in caplog.text and "Spoolman could not follow" not in caplog.text


def test_usage_refused_is_not_an_empty_export(monkeypatch, refused):
    printer = SimpleNamespace(serial="one", family="klipper")
    monkeypatch.setattr(csv_io.registry, "load", lambda: {"one": printer})
    monkeypatch.setattr(csv_io.registry, "display_name", lambda p: p.serial)
    monkeypatch.setattr(analytics, "configured_usage_registry", lambda: {})
    read = Mock(side_effect=refused)
    mgr = SimpleNamespace(klipper=SimpleNamespace(usage=read))
    with pytest.raises(dm.DatastoreRefused) as error:
        csv_io._export_usage(printers_mgr=mgr)
    assert error.value.reason == "sealed_source" and error.value.action == dm.ACTIONS["sealed_source"]
    read.side_effect = OSError("printer offline")
    assert csv_io._export_usage(printers_mgr=mgr)


def test_catalog_summary_and_key_refuse_without_disclosing_path(monkeypatch):
    menu = config_menu._ConfigMenu({}, Mock())
    monkeypatch.setattr(menu, "features_on", lambda: {"library"})
    exc = dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME)
    monkeypatch.setattr(library, "status", Mock(side_effect=exc))
    text, dim = menu.summary("catalog")
    assert dim and exc.reason in text and exc.action in text and "/private/store" not in text
    guard = Mock(side_effect=exc)
    monkeypatch.setattr(dm, "guard_store", guard)
    with pytest.raises(dm.DatastoreRefused):
        menu.key_set()
    guard.assert_called_once_with("S08", config_menu.config.paths().etc / config_menu.KEY_FILE)
    text = menu.row_value(config_menu._ITEMS["apikey"])
    assert exc.reason in text and exc.action in text and "/private/store" not in text


def test_a_refused_clear_waits_before_it_is_tried_again(caplog):
    worker = _clearing_worker()
    worker._target = Mock(side_effect=dm.DatastoreRefused("sealed_source", "/private/store", mode=dm.HOME))
    worker._follow_check = Mock()                            # no change on the printer: only the clears
    with caplog.at_level(logging.WARNING, logger=loads.__name__):
        for _ in range(8):
            worker._follow_q.get.side_effect = ["p", None]
            worker._follow_run()
    assert worker._target.call_count == 2                   # once for each slot, then both wait
    assert all(until > 10.0 for until, _ in worker._uncleared["p"].values())
    assert len([r for r in caplog.records if r.name == loads.__name__]) == 2


def test_a_database_that_refuses_connections_logs_one_line_and_pauses(caplog):
    worker = loads.LoadsMixin()
    worker.add_listener = Mock()
    worker._loads_init()
    worker._follow_clock = lambda: 10.0
    worker._conn = Mock(return_value=Mock(state="connected", sub=Mock(connected=True)))
    worker._current = Mock(side_effect=OSError("connection refused"))
    worker._follow_q = Mock()
    worker._follow_q.empty.return_value = True
    with caplog.at_level(logging.WARNING, logger=loads.__name__):
        for _ in range(8):                                   # one status update each, all within the pause
            worker._follow_q.get.side_effect = ["p", None]
            worker._follow_run()
    records = [r for r in caplog.records if r.name == loads.__name__]
    assert len(records) == 1 and not records[0].exc_info
    assert worker._current.call_count == 1


def test_two_slots_refused_in_one_follow_pass_log_one_line(caplog, refused):
    worker = loads.LoadsMixin()
    worker._follow_fail = {}
    worker._follow_clock = lambda: 10.0
    worker._follow_move = Mock(side_effect=refused)
    with caplog.at_level(logging.WARNING, logger=loads.__name__):
        assert worker._follow_slot("p", "T0", 2) is False
        assert worker._follow_slot("p", "T1", 3) is False
    assert len([r for r in caplog.records if r.name == loads.__name__]) == 1
