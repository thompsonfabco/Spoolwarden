from contextlib import closing
import re
import ast
import http.server
import json
import math
from pathlib import Path
import socket
import sqlite3
import threading
import time
import types

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from spoolwarden import apply, inventory_migration as migration, moonraker_takeover as takeover
from spoolwarden.bridge.registry import Printer
from spoolwarden.inventory_backends import NATIVE_UNIT, NATIVE_URL
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.native_inventory_service import create_app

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
            assert printer.get("/api/v1/spool/7").json()["id"] == 7     # the listener serves the full spool read
            assert printer.get("/api/v1/spool/999").status_code == 404
            assert printer.put("/api/v1/spool/7/use", json={"use_length": 100}).json() == {"id": 7}
            for payload in ({"use_weight": 2}, {"use_length": -1}, {"use_length": 0},
                            {"use_length": True}, {"use_length": 100001}):
                assert printer.put("/api/v1/spool/7/use", json=payload).status_code == 422
            listing = printer.get("/api/v1/spool")
            assert listing.status_code == 200 and "X-Total-Count" in listing.headers
            # Without the printer-edits switch every write except the use route is refused.
            for method, path in (
                ("PATCH", "/api/v1/spool/7"), ("POST", "/api/v1/filament"), ("DELETE", "/api/v1/spool/7"),
            ):
                assert printer.request(method, path).status_code == 403
            for method, path in (
                ("GET", "/api/v1/export/spools"), ("GET", "/admin"), ("GET", "/setup/api/state"),
            ):
                assert printer.request(method, path).status_code == 404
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


def _finish_recorder(monkeypatch):
    seen = []
    monkeypatch.setattr(migration.apply, "execute", lambda actions: seen.extend(actions))
    monkeypatch.setattr(migration.config, "save", lambda cfg: seen.append("saved"))
    monkeypatch.setattr(migration, "_systemctl", lambda *args: seen.append(args))
    monkeypatch.setattr(migration, "_set_aside", lambda target: seen.append("aside"))
    monkeypatch.setattr(migration, "_store_files", lambda target: [target])
    monkeypatch.setattr(takeover, "require_port_owner", lambda *, serving=False: None)
    monkeypatch.setattr(takeover, "port_taken", lambda: "")
    return seen


def test_a_listener_that_fails_after_native_answers_never_restores_the_old_source(monkeypatch):
    seen = _finish_recorder(monkeypatch)
    monkeypatch.setattr(migration, "_wait_native", lambda: None)

    def bind_failed():
        raise migration.MigrationError("same-port readiness failed")

    monkeypatch.setattr(migration, "_wait_takeover", bind_failed)
    with pytest.raises(migration.MigrationError, match="modules apply"):
        migration.finish({}, [migration.HUB], takeover.Policy.parse(SPEC), lambda _: None, reenable_source=True)
    # Native answered, so the cutover stands: no config revert, no store aside, the old source stays off.
    assert "saved" not in seen and "aside" not in seen
    assert not [a for a in seen if isinstance(a, tuple) and migration.SOURCE_UNIT in a]
    assert ("disable", "--now", NATIVE_UNIT) not in seen
    assert seen.index(("restart", takeover.UNIT)) < seen.index(("start", migration.HUB))


def test_a_native_health_failure_restores_the_old_source_with_the_listener_never_started(monkeypatch):
    seen = _finish_recorder(monkeypatch)

    def unhealthy():
        raise migration.MigrationError("native did not answer")

    monkeypatch.setattr(migration, "_wait_native", unhealthy)
    monkeypatch.setattr(migration, "_wait_takeover", lambda: seen.append("takeover-checked"))
    with pytest.raises(migration.MigrationError, match="health check"):
        migration.finish({}, [migration.HUB], takeover.Policy.parse(SPEC), lambda _: None, reenable_source=True)
    assert not [a for a in seen if isinstance(a, tuple) and takeover.UNIT in a] and "takeover-checked" not in seen
    assert seen.index(("disable", "--now", NATIVE_UNIT)) < seen.index(("start", migration.SOURCE_UNIT))
    assert "saved" in seen and "aside" in seen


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
        assert client.patch("/api/v1/spool/7", json={"location": "Elsewhere"}).status_code == 403
        assert client.get("/api/v1/spool").status_code == 200
        assert client.put("/api/v1/spool/7/use", json={"use_length": 100}).status_code == 403      # a reader alone only looks up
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
    from spoolwarden import native_inventory_service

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

# ---------- NI-2: the fresh-install listener (for_printers, enable, disable, state, printers_off_hub) ----------

