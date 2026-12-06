from contextlib import closing
import json
import math
import socket
import sqlite3

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from filament_kit import apply, inventory_migration as migration, moonraker_takeover as takeover
from filament_kit.bridge.registry import Printer
from filament_kit.inventory_backends import NATIVE_UNIT, NATIVE_URL
from filament_kit.inventory_database import NativeInventory, import_inventory
from filament_kit.native_inventory_service import create_app

PRINTER = "192.168.50.18"
SPEC = {"bind": "0.0.0.0", "clients": [PRINTER]}
OLD = "http://print-hub.home.arpa:7912"


@pytest.fixture
def bridge(tmp_path):
    dbfile = tmp_path / "inventory.db"
    with closing(sqlite3.connect(dbfile)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "diameter": 1.75, "density": 1.24}],
                         spools=[{"id": 7, "filament": {"id": 2}, "used_weight": 0}])
    settings = tmp_path / "policy.json"

    def arm(enabled):
        settings.write_text(json.dumps({**SPEC, "armed": enabled}), encoding="utf-8")

    arm(False)
    app = create_app(dbfile, legacy_policy=settings)
    return dbfile, app, arm


def test_unchanged_remote_url_routes_only_stock_moonraker_operations(bridge):
    dbfile, app, arm = bridge
    with TestClient(app, base_url=OLD, client=(PRINTER, 12345)) as printer:
        assert printer.put("/api/v1/spool/7/use", json={"use_length": 100}).status_code == 503
        with pytest.raises(WebSocketDisconnect):
            with printer.websocket_connect("/api/v1/spool"):
                pass
        with TestClient(app, base_url=takeover.URL, client=("127.0.0.1", 1234)) as local:
            ready = local.get(takeover.READY)
            assert ready.status_code == 200 and ready.json() == {"name": takeover.NAME}
        arm(True)
        with printer.websocket_connect("/api/v1/spool"):
            assert printer.get("/api/v1/spool/7").json() == {"id": 7}
            assert printer.get("/api/v1/spool/999").status_code == 404
            assert printer.put("/api/v1/spool/7/use", json={"use_length": 100}).json() == {"id": 7}
            for payload in ({"use_weight": 2}, {"use_length": -1}, {"use_length": 0},
                            {"use_length": True}, {"use_length": 100001}):
                assert printer.put("/api/v1/spool/7/use", json=payload).status_code == 422
            for method, path in (
                ("GET", "/api/v1/spool"), ("PATCH", "/api/v1/spool/7"),
                ("POST", "/api/v1/filament"), ("DELETE", "/api/v1/spool/7"),
                ("GET", "/api/v1/export/spools"), ("GET", "/admin"), ("GET", "/setup/api/state"),
            ):
                assert printer.request(method, path).status_code in (404, 405)
            assert printer.get("/api/v1/spool/7", headers={"Origin": OLD}).status_code == 403
            assert printer.get(takeover.READY).status_code == 403
    with closing(sqlite3.connect(dbfile)) as db:
        expected = math.pi * (1.75 / 2) ** 2 * 1.24 / 1000 * 100
        assert NativeInventory(db).get_spool(7)["used_weight"] == round(expected, 3)


def test_wrong_peer_cannot_spoof_forwarded_address(bridge):
    _, app, arm = bridge
    arm(True)
    headers = {"X-Forwarded-For": PRINTER, "Forwarded": f"for={PRINTER}"}
    with TestClient(app, base_url=OLD, client=("192.168.50.90", 1234)) as other:
        assert other.get("/api/v1/spool/7", headers=headers).status_code == 403
        assert other.put("/api/v1/spool/7/use", headers=headers, json={"use_length": 100}).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with other.websocket_connect("/api/v1/spool", headers=headers):
                pass


@pytest.mark.parametrize("cfg", [
    {"bind": "0.0.0.0", "clients": ["0.0.0.0/0"]},
    {"bind": "0.0.0.0", "clients": ["8.8.8.8"]},
    {"bind": "127.0.0.1", "clients": [PRINTER]},
    {"bind": "0.0.0.0", "clients": [PRINTER, PRINTER]},
])
def test_policy_never_accepts_wide_or_public_bind_permissions(cfg):
    with pytest.raises(ValueError):
        takeover.Policy.parse(cfg)


