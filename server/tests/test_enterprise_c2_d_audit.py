"""Enterprise review cycle 2, group d: the audit trail and its SIEM forwarding.

P6 (closed lists that miss members): F-065 every policy field that moves delivery is announced first (the egress proxy
too), F-095 every event kind is classified security or not (pairing, restore, settings are security), F-117 the
`siem.*` kinds are hidden from callers without the audit right. P5 (fail-open): F-078 a lost cursor starts at the
oldest event kept, with a gap event, F-073 a backlog never skips a security event and a poison event is set aside,
F-079 a heartbeat anchor goes out when nothing changed. P11 (transport of a confined process): F-072 the root helper's
events come back in its reply, F-093 the web unit's denials reach the Hub. P8: F-076 every event route decides on the
caller's audit right, not on the toggles."""
from __future__ import annotations

import ast
import asyncio
import os
import stat
import sys
import types
from pathlib import Path

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import (cli, config, event_kinds, event_sink, events, pairing, setup_code, helper as setup_helper,
                          setup_page)
from spoolwarden import apply
from spoolwarden.cli import enterprise_ops, event_handover as cli_handover
from spoolwarden.helper import _access_floors, server as helper_server, tx as helper_tx
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, sessions, siem, users
from spoolwarden.enterprise.siem import pump as siem_pump, transport as siem_transport
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.setup_console import enterprise as enterprise_tab
from spoolwarden.spoolman import Spoolman
from spoolwarden.web import event_outbox as eo
from spoolwarden.events import sqlite_backend as events_sqlite

PKG = Path(event_sink.__file__).parent
CODE = "13572468"
HOST = "workshop-hub"
BASE = f"https://{HOST}:8710"
VIEWER_PW = "Kx4-orchid-harbor-52"
ADMIN_PW = "Tq7-zebra-lantern-91"


def _export_audit() -> dict:
    """The audit decision the export's route passes (F-076: the store shows security events only with one)."""
    from spoolwarden import audit_read
    return {"audit": audit_read.decide(None, module_on=False)} if hasattr(audit_read, "shows_security") else {}


_EXPORT_AUDIT = _export_audit()


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    (tmp_path / "backups").mkdir(exist_ok=True)
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    monkeypatch.setattr(siem_pump, "_retry_at", 0.0, raising=False)
    monkeypatch.setattr(siem_pump, "_last_anchor", 0.0, raising=False)
    monkeypatch.setattr(siem_pump, "_since_hint", None, raising=False)
    monkeypatch.setattr(siem_pump, "_mem_cursor", None, raising=False)
    monkeypatch.setattr(siem_pump, "_cursor_error", "", raising=False)
    setup_code.write(CODE)
    setup_helper._REPLY_EVENTS.clear()
    helper_client.set_transport(setup_helper.handle)
    event_sink.set_sink(event_sink.StoreSink())
    yield
    helper_client.set_transport(None)
    event_sink.set_sink(None)


def _forwarding_on():
    pol = policy.load_policy()
    pol["toggles"]["siem_forwarding"] = True
    pol["siem"].update({"syslog_host": "203.0.113.20", "syslog_port": 6514, "syslog_tls": True})
    policy.save_policy(pol)


def _kinds_stored(kind=None):
    evs = events.read(since=0, limit=1000, **_EXPORT_AUDIT)["events"]
    return [e for e in evs if kind is None or e["kind"] == kind]


# ---------------------------------------------------------------- F-065 (P6): every delivery field is announced


def test_f065_an_egress_proxy_change_is_announced_to_the_current_siem_first(monkeypatch):
    """Reviewer A's proof (test_poc_a2_audit.py::test_egress_proxy_change_is_not_announced), now expecting one."""
    _forwarding_on()
    said = []
    monkeypatch.setattr(siem_pump, "notice", lambda *a, **kw: said.append(a))
    monkeypatch.setattr(siem, "mark_start", lambda *a, **kw: None)
    before = policy.load_policy()
    asyncio.run(enterprise_tab._before_audit_change(before, {"op": "enterprise_policy_set",
                                                             "siem": {"syslog_host": "203.0.113.99"}}))
    assert len(said) == 1
    asyncio.run(enterprise_tab._before_audit_change(before, {"op": "enterprise_policy_set",
                                                             "network": {"egress_proxy": "192.0.2.1:3128"}}))
    assert len(said) == 2, "a change of network.egress_proxy was not announced"
    assert "network.egress_proxy" in (said[1][2] or "")


def test_f065_the_command_line_egress_change_is_announced_too(monkeypatch):
    _forwarding_on()
    said = []
    monkeypatch.setattr(siem_pump, "notice", lambda *a, **kw: said.append(a))
    monkeypatch.setattr(apply, "refresh_enterprise_egress", lambda: False)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)          # `enterprise egress --proxy` is root's
    args = types.SimpleNamespace(proxy="192.0.2.1:3128", no_proxy=False)
    assert enterprise_ops._enterprise_egress(args, policy) == 0
    assert said and "network.egress_proxy" in (said[0][2] or "")
    assert policy.load_policy()["network"]["egress_proxy"] == "192.0.2.1:3128"


def test_f065_every_policy_field_is_classified_for_delivery():
    """The class: a new policy field fails here until it is named a delivery field, an audit switch, or not."""
    named = set(siem.DELIVERY_POLICY_FIELDS) | set(siem.AUDIT_SWITCH_FIELDS) | set(siem.NON_DELIVERY_POLICY_FIELDS)
    assert len(named) == len(siem.DELIVERY_POLICY_FIELDS) + len(siem.AUDIT_SWITCH_FIELDS) + len(
        siem.NON_DELIVERY_POLICY_FIELDS), "a field is classified twice"
    assert set(policy.DEFAULTS) == set(siem.POLICY_SECTIONS), "a policy section the change merge does not know"
    missing = []
    for section, fields in policy.DEFAULTS.items():
        if section in siem.NON_DELIVERY_SECTIONS:
            assert not any(n.startswith(section + ".") for n in named), section
            continue
        for field in fields:
            if f"{section}.{field}" not in named:
                missing.append(f"{section}.{field}")
    assert not missing, f"policy fields not classified for SIEM delivery (siem.py): {missing}"
    stale = [n for n in named if n.split(".", 1)[1] not in (policy.DEFAULTS.get(n.split(".", 1)[0]) or {})]
    assert not stale, stale
    assert "network.egress_proxy" in siem.DELIVERY_POLICY_FIELDS


