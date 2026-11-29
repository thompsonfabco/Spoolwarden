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
import re
import stat
import types
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from filament_kit import (cli, config, event_kinds, event_sink, events, pairing, setup_code, setup_helper,
                          setup_page)
from filament_kit.api import create_app
from filament_kit.enterprise import policy, sessions, siem, users
from filament_kit.setup_console import enterprise_tab
from filament_kit.spoolman import Spoolman
from filament_kit.web import event_outbox as eo

PKG = Path(event_sink.__file__).parent
CODE = "13572468"
HOST = "workshop-hub"
BASE = f"https://{HOST}:8710"
VIEWER_PW = "Kx4-orchid-harbor-52"
ADMIN_PW = "Tq7-zebra-lantern-91"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    monkeypatch.setattr(siem, "_ensure_worker", lambda: None)
    monkeypatch.setattr(siem, "_retry_at", 0.0, raising=False)
    monkeypatch.setattr(siem, "_last_anchor", 0.0, raising=False)
    monkeypatch.setattr(siem, "_since_hint", None, raising=False)
    setup_code.write(CODE)
    setup_helper._REPLY_EVENTS.clear()
    event_sink.set_sink(event_sink.StoreSink())
    yield
    event_sink.set_sink(None)


def _forwarding_on():
    pol = policy.load_policy()
    pol["toggles"]["siem_forwarding"] = True
    pol["siem"].update({"syslog_host": "203.0.113.20", "syslog_port": 6514, "syslog_tls": True})
    policy.save_policy(pol)


def _kinds_stored(kind=None):
    return [e for e in events.store()._events_after(0, ()) if kind is None or e["kind"] == kind]


# ---------------------------------------------------------------- F-065 (P6): every delivery field is announced


def test_f065_an_egress_proxy_change_is_announced_to_the_current_siem_first(monkeypatch):
    """Reviewer A's proof (test_poc_a2_audit.py::test_egress_proxy_change_is_not_announced), now expecting one."""
    _forwarding_on()
    said = []
    monkeypatch.setattr(siem, "notice", lambda *a, **kw: said.append(a))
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
    monkeypatch.setattr(siem, "notice", lambda *a, **kw: said.append(a))
    monkeypatch.setattr(cli.apply, "refresh_enterprise_egress", lambda: False)
    args = types.SimpleNamespace(proxy="192.0.2.1:3128", no_proxy=False)
    assert cli._enterprise_egress(args, policy) == 0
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
    monkeypatch.setattr(siem, "notice", lambda *a, **kw: said.append(a))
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


def test_f078_a_missing_cursor_keeps_the_last_safe_position_and_reports_a_gap(monkeypatch):
    """Reviewer A's proof (test_missing_cursor_skips_backlog_without_gap), now expecting the backlog and a gap."""
    _forwarding_on()
    _policy_events(10)
    top = events.store().last_id()
    st = siem._load_cursor()
    st["last"] = top - 7
    siem._save_cursor(st)
    (events.store().root / siem.CURSOR_NOTE).unlink()
    sent = []
    monkeypatch.setattr(siem, "_deliver_event", lambda ev, cfg: sent.append(ev))
    assert siem._pump() is True
    ids = [e["id"] for e in sent]
    assert [i for i in ids if i <= top] == list(range(1, top + 1)), "the backlog was skipped"
    gaps = [e for e in sent if e["kind"] == "siem.gap"]
    assert gaps and gaps[0]["data"]["reason"] == "cursor_lost" and gaps[0]["data"]["first"] == "1"
    assert siem.dropped_count() == 0                                  # sent again, not lost


def test_f078_a_damaged_cursor_is_the_same_as_a_missing_one(monkeypatch):
    _forwarding_on()
    _policy_events(4)
    (events.store().root / siem.CURSOR_NOTE).write_bytes(b"<siem-cursor last=")
    sent = []
    monkeypatch.setattr(siem, "_deliver_event", lambda ev, cfg: sent.append(ev))
    siem._pump()
    assert [e["id"] for e in sent][:4] == [1, 2, 3, 4]
    assert any(e["kind"] == "siem.gap" and e["data"]["reason"] == "cursor_lost" for e in sent)


def test_f073_a_backlog_never_skips_an_unsent_security_event(monkeypatch):
    """B: fail delivery once, write one auth.login, then more than _BACKLOG_MAX spool events: auth.login is delivered."""
    monkeypatch.setattr(siem, "_BACKLOG_MAX", 50)
    _forwarding_on()
    siem.mark_start()
    down = [True]
    sent = []

    def deliver(ev, cfg):
        if down[0]:
            raise OSError("collector unreachable")
        sent.append(ev)

    monkeypatch.setattr(siem, "_deliver_event", deliver)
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
    assert kinds.index("auth.login") < kinds.index("siem.gap") or "auth.login" in kinds