# Tag v0.7.7, server/spoolwarden/moonraker_takeover.py lines 2-58, verbatim except the unit, URL, policy-path and name
# constants and two unused imports: the parser a Hub that went back to 0.7.7 applies to `native_moonraker` on every run.
POLICY_077 = r'''
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
from pathlib import Path

PORT = 7912
MAX_CLIENTS = 128
MAX_POLICY_BYTES = 8192
LOCAL = ipaddress.IPv4Address("127.0.0.1")
# This legacy HTTP ingress is not an internet-facing authentication mechanism.
PRIVATE = tuple(ipaddress.IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
))


@dataclass(frozen=True)
class Policy:
    bind: str
    clients: tuple[str, ...]
    nfc_readers: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: dict) -> Policy:
        if not isinstance(value, dict) or set(value) not in ({"bind", "clients"}, {"bind", "clients", "nfc_readers"}):
            raise ValueError("invalid Moonraker compatibility settings")
        bind, clients = value["bind"], value["clients"]
        if bind not in ("127.0.0.1", "0.0.0.0") or not isinstance(clients, list) or not 1 <= len(clients) <= MAX_CLIENTS:
            raise ValueError("Moonraker takeover needs an existing local bind and a bounded printer allowlist")
        if any(not isinstance(item, str) for item in clients):
            raise ValueError("Moonraker clients must be individual IPv4 addresses")
        addrs = [ipaddress.IPv4Address(item) for item in clients]
        if len(set(addrs)) != len(addrs):
            raise ValueError("Moonraker client addresses must be unique")
        if any(ip != LOCAL and (bind == "127.0.0.1" or not any(ip in net for net in PRIVATE)) for ip in addrs):
            raise ValueError("Moonraker takeover accepts only local or private printer addresses")
        readers = value.get("nfc_readers", [])
        if (not isinstance(readers, list) or len(readers) > len(addrs)
                or any(not isinstance(r, str) or r not in clients or r == str(LOCAL) for r in readers)
                or len(set(readers)) != len(readers)):
            raise ValueError("NFC readers must be distinct remote printers already admitted to the Moonraker listener")
        return cls(bind, tuple(sorted(map(str, addrs))), tuple(sorted(readers)))

    def config(self) -> dict:
        result = {"bind": self.bind, "clients": list(self.clients)}
        if self.nfc_readers:
            result["nfc_readers"] = list(self.nfc_readers)
        return result
'''


def _policy_077():
    """0.7.7's Policy class, built from its source above."""
    import sys
    import types
    module = types.ModuleType("ni2_policy_077")
    sys.modules[module.__name__] = module       # a dataclass looks its module up by name
    try:
        exec(compile(POLICY_077, "v0.7.7/moonraker_takeover.py", "exec"), module.__dict__)
    finally:
        del sys.modules[module.__name__]
    return module.Policy


def _klipper(pid, host, **kw):
    return Printer(pid, name=kw.pop("name", pid), family="klipper", host=host, configured=kw.pop("configured", True), **kw)