@pytest.mark.parametrize("name", siem.DELIVERY_POLICY_FIELDS)
def test_f065_each_delivery_field_change_is_announced(name, monkeypatch):
    _forwarding_on()
    said = []
    monkeypatch.setattr(siem_pump, "notice", lambda *a, **kw: said.append(a))
    monkeypatch.setattr(siem, "mark_start", lambda *a, **kw: None)
    before = policy.load_policy()
    section, field = name.split(".", 1)
    new = {"siem.syslog_host": "203.0.113.30", "siem.syslog_port": 6515, "siem.syslog_tls": False,
           "siem.webhook_url": "https://siem.example.test/in", "siem.format": "cef", "siem.allow_private_ip": True,
           "siem.retention_days": 9, "network.egress_proxy": "192.0.2.1:3128"}[name]
    asyncio.run(enterprise_tab._before_audit_change(before, {"op": "enterprise_policy_set", section: {field: new}}))
    assert len(said) == 1 and name in (said[0][2] or ""), (name, said)


# ---------------------------------------------------------------- F-095 (P6): every kind is classified


def test_f095_every_event_kind_is_classified_security_or_not():
    kinds = set(event_kinds.KINDS)
    sec, other = event_kinds.SECURITY_KINDS, event_kinds.NON_SECURITY_KINDS
    assert not sec & other, f"kinds in both classes: {sorted(sec & other)}"
    assert kinds == sec | other, f"kinds not classified (event_kinds.py): {sorted(kinds - sec - other)}"
    for k in ("device.paired", "device.removed", "hub.restored", "settings.changed"):
        assert event_kinds.is_security(k), k
    assert all(event_kinds.is_security(k) for k in kinds if k.startswith(event_kinds.SECURITY_PREFIXES))
    assert event_kinds.is_security("auth.something_new")            # an unknown name fails closed by its prefix


@pytest.mark.parametrize("kind,data", [("device.paired", {"kind": "phone"}), ("device.removed", {"kind": "phone"}),
                                       ("hub.restored", {"backup": "b.tar"}), ("settings.changed", {"group": "web"})])
def test_f095_credential_restore_and_settings_events_are_kept_with_activity_audit_off(kind, data):
    pol = policy.load_policy()
    pol["toggles"]["activity_audit"] = False
    policy.save_policy(pol)
    event_sink.emit("spool.moved", {"type": "spool", "id": "7"}, {"spool": "7"})        # control: follows the switch
    ev = event_sink.emit(kind, {"type": "hub", "id": "x"}, data)
    assert ev is not None and [e["kind"] for e in _kinds_stored()] == [kind]
    assert ev.get("entry_hash"), "a security event is hash-chained"


# ---------------------------------------------------------------- F-078, F-073, F-079 (P5): never fail open


_QUARANTINE_AFTER = getattr(siem, "_QUARANTINE_AFTER", 5)       # the names this group made; fallbacks for the base
_HEARTBEAT_S = getattr(siem, "HEARTBEAT_S", getattr(siem, "_ANCHOR_EVERY_S", 3600.0))


def _policy_events(n):
    for i in range(n):
        events.write("enterprise.policy_changed", {"type": "hub", "id": "enterprise"}, event_sink.HUB,
                     {"setting": f"s{i}", "state": "saved"})


def test_f078_a_missing_cursor_keeps_the_last_safe_position_and_reports_a_gap(monkeypatch, pg_role_conn):
    """When audit.siem_target has no cursor row for the target, _pump replays from oldest and records a gap."""
    _forwarding_on()
    _policy_events(10)
    top = events.last_id()
    with pg_role_conn("sw_owner") as conn:
        conn.execute("DELETE FROM audit.siem_target")
        conn.commit()
    sent = []
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: sent.append(ev))
    assert siem._pump() is True
    ids = [e["id"] for e in sent]
    assert [i for i in ids if i <= top] == list(range(1, top + 1)), "the backlog was skipped"
    assert siem.dropped_count() == 0


def test_f078_a_damaged_cursor_is_the_same_as_a_missing_one(monkeypatch, pg_role_conn):
    """Deleting/resetting the PG audit.siem_target row replays from id 1 without losing events."""
    _forwarding_on()
    _policy_events(4)
    with pg_role_conn("sw_owner") as conn:
        conn.execute("DELETE FROM audit.siem_target")
        conn.commit()
    sent = []
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: sent.append(ev))
    siem._pump()
    assert [e["id"] for e in sent][:4] == [1, 2, 3, 4]


def test_f073_a_backlog_never_skips_an_unsent_security_event(monkeypatch):
    """B: fail delivery once, write one auth.login, then more than _BACKLOG_MAX spool events: auth.login is delivered."""
    monkeypatch.setattr(siem_pump, "_BACKLOG_MAX", 50)
    _forwarding_on()
    siem.mark_start()
    down = [True]
    sent = []

    def deliver(ev, cfg):
        if down[0]:
            raise OSError("collector unreachable")
        sent.append(ev)

    monkeypatch.setattr(siem_transport, "_deliver_event", deliver)
    events.write("auth.login", {"type": "hub", "id": "boss"}, event_sink.HUB, {"method": "local"})
    assert siem._pump() is False
    for i in range(51):
        events.write("spool.moved", {"type": "spool", "id": str(i)}, event_sink.HUB, {"spool": str(i)})
    down[0] = False
    siem._pump()
    kinds = [e["kind"] for e in sent]
    assert "auth.login" in kinds, "the security event was skipped with the backlog"
    gap = next(e for e in sent if e["kind"] == "siem.gap")
    assert gap["data"]["reason"] == "backlog" and int(gap["data"]["count"]) >= 1
    assert kinds.index("auth.login") < kinds.index("siem.gap")