def test_plan_stages_closed_listener_before_retiring_source_and_arms_after_health():
    cfg = {"inventory_backend": "native", "spoolman_url": NATIVE_URL,
           "modules": {"server": True, "spoolman": False}, "native_moonraker": SPEC}
    actions = [(a.kind, a.arg) for a in apply.plan(cfg)]
    close = next(i for i, (k, a) in enumerate(actions) if k == "install_file" and a[0] == str(takeover.POLICY))
    opened = next(i for i, (k, a) in enumerate(actions)
                  if k == "install_file" and a[0] == str(takeover.POLICY) and json.loads(a[1])["armed"])
    assert json.loads(actions[close][1][1])["armed"] is False
    assert close < actions.index(("retire_spoolman", "spoolman.service"))
    assert actions.index(("retire_spoolman", "spoolman.service")) < actions.index(("enable", takeover.UNIT))
    assert actions.index(("wait_http", takeover.URL + takeover.READY)) < opened
    assert takeover.reporting_url(cfg, NATIVE_URL) == takeover.URL
    assert takeover.reporting_url(cfg, "http://external.test:7912") == "http://external.test:7912"


def test_migration_disables_compat_before_restoring_old_spoolman(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(migration.apply, "execute", lambda actions: seen.extend(actions))
    monkeypatch.setattr(migration, "_stage", lambda *a: None)
    monkeypatch.setattr(migration, "_wait_native", lambda: None)
    monkeypatch.setattr(migration.config, "load_raw", dict)
    monkeypatch.setattr(migration.config, "save", lambda cfg: seen.append("saved"))
    monkeypatch.setattr(migration, "_systemctl", lambda *args: seen.append(args))

    def bind_failed():
        raise migration.MigrationError("same-port readiness failed")

    monkeypatch.setattr(migration, "_wait_takeover", bind_failed)
    with pytest.raises(migration.MigrationError, match="same-port readiness failed"):
        migration._cutover({}, {}, tmp_path / "native.db", {}, [migration.HUB], lambda _: None, lambda: None,
                           takeover.Policy.parse(SPEC))
    assert "saved" not in seen
    assert ("disable", "--now", NATIVE_UNIT) in seen
    assert seen.index(("disable", "--now", migration.SOURCE_UNIT)) < seen.index(("start", takeover.UNIT))
    assert seen.index(("disable", "--now", takeover.UNIT)) < seen.index(("start", migration.SOURCE_UNIT, migration.HUB))


def test_preflight_pins_registered_printer_and_verifies_existing_endpoint(monkeypatch):
    from filament_kit.apply import systemd_units
    from filament_kit.bridge.klipper import moonraker, usage

    monkeypatch.setattr(systemd_units, "spoolman_bind", lambda: "0.0.0.0")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [(2, 1, 6, "", (PRINTER, 7125))])
    monkeypatch.setattr(usage, "compare_spoolman", lambda *args: "same")
    monkeypatch.setattr(usage, "spoolman_connected", lambda *args: True)
    monkeypatch.setattr(moonraker.Moonraker, "server_config", lambda self: {"spoolman": {"server": OLD}})
    printers = {"kl": Printer("kl", family="klipper", host="voron.home.arpa", configured=True)}
    assert takeover.for_migration({"spoolman": {"allow": ["192.168.50.0/24"]}}, printers).config() == SPEC
    monkeypatch.setattr(moonraker.Moonraker, "server_config", lambda self: {"spoolman": {
        "server": "https://print-hub.home.arpa:7912"}})
    with pytest.raises(ValueError, match="direct Spoolman port"):
        takeover.for_migration({"spoolman": {"allow": ["192.168.50.0/24"]}}, printers)


