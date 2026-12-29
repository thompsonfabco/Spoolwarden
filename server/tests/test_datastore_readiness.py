"""Database readiness at the Checks and HTTP boundaries."""
from unittest.mock import Mock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import cli, config, datastore_mode as dm, status
from spoolwarden.api import routes_core
from spoolwarden.enterprise.store import datastore_epoch
from spoolwarden.station.page import catalogue_text


def test_epoch_warning_is_part_of_the_single_mode_row(monkeypatch):
    state = dm.ModeState(dm.ENTERPRISE_PG, record=dm.Record(dm.ENTERPRISE_PG, generation=17))
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    monkeypatch.setattr(datastore_epoch, "epoch_warning", lambda: "backup pending for nightly.dump")
    monkeypatch.setattr(cli, "_no_systemd", lambda: True)
    monkeypatch.setattr(status.modules, "enabled", lambda cfg: {"server"})
    for name in ("inventory_rows", "storage_rows", "alerts_rows", "siem_rows", "satellite_rows"):
        monkeypatch.setattr(status, name, lambda *args: ())
    monkeypatch.setattr(status.pairing, "devices", lambda: [])
    monkeypatch.setattr(status, "_outdated_devices", lambda: 0)
    monkeypatch.setattr(cli, "_reads_today", lambda: 0)

    (row,) = [r for r in status.rows(config.DEFAULTS) if r.key == "hub.datastore-mode"]
    assert row.state == status.FAIL and "nightly.dump" in row.text
    assert "PostgreSQL" in row.text and "generation 17" in row.text
    assert "datastore verify" in row.fix


@pytest.mark.parametrize("mode, reason", [
    (dm.MIGRATING, "migrating"),
    (dm.RECOVERY_REQUIRED, "cutover_row"),
    (dm.RECOVERY_REQUIRED, "identity_mismatch"),
    (dm.RECOVERY_REQUIRED, "cutover_unreadable"),
])
def test_checks_explain_unavailable_mode(monkeypatch, mode, reason):
    state = dm.ModeState(mode, reason, record=dm.Record(mode, generation=8))
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    (row,) = status.datastore_rows()
    assert row.key == "hub.datastore-mode" and row.state == status.FAIL
    assert catalogue_text(f"datastore_mode_{mode.lower()}", mode) in row.text and "generation 8" in row.text
    assert reason not in row.text and dm.REASONS[reason] in row.text
    assert row.fix == state.action
    if mode == dm.MIGRATING:
        assert "maintenance" in row.text


def test_health_refusal_uses_one_snapshot_during_transition(monkeypatch):
    state = dm.ModeState(dm.RECOVERY_REQUIRED, "sealed_source", record=dm.Record(dm.RECOVERY_REQUIRED, generation=9),
                         record_action=dm.RECORD_ACTIONS["sealed_source"])
    read = Mock(side_effect=[state, dm.ModeState(dm.HOME)])
    monkeypatch.setattr(dm, "read_mode", read)
    with TestClient(Starlette(routes=[Route("/api/health", routes_core.health_get)])) as client:
        response = client.get("/api/health")
    read.assert_called_once_with()
    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["error"] == body["code"] == dm.REFUSAL_CODE
    assert body["datastore"]["generation"] == "9" and body["datastore"]["state"] == "refused"
    for key in ("mode", "reason", "action", "message"):
        assert body[key] == body["datastore"][key] == dm.refusal_fields(state.refusal())[key]


def test_unreadable_web_health_keeps_liveness_separate(monkeypatch):
    from spoolwarden.web import app as web_app

    monkeypatch.setattr(dm, "health_fields", Mock(side_effect=OSError("private path")))
    with TestClient(Starlette(routes=[Route("/health", web_app.health)])) as client:
        response = client.get("/health")
    assert response.status_code == 200 and response.content == b"ok"
    assert response.headers["X-Spoolwarden-Datastore-Mode"] == "unknown"
    assert response.headers["X-Spoolwarden-Datastore-State"] == "refused"
    assert response.headers["X-Spoolwarden-Datastore-Reason"] == "record_unreadable"