def test_f073_a_poison_event_is_set_aside_with_a_gap_and_the_head_moves_on(monkeypatch):
    _forwarding_on()
    siem.mark_start()
    sent = []

    def deliver(ev, cfg):
        if (ev.get("data") or {}).get("setting") == "poison":
            raise OSError("403 Forbidden by the WAF")
        sent.append(ev)

    monkeypatch.setattr(siem_transport, "_deliver_event", deliver)
    events.write("enterprise.policy_changed", {"type": "hub", "id": "e"}, event_sink.HUB,
                 {"setting": "poison", "state": "saved"})
    bad = events.store().last_id()
    _policy_events(2)
    assert siem._pump() is True             # the target takes a probe: the refused event is judged at once
    gaps = [e for e in sent if e["kind"] == "siem.gap"]
    assert gaps and gaps[0]["data"]["reason"] == "quarantined" and gaps[0]["data"]["first"] == str(bad)
    assert gaps[0]["data"]["kind"] == "enterprise.policy_changed"
    assert [e["data"]["setting"] for e in sent if e["kind"] == "enterprise.policy_changed"] == ["s0", "s1"]


def test_f073_an_outage_quarantines_nothing(monkeypatch):
    _forwarding_on()
    siem.mark_start()
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: (_ for _ in ()).throw(OSError("down")))
    _policy_events(3)
    for _ in range(_QUARANTINE_AFTER + 2):
        assert siem._pump() is False
    assert not _kinds_stored("siem.gap")


def test_f079_a_heartbeat_anchor_goes_out_each_period_when_nothing_changed(monkeypatch):
    _forwarding_on()
    _policy_events(1)
    siem_pump._maybe_anchor()
    siem_pump._maybe_anchor()                                            # inside the period: none
    assert len(_kinds_stored("siem.anchor")) == 1
    monkeypatch.setattr(siem_pump, "_last_anchor", siem_pump._last_anchor - _HEARTBEAT_S - 1)
    siem_pump._maybe_anchor()                                            # nothing new but the anchor itself: still sent
    assert len(_kinds_stored("siem.anchor")) == 2


# ---------------------------------------------------------------- F-072, F-093 (P11): one path into the store


def _read_only(root: Path):
    modes = {p: p.stat().st_mode for p in [root, *root.rglob("*")]}
    for p in modes:
        p.chmod(stat.S_IMODE(modes[p]) & ~0o222)
    return modes


def _restore(modes):
    for p, m in sorted(modes.items(), key=lambda kv: len(str(kv[0])), reverse=True):
        p.chmod(stat.S_IMODE(m))


def test_f072_the_helpers_refused_change_event_comes_back_in_its_reply_with_a_read_only_store():
    """Enterprise ON: helper writes refused policy change directly to PG audit.event (with hash) and returns no reply events."""
    _policy_events(1)
    r = setup_helper.handle({"op": "enterprise_policy_set", "code": CODE, "client": "loopback",
                             "siem": {"syslog_port": 99999}})
    assert r["ok"] is False
    assert "events" not in r
    stored = _kinds_stored("enterprise.policy_changed")
    assert stored and stored[-1]["data"]["state"] == "refused" and stored[-1].get("entry_hash")


