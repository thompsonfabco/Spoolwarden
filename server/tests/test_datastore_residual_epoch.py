"""Backup epoch diagnostics must not hide the database mode."""
import sys
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm, status
from spoolwarden.enterprise.store import datastore_epoch
from spoolwarden.station.page import catalogue_text


@pytest.mark.parametrize("failure", ["import", "read"])
def test_epoch_error_keeps_mode_and_generation(monkeypatch, failure):
    state = dm.ModeState(dm.ENTERPRISE_PG, record=dm.Record(dm.ENTERPRISE_PG, generation=19))
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    if failure == "import":
        monkeypatch.setitem(sys.modules, datastore_epoch.__name__, None)
    else:
        monkeypatch.setattr(datastore_epoch, "epoch_warning", Mock(side_effect=ValueError("/private/backup")))

    (row,) = status.datastore_rows()
    assert row.key == "hub.datastore-mode" and row.state == status.FAIL
    assert "PostgreSQL" in row.text and "generation 19" in row.text
    assert "backup epoch" in row.text and "datastore verify" in row.fix
    assert "/private" not in row.text + row.fix


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_other_modes_skip_epoch_check(monkeypatch, mode):
    reason = {dm.MIGRATING: "migrating", dm.RECOVERY_REQUIRED: "record_missing"}.get(mode, "")
    state = dm.ModeState(mode, reason)
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    warning = Mock()
    monkeypatch.setattr(datastore_epoch, "epoch_warning", warning)

    (row,) = status.datastore_rows()
    warning.assert_not_called()
    assert catalogue_text(f"datastore_mode_{mode.lower()}", mode) in row.text
    assert row.state == (status.FAIL if reason else status.OK)
    if reason:
        assert dm.REASONS[reason] in row.text and reason not in row.text and row.fix == state.action