def _resolver(monkeypatch, table):
    """socket.getaddrinfo answers from `table` (host -> addresses); a host that is not in it does not resolve."""
    real = socket.getaddrinfo

    def lookup(host, port, *args, **kw):
        if host == "127.0.0.1":             # the fake Moonraker's own address: left to the real resolver
            return real(host, port, *args, **kw)
        if host not in table:
            raise socket.gaierror("no such host")
        return [(2, 1, 6, "", (ip, port)) for ip in table[host]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


LAN_CFG = {"web": {"lan": ["192.168.50.0/24"]}}      # settings whose local network holds the test printers


def test_for_printers_builds_a_policy_that_0_7_7_parses(monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"], "same.test": ["192.168.50.18"]})
    printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test"), "dup": _klipper("dup", "same.test"),
                "bambu": Printer("bambu", ip="192.168.50.99", configured=True),
                "unset": _klipper("unset", "a.test", configured=False)}
    policy, skipped = takeover.for_printers(LAN_CFG, printers)
    assert skipped == ()
    assert policy.bind == "0.0.0.0" and policy.clients == ("192.168.50.18", "192.168.50.19")
    old = _policy_077().parse(policy.config())
    assert (old.bind, old.clients, old.nfc_readers) == (policy.bind, policy.clients, policy.nfc_readers)
    assert set(policy.config()) == {"bind", "clients"}      # no new key
    assert takeover.Policy.parse(json.loads(json.dumps(policy.config()))) == policy


def test_for_printers_skips_each_unresolvable_case_with_its_reason(monkeypatch):
    _resolver(monkeypatch, {"ok.test": ["192.168.50.18"], "two.test": ["192.168.50.20", "192.168.50.21"],
                            "pub.test": ["8.8.8.8"], "far.test": ["10.9.9.9"]})
    printers = {"ok": _klipper("ok", "ok.test"), "gone": _klipper("gone", "gone.test", name="Gone"),
                "two": _klipper("two", "two.test"), "pub": _klipper("pub", "pub.test"),
                "far": _klipper("far", "far.test")}
    policy, skipped = takeover.for_printers(LAN_CFG, printers)
    assert policy.clients == ("192.168.50.18",)
    assert skipped == (takeover.Skipped("gone", "Gone", "no_address"), takeover.Skipped("two", "two", "several_addresses"),
                       takeover.Skipped("pub", "pub", "not_private"), takeover.Skipped("far", "far", "outside_lan"))
    assert {s.reason for s in skipped} == set(takeover.REASONS)


def test_for_printers_gives_no_policy_when_no_printer_qualifies(monkeypatch):
    _resolver(monkeypatch, {})
    assert takeover.for_printers(LAN_CFG, {"a": _klipper("a", "gone.test")}) == (
        None, (takeover.Skipped("a", "a", "no_address"),))
    assert takeover.for_printers(LAN_CFG, {}) == (None, ())


def test_for_printers_reads_the_lan_from_web_lan_not_the_spoolman_allowlist(monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"]})
    cfg = {"web": {"lan": ["192.168.99.0/24"]}, "spoolman": {"allow": ["192.168.50.0/24"]}}
    assert takeover.for_printers(cfg, {"a": _klipper("a", "a.test")})[1][0].reason == "outside_lan"
    assert takeover.for_printers({}, {"a": _klipper("a", "a.test")})[0].clients == ("192.168.50.18",)   # the default lan


FOREIGN = takeover.PortLook("other", "foreign", "nginx, process 12")     # a look that finds a program outside the unit


@pytest.fixture
def listener(monkeypatch):
    """enable/disable with nothing real behind them: the applied actions, the saved settings and the look at the port."""
    from spoolwarden import config
    from spoolwarden.bridge import registry
    seen = types.SimpleNamespace(actions=[], saved=[], raw={"modules": {}}, look=takeover.PortLook("listener"), printers={})
    monkeypatch.setattr(apply, "execute", lambda actions: seen.actions.extend(actions))
    monkeypatch.setattr(config, "load_raw", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "save", lambda cfg: (seen.saved.append(cfg), seen.raw.clear(), seen.raw.update(cfg)))
    monkeypatch.setattr(registry, "load", lambda: seen.printers)
    monkeypatch.setattr(takeover, "_look", lambda: seen.look)
    monkeypatch.setattr(takeover, "_hub_url", lambda ip: f"http://192.168.50.2:{takeover.PORT}")
    monkeypatch.setattr(takeover, "POLICY", Path("/nonexistent/policy.json"))
    return seen


def test_enable_refuses_while_another_process_holds_the_port(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"]})
    listener.printers, listener.look = {"a": _klipper("a", "a.test")}, FOREIGN
    with pytest.raises(takeover.TakeoverError, match=rf"Another program is using port {takeover.PORT} \(nginx, process 12\)"):
        takeover.enable(LAN_CFG, ["a"], write_printer_config=False)
    assert listener.actions == [] and listener.saved == []


def test_enable_refuses_when_no_listed_printer_qualifies(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["8.8.8.8"]})
    listener.printers = {"a": _klipper("a", "a.test")}
    with pytest.raises(takeover.TakeoverError, match="None of the chosen printers"):
        takeover.enable(LAN_CFG, ["a"], write_printer_config=False)
    with pytest.raises(takeover.TakeoverError, match="not a registered Klipper printer"):
        takeover.enable(LAN_CFG, ["nobody"], write_printer_config=False)
    assert listener.actions == [] and listener.saved == []


def test_enable_starts_a_closed_listener_arms_it_after_health_and_hands_out_instructions(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"], "far.test": ["10.9.9.9"]})
    listener.printers = {"a": _klipper("a", "a.test", name="Voron"), "far": _klipper("far", "far.test")}
    result = takeover.enable(LAN_CFG, ["a", "far"], write_printer_config=False)
    assert listener.saved[-1]["native_moonraker"] == {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}
    assert result.policy.clients == ("192.168.50.18",) and result.written == ()
    assert result.skipped == (takeover.Skipped("far", "far", "outside_lan"),)
    assert result.instructions == (takeover.Instruction("a", "Voron", f"[spoolman] server: http://192.168.50.2:{takeover.PORT}"),)
    kinds = [(a.kind, a.arg) for a in listener.actions]
    closed = next(i for i, (k, a) in enumerate(kinds) if k == "install_file" and a[0] == str(takeover.POLICY))
    assert json.loads(kinds[closed][1][1])["armed"] is False
    wait = kinds.index(("wait_http", takeover.URL + takeover.READY))
    assert closed < kinds.index(("daemon_reload", "")) < kinds.index(("enable", takeover.UNIT)) < wait
    armed = json.loads(kinds[-1][1][1])
    assert armed == {"armed": True, "printer_edits": True, "bind": "0.0.0.0", "clients": ["192.168.50.18"]} and wait < len(kinds) - 1
    dropin = next(a[1] for k, a in kinds if k == "install_file" and a[0] == takeover.DROPIN)
    assert "IPAddressAllow=192.168.50.18/32" in dropin


def test_enable_keeps_nfc_readers_that_are_still_admitted(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"], "b.test": ["192.168.50.19"]})
    listener.printers = {"a": _klipper("a", "a.test"), "b": _klipper("b", "b.test")}
    cfg = {**LAN_CFG, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18", "192.168.50.19", "192.168.50.20"],
                                           "nfc_readers": ["192.168.50.18", "192.168.50.20"]}}
    result = takeover.enable(cfg, ["a", "b"], write_printer_config=False)
    assert result.policy.nfc_readers == ("192.168.50.18",)


def test_enable_puts_the_old_settings_back_when_the_listener_does_not_start(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"]})
    listener.printers = {"a": _klipper("a", "a.test")}

    def broken(actions):
        raise apply.ApplyError("did not answer", fix="see the log")

    monkeypatch.setattr(apply, "execute", broken)
    with pytest.raises(takeover.TakeoverError, match="did not start"):
        takeover.enable(LAN_CFG, ["a"], write_printer_config=False)
    assert "native_moonraker" not in listener.raw


def test_enable_saves_nothing_when_the_settings_cannot_be_read_again(listener, monkeypatch):
    from spoolwarden import config

    _resolver(monkeypatch, {"a.test": ["192.168.50.18"]})
    listener.printers = {"a": _klipper("a", "a.test")}

    def unreadable():
        raise OSError("read failed")

    monkeypatch.setattr(config, "load", unreadable)
    with pytest.raises(OSError, match="read failed"):
        takeover.enable(LAN_CFG, ["a"], write_printer_config=False)
    assert "native_moonraker" not in listener.raw and listener.actions == []


class _Printer:
    """A Moonraker file API on 127.0.0.1: moonraker.conf kept in memory, every call logged in order."""

    def __init__(self, text, *, keep_writes=True, effective=None, print_state="standby", idle="Ready", klipper_fails=False,
                 heaters=None, moonraker_fails=False):
        self.heaters = dict(heaters or {})          # heater name -> target
        self.moonraker_fails = moonraker_fails      # Moonraker refuses its own restart
        self.text, self.keep_writes, self.log = text, keep_writes, []
        self.print_state, self.idle, self.klipper_fails = print_state, idle, klipper_fails   # print_state None: unreadable
        self.effective = effective if effective is not None else {}      # what /server/config reports
        handler = self._handler()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, body, kind="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/server/files/config/moonraker.conf":
                    owner.log.append("read")
                    self._send(owner.text.encode(), "text/plain")
                else:
                    owner.log.append("config")
                    self._send(json.dumps({"result": {"config": owner.effective}}).encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/server/files/upload":
                    owner.log.append("write")
                    part = body.split(b'filename="moonraker.conf"')[1].split(bytes((13, 10)) * 2, 1)[1]
                    text = part.rsplit(bytes((13, 10)) + b"--", 1)[0].decode()
                    if owner.keep_writes:
                        owner.text = text
                    owner.last_upload = body
                    self._send(b'{"result": {"item": {}}}')
                elif self.path == "/printer/objects/query":
                    wanted = json.loads(body or b"{}").get("objects", {})
                    status = {name: {"target": owner.heaters[name]} for name in wanted if name in owner.heaters}
                    if "print_stats" in wanted:
                        owner.log.append("state")
                        if owner.print_state is not None:
                            status = {"print_stats": {"state": owner.print_state}, "idle_timeout": {"state": owner.idle},
                                      "heaters": {"available_heaters": list(owner.heaters)}}
                    self._send(json.dumps({"result": {"status": status}}).encode())
                else:
                    owner.log.append("restart " + self.path)
                    if (owner.klipper_fails and self.path == "/printer/restart") or (
                            owner.moonraker_fails and self.path == "/server/restart"):
                        self.send_error(500)
                        return
                    self._send(b'{"result": "ok"}')

        return Handler

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def moonraker_conf():
    made = []

    def make(*args, **kw):
        made.append(_Printer(*args, **kw))
        return made[-1]

    yield make
    for each in made:
        each.stop()


def test_enable_writes_the_printer_setting_reads_it_back_then_restarts_moonraker(listener, monkeypatch, moonraker_conf):
    fake = moonraker_conf("[server]\nhost: 0.0.0.0\n\n[spoolman]\nserver: http://old.test:7912\nsync_rate: 5\n")
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    result = takeover.enable(LAN_CFG, ["a"], write_printer_config=True)
    assert result.written == ("a",) and result.instructions == () and result.tell == ()
    assert fake.log == ["read", "write", "read", "state", "restart /printer/restart",
                        "restart /server/restart"]
    assert fake.text == ("[server]\nhost: 0.0.0.0\n\n[spoolman]\nserver: http://192.168.50.2:7912\nsync_rate: 5\n")


@pytest.mark.parametrize("state", [{"print_state": "printing"}, {"print_state": "paused"}, {"idle": "Printing"},
                                   {"print_state": None}], ids=["printing", "paused", "busy", "unreadable"])
def test_enable_never_restarts_klipper_on_a_printer_that_is_not_idle(listener, monkeypatch, moonraker_conf, state):
    fake = moonraker_conf("[server]\n", **state)
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    result = takeover.enable(LAN_CFG, ["a"], write_printer_config=True)
    assert result.written == ("a",) and len(result.tell) == 1
    assert [e for e in fake.log if e.startswith("restart")] == ["restart /server/restart"]


def test_enable_keeps_the_setting_and_tells_when_klipper_does_not_restart(listener, monkeypatch, moonraker_conf):
    fake = moonraker_conf("[server]\n", klipper_fails=True)
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    result = takeover.enable(LAN_CFG, ["a"], write_printer_config=True)
    assert result.written == ("a",) and len(result.tell) == 1 and fake.text != "[server]\n"      # the setting stays
    assert fake.log[-1] == "restart /server/restart"


def _enable_one(listener, monkeypatch, fake):
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    return takeover.enable(LAN_CFG, ["a"], write_printer_config=True)


@pytest.mark.parametrize("heaters", [{"extruder": 60.0, "heater_bed": 0.0}, {"extruder": 0.0, "heater_generic chamber": 40.0}],
                         ids=["nozzle", "chamber"])
def test_enable_leaves_klipper_alone_while_a_heater_has_a_target(listener, monkeypatch, moonraker_conf, heaters):
    fake = moonraker_conf("[server]\n", heaters=heaters)
    result = _enable_one(listener, monkeypatch, fake)
    assert "restart /printer/restart" not in fake.log and takeover.RESTART_NOTE in result.tell[0]


def test_enable_restarts_klipper_when_every_heater_target_is_zero(listener, monkeypatch, moonraker_conf):
    fake = moonraker_conf("[server]\n", heaters={"extruder": 0.0, "heater_bed": 0.0})
    result = _enable_one(listener, monkeypatch, fake)
    assert "restart /printer/restart" in fake.log and result.tell == ()


@pytest.mark.parametrize("state,klipper", [({}, "Klipper restarted"), ({"print_state": "printing"}, "Klipper was not restarted")],
                         ids=["idle", "printing"])
def test_enable_says_which_restart_failed_and_keeps_the_written_setting(listener, monkeypatch, moonraker_conf, state, klipper):
    fake = moonraker_conf("[server]\n", moonraker_fails=True, **state)
    result = _enable_one(listener, monkeypatch, fake)
    assert result.written == ("a",) and result.instructions == () and fake.text != "[server]\n"
    assert klipper in result.tell[0] and "Moonraker did not restart" in result.tell[0]
    assert takeover.RESTART_NOTE in result.tell[0]


def test_the_sentence_says_to_wait_for_the_end_of_a_print():
    assert "when no print is running" in takeover.RESTART_NOTE


@pytest.mark.parametrize("tell,lines", [((f"On Voron: {takeover.RESTART_NOTE}",), ()), ((), (takeover.Instruction("a", "Voron", "the line to set"),))],
                         ids=["not-restarted", "set-by-hand"])
def test_the_console_job_says_the_restart_sentence(monkeypatch, capsys, tell, lines):
    from spoolwarden import inventory_migration

    policy = types.SimpleNamespace(clients=("127.0.0.1",))
    monkeypatch.setattr(takeover, "enable", lambda *a, **k: takeover.EnableResult(policy, (), (), lines, tell))
    monkeypatch.setattr(inventory_migration, "read_report", lambda: None)
    assert inventory_migration._run_klipper({"action": "enable", "write_printer_config": "true"}) == 0
    assert takeover.RESTART_NOTE in capsys.readouterr().out


@pytest.mark.parametrize("writes", [True, False])
def test_the_command_says_before_it_asks_that_the_printer_homes_again(monkeypatch, writes):
    from spoolwarden import inventory_migration
    from spoolwarden.cli import cmd_inventory

    asked = []
    monkeypatch.setattr(cmd_inventory.context, "_require_root", lambda: True)
    monkeypatch.setattr(cmd_inventory.output, "confirm", lambda question, **kw: asked.append(question) or 1)
    monkeypatch.setattr(inventory_migration, "pending_writes_printers", lambda: writes)
    assert cmd_inventory._run_pending("klipper-compat", False) == 1
    assert (takeover.HOME_NOTE in asked[0]) is writes


def test_the_restart_sentence_is_the_same_everywhere():
    root = Path(__file__).resolve().parents[2]
    for name in ("docs/klipper.md", "printer-pack/README.md"):
        assert takeover.RESTART_NOTE in " ".join((root / name).read_text(encoding="utf-8").split()), name
    pack = (root / "printer-pack" / "sw_pack.py").read_text(encoding="utf-8")
    assert ast.literal_eval(re.search(r"^RESTART_NOTE = (\(.*?\))$", pack, re.M | re.S).group(1)) == takeover.RESTART_NOTE


def test_enable_adds_the_section_when_the_printer_has_none(listener, monkeypatch, moonraker_conf):
    fake = moonraker_conf("[server]\nhost: 0.0.0.0\n")
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    assert takeover.enable(LAN_CFG, ["a"], write_printer_config=True).written == ("a",)
    assert fake.text == "[server]\nhost: 0.0.0.0\n\n[spoolman]\nserver: http://192.168.50.2:7912\n"


def test_enable_does_not_restart_when_the_setting_does_not_read_back(listener, monkeypatch, moonraker_conf):
    original = "[server]\nhost: 0.0.0.0\n"
    fake = moonraker_conf(original, keep_writes=False)
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    result = takeover.enable(LAN_CFG, ["a"], write_printer_config=True)
    assert result.written == () and [i.printer_id for i in result.instructions] == ["a"]
    assert not any(e.startswith("restart") for e in fake.log) and fake.text == original


def test_enable_leaves_a_section_that_an_included_file_defines_to_the_owner(listener, monkeypatch, moonraker_conf):
    fake = moonraker_conf("[include extra.conf]\n", effective={"spoolman": {"server": "http://old.test:7912"}})
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=fake.port)}
    result = takeover.enable(LAN_CFG, ["a"], write_printer_config=True)
    assert result.written == () and len(result.instructions) == 1 and "write" not in fake.log


def test_enable_gives_an_instruction_when_the_printer_cannot_be_reached(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["127.0.0.1"]})
    listener.printers = {"a": _klipper("a", "a.test", port=1)}
    result = takeover.enable(LAN_CFG, ["a"], write_printer_config=True)
    assert result.written == () and len(result.instructions) == 1


def test_disable_is_idempotent_and_removes_policy_dropin_and_setting(listener):
    listener.raw = {"modules": {}, "native_moonraker": {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}}
    takeover.disable({})
    assert "native_moonraker" not in listener.raw and len(listener.saved) == 1
    kinds = [(a.kind, a.arg) for a in listener.actions]
    assert kinds == [("disable", takeover.UNIT), ("remove_file", str(takeover.POLICY)),
                     ("remove_file", takeover.DROPIN), ("daemon_reload", "")]
    listener.actions.clear()
    takeover.disable({})                  # again: nothing to forget, the same safe actions, no new save
    assert len(listener.saved) == 1 and [(a.kind, a.arg) for a in listener.actions] == kinds


def test_disable_closes_the_policy_before_stopping_the_listener(listener, tmp_path, monkeypatch):
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"armed": True, **SPEC}), encoding="utf-8")
    monkeypatch.setattr(takeover, "POLICY", policy_file)
    takeover.disable({})
    first = listener.actions[0]
    assert first.kind == "install_file" and json.loads(first.arg[1])["armed"] is False