def test_linked_nfc_uid_returns_only_identity_to_opted_in_printer(bridge):
    dbfile, app, arm = bridge
    with closing(sqlite3.connect(dbfile)) as db:
        inv = NativeInventory(db)
        inv.update_spool(7, {"extra": {"nfc_id": json.dumps("aa:0b:cc:dd")}, "location": "Private bin"})
    arm(True)
    settings = dbfile.with_name("policy.json")
    other_ip = "192.168.50.19"
    with TestClient(app, base_url=OLD, client=(PRINTER, 1234)) as client:
        route = "/api/v1/nfc/AA%3Ab%3Acc%3Add"
        assert client.get(route).status_code == 403
        settings.write_text(json.dumps({**SPEC, "armed": True, "clients": [PRINTER, other_ip],
                                        "nfc_readers": [PRINTER]}))
        response = client.get(route)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json() == {"id": 7, "filament": {"id": 2}}
        assert client.get("/api/v1/nfc/aa:bb:cc:dd").status_code == 404
        assert client.get("/api/v1/nfc/aa:bb").status_code == 422
        assert client.get(route, headers={"Origin": OLD}).status_code == 403
        assert client.patch("/api/v1/spool/7", json={"location": "Elsewhere"}).status_code == 405
        assert client.get("/api/v1/spool").status_code == 404
        assert client.put("/api/v1/spool/7/use", json={"use_length": 100}).status_code == 200
    with TestClient(app, base_url=OLD, client=(other_ip, 1234)) as other:
        assert other.get(route, headers={"X-Forwarded-For": PRINTER}).status_code == 403


def test_nfc_read_only_service_fails_on_ambiguous_tags_and_offers_no_usage(bridge):
    dbfile, _, _ = bridge
    uid = "aa:bb:cc:dd"
    with closing(sqlite3.connect(dbfile)) as db:
        inv = NativeInventory(db)
        inv.update_spool(7, {"extra": {"nfc_id": json.dumps(uid)}})
        db.execute("INSERT INTO spool SELECT 8, filament_id, payload FROM spool WHERE id=7")
        db.commit()
    # Tests the application surface; mTLS is enforced by the server transport in main().
    app = create_app(dbfile, nfc_read_only=True)
    with TestClient(app, base_url="https://hub.example") as client:
        route = f"/api/v1/nfc/{uid}"
        assert client.get(route).status_code == 409
        assert client.get("/api/v1/spool/7").status_code == 404
        assert client.put("/api/v1/spool/7/use", json={"use_length": 100}).status_code == 404
        assert client.post(route, json={}).status_code == 405
        with closing(sqlite3.connect(dbfile)) as db:
            NativeInventory(db).update_spool(8, {"archived": True})
        assert client.get(route).json() == {"id": 7, "filament": {"id": 2}}


def test_nfc_policy_scope_is_a_subset_of_remote_moonraker_peers():
    assert takeover.Policy.parse({**SPEC, "nfc_readers": [PRINTER]}).nfc_readers == (PRINTER,)
    for readers in ([PRINTER, PRINTER], ["192.168.50.90"], ["127.0.0.1"], PRINTER, [[]]):
        with pytest.raises(ValueError):
            takeover.Policy.parse({**SPEC, "nfc_readers": readers})


def test_nfc_transport_requires_tls_and_enables_client_cert_verification(monkeypatch, tmp_path):
    import ssl
    import sys
    import uvicorn
    from filament_kit import native_inventory_service

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    cmd = ["service", str(tmp_path / "db"), "--nfc-read-only"]
    for args in ([], ["--moonraker-bind", "127.0.0.2"]):
        monkeypatch.setattr(sys, "argv", cmd + args)
        with pytest.raises(SystemExit):
            native_inventory_service.main()
    assert calls == []
    monkeypatch.setattr(sys, "argv", cmd + ["--moonraker-bind", "127.0.0.2", "--server-cert", "server.pem",
                                            "--server-key", "server.key", "--client-ca", "clients.pem"])
    native_inventory_service.main()
    assert calls[0]["ssl_cert_reqs"] == ssl.CERT_REQUIRED and calls[0]["ssl_ca_certs"] == "clients.pem"
    assert calls[0]["proxy_headers"] is False