def test_f073_a_poison_event_is_set_aside_with_a_gap_and_the_head_moves_on(monkeypatch):
    _forwarding_on()
    siem.mark_start()
    sent = []

    def deliver(ev, cfg):
        if (ev.get("data") or {}).get("setting") == "poison":
            raise OSError("403 Forbidden by the WAF")
        sent.append(ev)

    monkeypatch.setattr(siem, "_deliver_event", deliver)
    events.write("enterprise.policy_changed", {"type": "hub", "id": "e"}, event_sink.HUB,
                 {"setting": "poison", "state": "saved"})
    bad = events.store().last_id()
    _policy_events(2)
    for _ in range(_QUARANTINE_AFTER - 1):
        assert siem._pump() is False
        assert not sent
    assert siem._pump() is True
    gaps = [e for e in sent if e["kind"] == "siem.gap"]
    assert gaps and gaps[0]["data"]["reason"] == "quarantined" and gaps[0]["data"]["first"] == str(bad)
    assert gaps[0]["data"]["kind"] == "enterprise.policy_changed"
    assert [e["data"]["setting"] for e in sent if e["kind"] == "enterprise.policy_changed"] == ["s0", "s1"]


def test_f073_an_outage_quarantines_nothing(monkeypatch):
    _forwarding_on()
    siem.mark_start()
    monkeypatch.setattr(siem, "_deliver_event", lambda ev, cfg: (_ for _ in ()).throw(OSError("down")))
    _policy_events(3)
    for _ in range(_QUARANTINE_AFTER + 2):
        assert siem._pump() is False
    assert not _kinds_stored("siem.gap")


def test_f079_a_heartbeat_anchor_goes_out_each_period_when_nothing_changed(monkeypatch):
    _forwarding_on()
    _policy_events(1)
    siem._maybe_anchor()
    siem._maybe_anchor()                                            # inside the period: none
    assert len(_kinds_stored("siem.anchor")) == 1
    monkeypatch.setattr(siem, "_last_anchor", siem._last_anchor - _HEARTBEAT_S - 1)
    siem._maybe_anchor()                                            # nothing new but the anchor itself: still sent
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


def test_f072_the_helpers_refused_change_event_comes_back_in_its_reply_with_a_read_only_store(caplog):
    """B: state folder read-only (the helper unit's ProtectSystem), a refused policy change: the reply carries it."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores the read-only mode")
    _policy_events(1)                                     # the store exists
    root = events.store().root
    event_sink.set_sink(None)                             # the helper process: no sink given
    modes = _read_only(root)
    try:
        r = setup_helper.handle({"op": "enterprise_policy_set", "code": CODE, "client": "loopback",
                                 "siem": {"syslog_port": 99999}})
    finally:
        _restore(modes)
        event_sink.set_sink(event_sink.StoreSink())
    assert r["ok"] is False
    carried = [e for e in r.get("events") or () if e["kind"] == "enterprise.policy_changed"]
    assert carried and carried[0]["data"]["state"] == "refused", r.get("events")
    assert setup_helper.store_reply_events(r) >= 1
    stored = _kinds_stored("enterprise.policy_changed")
    assert stored[-1]["data"]["state"] == "refused" and stored[-1].get("entry_hash")
    assert "events" not in r                                # taken once


def test_f072_the_helpers_settings_events_come_back_too_and_name_the_sessions_user(monkeypatch):
    """Any event raised while the helper answers (settings.changed here) takes the reply, by the session's user."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, _ = sessions.create_session(boss, kind="browser", auth_method="local")

    def op(req):
        setup_helper._emit_settings_changed(group="web", names="passphrase")
        return {}

    monkeypatch.setitem(setup_helper.OPS, "_c2d_probe", op)
    monkeypatch.setattr(setup_helper, "NO_CODE_OPS", (*setup_helper.NO_CODE_OPS, "_c2d_probe"))
    event_sink.set_sink(None)
    try:
        r = setup_helper.handle({"op": "_c2d_probe", "enterprise_session": tok})
    finally:
        event_sink.set_sink(event_sink.StoreSink())
    ev = next(e for e in r["events"] if e["kind"] == "settings.changed")
    assert ev["actor"] == {"type": "user", "id": boss["id"], "name": "boss"}
    assert setup_helper.store_reply_events(r) == 1
    assert _kinds_stored("settings.changed")[-1]["actor"]["name"] == "boss"