def test_state_reads_settings_policy_file_and_unit_and_never_asks_a_printer(monkeypatch, tmp_path):
    from spoolwarden.bridge.klipper import moonraker

    def asked(*args, **kw):
        raise AssertionError("a printer was contacted")

    monkeypatch.setattr(moonraker.Moonraker, "_send", asked)
    monkeypatch.setattr(socket, "getaddrinfo", asked)
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"armed": True, **SPEC}), encoding="utf-8")
    monkeypatch.setattr(takeover, "POLICY", policy_file)
    monkeypatch.setattr(takeover, "_unit_enabled", lambda: True)
    monkeypatch.setattr(takeover, "_port_holder", lambda: "listener")
    assert takeover.state({"native_moonraker": SPEC, "inventory_printer_edits": True}) == takeover.ListenerState(
        True, True, "0.0.0.0", (PRINTER,), "listener", False)      # the config key alone does not show on
    policy_file.write_text(json.dumps({"armed": True, "printer_edits": True, **SPEC}), encoding="utf-8")
    assert takeover.state({"native_moonraker": SPEC}).printer_edits is True        # the policy file decides
    monkeypatch.setattr(takeover, "POLICY", tmp_path / "missing.json")
    monkeypatch.setattr(takeover, "_port_holder", lambda: "free")
    assert takeover.state({}) == takeover.ListenerState(False, False, None, (), "free", False)
    assert takeover.state({"native_moonraker": {"bind": "0.0.0.0", "clients": ["8.8.8.8"]}}).on is False


