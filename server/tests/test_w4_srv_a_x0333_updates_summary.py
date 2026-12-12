"""RTA-X0333: the Updates line of the navigation says "up to date" only after a check found nothing newer; with no
check saved (or an unreadable one) it says the version has not been checked yet."""
from __future__ import annotations

from spoolwarden import updates
from spoolwarden.setup_console import summaries


def _summary(monkeypatch, latest, newer):
    monkeypatch.setattr(updates, "summary", lambda: {"installed": "0.8.2", "latest": latest, "newer": newer,
                                                     "checked_at": None, "half_install": None})
    return summaries._updates()


def test_x0333_no_saved_check_is_not_called_up_to_date(monkeypatch):
    assert _summary(monkeypatch, None, False) == "0.8.2 · not checked yet"


def test_x0333_a_check_that_found_nothing_newer_is_up_to_date(monkeypatch):
    assert _summary(monkeypatch, "0.8.2", False) == "0.8.2 · up to date"


def test_x0333_a_newer_release_is_named(monkeypatch):
    assert _summary(monkeypatch, "0.8.3", True) == "0.8.3 is available"
