"""RTA-X0141: Unload and Clear slot end the slot's waiting assignment under the slot lock, so a new assignment made for that
slot while the unload is running is not ended by it. The printer side (`loading.unload` / `loading.clear`) is a stand-in that
lets a second request assign the slot while it runs; the pending store is the real one."""
from __future__ import annotations

import threading

import pytest

from spoolwarden.bridge import loading, pending

SERIAL, SLOT = "P1", "A1"      # the printer and slot of the race


@pytest.mark.parametrize("action", ["unload", "clear_slot"])
def test_an_assignment_made_during_an_unload_survives_it(monkeypatch, action):
    store = pending.Store(start_thread=False)
    store.add(None, None, SERIAL, SLOT, 7)                    # the old assignment, which the unload ends
    racer = threading.Thread(target=lambda: store.add(None, None, SERIAL, SLOT, 9))      # a new assignment of the slot

    def printer_side(*a, **kw):
        racer.start()
        racer.join(0.5)                                       # with the slot held, the new assignment waits for the unload
        return {"ok": True}

    monkeypatch.setattr(loading, "_label", lambda serial, label: label)
    monkeypatch.setattr(loading, "unload", printer_side)
    monkeypatch.setattr(loading, "clear", printer_side)
    monkeypatch.setattr(loading, "clear_view", lambda r, ended: {**r, "waiting_ended": ended})
    getattr(pending, action)(None, None, SERIAL, SLOT, False, store=store)
    racer.join(5)
    jobs = store.jobs()
    assert (SERIAL, SLOT) in jobs, "the unload ended an assignment made after it started"
    assert jobs[(SERIAL, SLOT)].spool_id == 9