def test_state_is_on_for_listed_api_clients_without_a_printer(tmp_path, monkeypatch):
    """B-S4: the listener runs for the printer policy or the D12 client list, so a clients-only Hub reads as on."""
    from types import SimpleNamespace
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"armed": True, "bind": "0.0.0.0", "clients": []}), encoding="utf-8")
    monkeypatch.setattr(takeover, "POLICY", policy_file)
    monkeypatch.setattr(takeover, "_unit_enabled", lambda: True)
    monkeypatch.setattr(takeover, "_port_holder", lambda: "listener")
    monkeypatch.setattr(takeover, "_api_clients", lambda: SimpleNamespace(clients=("192.0.2.9", "192.0.2.10"), bind="192.0.2.1"))
    got = takeover.state({})
    assert got.on is True and got.armed is True and got.api_clients == 2 and got.clients == () and got.bind == "192.0.2.1"
    monkeypatch.setattr(takeover, "_api_clients", lambda: SimpleNamespace(clients=(), bind=None))
    assert takeover.state({}).on is False and takeover.state({}).api_clients == 0      # neither list has entries: off


def test_state_says_when_the_api_client_list_was_not_read(monkeypatch):
    from spoolwarden import inventory_api_clients
    from spoolwarden.setup_console import inventory_state

    def broken(*args, **kwargs):
        raise OSError("no read")

    monkeypatch.setattr(takeover, "_port_holder", lambda: "free")
    monkeypatch.setattr(inventory_api_clients, "load", broken)
    got = takeover.state({})
    assert got.api_unread is True and got.api_clients == 0
    assert inventory_state.listener({})["api_unread"] is True
    monkeypatch.setattr(inventory_api_clients, "load", lambda *args, **kwargs: inventory_api_clients.EMPTY)
    assert takeover.state({}).api_unread is False


