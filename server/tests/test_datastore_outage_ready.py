"""A refused datastore must keep a restored Hub out of service even with healthy inventory."""
import os

import pytest

from spoolwarden import cli, config, datastore_mode as dm, hub_ready, status
from spoolwarden.station.page import catalogue_text


def _assert_not_ready(monkeypatch, reason):
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    monkeypatch.setattr(status.modules, "enabled", lambda cfg: {"server"})
    monkeypatch.setattr(status, "inventory_rows", lambda cfg, on: [
        status.Row(status.OK, "inventory answering", key="hub.inventory"),
    ])
    monkeypatch.setattr(hub_ready, "WAIT_SECONDS", 0)
    (failure,) = hub_ready.wait(config.DEFAULTS)
    assert failure.key == "hub.datastore-mode"
    assert failure.state == status.FAIL
    assert catalogue_text("datastore_mode_recovery_required", "") in failure.text and dm.REASONS[reason] in failure.text


def test_restore_refuses_recovery_required(monkeypatch):
    state = dm.ModeState(dm.RECOVERY_REQUIRED, "record_unreadable")
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    _assert_not_ready(monkeypatch, "record_unreadable")


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name == "nt", reason="Windows uses fixed HOME without migration seals")
def test_restore_refuses_sealed_inventory(tmp_path, monkeypatch):
    etc = tmp_path / "etc"
    etc.mkdir()
    store = tmp_path / "inventory" / "inventory.db"
    store.parent.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(store))
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "authority" / dm.RECORD_NAME)
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc, store.parent))
    dm.seal_path(store).write_text("cutover-1", encoding="utf-8")
    dm.forget_cache()
    try:
        assert dm.establish().state.reason == "sealed_source"
        _assert_not_ready(monkeypatch, "sealed_source")
    finally:
        dm.forget_cache()
