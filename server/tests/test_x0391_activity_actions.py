"""RTA-X0391: an activity event about a printer that is still there carries the same action as a printer alert
(`{place: "printer", id}`), so every interface links it to that printer from the Hub's answer; a removed printer has
none, and only places every interface knows are given (no spool place: the Hub page links spools from the subject)."""
from __future__ import annotations

import pytest

from spoolwarden import alerts_api, event_kinds


def _ev(kind, stype="printer", sid="P1"):
    return {"kind": kind, "subject": {"type": stype, "id": sid, "name": "x"}}


@pytest.mark.parametrize("kind", ["printer.added", "printer.changed"])
def test_printer_activity_links_to_the_printer(kind):
    assert kind in event_kinds.ACTIVITY_KINDS
    assert alerts_api.action_of(_ev(kind)) == {"place": "printer", "id": "P1"}


@pytest.mark.parametrize("kind", ["printer.removed", "spool.moved", "backup.finished"])
def test_no_action_for_a_removed_printer_or_another_place(kind):
    assert alerts_api.action_of(_ev(kind)) is None


def test_every_activity_action_is_an_activity_kind_and_a_known_place():
    acts = alerts_api._ACTIVITY_ACTION
    assert set(acts) <= event_kinds.ACTIVITY_KINDS
    assert set(acts.values()) <= set(alerts_api.ACTION_LABELS)