def test_f072_the_kit_logs_a_reply_event_it_does_not_take(caplog):
    forged = {"events": [{"kind": "spool.moved", "subject": {"type": "spool", "id": "1"}, "data": {}}]}
    assert setup_helper.store_reply_events(forged) == 0
    assert any("not taken" in r.getMessage() for r in caplog.records)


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


def _sink_classes():
    seen, todo = set(), [event_sink.NullSink]
    while todo:
        c = todo.pop()
        for s in c.__subclasses__():
            if s not in seen:
                seen.add(s)
                todo.append(s)
    return seen


def test_p11_every_process_sink_hands_security_events_on(tmp_path):
    """The class: each sink a process may run with (the Hub and the root command line: StoreSink; the root helper:
    ReplySink; the web unit: OutboxSink) keeps a security event; a new sink class fails here until it is listed."""
    calls = []
    handled = {
        event_sink.StoreSink: lambda: event_sink.StoreSink().write("auth.denied", {"type": "hub", "id": "/p"},
                                                                     event_sink.HUB, {"method": "GET"}),
        event_sink.ReplySink: lambda: event_sink.ReplySink(lambda *a: calls.append(a)).write(
            "auth.denied", {"type": "hub", "id": "/p"}, event_sink.HUB, {"method": "GET"}),
        eo.OutboxSink: lambda: eo.OutboxSink(eo.Outbox(tmp_path / "x.xml")).write(
            "auth.denied", {"type": "hub", "id": "/p"}, None, {"method": "GET"}),
    }
    assert _sink_classes() == set(handled), f"an event sink this test does not check: {_sink_classes() - set(handled)}"
    handled[event_sink.StoreSink]()
    assert _kinds_stored("auth.denied")
    handled[event_sink.ReplySink]()
    assert calls and calls[0][0] == "auth.denied"
    handled[eo.OutboxSink]()
    assert [i["kind"] for i in eo.Outbox(tmp_path / "x.xml").pending()] == ["auth.denied"]
    # every set_sink call in the code gives one of these (or puts the one before back)
    uses = set()
    for path in PKG.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "set_sink" and node.args:
                a = node.args[0]
                name = (a.func.attr if isinstance(a.func, ast.Attribute) else getattr(a.func, "id", "")) \
                    if isinstance(a, ast.Call) else ("None" if isinstance(a, ast.Constant) else "restore")
                uses.add(name)
    assert uses <= {"StoreSink", "ReplySink", "OutboxSink", "None", "restore"}, uses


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


# every GET route the Hub serves (kit API, Hub page, phone web app) whose path names events, activity, exports,
# history, alerts, the audit, the report or the SIEM: the ones that answer with events, and what the others answer
EVENT_ROUTES = {"/api/events": ("/api/events", "/api/events?kinds=auth,siem.,device.", "/api/events?activity=1"),
                "/api/export/{set}.csv": ("/api/export/activity.csv",),
                "/setup/api/events": (), "/setup/api/activity": (), "/setup/api/enterprise/activity": (),
                "/setup/api/export/{set}.csv": (),            # the Hub page's: test_f076_every_setup_page_event_route
                "/intake/api/events": (), "/intake/api/activity": ()}   # the phone app's: test_f076_the_phone_web_app
OTHER_ROUTES = {
    "/api/alerts": "alert types and numbers", "/setup/api/alerts": "alert types and numbers",
    "/intake/api/alerts": "alert types and numbers",
    "/api/intake/history": "label-reader reads", "/api/intake/history/{hid}": "label-reader reads",
    "/api/intake/history/{hid}/photos/{n:int}": "a photo",
    "/setup/api/intake/history": "label-reader reads", "/setup/api/intake/history/{hid}": "label-reader reads",
    "/setup/api/intake/history/{hid}/photos/{n:int}": "a photo",
    "/intake/api/history": "label-reader reads", "/intake/api/history/{hid}": "label-reader reads",
    "/intake/api/history/{hid}/photos/{n:int}": "a photo",
    "/intake/api/export/{name}": "usage, recent, spoolman-spools (no events)",
    "/setup/api/export/printers.csv": "the printers list",
    "/setup/api/enterprise/siem": "SIEM settings and counts (enterprise.audit route permission)",
    "/setup/api/report/download": "the Hub report: system.logs and the code; carries recent events (X-d-01)"}
_EVENTISH = re.compile(r"event|activity|export|history|alert|audit|report|siem")


