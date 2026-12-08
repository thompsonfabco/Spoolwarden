"""Scoped observed storage, device retention, and private configured network diagnostics."""
import socket
import ssl
import time
from types import SimpleNamespace

import pytest

from spoolwarden import operations_assurance as ops
from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.setting_changes import setting_changes
from fakes.workshop_hub import hub_app  # noqa: F401 - disposable Hub and local code authority


def test_config_values_require_typed_public_vocabulary():
    before = {"local_intake.tier": "SECRET", "appearance.theme": "console", "setup.hosts": ["sensitive"]}
    after = {"local_intake.tier": "cpu", "appearance.theme": "palette", "setup.hosts": ["secret.example"],
             "private_key": "PEM", "token": "secret", "password": "secret", "reads_per_day": "secret"}
    assert setting_changes(before, after) == {"changes": "appearance.theme: console → palette, local_intake.tier: ? → cpu"}
    assert setting_changes({}, {"reads_per_day": True, "intake.history_keep": -5}) == {}


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_STATE", str(tmp_path))
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(ops.config, "load", lambda: {"modules": {"server": True}, "inventory_backend": "native", "spoolman_url": NATIVE_URL})
    monkeypatch.setattr(ops, "native_db", lambda: tmp_path / "inventory.db")      # the inventory file is not there: no size to report
    ops.activate(True)
    return tmp_path


