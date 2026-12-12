"""RTA-X0171: follow mode reads the held (returned by hand) slots of a printer while `return_spool` adds one from another
thread. The second must not break the first ("dictionary changed size during iteration"). The race is made certain: the
held dict hands out its first entry, and then a real `return_spool` runs on a second thread before the walk goes on."""
from __future__ import annotations

import threading
from types import SimpleNamespace

from spoolwarden import inventory
from spoolwarden.bridge import loading, registry
from spoolwarden.bridge.klipper.manager import KlipperFamily

PID = "P1"      # the printer of the race


class _PausingDict(dict):
    """A dict that runs `hook` once, after it has handed out its first entry to a walk over it."""

    hook = None         # set by the test: what happens in the middle of the walk

    def items(self):
        for n, kv in enumerate(super().items()):      # the live view: a key added meanwhile breaks this walk
            yield kv
            if n == 0 and self.hook is not None:
                hook, self.hook = self.hook, None
                hook()


def test_a_return_made_during_the_follow_walk_does_not_break_it(monkeypatch):
    fam = KlipperFamily(None)
    live = SimpleNamespace(state="connected", sub=SimpleNamespace(connected=True))
    calls = []      # the conn handed out, one per call: only the follow walk (the first call) sees a printer

    def once(pid):
        if not calls:
            calls.append(pid)
            return live
        return None

    monkeypatch.setattr(fam, "_conn", once)
    monkeypatch.setattr(fam, "_current", lambda pid: {"T0": 11, "T1": 12})
    monkeypatch.setattr(fam, "_location", lambda pid, label: "P - ")
    monkeypatch.setattr(registry, "load", lambda: {PID: object()})
    monkeypatch.setattr(loading, "_spool", lambda sm, sid: {"id": 7, "location": "P - T9"})
    monkeypatch.setattr(inventory, "return_spool", lambda *a, **kw: {})
    fam._seen[PID] = {"T0": 11, "T1": 12}
    held = _PausingDict({"T0": 5, "T1": 6})      # both differ from what the printer shows: both are pruned
    fam._returned[PID] = held
    errors = []

    def racer_body():
        try:
            fam.return_spool(None, PID, 7)
        except Exception as e:  # noqa: BLE001 - the test reports it
            errors.append(e)

    racer = threading.Thread(target=racer_body)

    def mid_walk():
        racer.start()
        racer.join(0.5)         # with the held slots locked, the return waits for the walk

    held.hook = mid_walk
    fam._follow_check(PID)      # RuntimeError "changed size during iteration" while unlocked
    racer.join(5)
    assert not errors, errors
    assert fam._returned[PID].get("T9") == 7, "the return was not kept"