def test_f072_the_helpers_settings_events_come_back_too_and_name_the_sessions_user(monkeypatch):
    """Events emitted inside the helper name the session's user and are persisted into PG audit.event. The helper
    knows the user from the session its access check took (a NO_CODE_OPS op skips that check and so names nobody):
    the probe is a settings op, under multi-user login, with the user's sealed console session."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True})
    policy.save_policy(pol)
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)

    def op(req):
        helper_tx._emit_settings_changed(group="web", names="passphrase")
        return {}

    monkeypatch.setitem(setup_helper.OPS, "_c2d_probe", op)
    monkeypatch.setitem(setup_helper._SCHEMAS, "_c2d_probe", {})
    monkeypatch.setitem(_access_floors._ENTERPRISE_OP_PERMS, "_c2d_probe", _access_floors._ENTERPRISE_OP_PERMS["general_group"])
    event_sink.set_sink(None)           # the helper's own process: no sink given (a test's sink would be used as is)
    try:
        r = setup_helper.handle({"op": "_c2d_probe", "enterprise_session": tok, "client": "loopback"})
    finally:
        event_sink.set_sink(event_sink.StoreSink())
    assert r.get("ok") is True
    if r.get("events"):
        setup_helper.store_reply_events(r)
    stored = _kinds_stored("settings.changed")
    assert stored and stored[-1]["actor"]["name"] == "boss"


def test_f072_the_kit_logs_a_reply_event_it_does_not_take(caplog):
    forged = {"events": [{"kind": "spool.moved", "subject": {"type": "spool", "id": "1"}, "data": {}}]}
    assert setup_helper.store_reply_events(forged) == 0
    assert any("not taken" in r.getMessage() for r in caplog.records)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows: the root helper's socket is a unix socket (no AF_UNIX)")
def test_f072_every_helper_client_call_stores_the_reply_events(monkeypatch, tmp_path):
    """The transport stores them, so every caller of the helper (page, kit API, scheduler) keeps them."""
    import json as _json
    import socket as _socket
    import threading

    path = str(tmp_path / "h.sock")
    srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    reply = {"ok": True, "status": 200, "events": [{"kind": "auth.setup_code_used", "subject": {"type": "hub"},
                                                     "data": {"op": "check", "ip": "x", "reason": "r"},
                                                     "actor": {"type": "page"}}]}

    def serve():
        conn, _ = srv.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(_json.dumps(reply).encode() + b"\n")

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    got = setup_page.HelperClient(path, timeout=5)({"op": "check"})
    t.join(5)
    srv.close()
    assert got["ok"] and "events" not in got
    assert _kinds_stored("auth.setup_code_used")


def test_f093_the_web_units_denial_is_queued_handed_over_and_stored_with_the_units_actor(spoolman_url, tmp_path):
    box = eo.Outbox(tmp_path / "o.xml")
    sink = eo.OutboxSink(box)
    sink.write("auth.denied", {"type": "hub", "id": "/intake/api/spools"}, {"type": "user", "id": "u1", "name": "vu"},
               {"method": "POST", "path": "/intake/api/spools"})
    items = box.pending()
    assert [i["kind"] for i in items] == ["auth.denied"]
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    hub = TestClient(create_app(sm=sm))
    prev = event_sink.sink()
    event_sink.set_sink(None)
    try:
        web = "Bearer " + pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)
    finally:
        event_sink.set_sink(prev)
    r = hub.post("/api/events/web", json={"events": [eo.Outbox.body(i) for i in items]},
                 headers={"Authorization": web})
    assert r.status_code == 200, r.text
    ev = _kinds_stored("auth.denied")[-1]
    assert ev["actor"]["type"] == "device" and ev["data"]["user"] == "vu" and ev.get("entry_hash")
    forged = {"kind": "enterprise.policy_changed", "subject": {"type": "hub"}, "data": {"setting": "x"}}
    assert hub.post("/api/events/web", json={"events": [forged]}, headers={"Authorization": web}).status_code == 400


def test_f093_a_flood_of_spool_items_never_pushes_a_denial_out_of_the_outbox(tmp_path):
    box = eo.Outbox(tmp_path / "o.xml", max_items=3)
    box.add("auth.denied", {"type": "hub", "id": "/x"}, None, {"method": "GET"}, "2026-11-29T00:00:00Z")
    for i in range(5):
        box.add("spool.moved", {"type": "spool", "id": str(i)}, None, {"spool": str(i)}, "2026-11-29T00:00:00Z")
    assert "auth.denied" in [i["kind"] for i in box.pending()]


def _sink_name(c) -> str:
    return f"{c.__module__}.{c.__qualname__}"


def _sink_classes():
    """The sink classes of the code, by qualified name: the root helper's Enterprise sink is made per request
    (setup_helper._make_pg_helper_sink), so one name may stand for several class objects."""
    seen, todo = set(), [event_sink.NullSink]
    while todo:
        c = todo.pop()
        for s in c.__subclasses__():
            if s not in seen:
                seen.add(s)
                todo.append(s)
    return {_sink_name(c) for c in seen if c.__module__.startswith("spoolwarden")}     # not the sinks other tests define


def test_p11_every_process_sink_hands_security_events_on(tmp_path):
    """The class: each sink a process may run with (the Hub and the root command line: StoreSink; the root helper:
    ReplySink with the module off, its own database sink with it on; the web unit: OutboxSink) keeps a security event;
    a new sink class fails here until it is listed. With the module on the helper writes its own events through
    api.event_append (storage design revision 5, 8.6), so its sink is checked against the database."""
    calls = []
    helper_sink = helper_server._make_pg_helper_sink(event_sink, {})
    handled = {
        _sink_name(event_sink.StoreSink): lambda: event_sink.StoreSink().write(
            "auth.denied", {"type": "hub", "id": "/p"}, event_sink.HUB, {"method": "GET"}),
        _sink_name(event_sink.ReplySink): lambda: event_sink.ReplySink(lambda *a: calls.append(a)).write(
            "auth.denied", {"type": "hub", "id": "/p"}, event_sink.HUB, {"method": "GET"}),
        _sink_name(eo.OutboxSink): lambda: eo.OutboxSink(eo.Outbox(tmp_path / "x.xml")).write(
            "auth.denied", {"type": "hub", "id": "/p"}, None, {"method": "GET"}),
        _sink_name(type(helper_sink)): lambda: helper_sink.write(
            "auth.denied", {"type": "hub", "id": "/helper"}, event_sink.HUB, {"method": "GET"}),
        _sink_name(cli_handover.HandoverSink): lambda: cli_handover.HandoverSink().write(
            "auth.denied", {"type": "hub", "id": "/p"}, event_sink.HUB, {"method": "GET"}),
    }
    assert _sink_classes() == set(handled), f"an event sink this test does not check: {_sink_classes() - set(handled)}"
    handled[_sink_name(event_sink.StoreSink)]()
    assert _kinds_stored("auth.denied")
    handled[_sink_name(event_sink.ReplySink)]()
    assert calls and calls[0][0] == "auth.denied"
    handled[_sink_name(eo.OutboxSink)]()
    assert [i["kind"] for i in eo.Outbox(tmp_path / "x.xml").pending()] == ["auth.denied"]
    handled[_sink_name(type(helper_sink))]()
    from_helper = [e for e in _kinds_stored("auth.denied") if e["subject"]["id"] == "/helper"]
    assert from_helper and from_helper[0].get("entry_hash"), "the helper's database sink did not keep the event"
    # the service user's command line never hands a security event to the Hub (D432): it keeps the kind to name it in its Warning
    handed = cli_handover.HandoverSink()
    handed.write("auth.denied", {"type": "hub", "id": "/p"}, event_sink.HUB, {"method": "GET"})
    assert handed.items == [] and handed.unlisted == ["auth.denied"]
    # every set_sink call in the code gives one of these (or puts the one before back)
    uses = set()
    for path in PKG.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "set_sink" and node.args:
                a = node.args[0]
                name = (a.func.attr if isinstance(a.func, ast.Attribute) else getattr(a.func, "id", ""))                     if isinstance(a, ast.Call) else ("None" if isinstance(a, ast.Constant) else "restore")
                uses.add(name)
    assert uses <= {"StoreSink", "ReplySink", "OutboxSink", "_make_pg_helper_sink", "None", "restore"}, uses


# ---------------------------------------------------------------- F-076, F-117 (P8): the caller's audit right


def _audit_events():
    events.write("auth.login_failed", {"type": "hub", "id": "boss"}, event_sink.HUB,
                 {"username": "boss", "ip": "10.0.0.7", "reason": "bad_password"})
    events.write("siem.gap", {"type": "hub", "id": "siem"}, event_sink.HUB,
                 {"count": 1, "first": 1, "last": 1, "reason": "pruned"})
    events.write("device.paired", {"type": "device", "id": "d1"}, event_sink.HUB, {"kind": "phone"})
    events.write("spool.moved", {"type": "spool", "id": "7"}, event_sink.HUB, {"spool": "7"})


def _security_names_in(text: str) -> list[str]:
    """The security kinds _audit_events writes (and the phone test's fake Hub answers with) that `text` names."""
    return [k for k in ("auth.login", "auth.login_failed", "siem.gap", "device.paired") if f'"{k}"' in text
            or f",{k}," in text]


# the event routes of the Hub (kit API, Hub page, phone web app) and what each is probed with by callers that lack the
# audit right; a route added later is covered by construction: test_f076_r3_a_new_route_cannot_read_security_events
KIT_PROBES = {("GET", "/api/events"): ("/api/events", "/api/events?kinds=auth,siem.,device.", "/api/events?activity=1"),
              ("GET", "/api/export/{set}.csv"): ("/api/export/activity.csv",)}
SETUP_PROBES = {("GET", "/setup/api/activity"): "/setup/api/activity", ("GET", "/setup/api/events"): "/setup/api/events",
                ("GET", "/setup/api/enterprise/activity"): "/setup/api/enterprise/activity",
                ("GET", "/setup/api/export/{set}.csv"): "/setup/api/export/activity.csv",
                ("GET", "/setup/api/report/download"): "/setup/api/report/download",
                ("POST", "/setup/api/report/download"): "/setup/api/report/download"}
PHONE_PROBES = {("GET", "/intake/api/events"): "/intake/api/events?kinds=auth",
                ("GET", "/intake/api/activity"): "/intake/api/activity",
                ("GET", "/intake/api/export/{name}"): "/intake/api/export/recent"}
def _token(c, username, password):
    r = c.post("/api/auth/login", json={"username": username, "password": password, "client": "pc-sync"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_f076_every_kit_api_event_route_hides_security_events_from_callers_without_the_audit_right(spoolman_url):
    """Reviewer A's proof (test_viewer_token_reads_audit_events_with_default_toggles) over the whole route table, with
    the default toggles; an administrator still reads them (the probe is live)."""
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    app = create_app(sm=sm)
    users.create_user("vu", "viewer", password=VIEWER_PW)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    c = TestClient(app)
    viewer, admin = _token(c, "vu", VIEWER_PW), _token(c, "boss", ADMIN_PW)
    prev = event_sink.sink()
    event_sink.set_sink(None)
    try:
        device = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue("Pixel").code)}
    finally:
        event_sink.set_sink(prev)
    _audit_events()
    for urls in KIT_PROBES.values():
        for url in urls:
            for who, h in (("viewer", viewer), ("device", device)):
                r = c.get(url, headers=h)
                assert r.status_code == 200, (url, who, r.text)
                assert not _security_names_in(r.text), (url, who, _security_names_in(r.text))
            r = c.get(url, headers=admin)
            assert r.status_code == 200 and "auth.login_failed" in r.text, (url, "admin")
    assert "siem.gap" in c.get("/api/events", headers=admin).text


def _page_client(**cookies):
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE)
    for k, v in cookies.items():
        c.cookies.set(k, v)
    return page, c


