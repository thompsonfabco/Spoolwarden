"""An import whose store is in keeps its report when the Hub's services do not start again afterwards (RTA-X0034)."""
from __future__ import annotations

import os

import pytest

from spoolwarden import config, inventory_migration as mig
from test_inventory_migration import (  # noqa: F401  (a native Hub, a fake source, root stood in for by the test user)
    NATIVE_URL, OTHER_URL, _store, api, into, native, root_owner, scratch)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX ownership")  # whole-module skip


def test_x0034_a_start_that_fails_after_the_import_keeps_the_report_and_says_so(native, into, api, monkeypatch, capsys):  # noqa: F811
    _store(native)
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL)
    config.save(cfg)
    mig.write_request("inventory_import_url", url=OTHER_URL)

    def systemctl(*args):
        if args[0] == "start":
            raise mig.MigrationError("systemctl start did not complete. Check the Hub system log.")
        return "inactive"

    monkeypatch.setattr(mig, "_systemctl", systemctl)
    assert mig.run_pending() == 1
    report = mig.read_report()
    assert report is not None and report.counts == mig.Counts(1, 1, 1)          # the import is in and said
    assert any("did not start again" in n for n in report.notes)
    out = capsys.readouterr().out
    assert "Imported 1 vendors, 1 filaments and 1 spools." in out
    assert "error: The inventory was imported, but the Hub's services did not start again" in out
