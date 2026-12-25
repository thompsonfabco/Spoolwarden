"""One inaccessible status source must not suppress the database readiness checks."""
from unittest.mock import Mock
import os

import pytest

from spoolwarden import alerts_api, cli, config, datastore_mode as dm, status
from spoolwarden.bridge import hardware
from spoolwarden.bridge.klipper import hardware as klipper_hardware
from spoolwarden.enterprise.store import datastore_epoch
from spoolwarden.inventory_client import InventoryError


posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.O_NOFOLLOW: the Linux record reader of datastore_mode")    # it pretends to be a Linux Hub


@posix_only
def test_bound_server_keeps_status_rows(monkeypatch, tmp_path):
    for name in ("ETC", "STATE"):
        monkeypatch.setenv("SPOOLWARDEN_" + name, str(tmp_path / name))
    state = dm.ModeState(dm.ENTERPRISE_PG, record=dm.Record(dm.ENTERPRISE_PG, generation=17))
    monkeypatch.setattr(dm, "windows", lambda: False)
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    monkeypatch.setattr(datastore_epoch, "epoch_warning", lambda: "")
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    monkeypatch.setattr(status.modules, "enabled", lambda cfg: {"server", "enterprise", "printers"})
    for name in ("storage_rows", "inventory_rows", "_forwarded_loopback_rows", "alerts_rows",
                 "siem_rows", "admin_sign_in_rows", "satellite_rows"):
        monkeypatch.setattr(status, name, lambda *args: ())
    db = status.Row(status.FAIL, "Database unavailable", "Check database", key="hub.enterprise-db")
    monkeypatch.setattr(status, "enterprise_db_rows", lambda cfg: [db])
    refused = dm.DatastoreRefused("sealed_source", "/private/override")
    native = InventoryError("private error", 503, dm.refusal_fields(refused))
    monkeypatch.setattr(hardware, "load", Mock(side_effect=refused))
    monkeypatch.setattr(klipper_hardware, "load", Mock(side_effect=native))
    monkeypatch.setattr(status.pairing, "devices", Mock(side_effect=refused))
    monkeypatch.setattr(status, "device_warning", Mock(side_effect=refused))
    monkeypatch.setattr(cli, "_reads_today", Mock(side_effect=refused))

    rows = {row.key: row for row in status.rows(config.DEFAULTS)}
    assert rows["hub.enterprise-db"] == db
    assert rows["hub.datastore-mode"].text == "database mode: PostgreSQL (generation 17)"
    for key in ("devices.paired", "devices.out-of-date", "label-reader.reads-today",
                "printers.hardware-data", "printers.klipper-hardware-data"):
        row = rows[key]
        assert row.state == status.FAIL and "sealed_source" in row.text
        assert row.fix == refused.action and "private" not in row.text


@pytest.mark.parametrize("blocked", ["storage", "running_low"])
def test_json_numbers_preserve_available_values(monkeypatch, blocked):
    refusal = dm.DatastoreRefused("sealed_source")
    storage = Mock(return_value={"filesystems": [], "items": []})
    low = Mock(return_value=4)
    if blocked == "storage":
        storage.side_effect = refusal
    else:
        low.side_effect = InventoryError("private error", 503, dm.refusal_fields(refusal))
    monkeypatch.setattr(alerts_api, "storage_view", storage)
    monkeypatch.setattr(status, "low_spools", low)
    assert status.numbers() == {"storage": None if blocked == "storage" else storage.return_value,
                                "running_low": None if blocked == "running_low" else 4}