def _get_paths(routes) -> set[str]:
    out = set()
    for r in routes:
        if (isinstance(r, Route) and "GET" in (r.methods or ()) and _EVENTISH.search(r.path)
                and r.path.startswith(("/api/", "/setup/api/", "/intake/api/"))):
            out.add(r.path)
    return out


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
    assert _get_paths(app.routes) == set(EVENT_ROUTES) | set(OTHER_ROUTES), \
        f"classify these routes: {_get_paths(app.routes) ^ (set(EVENT_ROUTES) | set(OTHER_ROUTES))}"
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
    for urls in EVENT_ROUTES.values():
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


SETUP_EVENT_ROUTES = {"/setup/api/activity": "/setup/api/activity", "/setup/api/events": "/setup/api/events",
                      "/setup/api/enterprise/activity": "/setup/api/enterprise/activity",
                      "/setup/api/export/{set}.csv": "/setup/api/export/activity.csv"}


def test_f076_every_setup_page_event_route_decides_on_the_audit_right():
    page, c = _page_client()
    assert set(SETUP_EVENT_ROUTES) == {p for p in EVENT_ROUTES if p.startswith("/setup/")}
    _audit_events()
    # no user, the page not unlocked: none
    for url in ("/setup/api/activity", "/setup/api/events"):
        r = c.get(url)
        assert r.status_code in (200, 401, 403), (url, r.text)
        assert not _security_names_in(r.text), (url, _security_names_in(r.text))
    # multi-user login, rbac off: a viewer user is no administrator and holds no audit right
    users.create_user("vu", "viewer", password=VIEWER_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": False, "local_accounts": True})
    policy.save_policy(pol)
    tok, _ = sessions.create_session(users.get_by_username("vu"), kind="browser", auth_method="local")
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
    from filament_kit import audit_read
    for toggles in ({}, {"multiuser_login": True}, {"rbac": True}, {"multiuser_login": True, "rbac": True}):
        pol = policy.load_policy()
        pol["toggles"].update({"multiuser_login": False, "rbac": False, **toggles})
        policy.save_policy(pol)
        assert audit_read.may_read({"role": "viewer"}) is False
        assert audit_read.may_read({"role": "administrator"}) is True
        assert audit_read.may_read(None) is False
        assert audit_read.may_read(None, unlocked=True) is True


def test_f117_siem_kinds_are_hidden_with_every_other_security_kind():
    from filament_kit import audit_read
    res = {"events": [{"kind": k} for k in ("siem.gap", "siem.anchor", "auth.login", "device.paired", "spool.moved")],
           "conditions": [{"kind": "siem.gap"}, {"kind": "spool.low"}]}
    audit_read.strip(res)
    assert [e["kind"] for e in res["events"]] == ["spool.moved"] and [e["kind"] for e in res["conditions"]] == ["spool.low"]
    assert all(audit_read.hidden(k) for k in event_kinds.SECURITY_KINDS)


def test_f076_the_phone_web_app_hides_security_events_without_a_signed_in_audit_role(monkeypatch):
    """The phone app's twins of api/events and the activity list: with multi-user login off nobody is signed in, so
    nobody on the LAN reads security events (A: /intake/api/events?kinds=auth)."""
    pytest.importorskip("mcp")
    from test_web_printers import FakeKit, make_app, signed
    from filament_kit import modules

    sec = [{"id": i + 1, "kind": k} for i, k in enumerate(("auth.login_failed", "siem.gap", "device.paired"))]

    class Kit(FakeKit):
        def get(self, path):
            if path.startswith("/api/events"):
                return {"events": [*sec, {"id": 9, "kind": "spool.moved"}], "next": 9, "oldest": 1,
                        "conditions": [{"kind": "siem.gap"}]}
            return super().get(path)

    from filament_kit.web import auth
    mods = {n: True for n in modules.MODES["server"]}
    mods.update({"web": True, "enterprise": True})
    config.save({"modules": mods, "web": {"public_url": "https://spools.example.test", "lan": ["192.168.1.0/24"]}})
    (Path(os.environ["FK_ETC"]) / "web_passphrase").write_text(auth.hash_passphrase("correct horse battery") + "\n",
                                                               encoding="utf-8")
    app = make_app(Path(os.environ["FK_ETC"]).parent, Kit())
    c = signed(app, who=("192.168.1.20", 50000))
    for url in ("/intake/api/events?kinds=auth", "/intake/api/activity"):
        r = c.get(url)
        assert r.status_code == 200, (url, r.text)
        assert not _security_names_in(r.text) and "spool.moved" in r.text, (url, r.text)