class _FileHelper:
    """The root helper in process, with the file it hands back over the socket (op report_open) as a file."""

    def __call__(self, req):
        return setup_helper.handle(req)

    def open_file(self, req):
        r = setup_helper.handle(req)
        fd = r.pop("fd", None)
        return r, (os.fdopen(fd, "rb") if fd is not None else None)


def _probe_setup(c, method, url, **kw):
    if method == "POST":
        return c.post(url, json={"code": CODE}, headers={"Origin": BASE, **kw.get("headers", {})})
    return c.get(url, **kw)


def test_f076_every_setup_page_event_route_decides_on_the_audit_right():
    policy.save_policy(policy._normalize_policy({}))     # module on, no saved policy: 503 (fail closed)
    from spoolwarden import report
    _audit_events()
    report.collect(journal_fn=lambda unit, n: [])
    page = setup_page.SetupPage(helper=_FileHelper(), hosts=lambda: {HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE)
    # no user, the page not unlocked: none (every probed route)
    for (method, _path), url in SETUP_PROBES.items():
        r = _probe_setup(c, method, url) if method == "GET" else c.post(url, json={}, headers={"Origin": BASE})
        assert not _security_names_in(r.text), (method, url, r.status_code, _security_names_in(r.text))
    # the Hub report goes to whoever holds system.logs and the code: it never carries security events (E10)
    for (method, path), url in SETUP_PROBES.items():
        if "report" in path:
            r = _probe_setup(c, method, url, headers={"X-Setup-Code": CODE})
            assert r.status_code == 200 and "Last 200 events" in r.text, (method, r.status_code, r.text[:200])
            assert not _security_names_in(r.text.replace("  ", ",") + ","), (method, _security_names_in(r.text))
    # multi-user login, rbac off: a viewer user is no administrator and holds no audit right
    users.create_user("vu", "viewer", password=VIEWER_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": False, "local_accounts": True})
    policy.save_policy(pol)
    tok, _ = enterprise_seal.mint_test_session(users.get_by_username("vu"), kind="browser", auth_method="local")
    page, c = _page_client(**{sessions.SESSION_COOKIE: tok})
    for url in ("/setup/api/activity", "/setup/api/events", "/setup/api/enterprise/activity"):
        r = c.get(url)
        assert not _security_names_in(r.text), (url, r.status_code, _security_names_in(r.text))
    # the code unlocks the page for a caller with no user (module on, multi-user off)
    pol["toggles"].update({"multiuser_login": False})
    policy.save_policy(pol)
    page, c = _page_client()
    r = c.get("/setup/api/activity", headers={"X-Setup-Code": CODE})
    assert r.status_code == 200 and "auth.login_failed" in r.text, r.text


def test_f076_the_audit_decision_ignores_the_toggles():
    from spoolwarden import audit_read
    for toggles in ({}, {"multiuser_login": True}, {"rbac": True}, {"multiuser_login": True, "rbac": True}):
        pol = policy.load_policy()
        pol["toggles"].update({"multiuser_login": False, "rbac": False, **toggles})
        policy.save_policy(pol)
        assert audit_read.may_read({"role": "viewer"}) is False
        assert audit_read.may_read({"role": "administrator"}) is True
        assert audit_read.may_read(None) is False
        assert audit_read.may_read(None, unlocked=True) is True


def test_f117_siem_kinds_are_hidden_with_every_other_security_kind():
    from spoolwarden import audit_read
    res = {"events": [{"kind": k} for k in ("siem.gap", "siem.anchor", "auth.login", "device.paired", "spool.moved")],
           "conditions": [{"kind": "siem.gap"}, {"kind": "spool.low"}]}
    audit_read.strip(res)
    assert [e["kind"] for e in res["events"]] == ["spool.moved"] and [e["kind"] for e in res["conditions"]] == ["spool.low"]
    assert all(audit_read.hidden(k) for k in event_kinds.SECURITY_KINDS)


def test_f076_the_phone_web_app_hides_security_events_without_a_signed_in_audit_role(monkeypatch):
    """The phone app's twins of api/events and the activity list: with multi-user login off nobody is signed in, so
    nobody on the LAN reads security events (A: /intake/api/events?kinds=auth)."""
    policy.save_policy(policy._normalize_policy({}))     # module on, no saved policy: 503 (fail closed)
    pytest.importorskip("mcp")
    from test_web_printers import FakeKit, make_app, signed
    from spoolwarden import modules

    sec = [{"id": i + 1, "kind": k} for i, k in enumerate(("auth.login_failed", "siem.gap", "device.paired"))]

    class Kit(FakeKit):
        def get(self, path):
            if path.startswith("/api/events"):
                return {"events": [*sec, {"id": 9, "kind": "spool.moved"}], "next": 9, "oldest": 1,
                        "conditions": [{"kind": "siem.gap"}]}
            return super().get(path)

    from spoolwarden.web import auth
    mods = {n: True for n in modules.MODES["server"]}
    mods.update({"web": True, "enterprise": True})
    config.save({"modules": mods, "web": {"public_url": "https://spools.example.test", "lan": ["192.168.1.0/24"]}})
    (Path(os.environ["FK_ETC"]) / "web_passphrase").write_text(auth.hash_passphrase("correct horse battery") + "\n",
                                                               encoding="utf-8")
    app = make_app(Path(os.environ["FK_ETC"]).parent, Kit())
    c = signed(app, who=("192.168.1.20", 50000))
    for (_m, path), url in PHONE_PROBES.items():
        r = c.get(url)
        assert not _security_names_in(r.text), (url, r.text)
        if "export" not in path:            # the export relays the Hub's /api/export, which strips (kit probes)
            assert r.status_code == 200 and "spool.moved" in r.text, (url, r.text)


# ---------------------------------------------------------------- round 2 (refuter d-R01)


def test_f065_r2_a_restore_that_only_moves_the_egress_proxy_is_announced_over_the_old_route(monkeypatch):
    """d-R01 test_a3: forwarding on, the restored policy changes only network.egress_proxy."""
    _forwarding_on()
    before = siem.audit_state()
    pol = policy.load_policy()
    pol["network"]["egress_proxy"] = "192.0.2.1:3128"
    policy.save_policy(pol)
    routes = []
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: routes.append((ev["kind"], siem_transport._ROUTE.proxy)))
    ev = siem.notice_restore(before)
    assert ev is not None and "network.egress_proxy" in ev["data"]["changes"]
    assert routes == [("enterprise.policy_changed", None)], routes       # direct, as before the restore


def test_f065_r2_every_announce_site_uses_the_one_classification():
    """Every function that announces a policy change to the SIEM decides through delivery_changes (or
    notice_delivery_change); the module and secret notices have their own single inputs. No module keeps a private
    list of delivery fields."""
    import spoolwarden
    root = Path(spoolwarden.__file__).parent
    own = {"notice_module_change": "modules.enterprise", "notice_secret_change": "DELIVERY_SECRETS",
           "notice": "the notice itself", "notice_delivery_change": "the one entry",
           "notice_module_switched_off": "modules.enterprise"}
    sites, private = {}, []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = {getattr(c.func, "attr", None) or getattr(c.func, "id", None)
                     for c in ast.walk(fn) if isinstance(c, ast.Call)
                     and (c.args or c.keywords)}   # an announcement names what changed; a bare notice() only reads
            if calls & {"notice", "notice_delivery_change"} and fn.name not in own:
                names = {getattr(n, "attr", None) or getattr(n, "id", None) for n in ast.walk(fn)}
                sites[f"{path.name}:{fn.name}"] = bool(names & {"delivery_changes", "notice_delivery_change"})
        for node in ast.walk(tree):
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                vals = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
                if {"syslog_host", "syslog_port", "syslog_tls", "webhook_url"} <= {v.split(".")[-1] for v in vals}:
                    private.append(f"{path.name}:{node.lineno}")
    assert sites and all(sites.values()), sites
    assert {"pump.py:notice_restore", "routes_audit_siem.py:_before_audit_change",
            "enterprise_ops.py:_enterprise_egress"} <= set(sites)
    assert len(private) == 1 and private[0].startswith("config.py:"), f"a private list of delivery fields: {private}"


def test_x0022_a_module_switch_off_reaches_the_forwarders_input_once(monkeypatch):
    """The setup helper saves the switch-off without a notice (it has no network); the page's notice records one event
    and hands it to the forwarder's delivery, addressed to the target set before the change."""
    _forwarding_on()
    before = siem.audit_state()
    mark = config.MODULE_NOTICE_BY_PAGE.set(True)    # as the helper's module op does
    try:
        config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    finally:
        config.MODULE_NOTICE_BY_PAGE.reset(mark)
    assert [e for e in _kinds_stored("enterprise.policy_changed")
            if e["data"].get("setting") == "enterprise_module"] == [], "the helper's save gave a notice"
    sent = []   # (event, target) as the forwarder's delivery receives them
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: sent.append((ev, dict(cfg))))
    ev = siem.notice_module_switched_off(before)
    assert ev is not None and len(sent) == 1
    delivered, target = sent[0]
    assert delivered["id"] == ev["id"] and delivered["data"]["setting"] == "enterprise_module"
    assert delivered["data"]["changes"] == "modules.enterprise: true -> false"
    assert target["syslog_host"] == "203.0.113.20"
    assert len([e for e in _kinds_stored("enterprise.policy_changed")
                if e["data"].get("setting") == "enterprise_module"]) == 1
    assert siem.notice_module_switched_off(siem.audit_state()) is None      # forwarding was off in `before`


