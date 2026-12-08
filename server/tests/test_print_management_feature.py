"""Regression checks through module discovery, public health, CLI and the configuration save boundary."""
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from spoolwarden import config, demo, modules
from spoolwarden.core import maintenance, plugins
from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management import service


def _cfg(profile="manual_core", draining=False):
    return {"modules": {"server": True, "enterprise": True, "print_management": True},
            "print_management": {"profile": profile, "draining": draining}}


@pytest.mark.parametrize("first", ["plugin", "private_api", "endpoint_registry", "upload_api", "jobs_api"])
def test_first_import_keeps_feature_visible(first):
    server = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(server))
    code = ("import importlib, sys; importlib.import_module('spoolwarden.plugins.print_management.' + sys.argv[1]); "
            "from spoolwarden import modules; assert 'print_management' in modules.MODULES")
    subprocess.run([sys.executable, "-B", "-c", code, first], cwd=server, env=env, check=True, timeout=30)


def test_discovery_and_rollback():
    plugin = plugins.discover_plugins(include_entry_points=False)["print_management"]
    assert plugin.trusted and plugin.meta.opt_in
    assert plugin.meta.depends == ("server", "enterprise")
    assert all("print_management" not in on for on in modules.MODES.values())
    assert "print_management" not in modules.module_map(modules.LEGACY)
    stripped = plugins._clone_with_trust(plugin, trusted=False)
    assert not stripped.config_validators and not stripped.health_checks
    assert {(route.method, route.path) for route in plugin.api_routes} == {
        ("POST", "/api/production/v1/admission-contexts"), ("POST", "/api/production/v1/jobs"),
        ("POST", "/api/production/v1/jobs/{id}/validate"), ("POST", "/api/production/v1/jobs/{id}/approve"),
        ("POST", "/api/production/v1/jobs/{id}/hold"), ("POST", "/api/production/v1/jobs/{id}/release"),
        ("POST", "/api/production/v1/attempts/{id}/quality"), ("POST", "/api/production/v1/submission-reconciliation/{id}/resolve"),
        ("POST", "/api/production/v1/plates/{id}/assign"), ("POST", "/api/production/v1/plates/{id}/unassign"),
        ("GET", "/api/production/v1/reservations"),
        ("GET", "/api/production/v1/circuits"), ("POST", "/api/production/v1/circuits"),
        ("PATCH", "/api/production/v1/circuits/{id}"), ("POST", "/api/production/v1/circuits/{id}/bindings"),
        ("GET", "/api/production/v1/jobs/{id}"), ("GET", "/api/production/v1/submission-reconciliation"),
        ("GET", "/api/production/v1/reconciliation"), ("POST", "/api/production/v1/reconciliation/{id}/resolve"),
        ("POST", "/api/production/v1/uploads"), ("PUT", "/api/production/v1/uploads/{id}/chunks"),
        ("POST", "/api/production/v1/uploads/{id}/finalize"),
        ("POST", "/api/production/v1/fleet/{id}/readiness"), ("POST", "/api/production/v1/fleet/{id}/maintenance"),
        ("GET", "/api/production/v1/fleet"), ("GET", "/api/production/v1/fleet/{id}"),
        ("GET", "/api/production/v1/maintenance"),
        ("GET", "/api/production/v1/gateway/endpoints/{id}/status"),
        ("GET", "/api/production/v1/gateway/endpoints/{id}/events"),
        ("GET", "/api/production/v1/gateway/endpoints/{id}/device"),
        ("GET", "/api/production/v1/webhooks"), ("POST", "/api/production/v1/webhooks"),
        ("GET", "/api/production/v1/webhooks/{id}"), ("DELETE", "/api/production/v1/webhooks/{id}"),
        ("POST", "/api/production/v1/webhooks/{id}/replay"),
        ("GET", "/api/production/v1/jobs"), ("GET", "/api/production/v1/artifacts/{id}"),
        ("GET", "/api/production/v1/artifacts/{id}/download"), ("GET", "/api/production/v1/events"),
        ("GET", "/api/production/v1/gateway/endpoints"), ("POST", "/api/production/v1/gateway/endpoints"),
        ("PATCH", "/api/production/v1/gateway/endpoints/{id}"),
        ("POST", "/api/production/v1/attempts/{id}/stage"), ("POST", "/api/production/v1/attempts/{id}/start"),
        ("POST", "/api/production/v1/attempts/{id}/resume"), ("POST", "/api/production/v1/attempts/{id}/pause"),
        ("POST", "/api/production/v1/attempts/{id}/cancel"), ("POST", "/api/production/v1/attempts/{id}/reconcile"),
        ("GET", "/api/production/v1/commands/{id}"),
        ("POST", "/api/production/v1/gateway/endpoints/{id}/submit"),
        ("POST", "/api/production/v1/gateway/endpoints/{id}/commands"),
        ("GET", "/api/production/v1/gateway/endpoints/{id}/camera"),
        ("POST", "/api/production/v1/gateway/endpoints/{id}/camera"),
        ("GET", "/api/production/v1/gateway/qualification"),
        ("GET", "/api/production/v1/plates/{id}/candidates"),
        ("GET", "/api/production/v1/rules"), ("POST", "/api/production/v1/rules"),
        ("POST", "/api/production/v1/rules/{id}/simulate"), ("POST", "/api/production/v1/rules/{id}/publish"),
        ("POST", "/api/production/v1/automation/arm"), ("POST", "/api/production/v1/automation/disarm"),
        ("GET", "/api/production/v1/automation/status"),
        ("POST", "/api/production/v1/fleet/{id}/exclusion-qualification"),
        ("GET", "/api/production/v1/work-orders"), ("POST", "/api/production/v1/work-orders"),
        ("GET", "/api/production/v1/work-orders/{id}"), ("PATCH", "/api/production/v1/work-orders/{id}"),
        ("POST", "/api/production/v1/plates/{id}/rework"),
        ("GET", "/api/production/v1/tasks"), ("POST", "/api/production/v1/tasks"),
        ("POST", "/api/production/v1/tasks/{id}/complete"), ("POST", "/api/production/v1/tasks/{id}/escalate"),
        ("GET", "/api/production/v1/shift-handoffs"), ("POST", "/api/production/v1/shift-handoffs"),
        ("POST", "/api/production/v1/shift-handoffs/{id}/ack"),
        ("GET", "/api/production/v1/meters"), ("POST", "/api/production/v1/meters"),
        ("GET", "/api/production/v1/telemetry"), ("GET", "/api/production/v1/reports"),
        ("POST", "/api/production/v1/exports"), ("GET", "/api/production/v1/exports/{id}/download"),
        ("GET", "/api/production/v1/maintenance/schedules"), ("POST", "/api/production/v1/maintenance/schedules"),
        ("POST", "/api/production/v1/maintenance/complete"), ("POST", "/api/production/v1/maintenance/override"),
        ("GET", "/api/production/v1/environment-correlation"),
    }
    assert {action.key for action in plugin.rule_actions} == {
        "print_management.request_recompute",
        "print_management.recompute_schedule",
    }
    assert not stripped.rule_actions and not stripped.maintenance_tasks
    assert [task.key for task in plugin.maintenance_tasks] == [
        "print_management.usage_reconciliation",
        "print_management.upload_cleanup",
        "print_management.receipt_retention",
        "print_management.dispatch_reconcile",
        "print_management.reservation_reconciliation",
        "print_management.service_schedules",
        "print_management.telemetry_pruning",
    ]
    assert {check.key for check in plugin.health_checks} == {
        "print_management.availability",
        "print_management.maintenance_due",
    }


