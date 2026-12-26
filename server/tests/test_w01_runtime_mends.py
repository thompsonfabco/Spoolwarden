"""Small faults the runs on installed Hubs found: what a refusal, the watcher and a PC's output say."""
from __future__ import annotations

import copy

import pytest

from spoolwarden import config, modules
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