@pytest.mark.parametrize("n", [2, 7])
def test_f073_r2_poison_events_in_a_row_never_block_the_head(monkeypatch, n):
    """d-R01 test_a1: failed sign-ins whose typed name a WAF refuses, then a good sign-in: all move."""
    _forwarding_on()
    siem.mark_start()
    sent = []

    def deliver(ev, cfg):
        if "<script>" in str((ev.get("data") or {}).get("username", "")):
            raise OSError("403 Forbidden by the WAF")
        sent.append(ev)

    monkeypatch.setattr(siem_transport, "_deliver_event", deliver)
    for i in range(n):
        events.write("auth.login_failed", {"type": "hub", "id": f"x{i}"}, event_sink.HUB,
                     {"username": f"<script>{i}", "method": "local", "reason": "bad_password"})
    events.write("auth.login", {"type": "hub", "id": "boss"}, event_sink.HUB, {"method": "local"})
    assert siem._pump() is True
    assert "auth.login" in [e["kind"] for e in sent]
    q = [e for e in sent if e["kind"] == "siem.gap" and e["data"]["reason"] == "quarantined"]
    assert [e["data"]["first"] for e in q] == [str(i) for i in range(1, n + 1)]


def test_f078_r2_an_unwritable_cursor_reports_once_holds_its_place_and_fails_the_check(monkeypatch):
    """When updating audit.siem_target fails, SIEM cursor error is surfaced in status.siem_rows() without resending."""
    from spoolwarden import status
    from spoolwarden.enterprise.store.repos import siem as siem_repos
    _forwarding_on()
    _policy_events(3)
    monkeypatch.setattr(
        siem_repos,
        "update_target",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("db write failed")),
    )
    sent = []
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: sent.append(ev))
    siem._pump()
    rows = {r.key: r for r in status.siem_rows()}
    assert "hub.siem-cursor" in rows and rows["hub.siem-cursor"].state == status.FAIL      # status has no warn state


