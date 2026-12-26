"""Real service-role PostgreSQL transactions scope workshop evidence and immutable attribution."""
import datetime as dt
import hashlib
import time
import uuid
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import audit_read, config, events, helper, moved_store, setup_page
from spoolwarden import printer_care as care, printer_observations as observations
from spoolwarden.bridge import registry
from spoolwarden.enterprise import policy, rbac, sessions, store, users, workshop
from spoolwarden.enterprise.store.errors import PermissionDenied
from spoolwarden.enterprise.store.repos import operations_c
from spoolwarden.enterprise.store.repos.events import append_via_api
from spoolwarden.events import sink
from spoolwarden.setup_console import printer_care_tab
from moved_store_fixtures import moved_pg  # noqa: F401
from test_enterprise_users_sessions import enterprise_env  # noqa: F401


def test_workshop_attributes_only_verified_checkouts_and_freezes_centers(enterprise_env, monkeypatch):
    cfg = policy.load_policy()
    cfg["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True)
    policy.save_policy(cfg)
    rbac.create_role("report_user", "Workshop reports", sections={"analytics": rbac.RO, "spools": rbac.RO})
    people = [users.create_user(name, role, password="temporary-fixture-password-123")
              for name, role in (("workshopboss", "administrator"), ("workshopone", "report_user"), ("workshoptwo", "report_user"))]
    boss, a, b = [p["id"] for p in people]
    tok, ta, tb = [enterprise_seal.mint_test_session(p)[0] for p in people]
    center = str(uuid.uuid4())
    def view(token, uid, **data):
        return workshop.request(token, uid, data or None)
    view(tok, boss, action="center", id=center, department="Studio", project="Prototype", members=[a])
    assert view(ta, a, action="choose", id=center)["selected"] == center
    with pytest.raises(PermissionDenied):
        view(tb, b, action="choose", id=center)
    def emit(kind, token=None):
        time.sleep(0.02)    # a coarse clock must move: a checkout counts only strictly before a use
        now = dt.datetime.now(dt.timezone.utc)
        db = store.get("service")
        handle = db.write.task("maintenance") if token is None else db.write.user(hashlib.sha256(token.encode()).digest())
        with handle as opened:
            tx = opened if token is None else opened[0]
            return append_via_api(tx, at=now, kind=kind, severity="info",
                                  subject=("spool", "1", "PLA"), actor=("service", "", "") if token is None else ("user", "display", ""),
                                  data={"spool":"1","inventory_authority":"authority","spool_registered":"original","grams":"50","printer":"P", "ended":str(now.timestamp())})
    emit("usage.recorded")
    checkout = emit("spool.loaded", ta)
    emit("usage.recorded")
    emit("spool.returned", ta)
    emit("usage.recorded")
    view(tok, boss, action="center", id=center, department="Studio", project="Renamed", members=[a])
    mine = view(ta, a)
    attributed, = mine["usage"]
    assert attributed["person"] == a and attributed["project"] == "Prototype" and attributed["grams"] == "50"
    assert mine["checkouts"][-1]["event_id"] == checkout
    assert view(tb, b)["usage"] == []
    unknown, = [r for r in view(tok, boss)["usage"] if r["person"] is None]
    assert unknown["entries"] == 2 and unknown["grams"] == "100"
    handoff = str(uuid.uuid4())
    view(ta, a, action="handoff", id=handoff, recipient=b, note="Review the next shift.")
    assert view(tb, b)["handoffs"][0]["note"] == "Review the next shift."
    assert view(tb, b, action="ack", id=handoff)["handoffs"][0]["acknowledged"]
    assert not view(tok, boss)["handoffs"]
    from spoolwarden.bridge import registry
    from spoolwarden import printer_care
    printer = registry.Printer("p1", name="Mock printer", configured=True)
    monkeypatch.setattr(registry, "load", lambda: {"p1":printer})
    gid = str(uuid.uuid4())
    grouped = view(tok, boss, action="group", id=gid, label="Engineering", printers=["p1"])
    assert grouped["groups"][0]["printers"] == ["p1"]
    assert view(ta,a)["groups"] == [] and view(ta,a)["printers"] == {}
    view(tok, boss, action="remove_group", id=gid)
    assert view(tok,boss)["printers"] == {"p1":"Mock printer"} and view(tok,boss)["groups"] == []
    printer_care.apply("p1", "test", boss, {"id":str(uuid.uuid4()), "action":"schedule", "unit":"hours", "task":"Service feed",
                                           "every":25, "guidance":"Fixture manual"})
    # A handoff snapshots the visible job as it was when the shift ended.
    started_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
    def printer_event(kind, at):
        with store.get("service").write.user(hashlib.sha256(tok.encode()).digest()) as (tx, _):
            return append_via_api(tx, at=at, kind=kind, severity="info", subject=("printer", "p1", "Mock printer"),
                                  actor=("user", "display", ""), data={})
    started = printer_event("print.started", started_at)
    private = str(uuid.uuid4())
    authored = view(tok, boss, action="handoff", id=private, recipient=b, note="Private service snapshot")
    assert authored["handoffs"][0]["maintenance"][0]["label"] == "Service feed"
    saved = authored["handoffs"][0]
    source = next(row for row in saved["snapshot"] if row["id"] == started)
    assert dt.datetime.fromisoformat(source["at"]) == started_at
    printer_event("print.finished", started_at + dt.timedelta(minutes=2))
    reopened = next(row for row in view(tok, boss)["handoffs"] if row["id"] == private)
    assert reopened["created"] == saved["created"] and reopened["snapshot"] == saved["snapshot"]
    next_shift = str(uuid.uuid4())
    later = view(tok, boss, action="handoff", id=next_shift, recipient=b, note="Shift after the job finished")
    later_snapshot = next(row["snapshot"] for row in later["handoffs"] if row["id"] == next_shift)
    assert started not in {row["id"] for row in later_snapshot}
    assert private not in {h["id"] for h in view(tb,b)["handoffs"]}
    with store.get("service").read.user(hashlib.sha256(tb.encode()).digest()) as (tx, _):
        tx.cur.execute("SELECT count(*) FROM ops.workshop_handoff_care WHERE handoff=%s", (private,))
        assert tx.cur.fetchone() == (0,)
    with pytest.raises(PermissionDenied):
        view("expired-token", a)

def test_spool_event_binding_uses_database_verified_session_only(enterprise_env):
    from spoolwarden import events
    from spoolwarden.events.sink import spool_caller
    boss = users.create_user("workshopadmin", "administrator", password="temporary-admin-password-123")
    user = users.create_user("workshopactor", "operator", password="temporary-actor-password-123")
    token, _ = enterprise_seal.mint_test_session(boss)
    proof, _ = enterprise_seal.mint_test_session(user)
    sink = events.PgEventStore()
    def loaded():
        return sink.write("spool.loaded", {"type":"spool","id":"22"}, {"type":"user","id":"untrusted-display"},
                          {"spool":22,"inventory_authority":"test-authority","spool_registered":"registration"})["id"]
    with spool_caller(proof, user["id"]):
        accepted = loaded()
    no_user = loaded()
    with spool_caller("expired-proof", user["id"]):
        expired = loaded()
    facts = workshop.request(token, boss["id"])["checkouts"]
    by_event = {r["event_id"]:r["person"] for r in facts}
    assert by_event[accepted] == user["id"] and by_event[no_user] is None and by_event[expired] is None


def test_scoped_reader_sees_recorded_idle_time_and_no_print_of_another(moved_pg, enterprise_env, monkeypatch):
    # the fixture saved its settings to the file before the database-backed mode: they are saved again, there
    for name in ("config.json", "config.xml"):
        (enterprise_env / "etc" / name).unlink(missing_ok=True)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True, "server": True}})
    monkeypatch.setattr(events, "_is_root", lambda: False)
    monkeypatch.setattr(sink, "_is_root", lambda: False)
    rules = policy.load_policy()
    rules["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True, setup_code_fallback=False)
    policy.save_policy(rules)
    rbac.create_role("idle_reader", "Utilization reader", sections={"analytics": rbac.RO})
    reader = users.create_user("idlereader", "idle_reader", password="temporary-fixture-password-123")
    token, _ = enterprise_seal.mint_test_session(reader)
    # hours of one past day, so that all of them are in one month and none is still running
    base = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).replace(hour=2, minute=0, second=0, microsecond=0)
    at = lambda hour, minute=0: base + dt.timedelta(hours=hour, minutes=minute)
    db = store.get("service")

    def event(when, kind, severity, **data):
        with db.write.task("maintenance") as tx:
            append_via_api(tx, at=when, kind=kind, severity=severity, subject=("printer", "P", "Printer"),
                           actor=("service", "", ""), data=data)

    def printed(start, end, run, **mark):
        event(start, "print.started", "info", run=run, job="job-" + run, **mark)
        event(end, "print.finished", "ok", run=run, job="job-" + run, **mark)

    def recorded(start, end, kind):
        with moved_store.write() as tx:
            operations_c.observe(tx, observations._ref("P"), start.timestamp(), end.timestamp(), kind,
                                 cutoff=start.timestamp() - observations.RETENTION, limit=observations.LIMIT)

    printed(at(0), at(1), "first")
    printed(at(4), at(4, 15), "quarter")
    printed(at(5), at(6), "secret", private="1")
    printed(at(6), at(6, 15), "cut")
    event(at(6, 30), "printer.offline", "warn")
    event(at(6, 45), "printer.online", "ok")
    recorded(at(0), at(1), "busy")
    recorded(at(1), at(4), "idle")
    recorded(at(4, 15), at(4, 30), "idle")
    recorded(at(5), at(6), "busy")
    recorded(at(6, 10), at(6, 20), "idle")  # overlaps the last five minutes of a print

    base_url = "https://workshop-hub:8710"
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    with TestClient(app, base_url=base_url, client=("127.0.0.1", 5000)) as hub:
        hub.cookies.set(sessions.SESSION_COOKIE, token)

        def hours(denominator):
            reply = hub.get("/setup/api/analytics/utilization", params={
                "printer": "P", "month": base.strftime("%Y-%m"), "zone": "UTC", "denominator": denominator})
            assert reply.status_code == 200, reply.text
            assert "secret" not in reply.text
            rows = {row["hour"]: row for row in reply.json()["hours"]}
            return [rows[at(hour).strftime("%Y-%m-%d %H:00 +0000")] for hour in range(7)]

        seen, capacity = hours("observed"), hours("capacity")

    assert [row["utilization"] for row in seen[:4]] == [1, 0, 0, 0]
    assert [row["idle"] for row in seen[1:4]] == [3600, 3600, 3600]
    busy = sum(row["busy"] for row in seen[:4])
    assert busy / (busy + sum(row["idle"] for row in seen[:4])) == .25
    assert (seen[4]["utilization"], capacity[4]["utilization"], seen[4]["unknown"]) == (.5, .25, 1800)
    assert (seen[5]["busy"], seen[5]["idle"], seen[5]["unknown"], seen[5]["utilization"]) == (0, 0, 3600, None)
    assert {key: seen[6][key] for key in ("busy", "idle", "offline", "unknown")} == {
        "busy": 600, "idle": 300, "offline": 900, "unknown": 1800}

    decision = audit_read.decide(reader, caller=audit_read.caller("user", token))
    monkeypatch.setattr(registry, "load", lambda: {"P": SimpleNamespace(configured=True, family="f", model="m")})
    monkeypatch.setattr(care, "view", lambda pid, now: {"failures": {}, "downtime": []})
    connection = printer_care_tab.printer_view("P", decision, "7", time.time())["connection"]
    assert (connection["online"], connection["offline"]) == (17100, 900)
    assert connection["uptime"] == 17100 / 18000