def test_printers_off_hub_lists_elsewhere_none_and_unreachable_and_never_raises(monkeypatch):
    from spoolwarden.bridge import registry
    from spoolwarden.bridge.klipper import moonraker, usage

    answers = {"here.test": {"spoolman": {"server": f"http://hub.test:{takeover.PORT}"}},
               "else.test": {"spoolman": {"server": "http://other.test:7912"}},
               "none.test": {"server": {}}, "empty.test": {"spoolman": {"server": ""}}}

    def server_config(self):
        if self.host == "down.test":
            raise moonraker.Offline("down")
        if self.host == "odd.test":
            raise RuntimeError("anything")
        return answers[self.host]

    monkeypatch.setattr(moonraker.Moonraker, "server_config", server_config)
    monkeypatch.setattr(usage, "compare_spoolman", lambda server, kit, host: "same" if "hub.test" in server else "different")
    printers = {name: _klipper(name, f"{name}.test", name=name.title()) for name in
                ("here", "else", "none", "empty", "down", "odd")}
    printers["unset"] = _klipper("unset", "unset.test", configured=False)
    monkeypatch.setattr(registry, "load", lambda: printers)
    monkeypatch.setattr(takeover, "state", lambda cfg: types.SimpleNamespace(on=True))     # the listener serves the printers
    rest = [takeover.OffHub("else", "Else", "other.test:7912", "elsewhere"), takeover.OffHub("none", "None", None, "none"),
            takeover.OffHub("empty", "Empty", None, "none"), takeover.OffHub("down", "Down", None, "unreachable"),
            takeover.OffHub("odd", "Odd", None, "unreachable")]
    assert takeover.printers_off_hub({}) == rest
    monkeypatch.setattr(takeover, "state", lambda cfg: types.SimpleNamespace(on=False))    # nothing serves 7912: that printer is listed
    assert takeover.printers_off_hub({}) == [takeover.OffHub("here", "Here", "hub.test:7912", "listener_off"), *rest]
    monkeypatch.setattr(takeover, "state", lambda cfg: 1 / 0)                              # an unreadable state names nobody wrongly
    assert takeover.printers_off_hub({}) == rest

    def broken():
        raise OSError("no registry")

    monkeypatch.setattr(registry, "load", broken)
    assert takeover.printers_off_hub({}) == []


