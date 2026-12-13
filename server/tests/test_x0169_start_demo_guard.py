"""RTA-X0169: the demo does not finish the Hub's real Getting started list.

The Getting started card is finished for good (`firstrun.finish`) once every step reads done. While the demo runs,
the steps read the demo's made-up printers, slots and spools, so the real list could be finished by the demo and stay
hidden after it ended. Now the list is only finished while the demo is off."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden import demo, firstrun, getting_started
from spoolwarden.setup_console import start_tab

PAGE = SimpleNamespace(_last_backup=lambda: None)  # the setup page as the card reads it: no backup made


@pytest.fixture
def all_done(monkeypatch):
    """Every step reads done; returns the list of finish() calls."""
    monkeypatch.setattr(getting_started, "view", lambda backup_done: {"show": True, "done": 9, "total": 9})
    finished = []
    monkeypatch.setattr(firstrun, "finish", lambda: finished.append(1) or True)
    return finished


def test_the_demo_does_not_finish_the_real_list(all_done, monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: True)
    assert start_tab._view(PAGE)["done"] == 9
    assert all_done == []


def test_with_the_demo_off_every_step_done_finishes_the_list(all_done, monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    start_tab._view(PAGE)
    assert all_done == [1]
