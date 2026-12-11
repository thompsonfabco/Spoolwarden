"""RTA-X0225 (station part): a Weigh Station without a USB tag reader logs the missing reader once, not a warning every
5 s for as long as it runs. The same failure again goes to debug; a new failure is a warning again.

The onnxruntime telemetry line of the row is not the station's code (no change)."""
from __future__ import annotations

import logging
import sys
import threading
import types

from spoolwarden.station import nfc as station_nfc


class _Stop(threading.Event):
    """nfc_stop that ends the loop after `n` retry waits, without sleeping."""

    def __init__(self, n):
        super().__init__()
        self.left = n  # retry waits before the loop is told to stop

    def wait(self, timeout=None):
        self.left -= 1
        if self.left <= 0:
            self.set()
        return self.is_set()


def _fake_nfcpy(monkeypatch):
    mod = types.ModuleType("nfc")
    clf = types.ModuleType("nfc.clf")
    clf.RemoteTarget = lambda *a: None
    mod.clf = clf
    mod.ContactlessFrontend = lambda path: (_ for _ in ()).throw(OSError("unreachable"))
    monkeypatch.setitem(sys.modules, "nfc", mod)
    monkeypatch.setitem(sys.modules, "nfc.clf", clf)


def test_no_reader_is_one_warning_not_one_every_5_s(monkeypatch, caplog):
    _fake_nfcpy(monkeypatch)
    monkeypatch.setattr(station_nfc, "nfc_path", lambda: None)
    monkeypatch.setattr(station_nfc, "nfc_stop", _Stop(6))
    with caplog.at_level(logging.DEBUG, logger=station_nfc.log.name):
        station_nfc.nfc_loop()
    retries = [r for r in caplog.records if "retrying in 5 s" in r.getMessage()]
    assert len(retries) == 6
    assert [r.levelno for r in retries].count(logging.WARNING) == 1
