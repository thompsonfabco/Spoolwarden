"""Verified workshop attribution restricts recent stock, spool passports and printable usage."""
import datetime as dt
import hashlib

import enterprise_seal

from spoolwarden import audit_read, events, operating_report, spool_passport
from spoolwarden.enterprise import policy, rbac, store, users
from spoolwarden.enterprise.store.repos.events import append_via_api
from spoolwarden.inventory import stock_views
from test_enterprise_users_sessions import enterprise_env  # noqa: F401 -- isolated real PostgreSQL store


def test_verified_usage_is_visible_only_to_checkout_owner_and_administrator(enterprise_env, monkeypatch):
    settings = policy.load_policy()
    settings["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True)
    policy.save_policy(settings)
    rbac.create_role("stock_history", "Stock history", sections={"analytics": rbac.RO, "spools": rbac.RO})
    actors = [users.create_user(name, role, password="workshop-test-pass-123")
              for name, role in (("historyowner", "stock_history"), ("historyother", "stock_history"),
                                 ("historyadmin", "administrator"))]
    session = [enterprise_seal.mint_test_session(user)[0] for user in actors]
    decisions = [audit_read.decide(None, caller=audit_read.caller("user", token)) for token in session]
    now = dt.datetime.now(dt.timezone.utc)
    birth = (now - dt.timedelta(days=90)).isoformat()
    occurrence = now - dt.timedelta(days=2)
    spool = {"id": 17, "registered": birth, "filament": {"id": 91}}
    facts = {"inventory_authority": "dataset", "spool": "17", "spool_registered": birth, "printer": "P"}
    database = store.get("service")
    # Use the service role even when the disposable test runner has a privileged OS account.
    from spoolwarden.events import sink as event_backend
    monkeypatch.setattr(events, "_is_root", lambda: False)
    monkeypatch.setattr(event_backend, "_is_root", lambda: False)
    monkeypatch.setattr(operating_report.analytics, "_collect_entries", lambda *a, **kw: [])

    def add(kind, entry, at, *, checked_out=False):
        handle = (database.write.user(hashlib.sha256(session[0].encode()).digest()) if checked_out
                  else database.write.task("maintenance"))
        with handle as opened:
            tx = opened[0] if checked_out else opened
            return append_via_api(tx, at=at, kind=kind, severity="info",
                                  subject=("spool", "17", "Stock") if checked_out else ("printer", "P", "Workshop"),
                                  actor=("user", "", "") if checked_out else ("service", "", ""),
                                  data={**facts, **({"entry": entry, "grams": "24",
                                         "ended": str((occurrence - dt.timedelta(days=1) if entry == "unattributed" else occurrence).timestamp())} if entry else {})})

    add("usage.recorded", "unattributed", now - dt.timedelta(seconds=5))
    checkout = add("spool.loaded", None, occurrence - dt.timedelta(seconds=1), checked_out=True)
    add("usage.recorded", "kept", now - dt.timedelta(seconds=3))
    add("usage.recorded", "refunded", now - dt.timedelta(seconds=2))
    add("usage.undone", "refunded", now - dt.timedelta(seconds=1))
    for who, expected in zip(decisions, ({"kept"}, set(), {"kept", "unattributed"}), strict=True):
        uses, _ = stock_views.recent_uses([spool], "dataset", decision=who, now=now)
        assert uses == ({17: occurrence.isoformat(timespec="microseconds")} if expected else {})
        rows = spool_passport.read(spool, "dataset", who, enterprise=True)["events"]
        assert sum(r["kind"] == "usage.recorded" and not r["undone"] for r in rows) == len(expected)
        assert any(r["id"] == f"event-{checkout}" for r in rows) == bool(expected)
        report = operating_report.visible_usage(now - dt.timedelta(days=7), now, "P", who, 7)
        assert {row["id"] for _, _, row in report} == expected


def test_delayed_usage_follows_original_checkout_and_survives_scoped_restore(
        enterprise_env, pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    from spoolwarden.events import sink as event_backend
    from sw_pg import write_database_xml
    from test_enterprise_pg_restore_scope import _dump, _run

    write_database_xml(tmp_path / "etc", pg_cluster, pg_db)

    settings = policy.load_policy()
    settings["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True)
    policy.save_policy(settings)
    rbac.create_role("usage_review", "Usage reviewer", sections={"analytics": rbac.RO, "spools": rbac.RO})
    actors = [users.create_user(name, role, password="workshop-test-pass-123")
              for name, role in (("firsthistory", "usage_review"), ("nexthistory", "usage_review"),
                                 ("reviewhistory", "administrator"))]
    tokens = [enterprise_seal.mint_test_session(user)[0] for user in actors]
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    birth = (now - dt.timedelta(days=90)).isoformat()
    spool = {"id": 17, "registered": birth, "filament": {"id": 91}}
    facts = {"inventory_authority": "current", "spool": "17", "spool_registered": birth, "printer": "P"}
    monkeypatch.setattr(events, "_is_root", lambda: False)
    monkeypatch.setattr(event_backend, "_is_root", lambda: False)
    monkeypatch.setattr(operating_report.analytics, "_collect_entries", lambda *a, **kw: [])
    def at(minutes):
        return now - dt.timedelta(minutes=minutes)

    def add(kind, stamp, person=None, *, entry=None, ended=None, origin=None, undo=None):
        client = store.get("service").write
        handle = client.task("maintenance") if person is None else client.user(hashlib.sha256(tokens[person].encode()).digest())
        with handle as opened:
            tx = opened if person is None else opened[0]
            data = {**facts}
            if entry:
                data.update(entry=entry, grams="24")
            if ended is not None:
                data["ended"] = ended
            if origin:
                data["inventory_authority"] = origin
            return append_via_api(tx, at=stamp, kind=kind, severity="info", undo_of=undo,
                                  subject=("printer", "P", "") if entry else ("spool", "17", ""),
                                  actor=("service", "", "False label") if person is None else ("user", "", "False label"),
                                  data=data)

    load = add("spool.loaded", at(160), 0)
    opened = add("spool.opened", at(150), 0)
    weighed = add("spool.weighed", at(145), 0)
    add("spool.returned", at(100), 0)
    add("spool.loaded", at(90), 1)
    # The writer reports after the second checkout. The printer and entry deliberately collide across occurrences.
    add("usage.recorded", at(60), entry="same", ended=at(130).isoformat())
    add("usage.recorded", at(59), entry="same", ended=str(at(80).timestamp()))
    add("usage.recorded", at(58), entry="same", ended=str(at(75).timestamp()), origin="other")
    add("usage.undone", at(57), entry="same", ended=str(at(75).timestamp()), origin="other")
    add("usage.undone", at(56), entry="same")  # Ambiguous without the source clock.
    add("usage.undone", at(55), entry="same", ended=str(at(80).timestamp()))
    add("usage.recorded", at(54), entry="no-clock")
    add("usage.recorded", at(53), entry="boundary", ended=str(at(90).timestamp()))
    add("spool.loaded", at(50), 2, undo=load)
    add("usage.recorded", at(49), entry="inverse", ended=str(at(49).timestamp()))
    add("spool.weighed", at(48), 2, undo=weighed)

    def check():
        decisions = [audit_read.decide(user, caller=audit_read.caller("user", token))
                     for user, token in zip(actors, tokens, strict=True)]
        for index, decision in enumerate(decisions):
            rows = spool_passport.read(spool, "current", decision, enterprise=True)["events"]
            assert all(r["actor"] != "False label" for r in rows)
            if index == 0:
                assert next(r for r in rows if r["id"] == f"event-{weighed}")["undone"]
                assert any(r["id"] == f"event-{opened}" for r in rows)
            if index == 2:
                assert next(r for r in rows if r["id"] == f"event-{opened}")["actor"] == actors[0]["id"]
            recent, _ = stock_views.recent_uses([spool], "current", decision=decision, now=now)
            if index == 0:
                assert recent == {17: at(130).isoformat(timespec="microseconds")}
            if index == 1:
                assert recent == {}
            visible = list(operating_report.visible_usage(at(180), now, "P", decision, 7))
            ids = [r["id"] for _, _, r in visible]
            assert ids.count("same") == (0 if index == 1 else 1)
            assert ("boundary" in ids) == (index == 2)
            assert ("inverse" in ids) == (index == 2)
            assert ("no-clock" in ids) == (index == 2)
            if index == 0:
                totals = operating_report.project(visible, at(180), now, now.timestamp())
                assert totals["lines"] == 1 and totals["grams"] == 24
    check()
    dump = tmp_path / "workshop-history.dump"
    _dump(pg_role_conn, dump)
    store.reset_for_tests()
    assert _run(pg_cluster, pg_db, tmp_path, dump, "workshop-history").ok
    store.reset_for_tests()
    tokens[:] = [enterprise_seal.mint_test_session(user)[0] for user in actors]
    check()
