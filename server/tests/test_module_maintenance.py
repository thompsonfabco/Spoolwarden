"""Module maintenance and health checks use the existing trusted feature gate."""
from types import SimpleNamespace

import pytest

from spoolwarden.core import maintenance, plugins


def fixture(monkeypatch, tasks=(), checks=()):
    module = SimpleNamespace(meta=SimpleNamespace(name="extra"), maintenance_tasks=tasks,
                             health_checks=checks)
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg: (module,) if cfg.get("on") else ())
    monkeypatch.setattr(maintenance.demo, "is_on", lambda: False)
    import json
    monkeypatch.setattr(maintenance.operational_state, "read", lambda path, default: json.loads(path.read_text()) if path.exists() else default)
    monkeypatch.setattr(maintenance.operational_state, "write", lambda path, value: path.write_text(json.dumps(value)))


def test_maintenance_cadence_failure_and_module_switch(monkeypatch, tmp_path):
    now, seen, cfg = [0.0], [], {"on": True}
    def bad():
        seen.append("bad")
        raise RuntimeError("private")
    fixture(monkeypatch, (maintenance.MaintenanceTask("extra.bad", 300, bad),
                           maintenance.MaintenanceTask("extra.good", 600, lambda: seen.append("good"))))
    loop = maintenance.MaintenanceLoop(clock=lambda: now[0], wall_clock=lambda: now[0],
                                      config_loader=lambda: cfg, path=tmp_path / "schedule.json")
    assert loop.tick() == 1
    assert loop.tick() == 0
    now[0] = 300
    assert loop.tick() == 0
    now[0] = 600
    assert loop.tick() == 1
    assert seen == ["bad", "good", "bad", "bad", "good"]
    cfg["on"] = False
    assert loop.tick() == 0
    cfg["on"] = True
    assert loop.tick() == 1


def test_health_check_failures_do_not_expose_callback_payload(monkeypatch):
    def bad():
        raise RuntimeError("private token")
    fixture(monkeypatch, checks=(maintenance.HealthCheck("extra.bad", "Extra check", "Hub", bad),
                                 maintenance.HealthCheck("extra.good", "Another check", "Hub", lambda: True)))
    rows = maintenance.health_rows({"on": True})
    assert [(row.key, row.state) for row in rows] == [
        ("extension.extra.bad", "fail"), ("extension.extra.good", "ok")]
    assert "private token" not in str(rows)
    monkeypatch.setattr(maintenance.demo, "is_on", lambda: True)
    assert maintenance.health_rows({"on": True}) == []


def test_foreign_module_task_rejected(monkeypatch):
    fixture(monkeypatch, (maintenance.MaintenanceTask("other.job", 300, lambda: None),))
    with pytest.raises(ValueError):
        maintenance.configured_tasks({"on": True})


def test_durable_cadence_survives_restart_and_clock_rollback(monkeypatch, tmp_path):
    wall, seen = [1000.0], []
    fixture(monkeypatch, (maintenance.MaintenanceTask("extra.job", 300, lambda: seen.append(1)),))
    path = tmp_path / "schedule.json"
    def new():
        return maintenance.MaintenanceLoop(clock=lambda: wall[0], wall_clock=lambda: wall[0],
                                          config_loader=lambda: {"on": True}, path=path)
    assert new().tick() == 1
    wall[0] += 60
    assert new().tick() == 0
    wall[0] = 900
    assert new().tick() == 0
    wall[0] += 300
    assert new().tick() == 1
    assert seen == [1, 1]


def test_schedule_write_failure_prevents_dispatch(monkeypatch, tmp_path):
    fixture(monkeypatch, (maintenance.MaintenanceTask("extra.job", 300, lambda: pytest.fail("unrecorded dispatch")),))
    def unavailable(*args):
        raise OSError("disk full")
    monkeypatch.setattr(maintenance.operational_state, "write", unavailable)
    loop = maintenance.MaintenanceLoop(config_loader=lambda: {"on": True}, path=tmp_path / "schedule.json")
    with pytest.raises(OSError):
        loop.tick()
