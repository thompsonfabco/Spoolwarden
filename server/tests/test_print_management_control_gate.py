"""PM-210 control gate, interlock, fail-closed, and Printer Care boundary proofs."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config, demo, pairing, printer_care, rule_execution, rule_journal, rules
from spoolwarden.api import create_app
from spoolwarden.bridge import family
from spoolwarden.bridge.connection import Manager, PrinterConnection
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.bridge.prusalink import PrusaLink
from spoolwarden.cli import printer_map as cli_printer_map
from spoolwarden.core import maintenance
from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management import control_gate, dispatch_ports, service
from spoolwarden.setup_console import printer_live_tab
from spoolwarden.setup_page import Refused, SetupPage
from test_enterprise_pg_job_lifecycle import _paused_run
from test_print_management_ownership import _login


_SENSITIVE_MARKERS = ("secret-maintenance-reason", "owner-uid", "attempt-secret")  # Strings that must never leak in gate errors.


class _DummyBambuManager(Manager):
    """Minimal Manager subclass recording transport sends without real MQTT."""

    def __init__(self, serial: str) -> None:
        self.serial = serial  # Target printer serial for control gate calls.
        self.sends: list[tuple[str, object]] = []  # Recorded transport invocations.

    def _publish_body(self, body: dict) -> dict:
        self.sends.append(("publish", body))
        return {"ok": True}

    def _set_slot_impl(self, *args, **kwargs):
        self.sends.append(("set_slot", args))
        return {"ok": True}

    def _live(self, serial: str):
        conn = object.__new__(PrinterConnection)
        conn.serial = serial
        conn._state = "disconnected"
        conn.client = None
        return conn

    def model(self, serial: str):
        return None


def _seed_managed_printer(db, pg_store, *, maintenance_locked: bool = False):
    """Seed an owner, managed printer, active claim, and approved PM configuration."""
    with db.transaction(), db.cursor() as cur:
        uid, operator = _login(cur, f"cg-op-{uuid4().hex[:6]}", "administrator")
        _, viewer = _login(cur, f"cg-vw-{uuid4().hex[:6]}", "viewer")
        _, foreign = _login(cur, f"cg-fg-{uuid4().hex[:6]}", "operator")
    epoch = uuid4()
    db.execute(
        "UPDATE production.control SET recovery_hold=false,admission_open=true,admission_epoch=%s",
        (epoch,),
    )
    plate, attempt, printer, _, command, _ = _paused_run(db, pg_store, uid, initial_phase="staged")
    if maintenance_locked:
        db.execute(
            "INSERT INTO production.printer_guard(printer_id, generation, maintenance_locked, maintenance_revision) "
            "VALUES (%s, 1, true, 2) "
            "ON CONFLICT (printer_id) DO UPDATE SET maintenance_locked=true, maintenance_revision=2",
            (printer,),
        )
    return uid, operator, viewer, foreign, plate, attempt, printer, command, epoch


def _activate_pm(tmp_path, monkeypatch, *, profile: str = "manual_core", draining: bool = False) -> dict:
    """Configure and locally approve Print Management in isolated FK_ETC/FK_STATE."""
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    etc.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
    cfg = {
        **config.DEFAULTS,
        "port": 8443,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
        },
        "print_management": {"profile": profile, "draining": draining},
    }
    config.save(cfg)
    approved = service.policy_record(cfg)
    (etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(approved)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    return cfg


def _assert_no_private_leak(payload: object) -> None:
    text = str(payload).lower()
    for marker in _SENSITIVE_MARKERS:
        assert marker not in text


def test_at009_managed_maintenance_lock_blocks_all_legacy_and_direct_paths(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, _, _, _, attempt, printer, _, _ = _seed_managed_printer(db, pg_store, maintenance_locked=True)
    unmanaged_id = "unmanaged-" + uuid4().hex[:6]

    sends: list[tuple[str, object]] = []

    class _FakeKlipper(KlipperFamily):
        def _send_command(self, pid, action):
            sends.append(("klipper_cmd", pid, action))
            return {"ok": True}

    class _FakePrusa(PrusaLink):
        def _request(self, method, path, **kwargs):
            sends.append(("prusalink", method, path))
            return True

        def _snapshot(self, pid, fresh=False):
            return "connected", {"state": "PRINTING"}, {"id": 42}

    klipper_fam = _FakeKlipper(spoolman=object())
    prusa_fam = _FakePrusa("http://prusa.local", "user", "pass")
    bambu_mgr = _DummyBambuManager(printer)

    class _FakePrinters:
        klipper = klipper_fam

        def state(self, *a, **kw):
            return {}

        def family_of(self, pid):
            return "bambu" if pid == printer else "klipper"

        def command(self, pid, action):
            with control_gate.acquire_printer(pid, action):
                sends.append(("printers_cmd", pid, action))
                return {"ok": True}

        def map_slots(self, pid, **kwargs):
            with control_gate.acquire_printer(pid, "map_start"):
                sends.append(("map_slots", pid))
                return {"ok": True}

        def load_slot(self, pid, label, **kwargs):
            with control_gate.acquire_printer(pid, "load"):
                sends.append(("load_slot", pid, label))
                return {"ok": True}

    printers = _FakePrinters()

    # Register paired device + HA control token + web session token.
    pairing.make_cert("cg-hub", [], tmp_path / "etc")
    device_token = pairing.redeem_code(pairing.issue().code)
    ha_token = pairing.redeem_code(pairing.issue(role="ha_control").code)
    monkeypatch.setattr(
        "spoolwarden.api.routes_printers._known",
        lambda pid: SimpleNamespace(serial=pid, family="bambu", configured=True),
    )
    monkeypatch.setattr(
        "spoolwarden.api.routes_bridge._known",
        lambda pid: SimpleNamespace(serial=pid, family="bambu", configured=True),
    )
    monkeypatch.setattr(
        "spoolwarden.bridge.registry.load",
        lambda: {printer: SimpleNamespace(serial=printer, name=printer, family="bambu", configured=True)},
    )

    with TestClient(create_app(sm=object(), printers=printers)) as client:
        for tok in (device_token, ha_token, operator):
            res = client.post(
                f"/api/printers/{printer}/command",
                headers={"Authorization": f"Bearer {tok}"},
                json={"action": "pause"},
            )
            assert res.status_code == 409, res.text
            body = res.json()
            assert body.get("code") == "production_control_blocked" or body.get("error") == "production_control_blocked"
            _assert_no_private_leak(body)

        map_res = client.post(
            f"/api/printers/{printer}/map",
            headers={"Authorization": f"Bearer {device_token}"},
            json={},
        )
        assert map_res.status_code == 409
        assert map_res.json().get("error") == "production_control_blocked"

        load_res = client.post(
            f"/api/printers/{printer}/slots/A1/load",
            headers={"Authorization": f"Bearer {device_token}"},
            json={"spool_id": 1},
        )
        assert load_res.status_code == 409
        assert load_res.json().get("error") == "production_control_blocked"

    # Setup console live tab /command
    page = SetupPage(printers=printers)
    monkeypatch.setattr(page, "guard", lambda fn, write=False: fn)
    live_handler = next(
        handler
        for path, handler, method in printer_live_tab.routes(page, sm=object())
        if method == "POST" and path.endswith("/command")
    )
    with pytest.raises(Refused) as exc_info:
        asyncio.run(live_handler(SimpleNamespace(path_params={"serial": printer}), {"action": "pause"}))
    assert exc_info.value.status == 409 and exc_info.value.extra.get("code") == "production_control_blocked"

    # Direct facade calls
    with pytest.raises(control_gate.ControlBlocked):
        klipper_fam.command(printer, "pause")
    with pytest.raises(control_gate.ControlBlocked):
        bambu_mgr.command(printer, "pause")
    with pytest.raises(control_gate.ControlBlocked):
        bambu_mgr.publish(printer, {"print": {"command": "pause"}})
    with pytest.raises(control_gate.ControlBlocked):
        bambu_mgr.set_slot(printer, 0, 0, {"tray_type": "PLA"})
    with pytest.raises(control_gate.ControlBlocked):
        prusa_fam.command(printer, "pause")

    # KlipperDispatchPort _send denied under maintenance lock
    port = dispatch_ports.KlipperDispatchPort(klipper_fam, printer)
    fake_client = SimpleNamespace(_call=lambda *a, **kw: sends.append(("moonraker_call", a)))
    with pytest.raises((control_gate.ControlBlocked, dispatch_ports.DispatchHeld)):
        port._send(fake_client, "start", f"sw-{attempt.hex}-{'a'*64}.gcode")

    assert sends == []
    assert bambu_mgr.sends == []

    # Unmanaged printer still passes through control_gate when PM is active.
    with control_gate.acquire_printer(unmanaged_id, "pause"):
        sends.append(("unmanaged_ok", unmanaged_id))
    assert sends == [("unmanaged_ok", unmanaged_id)]


def test_at072_contributed_families_cli_rules_and_maintenance_converge_on_gate(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    cfg = _activate_pm(tmp_path, monkeypatch)
    _, _, _, _, _, _, printer, _, _ = _seed_managed_printer(db, pg_store, maintenance_locked=False)

    sends: list[tuple[str, object]] = []

    class _SyntheticExtension:
        name = "synthetic_ext"

        def controls(self, pid):
            return ("pause", "resume", "stop")

        def command(self, pid, action):
            with control_gate.acquire_printer(pid, f"extension_{action}"):
                sends.append(("ext_cmd", pid, action))
                return {"ok": True}

        def load(self, pid, label, **kwargs):
            sends.append(("ext_load", pid, label))
            return {"ok": True}

        def unload(self, pid, label, **kwargs):
            sends.append(("ext_unload", pid, label))
            return {"ok": True}

        def clear(self, pid, label, **kwargs):
            sends.append(("ext_clear", pid, label))
            return {"ok": True}

    ext = _SyntheticExtension()

    class _PrintersStub(family.Printers):
        def __init__(self):
            pass

        def family_of(self, pid):
            return "synthetic_ext"

        def extension_names(self):
            return ("synthetic_ext",)

        def extension_provider(self, fam):
            return ext

        def command(self, pid, action):
            return ext.command(pid, action)

    printers = _PrintersStub()
    monkeypatch.setattr(
        "spoolwarden.api.routes_bridge._known",
        lambda pid: SimpleNamespace(serial=pid, family="synthetic_ext", configured=True),
    )
    monkeypatch.setattr(
        "spoolwarden.api.routes_printers._known",
        lambda pid: SimpleNamespace(serial=pid, family="synthetic_ext", configured=True),
    )
    pairing.make_cert("cg-ext", [], tmp_path / "etc")
    ha_token = pairing.redeem_code(pairing.issue(role="ha_control").code)

    with TestClient(create_app(sm=object(), printers=printers)) as client:
        # Contributed load/unload/clear converge on control_gate before provider I/O.
        for op in ("load", "unload", "clear"):
            res = client.post(
                f"/api/printers/{printer}/slots/A1/{op}",
                headers={"Authorization": f"Bearer {ha_token}"},
                json={"spool_id": 1},
            )
            assert res.status_code == 409, res.text
            assert res.json().get("error") == "production_control_blocked"

        # Unsupported/raw commands deny before I/O.
        raw_res = client.post(
            f"/api/printers/{printer}/command",
            headers={"Authorization": f"Bearer {ha_token}"},
            json={"action": "raw_gcode"},
        )
        assert raw_res.status_code == 400

    # CLI _map_direct converges on control_gate via mapper.run.
    class _GatedMapper:
        def run(self, serial, on_step=None):
            with control_gate.acquire_printer(serial, "map_start"):
                sends.append(("cli_map", serial))
                return {}

    p_info = SimpleNamespace(serial=printer, family="bambu", configured=True, ip=None)
    monkeypatch.setattr("spoolwarden.cli.printer_map.registry.load", lambda: {printer: p_info})
    monkeypatch.setattr("spoolwarden.cli.printer_map.registry.display_name", lambda p: p.serial)
    mapping_stub = SimpleNamespace(
        Mapper=lambda *a, **kw: _GatedMapper(),
        LoadRunning=type("LoadRunning", (Exception,), {}),
        AlreadyRunning=type("AlreadyRunning", (Exception,), {}),
        CertChanged=type("CertChanged", (Exception,), {}),
    )
    rc = cli_printer_map._map_direct(
        printer,
        p_info,
        lambda *a, **kw: SimpleNamespace(
            sync=lambda: None,
            wait_settled=lambda *a: "connected",
            wait_report=lambda *a: {},
            stop=lambda: None,
        ),
        mapping_stub,
        type("PrinterOffline", (Exception,), {}),
        type("UnknownPrinter", (Exception,), {}),
        type("PrinterBusy", (Exception,), {}),
    )
    assert rc == 1

    # Generic rule executor and MaintenanceLoop unconditionally forbid printer actuation (even with PM off).
    with control_gate.forbid_printer_actuation():
        with pytest.raises(control_gate.ControlBlocked):
            with control_gate.acquire_printer("any-unmanaged", "pause"):
                sends.append(("rule_forbidden", "any"))

    # Rule execution wrapper blocks printer actuation inside execute_one.
    monkeypatch.setattr(
        rule_execution,
        "configured_registry",
        lambda _cfg: {
            "test.actuate": SimpleNamespace(
                authorize=lambda _intent, _caller: True,
                audit=lambda _intent, _status, _caller: True,
                execute=lambda _intent: control_gate.acquire_printer("unmanaged-1", "pause").__enter__(),
            )
        },
    )
    journal = SimpleNamespace(
        execute_one=lambda authorize, execute, audit: execute(SimpleNamespace(action="test.actuate")),
    )
    with pytest.raises(control_gate.ControlBlocked):
        rule_execution.execute_one(journal, cfg, {"id": "op"}, permission=lambda _c, _i: True)

    # MaintenanceLoop.tick blocks printer actuation inside task.run().
    called_maint = []

    def _bad_maint_task():
        with control_gate.acquire_printer("unmanaged-1", "pause"):
            called_maint.append("ran")

    monkeypatch.setattr(
        maintenance,
        "configured_tasks",
        lambda _cfg: {"test.bad_maint": SimpleNamespace(key="test.bad_maint", revision=1, interval_seconds=0, run=_bad_maint_task)},
    )
    loop = maintenance.MaintenanceLoop(config_loader=lambda: cfg)
    assert loop.tick() == 0
    assert called_maint == []
    assert sends == []


def test_fail_closed_when_draining_observe_only_or_pg_unreachable_and_pm_off_preserved(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch, profile="manual_core", draining=False)
    _, _, _, _, _, _, printer, _, _ = _seed_managed_printer(db, pg_store, maintenance_locked=False)

    # Draining refuses production dispatch token.
    _activate_pm(tmp_path, monkeypatch, profile="manual_core", draining=True)
    with pytest.raises(control_gate.ControlBlocked):
        with control_gate.acquire_printer(
            printer, "start", source="production", production_token=control_gate._ProductionGateToken()
        ):
            pass

    # observe_only refuses production dispatch token.
    obs_cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
        },
        "print_management": {"profile": "observe_only", "draining": False},
    }
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(obs_cfg))
    monkeypatch.setattr(config, "load", lambda: obs_cfg)
    with pytest.raises(control_gate.ControlBlocked):
        with control_gate.acquire_printer(
            printer, "start", source="production", production_token=control_gate._ProductionGateToken()
        ):
            pass

    # PG unreachable while PM activated fails closed.
    restored_cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
        },
        "print_management": {"profile": "manual_core", "draining": False},
    }
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(restored_cfg))
    monkeypatch.setattr(config, "load", lambda: restored_cfg)
    monkeypatch.setattr(store, "get", lambda *a, **kw: (_ for _ in ()).throw(store.StoreError("pg down")))
    with pytest.raises(control_gate.ControlBlocked):
        with control_gate.acquire_printer(printer, "pause"):
            pass

    # With PM off (and no activation file), legacy/contributed controls work normally.
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).unlink(missing_ok=True)
    off_cfg = {"modules": {"server": True, "printers": True}}
    monkeypatch.setattr(config, "load", lambda: off_cfg)
    entered = []
    with control_gate.acquire_printer(printer, "pause"):
        entered.append("ok")
    assert entered == ["ok"]


def test_gate_g6_printer_care_completion_boundary(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    uid, operator, viewer, foreign, plate, _, printer, _, _ = _seed_managed_printer(
        db, pg_store, maintenance_locked=True
    )
    # Release active claim so authorized clear can succeed once completion_id is supplied.
    db.execute("UPDATE production.execution_claim SET state='released' WHERE printer_id=%s", (printer,))

    # 1. Printer Care schedule + completion does NOT clear maintenance_locked.
    sched_id = str(uuid4())
    completion_id = str(uuid4())
    printer_care.apply(
        printer,
        "klipper",
        "care-tech",
        {"id": sched_id, "action": "schedule", "task": "Clean bed", "unit": "days", "every": 7, "guidance": "Wipe"},
        now=1000.0,
    )
    printer_care.apply(
        printer,
        "klipper",
        "care-tech",
        {"id": completion_id, "action": "complete", "schedule": sched_id, "serviced_at": 1005.0},
        now=1005.0,
    )
    assert len(printer_care.view(printer, now=1010.0)["completions"]) == 1
    assert db.execute(
        "SELECT maintenance_locked FROM production.printer_guard WHERE printer_id=%s", (printer,)
    ).fetchone() == (True,)

    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        # Maintenance review confirms lock remains active before explicit clear.
        review = client.post(
            f"/api/production/v1/fleet/{printer}/maintenance",
            headers={"Authorization": f"Bearer {operator}"},
            json={"review": True},
        )
        assert review.status_code == 200 and review.json()["maintenance_locked"] is True

        # Legacy facade still denied.
        with pytest.raises(control_gate.ControlBlocked):
            with control_gate.acquire_printer(printer, "pause"):
                pass

        # 2. Unauthorized callers replaying completion_id are refused (403).
        for bad_tok, expected_code in ((viewer, 403), (foreign, 403)):
            bad = client.post(
                f"/api/production/v1/fleet/{printer}/maintenance",
                headers={"Authorization": f"Bearer {bad_tok}"},
                json={"locked": False, "reason": "replay", "revision": 2, "completion_id": completion_id},
            )
            assert bad.status_code == expected_code
        assert db.execute(
            "SELECT maintenance_locked FROM production.printer_guard WHERE printer_id=%s", (printer,)
        ).fetchone() == (True,)

        # 3. Authorized operator with production.maintenance.manage clears hold with completion_id.
        cleared = client.post(
            f"/api/production/v1/fleet/{printer}/maintenance",
            headers={"Authorization": f"Bearer {operator}"},
            json={"locked": False, "reason": "verified after care", "revision": 2, "completion_id": completion_id},
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["maintenance_locked"] is False

    evt = db.execute(
        "SELECT payload FROM production.private_event "
        "WHERE printer_id=%s AND kind='maintenance.changed' ORDER BY occurred_at DESC LIMIT 1",
        (printer,),
    ).fetchone()
    assert evt is not None and evt[0]["completion_ref"] == completion_id
    assert len(printer_care.view(printer, now=1010.0)["completions"]) == 1


def test_printer_control_state_null_for_user_read_context(pg_store, pg_role_conn, tmp_path, monkeypatch):
    db = pg_role_conn("sw_owner", autocommit=True)
    _activate_pm(tmp_path, monkeypatch)
    _, operator, _, _, _, _, printer, _, _ = _seed_managed_printer(db, pg_store)

    with pg_store["service"].read.task("status") as tx:
        tx.cur.execute("SELECT ctx.production_printer_control_state(%s)", (printer,))
        assert tx.cur.fetchone() == ("managed",)

    with pg_store["service"].read.user(hashlib.sha256(operator.encode()).digest(), consistency="fresh") as (tx, _):
        tx.cur.execute("SELECT ctx.production_printer_control_state(%s)", (printer,))
        assert tx.cur.fetchone() == (None,)
