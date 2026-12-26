"""Small faults the runs on installed Hubs found: what a refusal, the watcher and a PC's output say."""
from __future__ import annotations

import copy

import pytest

from spoolwarden import config, modules, watch
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.plugins.print_management import service


def test_a_refusal_for_open_work_names_the_next_step(monkeypatch):
    before = config.load()
    before["modules"].update(server=True, enterprise=True, print_management=True)
    before.setdefault("print_management", {})["draining"] = True
    after = copy.deepcopy(before)
    after["modules"]["print_management"] = False
    monkeypatch.setattr(service, "_store_reader", lambda: type("R", (), {"production_drain_clear": lambda self: False})())
    with pytest.raises(modules.DrainError) as refused:
        service.validate_transition(before, after)
    assert "under Production" in str(refused.value) and "sudo spoolwarden print-management drain" in str(refused.value)


def test_the_watcher_says_once_that_the_database_is_away(caplog):
    def away():
        raise StoreUnavailable("no database", reason="unreachable")
    paused: dict = {}
    with caplog.at_level("INFO", logger=watch.log.name):
        assert watch._attempt(paused, "production ingest", away) is None
        assert watch._attempt(paused, "production ingest", away) is None
        assert watch._attempt(paused, "production ingest", lambda: 7) == 7
    said = [r.getMessage() for r in caplog.records]
    assert said == ["watcher: production ingest paused (unreachable): the database cannot be reached",
                    "watcher: production ingest resumed"]
    assert not any(r.exc_info for r in caplog.records)