def test_with_server_replaces_inserts_and_appends_without_touching_other_sections():
    assert takeover._with_server("[spoolman]\nserver = http://x:1\n[other]\nserver: keep\n", "http://h:7912") == (
        "[spoolman]\nserver: http://h:7912\n[other]\nserver: keep\n")
    assert takeover._with_server("[spoolman]  # note\nsync_rate: 5\n[other]\nserver: keep\n", "http://h:7912") == (
        "[spoolman]  # note\nserver: http://h:7912\nsync_rate: 5\n[other]\nserver: keep\n")
    assert takeover._with_server("[server]\nport: 7125", "http://h:7912") == (
        "[server]\nport: 7125\n\n[spoolman]\nserver: http://h:7912\n")


def test_policy_action_writes_printer_edits_only_when_on():
    policy = takeover.Policy.parse(SPEC)
    off = policy.policy_action(armed=True)
    assert off.arg[1] == json.dumps({"armed": True, **policy.config()}, sort_keys=True) + "\n"     # 0.7.7's bytes
    assert off.arg[1] == policy.policy_action(armed=True, printer_edits=False).arg[1]
    assert "printer_edits" not in off.arg[1]
    on = json.loads(policy.policy_action(armed=False, printer_edits=True).arg[1])
    assert on == {"armed": False, "printer_edits": True, **policy.config()}
    assert all("printer_edits" not in a.arg[1] for a in policy.install_actions() if a.kind == "install_file")
    last = policy.install_actions(printer_edits=True)[-1]
    assert json.loads(last.arg[1])["printer_edits"] is True and json.loads(last.arg[1])["armed"] is False


def test_read_policy_accepts_an_optional_bool_printer_edits(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"armed": True, "printer_edits": True, **SPEC}), encoding="utf-8")
    policy, armed = takeover.read_policy(path)
    assert armed is True and policy == takeover.Policy.parse(SPEC)
    path.write_text(json.dumps({"armed": True, **SPEC}), encoding="utf-8")
    assert takeover.read_policy(path)[0] == policy              # the 0.7.7 format still reads
    for bad in ("yes", 1, None, [True]):
        path.write_text(json.dumps({"armed": True, "printer_edits": bad, **SPEC}), encoding="utf-8")
        with pytest.raises(ValueError):
            takeover.read_policy(path)


def test_read_printer_edits_is_true_only_for_a_valid_file_with_the_switch_on_and_never_raises(tmp_path):
    path = tmp_path / "policy.json"
    assert takeover.read_printer_edits(path) is False           # missing
    path.write_text(json.dumps({"armed": True, "printer_edits": True, **SPEC}), encoding="utf-8")
    assert takeover.read_printer_edits(path) is True
    path.write_text(json.dumps({"armed": False, "printer_edits": True, **SPEC}), encoding="utf-8")
    assert takeover.read_printer_edits(path) is True
    path.write_text(json.dumps({"armed": True, **SPEC}), encoding="utf-8")
    assert takeover.read_printer_edits(path) is False           # off
    path.write_text(json.dumps({"armed": True, "printer_edits": "yes", **SPEC}), encoding="utf-8")
    assert takeover.read_printer_edits(path) is False
    path.write_text(json.dumps({"printer_edits": True, **SPEC}), encoding="utf-8")
    assert takeover.read_printer_edits(path) is False           # no armed state: invalid
    path.write_text("{not json", encoding="utf-8")
    assert takeover.read_printer_edits(path) is False
    path.write_bytes(b"\xff\xfe")
    assert takeover.read_printer_edits(path) is False
    path.write_text(json.dumps({"armed": True, "printer_edits": True, "pad": "x" * 9000, **SPEC}), encoding="utf-8")
    assert takeover.read_printer_edits(path) is False           # oversized
    assert takeover.read_printer_edits(tmp_path) is False       # a directory


def test_printer_edits_is_on_when_the_key_is_absent_and_off_for_false_or_anything_not_a_bool():
    for cfg in ({}, {"inventory_printer_edits": True}):
        assert takeover.printer_edits(cfg) is True
    for cfg in ({"inventory_printer_edits": False}, {"inventory_printer_edits": "yes"}, {"inventory_printer_edits": 1},
                {"inventory_printer_edits": None}):
        assert takeover.printer_edits(cfg) is False


