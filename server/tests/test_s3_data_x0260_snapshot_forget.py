"""RTA-X0260: two slots loaded at once each drop themselves from the pending slot snapshot (`snapshot.forget`). Each is a
read, a change and a write of one file, so without a lock one write undoes the other and a restore would later overwrite
the slot that was loaded. The race is made certain: the first forget pauses between its read and its write while a
second one runs."""
from __future__ import annotations

import threading

import pytest

from spoolwarden.bridge import snapshot

SERIAL = "01P00A000000001"      # the printer whose snapshot is edited


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))


def _slot(n: int) -> dict:
    return {"label": f"A{n}", "ams_id": 0, "tray_id": n, "setting": {"tray_type": "PLA"}}


def test_two_forgets_at_once_both_take_effect(monkeypatch):
    snapshot.save(SERIAL, "slottest", [_slot(0), _slot(1), _slot(2)])
    real_save = snapshot.save
    second = threading.Thread(target=snapshot.forget, args=(SERIAL, 0, 1))      # the other slot's forget
    paused = []     # set once the first forget has paused

    def save_after_the_other(*a, **kw):
        if not paused:
            paused.append(True)
            second.start()
            second.join(0.5)        # with the file locked, the second forget waits for this one
        real_save(*a, **kw)

    monkeypatch.setattr(snapshot, "save", save_after_the_other)
    snapshot.forget(SERIAL, 0, 0)
    second.join(5)
    left = [(s["ams_id"], s["tray_id"]) for s in snapshot.load(SERIAL)["slots"]]
    assert left == [(0, 2)], "a forget undid the other"