def test_shadow_refused(monkeypatch):
    plugin = plugins.discover_plugins(include_entry_points=False)["print_management"]
    monkeypatch.setattr(plugins.importlib_metadata, "entry_points",
                        lambda **kw: [SimpleNamespace(load=lambda: plugin)])
    with pytest.raises(ValueError, match="Duplicate plugin name"):
        plugins.discover_plugins()


@pytest.mark.parametrize("profile", ["observe_only", "manual_core"])
def test_policy_refusals_and_read_only_registry(monkeypatch, tmp_path, profile):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    cfg = _cfg(profile)
    config.save(cfg)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(store, "get", lambda: SimpleNamespace(read=SimpleNamespace(public_policy=lambda: {})))
    assert service.status()["family_modules"] == []
    assert maintenance.configured_checks(cfg).get("print_management.availability").check()
    denied = ["native_slicer", "auto_start", "metering"]
    if profile == "observe_only":
        denied.append("manual_execution")
    for capability in denied:
        with pytest.raises(modules.ModuleError, match="disabled"):
            service.require_capability(capability)
    cfg["print_management"]["draining"] = True
    config.save(cfg)
    assert service.status()["state"] == "DRAINING"
    with pytest.raises(modules.ModuleError):
        service.require_capability("manual_execution")