def test_printer_edits_action_keeps_armed_and_follows_the_config_key(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    monkeypatch.setattr(takeover, "POLICY", path)
    cfg = {"inventory_backend": "native", "native_moonraker": SPEC, "inventory_printer_edits": True}
    assert takeover.printer_edits_action(cfg) is None           # no policy file yet
    path.write_text(json.dumps({"armed": True, **SPEC}), encoding="utf-8")
    action = takeover.printer_edits_action(cfg)
    assert (action.kind, action.arg[0], action.arg[2], action.arg[3]) == ("install_file", str(path), "0644", "root:root")
    assert json.loads(action.arg[1]) == {"armed": True, "printer_edits": True, **SPEC}
    path.write_text(json.dumps({"armed": False, "printer_edits": True, **SPEC}), encoding="utf-8")
    off = takeover.printer_edits_action({**cfg, "inventory_printer_edits": False})
    assert off.arg[1] == takeover.Policy.parse(SPEC).policy_action(armed=False).arg[1]      # key dropped, closed stays
    assert takeover.printer_edits_action({**cfg, "native_moonraker": None}) is None
    assert takeover.printer_edits_action({**cfg, "inventory_backend": "other"}) is None
    path.write_text("{not json", encoding="utf-8")
    assert takeover.printer_edits_action(cfg) is None           # unreadable policy file


def test_enable_and_the_printer_edits_action_write_printer_edits_true_when_the_key_is_absent(listener, monkeypatch, tmp_path):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"]})
    listener.printers = {"a": _klipper("a", "a.test", name="Voron")}
    assert "inventory_printer_edits" not in LAN_CFG
    takeover.enable(dict(LAN_CFG), ["a"], write_printer_config=False)
    written = [json.loads(a.arg[1]) for a in listener.actions
               if a.kind == "install_file" and a.arg[0] == str(takeover.POLICY)]
    assert len(written) == 2 and all(w["printer_edits"] is True for w in written)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"armed": True, **SPEC}), encoding="utf-8")
    monkeypatch.setattr(takeover, "POLICY", path)
    action = takeover.printer_edits_action({"inventory_backend": "native", "native_moonraker": SPEC})
    assert json.loads(action.arg[1]) == {"armed": True, "printer_edits": True, **SPEC}


def test_enable_writes_the_policy_with_the_printer_edits_switch(listener, monkeypatch):
    _resolver(monkeypatch, {"a.test": ["192.168.50.18"]})
    listener.printers = {"a": _klipper("a", "a.test", name="Voron")}
    for on in (True, False):
        listener.actions.clear()
        takeover.enable({**LAN_CFG, "inventory_printer_edits": on}, ["a"], write_printer_config=False)
        written = [json.loads(a.arg[1]) for a in listener.actions
                   if a.kind == "install_file" and a.arg[0] == str(takeover.POLICY)]
        assert len(written) == 2 and all(("printer_edits" in w) is on for w in written)
        assert [w["armed"] for w in written] == [False, True]


def test_a_name_that_does_not_answer_holds_one_request_and_a_new_address_is_seen(monkeypatch):
    printer = types.SimpleNamespace(host="slow.example", ip="", port=7125, family="klipper", configured=True, name="Slow")
    asked, answer, address = [], threading.Event(), ["192.168.1.50"]  # look-ups made; lets them end; what they find

    def getaddrinfo(host, port, *args, **kwargs):
        asked.append(host)
        answer.wait(20)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address[0], port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(takeover, "ROW_LOOKUP_WAIT_S", 0.3)
    took = []  # seconds per request
    for _ in range(5):
        start = time.monotonic()
        assert takeover.admitted_names({"a": printer}, ["192.168.1.50"]) == []
        took.append(time.monotonic() - start)
    assert asked == ["slow.example"] and sum(took[1:]) < 0.3, (asked, took)
    answer.set()
    takeover._looks[("slow.example", 7125)]["thread"].join(5)
    assert takeover.admitted_names({"a": printer}, ["192.168.1.50"]) == ["Slow"]
    address[0] = "192.168.1.51"
    takeover._looks[("slow.example", 7125)]["at"] -= takeover.LOOKUP_KEEP_S
    assert takeover.admitted_names({"a": printer}, ["192.168.1.51"]) == ["Slow"]
    assert len(asked) == 2


def test_follow_says_the_restart_sentence_after_the_lines_to_set(monkeypatch):
    from spoolwarden.cli import cmd_inventory

    policy = types.SimpleNamespace(clients=("127.0.0.1",))
    lines = (takeover.Instruction("a", "Voron", "the line to set"),)
    said = []
    monkeypatch.setattr(cmd_inventory.context, "_require_root", lambda: True)
    monkeypatch.setattr(takeover, "follow_now", lambda cfg: takeover.EnableResult(policy, (), (), lines))
    monkeypatch.setattr(cmd_inventory, "_refresh_report", lambda: None)
    monkeypatch.setattr(cmd_inventory.output, "result", said.append)
    monkeypatch.setattr(cmd_inventory.output, "note", said.append)
    assert cmd_inventory._follow_registry(True) == 0
    assert said[-1] == takeover.RESTART_NOTE


def test_the_update_says_the_restart_sentence_for_a_printer_whose_klipper_did_not_restart(monkeypatch):
    from spoolwarden import update_migration
    from spoolwarden.bridge import registry

    off = [types.SimpleNamespace(printer_id="a", reason="elsewhere")]
    monkeypatch.setattr(takeover, "printers_off_hub", lambda cfg: off)
    monkeypatch.setattr(registry, "load", lambda: {"a": _klipper("a", "a.test")})
    monkeypatch.setattr(takeover, "point_at_hub", lambda *a, **k: (("a",), (), (f"On Voron: {takeover.RESTART_NOTE}",)))
    notes, said = [], []
    monkeypatch.setattr(update_migration, "_migration",
                        lambda: types.SimpleNamespace(refresh_printers_pending=lambda: None, add_report_notes=notes.extend))
    update_migration.repoint_printers(object(), out=said.append)
    assert said[0] == takeover.HOME_NOTE and f"On Voron: {takeover.RESTART_NOTE}" in said
    assert notes == [f"On Voron: {takeover.RESTART_NOTE}"]