def test_observed_disk_range_device_gaps_and_expiry(enabled, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(ops, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(ops.pairing, "devices", lambda: [{"id": "station", "last_seen": clock[0]-60}])
    monkeypatch.setattr(ops, "storage_snapshot", lambda cfg: {"telemetry_bytes": int(clock[0]), "state_free": 864000})
    for _ in range(6):
        ops.sample()
        ops.sample()
        clock[0] += ops.INTERVAL
    view = ops.report()
    assert len(view["samples"]) == 6
    assert view["telemetry_forecast"]["earliest_days"] == 10
    assert view["inventory_forecast"] is None
    assert ops.report(True)["samples"][-1]["devices"][0]["version"] is None
    clock[0] += ops.WINDOW
    assert ops.report(True)["samples"] == []
    assert ops.report()["telemetry_forecast"] is None


def test_storage_includes_index_and_page_and_a_missing_inventory_database(enabled):
    (enabled / "telemetry-history.json").write_bytes(b"known")
    (enabled / "telemetry-history.json.page-00").write_bytes(b"data")
    (enabled / ("telemetry-history.json.projection-20001-" + "a" * 64 + "-0")).write_bytes(b"edge")
    sample = ops.storage_snapshot(ops.config.load())
    assert sample["telemetry_bytes"] == 13
    assert sample["inventory_bytes"] is None


@pytest.mark.parametrize(("exc","expected"), [(TimeoutError(), "timeout"), (socket.gaierror(), "dns_failed"),
                         (ssl.SSLCertVerificationError("sensitive endpoint"), "invalid_tls"), (OSError(), "unreachable")])
def test_probe_only_uses_configured_transport_and_returns_public_code(enabled, monkeypatch, exc, expected):
    def fail(address, timeout):
        assert address == ("127.0.0.1", 7913)      # the built-in inventory's own address, nothing a caller names
        raise exc
    monkeypatch.setattr(ops.socket, "create_connection", fail)
    assert ops.probe() == expected


def test_hub_restricts_operational_evidence_and_forbids_caller_targets(hub_app, monkeypatch):
    from starlette.testclient import TestClient
    from test_setup_page import CODE
    endpoint = "/setup/api/operations/assurance"
    origin = {"Origin": "https://127.0.0.1"}
    monkeypatch.setattr(ops, "probe", lambda: "invalid_tls")
    with TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert client.get(endpoint).status_code == 403
        assert client.get("/setup/api/operations/devices").status_code == 403
        assert client.get(endpoint, headers={"X-Setup-Code": CODE}).status_code == 200
        refused = client.post(endpoint, json={"code": CODE, "action": "probe", "target": "https://other.example"}, headers=origin)
        assert refused.status_code == 400
        assert client.post(endpoint, json={"code": CODE, "action": "probe"}, headers=origin).json() == {"result": "invalid_tls"}
        result = client.post(endpoint, json={"code": CODE, "action": "tracking", "on": True}, headers=origin)
        assert result.status_code == 200 and result.json()["enabled"]
        assert client.get("/setup/api/operations/devices", headers={"X-Setup-Code": CODE}).json()["samples"] == []


def test_general_save_and_dry_run_emit_only_safe_changes(enabled, monkeypatch):
    from spoolwarden.helper import ops_storage
    cfg = {"appearance": {"theme": "console"}, "server_name": "private value"}
    written = []
    emitted = []
    monkeypatch.setattr(ops_storage.config, "load", lambda: dict(cfg, appearance={"theme": "console"}))
    monkeypatch.setattr(ops_storage.config, "save", written.append)
    monkeypatch.setattr(ops_storage._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_storage, "_emit_settings_changed", lambda **values: emitted.append(values))
    edit = {"values": {"appearance.theme": "palette", "server_name": "sensitive new value"}}
    ops_storage._general_group({**edit, "dry_run": True})
    assert not written and not emitted
    ops_storage._general_group(edit)
    assert len(written) == 1
    assert emitted == [{"group": "general", "names": "appearance.theme,server_name",
                        "changes": "appearance.theme: console → palette"}]


def test_only_growth_check_uses_the_existing_disk_warning_switch(enabled):
    from spoolwarden import alerts
    settings = alerts.load()
    event = {"kind": "check.failed", "condition": {"key": "check:extension.server.inventory-growth"}}
    assert alerts.is_alert(event, settings)
    assert not alerts.is_alert({**event, "kind": "check.ok"}, settings)
    assert not alerts.is_alert({**event, "condition": {"key": "check:other"}}, settings)
    settings["types"]["storage"] = False
    assert not alerts.is_alert(event, settings)


def test_exported_settings_diff_contains_only_typed_public_changes(hub_app):
    import csv
    import io
    from starlette.testclient import TestClient
    from spoolwarden.helper import ops_storage
    from test_setup_page import CODE

    canaries = {"password": "fixture-password-do-not-export", "token": "fixture-token-do-not-export",
                "certificate_private_key": "fixture-private-key-do-not-export"}
    previous = {"appearance.theme": "console", "local_intake.tier": canaries["password"]}
    changed = {**canaries, "appearance.theme": "palette", "local_intake.tier": "cpu"}
    ops_storage._emit_settings_changed(group="general", **setting_changes(previous, changed))
    headers = {"X-Setup-Code": CODE}
    with TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        ordinary = client.get("/setup/api/export/activity.csv", headers=headers)
        exported = client.get("/setup/api/export/enterprise_activity.csv", headers=headers)
    assert ordinary.status_code == 200 and "settings.changed" not in ordinary.text
    assert exported.status_code == 200, exported.text
    rows = list(csv.reader(io.StringIO(exported.text)))
    assert any("settings.changed" in row and "appearance.theme: console → palette, local_intake.tier: ? → cpu" in row
               for row in rows)
    assert all(secret not in exported.text for secret in canaries.values())


def test_forecast_crossing_warns_once_clears_and_rearms(enabled, monkeypatch):
    from spoolwarden import alerts, events, event_sink, watch
    from spoolwarden.core import maintenance

    clock = [time.time()]
    free = [2 * 86400]
    monkeypatch.setattr(ops, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(ops.pairing, "devices", lambda: [])
    monkeypatch.setattr(ops, "storage_snapshot", lambda cfg: {"telemetry_bytes": int(clock[0]), "state_free": free[0]})
    recorded = events.EventStore(enabled / "growth-events")
    sink = event_sink.StoreSink(recorded)
    def tick():
        ops.sample()
        rows = [r for r in maintenance.health_rows(ops.config.load()) if r.key == "extension.server.telemetry-growth"]
        watch.check_rows(sink, rows)
        clock[0] += ops.INTERVAL
    for _ in range(8):
        tick()
    free[0] = 15 * 86400
    tick()
    tick()
    free[0] = 2 * 86400
    tick()
    tick()
    transitions = recorded.read(kinds=["check.failed", "check.ok"])["events"]
    assert [e["kind"] for e in transitions] == ["check.failed", "check.ok", "check.failed"]
    assert {e["condition"]["key"] for e in transitions} == {"check:extension.server.telemetry-growth"}
    assert [alerts.is_alert(e, alerts.load()) for e in transitions] == [True, False, True]