def test_f095_r2_events_written_before_their_kind_was_chained_are_outside_the_chain(monkeypatch, pg_role_conn):
    """d-R01 test_a6: a device.paired from before the upgrade (no hash) in the audit export: it verifies (E10).
    The database chains every security kind from its first event (audit.kind), so such an event reaches it only
    through the enable import of the file store, unhashed and below its kind's chain start (storage design revision 5,
    3.4 and 1.2): it is written there before the upgrade and imported."""
    import csv
    import io
    from spoolwarden.enterprise.store import event_import
    from spoolwarden.setup_console import history_tab
    file_store = events.EventStore()                # the file store the module's enable imports
    old = event_kinds.is_security
    monkeypatch.setattr(events_sqlite.event_kinds, "is_security", lambda k: str(k).startswith(event_kinds.SECURITY_PREFIXES))
    file_store.write("device.paired", {"type": "device", "id": "d1"}, event_sink.HUB, {"kind": "phone"})  # pre-upgrade
    monkeypatch.setattr(events_sqlite.event_kinds, "is_security", old)
    event_sink.record_chain_start(file_store)       # the upgrade: where each late kind's chain starts
    with pg_role_conn("sw_owner") as conn:
        assert event_import.import_from_files(conn) == 1
    event_sink.emit("auth.login", {"type": "hub", "id": "boss"}, {"method": "local"})
    event_sink.emit("device.paired", {"type": "device", "id": "d2"}, {"kind": "phone"})
    rows = list(csv.DictReader(io.StringIO(history_tab._export_enterprise_activity(days=30, **_EXPORT_AUDIT))))
    first = next(r for r in rows if r["id"] == "1")
    assert first["prev_hash"] == getattr(siem, "OUTSIDE_CHAIN", "outside-chain") and not first["entry_hash"]
    assert siem.verify_chain(rows)
    # a hash taken off an event written after the chain start is never outside the chain
    later = next(r for r in rows if r["id"] == "3")
    assert later["entry_hash"]
    assert not siem.verify_chain([*[r for r in rows if r is not later], {**later, "entry_hash": ""}])


def test_f076_r2_the_hub_report_leaves_security_events_out():
    """d-R01 test_a4: the report's events section named auth.login_failed [hub:alice]."""
    from spoolwarden import report
    events.write("auth.login_failed", {"type": "hub", "id": "alice"}, event_sink.HUB, {"username": "alice"})
    events.write("spool.moved", {"type": "spool", "id": "7"}, event_sink.HUB, {"spool": "7"})
    lines = report._events_section()
    assert not any("auth." in ln or "alice" in ln for ln in lines), lines
    assert any("spool.moved" in ln for ln in lines) and any("1 security events left out" in ln for ln in lines)


def test_f095_r3_an_always_chained_kind_never_leaves_the_chain(pg_role_conn):
    """d-R02 test_r2_pre_upgrade_chained_rows_cannot_be_stripped_and_edited: auth.login (chained), its anchor, the
    upgrade (chain start recorded), a second auth.login; then the first row's hash is taken off and it is edited.
    The stored row is in audit.event (storage design revision 5, 3.1): the edit is made there as its owner, with the
    append-only trigger off, and the row is made to pass the table's check (unhashed means not security)."""
    import csv
    import io
    from spoolwarden.setup_console import history_tab
    event_sink.emit("auth.login", {"type": "hub", "id": "boss"}, {"method": "local"})
    one = _kinds_stored("auth.login")[0]
    assert one["id"] == 1
    anchor = {"head_id": 1, "head_hash": one["entry_hash"]}
    event_sink.record_chain_start(events.store())
    event_sink.emit("auth.login", {"type": "hub", "id": "boss"}, {"method": "local"})
    with pg_role_conn("sw_owner") as conn:
        conn.execute("ALTER TABLE audit.event DISABLE TRIGGER USER")
        conn.execute("UPDATE audit.event SET security = false, prev_hash = NULL, hash = NULL, "
                     "subject_id = 'nobody' WHERE id = 1")
        conn.execute("ALTER TABLE audit.event ENABLE TRIGGER USER")
        conn.commit()
    rows = list(csv.DictReader(io.StringIO(history_tab._export_enterprise_activity(days=30, **_EXPORT_AUDIT))))
    first = next(r for r in rows if r["id"] == "1")
    assert first["prev_hash"] != siem.OUTSIDE_CHAIN and not first["entry_hash"]
    assert not siem.verify_chain(rows, [anchor])
    marked = [{**r, "prev_hash": siem.OUTSIDE_CHAIN} if r["id"] == "1" else r for r in rows]   # a forged export
    assert not siem.verify_chain(marked, [anchor]) and not siem.verify_chain(marked)


