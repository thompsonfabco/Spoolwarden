"""Real service-role PostgreSQL transactions scope workshop evidence and immutable attribution."""
import datetime as dt
import hashlib
import uuid

import enterprise_seal
import pytest

from spoolwarden.enterprise import policy, rbac, store, users, workshop
from spoolwarden.enterprise.store.errors import PermissionDenied
from spoolwarden.enterprise.store.repos.events import append_via_api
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