@pytest.mark.parametrize("demo_on,enabled", [(True, True), (False, False)])
def test_off_and_demo_cli_refuse_before_db(monkeypatch, demo_on, enabled):
    cfg = _cfg()
    cfg["modules"]["print_management"] = enabled
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: demo_on)
    monkeypatch.setattr(store, "get", lambda: pytest.fail("unexpected DB access"))
    descriptor = plugins.discover_plugins(include_entry_points=False)["print_management"]
    assert descriptor.commands[0].handler(None) == 1
    if not enabled:
        assert "print_management.availability" not in maintenance.configured_checks(cfg).keys()


def test_config_save_retains_dependencies_until_drain(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(config, "_audit_module_off", lambda cfg: None)
    cfg = _cfg()
    config.save(cfg)
    off = {"modules": {"server": True}}
    with pytest.raises(modules.ModuleError, match="draining"):
        config.save(off)
    config.save(_cfg(draining=True))
    read = SimpleNamespace(production_drain_clear=lambda: False)
    monkeypatch.setattr(store, "get", lambda: SimpleNamespace(read=read))
    with pytest.raises(modules.ModuleError, match="unresolved"):
        config.save(off)
    assert config.load()["modules"]["print_management"]
    read.production_drain_clear = lambda: True
    config.save(off)
    assert "print_management" not in modules.enabled(config.load())


def test_invalid_profile_or_dependencies_refused():
    with pytest.raises(modules.ModuleError):
        service.validate_config(_cfg("unknown_profile_v99"))
    cfg = _cfg()
    cfg["modules"]["enterprise"] = False
    with pytest.raises(modules.ModuleError, match="requires"):
        service.validate_transition({}, cfg)

@pytest.mark.parametrize("flag", ["print_management", "enterprise", "server"])
def test_malformed_flags_refuse_at_activation_and_runtime(monkeypatch, flag):
    cfg = _cfg()
    cfg["modules"][flag] = "false"
    with pytest.raises(modules.ModuleError, match="requires true"):
        service.validate_transition({}, cfg)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(store, "get", lambda: pytest.fail("malformed flags reached the store"))
    with pytest.raises(modules.ModuleError, match="unavailable"):
        service.require_capability("manual_execution")


def test_capability_admission_requires_postgres(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    config.save(_cfg())
    monkeypatch.setattr(config, "load", _cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)

    def unavailable():
        raise store.StoreUnavailable()

    monkeypatch.setattr(store, "get", unavailable)
    with pytest.raises(modules.ModuleError, match="PostgreSQL"):
        service.require_capability("manual_execution")


def test_damaged_managed_configuration_refuses_and_preserves_recovery(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    config.save(_cfg())
    original = (tmp_path / "config.json").read_bytes()
    (tmp_path / "config.xml").write_text("<broken", encoding="utf-8")
    (tmp_path / "config.json").write_text("{", encoding="utf-8")
    with pytest.raises(modules.ModuleError, match="restore readable"):
        config.save({"modules": {"server": True}})
    assert (tmp_path / "config.xml").read_text() == "<broken"
    (tmp_path / "config.json").write_bytes(original)
    config.save(_cfg(draining=True))
    assert config.load()["print_management"]["draining"]


def test_real_cli_commands_and_rejected_change_do_not_audit(monkeypatch, tmp_path, capsys):
    from spoolwarden import cli
    from spoolwarden.cli import context

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    config.save(_cfg())
    notices = []
    monkeypatch.setattr(config, "_audit_module_off", notices.append)
    with pytest.raises(modules.ModuleError):
        config.save({"modules": {}})
    assert not notices
    assert cli.main(["print-management", "drain"]) == 0
    assert config.load()["print_management"]["draining"] is True
    monkeypatch.setattr(store, "get", lambda: SimpleNamespace(read=SimpleNamespace(public_policy=lambda: {})))
    assert cli.main(["print-management", "status"]) == 0
    assert "DRAINING" in capsys.readouterr().out

def test_interrupted_activation_and_removal_are_retryable(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    off = {"modules": {"server": True}}
    config.save(off)
    write = config._write

    def fail_write(path, writer):
        if path.name == "config.json":
            raise OSError("injected JSON write failure")
        return write(path, writer)

    with monkeypatch.context() as patch:
        patch.setattr(config, "_write", fail_write)
        with pytest.raises(OSError, match="JSON write"):
            config.save(_cfg())
    assert not config.print_management_activation()
    config.save({**off, "port": 8810})
    config.save(_cfg(draining=True))
    assert config.print_management_activation() == service.policy_record(_cfg(draining=True))
    monkeypatch.setattr(store, "get", lambda: SimpleNamespace(read=SimpleNamespace(production_drain_clear=lambda: True)))
    unlink = Path.unlink

    def fail_unlink(path, *args, **kwargs):
        if path.name == config.PRINT_MANAGEMENT_MARKER:
            raise PermissionError("injected cleanup failure")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(PermissionError, match="cleanup"):
            config.save(off)
    assert config.print_management_activation() == b"release-approved\n"
    assert not config.load()["modules"].get("print_management")
    config.save({**off, "port": 8820})
    assert not config.print_management_activation()


def test_copied_settings_do_not_activate_a_new_host(tmp_path, monkeypatch):
    import shutil
    from spoolwarden import cli

    source, target = tmp_path / "source", tmp_path / "target"
    monkeypatch.setenv("FK_ETC", str(source))
    config.save(_cfg())
    target.mkdir()
    for name in ("config.xml", "config.json"):
        shutil.copyfile(source / name, target / name)
    monkeypatch.setenv("FK_ETC", str(target))
    monkeypatch.setattr(store, "get", lambda: pytest.fail("unapproved settings reached PostgreSQL"))
    assert cli.main(["print-management", "status"]) == 1
    config.save({**config.load_raw(), "port": 8888})
    assert not config.print_management_activation()
    assert cli.main(["print-management", "status"]) == 1


def test_unmanaged_enterprise_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    enterprise = tmp_path / "enterprise"
    enterprise.mkdir()
    (enterprise / "database.xml").write_text("<db/>", encoding="utf-8")
    (tmp_path / "config.xml").write_text("<broken", encoding="utf-8")
    (tmp_path / "config.json").write_text("{", encoding="utf-8")
    config.save({"modules": {"server": True, "enterprise": True}})
    assert (tmp_path / "config.xml.unreadable").exists()
    assert not config.print_management_activation()

def test_same_host_rollback_cannot_widen_profile_or_cancel_drain(monkeypatch, tmp_path):
    import json
    from spoolwarden import cli
    from spoolwarden.cli import context

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    local = _cfg("observe_only", draining=True)
    config.save(local)
    # Legacy configuration rollback is a supported read path: config.json wins
    # when it differs from the checksum saved in config.xml.
    (tmp_path / "config.json").write_text(json.dumps(_cfg()), encoding="utf-8")
    assert config.load()["print_management"]["profile"] == "manual_core"
    with monkeypatch.context() as patch:
        patch.setattr(store, "get", lambda: pytest.fail("rollback reached PostgreSQL"))
        assert cli.main(["print-management", "status"]) == 1
        with pytest.raises(modules.ModuleError):
            service.require_capability("manual_execution")
        config.save({**config.load_raw(), "port": 8888})
        assert cli.main(["print-management", "status"]) == 1
    monkeypatch.setattr(store, "get", lambda: SimpleNamespace(read=SimpleNamespace(
        public_policy=lambda: {}, production_drain_clear=lambda: False)))
    assert cli.main(["print-management", "drain"]) == 0
    assert config.load()["print_management"] == local["print_management"]
    assert config.load()["port"] == 8888
    assert service.status()["state"] == "DRAINING"
    with pytest.raises(modules.ModuleError, match="unresolved"):
        config.save(_cfg())
    with pytest.raises(modules.ModuleError, match="disabled"):
        service.require_capability("manual_execution")


def test_interrupted_policy_write_stays_fenced_until_root_drain(monkeypatch, tmp_path):
    from spoolwarden import cli
    from spoolwarden.cli import context

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    config.save(_cfg())
    write = config._write

    def fail_marker(path, writer):
        if path.name == config.PRINT_MANAGEMENT_MARKER:
            raise OSError("injected marker commit failure")
        return write(path, writer)

    with monkeypatch.context() as patch:
        patch.setattr(config, "_write", fail_marker)
        with pytest.raises(OSError, match="marker commit"):
            config.save(_cfg(draining=True))
    monkeypatch.setattr(store, "get", lambda: pytest.fail("mismatched policy reached PostgreSQL"))
    assert cli.main(["print-management", "status"]) == 1
    assert cli.main(["print-management", "drain"]) == 0
    assert config.print_management_activation() == service.policy_record(_cfg(draining=True))

@pytest.mark.parametrize("off_flags", [{"print_management": False}, {}])
def test_root_drain_recovers_locally_approved_observation_after_off_restore(monkeypatch, tmp_path, off_flags):
    import json
    from spoolwarden import cli
    from spoolwarden.cli import context

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    approved = _cfg("observe_only", draining=True)
    config.save(approved)
    restored = {"modules": {"server": True, "enterprise": True, **off_flags}, "port": 8800}
    (tmp_path / "config.json").write_text(json.dumps(restored), encoding="utf-8")
    monkeypatch.setattr(context, "_require_root", lambda: False)
    assert cli.main(["print-management", "drain"]) == 1
    assert config.load_raw() == restored
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(store, "get", lambda: SimpleNamespace(read=SimpleNamespace(
        public_policy=lambda: {}, production_drain_clear=lambda: False)))
    assert cli.main(["print-management", "drain"]) == 0
    assert config.load_raw() == {**approved, "port": 8800}
    assert service.status()["state"] == "DRAINING"
    with pytest.raises(modules.ModuleError, match="unresolved"):
        config.save(_cfg())


def test_root_drain_cannot_reenable_missing_enterprise_on_restore(monkeypatch, tmp_path):
    import json
    from spoolwarden import cli
    from spoolwarden.cli import context

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    config.save(_cfg())
    restored = {"modules": {"server": True}}
    (tmp_path / "config.json").write_text(json.dumps(restored), encoding="utf-8")
    assert cli.main(["print-management", "drain"]) == 1
    assert config.load_raw() == restored

@pytest.mark.parametrize("mode", ["off", "observe_only", "manual_core", "demo"])
def test_unavailable_operations_through_public_dispatchers(monkeypatch, tmp_path, mode):
    from starlette.testclient import TestClient
    from spoolwarden import cli, output, rule_execution, rules
    from spoolwarden.api import create_app

    for name in ("etc", "state", "opt"):
        monkeypatch.setenv("FK_" + name.upper(), str(tmp_path / name))
    cfg = _cfg("observe_only" if mode == "observe_only" else "manual_core")
    cfg["modules"]["print_management"] = mode != "off"
    config.save(cfg)
    monkeypatch.setattr(demo, "is_on", lambda: mode == "demo")

    def unexpected_io(*args, **kwargs):
        pytest.fail("an unavailable print management operation reached a backend")

    # App startup is exercised normally. Only backend operation entry points are sentinels.
    class Backend:
        get = post = put = patch = delete = use = staticmethod(unexpected_io)

    with TestClient(create_app(sm=Backend(), printers=Backend())) as client:
        monkeypatch.setattr(store, "get", unexpected_io)
        operations = [
            ("POST", "gateway/endpoints/sample/submit", "native-submit", (401, "unauthorized")),
            ("POST", "automation/arm", "auto-start", (401, "unauthorized")),
            ("POST", "meters", "metering", (401, "unauthorized")),
        ]
        if mode != "manual_core":
            operations.append(("POST", "attempts/sample/start", "start", (401, "unauthorized")))
        for method, route, command, expected_http in operations:
            reply = client.request(method, "/api/production/v1/" + route)
            assert (reply.status_code, reply.json()["error"]) == expected_http, route
            with pytest.raises(SystemExit) as refused:
                cli.main(["print-management", command], client_factory=unexpected_io,
                         manager_factory=unexpected_io, sm_factory=unexpected_io)
            assert refused.value.code == output.USAGE

        actions = rules.configured_registry(cfg)
        executors = rule_execution.configured_registry(cfg, actions)
        tasks = maintenance.configured_tasks(cfg)
        for registry in (actions, executors, tasks):
            present = {key for key in registry.keys() if key.startswith("print_management.")}
            if mode == "off":
                expected_present = set()
            elif registry is tasks:
                expected_present = {
                    "print_management.usage_reconciliation",
                    "print_management.upload_cleanup",
                    "print_management.receipt_retention",
                    "print_management.dispatch_reconcile",
                    "print_management.reservation_reconciliation",
                    "print_management.service_schedules",
                    "print_management.telemetry_pruning",
                }
            else:
                expected_present = {
                    "print_management.request_recompute",
                    "print_management.recompute_schedule",
                }
            assert present == expected_present
            for name in ("native_submit", "auto_start", "meter_sample"):
                with pytest.raises(KeyError):
                    registry.get("print_management." + name)
        # Receipt retention has legitimate DB work in manual mode, after all denied operations above.
        scheduled = []
        if mode in {"observe_only", "manual_core"}:
            from spoolwarden.plugins.print_management import (
                assignment_reconcile,
                dispatch,
                maintenance_schedule,
                sample_ingest,
                usage_links,
            )
            monkeypatch.setattr(usage_links, "tick", lambda: scheduled.append("usage"))
            monkeypatch.setattr(dispatch, "reconcile_tick", lambda: scheduled.append("reconcile"))
            monkeypatch.setattr(assignment_reconcile, "reconcile_tick", lambda: None)
            monkeypatch.setattr(maintenance_schedule, "service_schedules_tick", lambda: None)
            monkeypatch.setattr(sample_ingest, "prune_expired_samples", lambda: None)
        if mode == "manual_core":
            from spoolwarden.enterprise.store.repos import production_jobs
            monkeypatch.setattr(production_jobs, "retention_tick", lambda: scheduled.append("retention"))
        assert maintenance.MaintenanceLoop(config_loader=lambda: cfg).tick() == (7 if mode in {"observe_only", "manual_core"} else 0)
        assert scheduled == (
            ["usage", "retention", "reconcile"] if mode == "manual_core"
            else ["usage", "reconcile"] if mode == "observe_only" else []
        )
        # The existing feature list still goes through its usual parser and config handler.
        assert cli.main(["features"], client_factory=unexpected_io,
                        manager_factory=unexpected_io, sm_factory=unexpected_io) == 0


def test_unmanaged_paired_inventory_read_still_succeeds(monkeypatch, tmp_path):
    from starlette.testclient import TestClient
    from spoolwarden import pairing
    from spoolwarden.api import create_app

    for name in ("etc", "state", "opt"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setenv("FK_" + name.upper(), str(folder))
    config.save({"modules": {"server": True}})
    pairing.make_cert("pm-unmanaged", [], tmp_path / "etc")
    token = pairing.redeem_code(pairing.issue().code)
    calls = []

    def inventory_get(path):
        calls.append(path)
        return [{"id": 1, "location": "Unmanaged spool shelf"}]

    monkeypatch.setattr(store, "get", lambda *a: pytest.fail("unmanaged inventory reached PostgreSQL"))
    with TestClient(create_app(sm=SimpleNamespace(get=inventory_get))) as client:
        response = client.get("/api/locations", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert "Unmanaged spool shelf" in response.json()["locations"]
    assert calls == ["spool"]