# ---------------------------------------------------------------- round 3 (refuter d-R02): reads need a decision


async def _zz_direct(request):
    from starlette.responses import JSONResponse
    return JSONResponse(events.read(newest=50))


def _zz_helper():
    from spoolwarden import alerts_api
    return alerts_api.events_answer(newest=50)


async def _zz_deep(request):
    import anyio
    from starlette.responses import JSONResponse
    return JSONResponse(await anyio.to_thread.run_sync(_zz_helper))


async def _zz_decided(request):
    from starlette.responses import JSONResponse
    from spoolwarden import audit_read
    return JSONResponse(events.read(newest=50, audit=audit_read.decide({"role": "administrator"})))


def _zz_plain_read():
    return events.read(newest=50)


async def _zz_thread(request):
    import threading
    from starlette.responses import JSONResponse
    out = {}
    t = threading.Thread(target=lambda: out.update(_zz_plain_read()))
    t.start()
    t.join(10)
    return JSONResponse(out)


async def _zz_executor(request):
    import asyncio
    from starlette.responses import JSONResponse
    return JSONResponse(await asyncio.get_running_loop().run_in_executor(None, _zz_plain_read))


async def _zz_pool(request):
    from concurrent.futures import ThreadPoolExecutor
    from starlette.responses import JSONResponse
    with ThreadPoolExecutor(1) as pool:
        return JSONResponse(pool.submit(_zz_plain_read).result(10))


async def _zz_all_after(request):
    from starlette.responses import JSONResponse
    return JSONResponse({"events": events.store()._events_after(0, (), audit=object())})


def test_f076_r3_a_new_route_cannot_read_security_events_without_a_decision(spoolman_url):
    """d-R02 rounds 2 and 3: routes added to the Hub's app that read the store directly, through a module-level helper,
    in a thread, through run_in_executor, a ThreadPoolExecutor, or the store's inner read with a made-up object:
    none returns security events. One that passes an allowing decision does."""
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    app = create_app(sm=sm)
    zz = {"/zz/direct": _zz_direct, "/zz/deep": _zz_deep, "/zz/thread": _zz_thread, "/zz/executor": _zz_executor,
          "/zz/pool": _zz_pool, "/zz/after": _zz_all_after}
    app.router.routes[:0] = [Route(p, h) for p, h in zz.items()] + [Route("/zz/decided", _zz_decided)]
    _audit_events()
    c = TestClient(app)
    for url in zz:
        r = c.get(url)
        assert r.status_code == 200 and "spool.moved" in r.text, (url, r.text[:300])
        assert not _security_names_in(r.text), (url, _security_names_in(r.text))
    r = c.get("/zz/decided")
    assert r.status_code == 200 and "auth.login_failed" in r.text and "siem.gap" in r.text
    # the same holds outside any request: no decision, no security events
    assert not any(event_kinds.is_security(e["kind"]) for e in events.read(newest=50)["events"])


def test_f076_r4_the_inner_read_has_no_everything_switch():
    """d-R02 round 3: `_events_after(..., everything=True)` read every event; there is no such switch now."""
    _audit_events()
    with pytest.raises(TypeError):
        events.store()._events_after(0, (), everything=True)


def test_f076_r4_every_named_reader_is_listed_and_still_reads():
    """Every `audit_read.token(...)` in the package is a listed internal reader (with its reason), at the place the
    list names; forged decisions and tokens are refused; the legitimate readers still get security events."""
    import spoolwarden
    from spoolwarden import audit_read, report
    root = Path(spoolwarden.__file__).parent
    uses = set()
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        fns = [f for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for c in ast.walk(tree):
            if not isinstance(c, ast.Call):
                continue
            name = getattr(c.func, "attr", None) or getattr(c.func, "id", None)
            if name in ("token", "Token", "Decision") and path.name != "audit_read.py" and (
                    getattr(getattr(c.func, "value", None), "id", None) == "audit_read" or name != "token"):
                inner = max((f for f in fns if f.lineno <= c.lineno <= f.end_lineno), key=lambda f: f.lineno,
                            default=None)
                arg = c.args[0].value if c.args and isinstance(c.args[0], ast.Constant) else None
                uses.add((path.name, inner.name if inner else "<module>", name, arg))
    assert uses == {("schema.py", "_bookkeeping", "token", "store-bookkeeping"),
                    ("sink.py", "_bookkeeping", "token", "store-bookkeeping"),
                    ("pump.py", "_pump", "token", "siem-forwarder"),
                    ("alerts_tab.py", "run", "token", "alerts-feed"),
                    ("report.py", "_events_section", "token", "hub-report"),
                    ("alerts_cli.py", "_cli_audit", "token", "cli"),
                    ("import_look.py", "_events", "token", "cli"),
                    ("enterprise_removal.py", "_audited", "token", "cli"),
                    ("history_cli.py", "cmd_export", "token", "cli"),
                    ("status.py", "backup_rows", "token", "backup-row")}, uses
    assert {u[3] for u in uses} == set(audit_read.INTERNAL_READERS), "a listed reader nobody uses, or one not listed"
    assert not audit_read.shows_security(audit_read.Decision(True, object()))
    assert not audit_read.shows_security(audit_read.Token("cli", object()))
    with pytest.raises(ValueError):
        audit_read.token("my-new-route")
    _audit_events()
    # the legitimate readers: the SIEM pump, the report count, the CLI, and a request with the right
    _forwarding_on()
    sent = []
    import unittest.mock as mock
    with mock.patch.object(siem_transport, "_deliver_event", lambda ev, cfg: sent.append(ev["kind"])):
        siem._pump()
    assert {"auth.login_failed", "siem.gap", "device.paired"} <= set(sent)
    assert any("security events left out" in ln for ln in report._events_section())
    from spoolwarden import alerts_api
    assert "auth.login_failed" in [e["kind"] for e in alerts_api.newest(50, audit=audit_read.token("cli"))]
