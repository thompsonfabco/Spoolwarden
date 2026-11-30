"""The audit trail's writers and its verifier (PostgreSQL): who may append which kind and actor, which conditions a
kind owns, value names and times the chain can hash, spool ids per writer, exports that verify, and the
`enterprise audit verify` command that ties the chain to its start and to the SIEM's anchors."""
from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from filament_kit import cli, event_kinds, events
from filament_kit.enterprise import siem
from filament_kit.enterprise.store import admin_ops, event_import
from filament_kit.enterprise.store.repos import events as events_repo


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _svc(pg_role_conn):
    return pg_role_conn("sw_service_w", autocommit=True)


def _append(conn, kind, *, severity="warn", subject=("hub", "e", ""), actor=("hub", "", ""), condition=None,
            names=(), values=(), at=None, spool_id=None):
    """`api.event_append` called as the connection's role, with no context (what a compromised service can do)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT api.event_append(coalesce(%s::timestamptz, now()), %s, %s, %s, %s, %s, NULL, %s, %s, %s)",
            (at, kind, severity, list(subject), list(actor), list(condition) if condition else None,
             list(names), list(values), spool_id),
        )
        return cur.fetchone()[0]


def _refused(conn, sqlstate, kind, **kw):
    with pytest.raises(Exception) as excinfo:
        _append(conn, kind, **kw)
    assert getattr(excinfo.value, "sqlstate", None) == sqlstate, excinfo.value


def _dba(pg_role_conn):
    """A superuser session that bypasses the append-only triggers: the database-level tamperer of design 13.3."""
    conn = pg_role_conn("postgres", autocommit=True)
    conn.execute("SET session_replication_role = replica")
    return conn


def _hashes(pg_role_conn) -> dict[int, tuple[str, str]]:
    with pg_role_conn("postgres", autocommit=True).cursor() as cur:
        cur.execute("SELECT id, prev_hash, hash FROM audit.event WHERE security ORDER BY id")
        return {int(i): (bytes(p).hex(), bytes(h).hex()) for i, p, h in cur.fetchall()}


def _dba_rewrite_subject(dba, event_id: int) -> str:
    """Change one event's subject and recompute its own hash, as A's proof does."""
    with dba.cursor() as cur:
        cur.execute(
            "UPDATE audit.event SET subject_name = 'forged', hash = sha256(prev_hash || audit.payload_v2("
            "id, at, kind, severity, ARRAY[subject_type, subject_id, 'forged'], "
            "ARRAY[actor_type, actor_id, actor_name], "
            "CASE WHEN condition_key IS NOT NULL THEN ARRAY[condition_key, condition_state] END, "
            "undo_of, value_names, value_values)) WHERE id = %s RETURNING hash",
            (event_id,),
        )
        return bytes(cur.fetchone()[0]).hex()


def _dba_append_merge(dba, data: dict[str, str]) -> int:
    """Append a chained `audit.chain_merge` the way the owner's import does (direct insert, chain head moved)."""
    names = sorted(data)
    vals = [data[n] for n in names]
    at = _now()
    with dba.cursor() as cur:
        cur.execute("SELECT last_id, chain_hash FROM audit.chain_head")
        last_id, head_hash = cur.fetchone()
        nid = int(last_id) + 1
        cur.execute(
            "SELECT sha256(%s || audit.payload_v2(%s, %s, 'audit.chain_merge', 'warn', ARRAY['hub','audit',''], "
            "ARRAY['hub','',''], NULL, NULL, %s, %s))",
            (bytes(head_hash), nid, at, names, vals),
        )
        new_hash = bytes(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
            "actor_type, actor_id, actor_name, security, value_names, value_values, chain_version, prev_hash, hash) "
            "VALUES (%s, %s, %s, 'audit.chain_merge', 'warn', 'hub', 'audit', '', 'hub', '', '', true, %s, %s, 2, "
            "%s, %s)",
            (nid, at, at, names, vals, bytes(head_hash), new_hash),
        )
        cur.execute("UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s",
                    (nid, nid, new_hash))
    return nid


def _export(pg_store, since_id=0, fmt="jsonl"):
    return admin_ops.audit_export(fmt=fmt, since_id=since_id, security_only=True, helper_store=pg_store["helper"])


def _five_events(pg_role_conn):
    svc = _svc(pg_role_conn)
    for i in range(1, 6):
        assert _append(svc, "auth.denied", subject=("hub", f"e{i}", "")) == i
    return svc


# ---------------------------------------------------------------- the chain merge (forged by a database tamperer)

@pytest.mark.parametrize("tamper", ["altered", "deleted"])
def test_forged_chain_merge_hides_an_altered_security_event(pg_store, pg_role_conn, tamper):
    """A's proof (altered row) and B's (deleted row): after a database-level edit, one appended `audit.chain_merge`
    naming a base below the export must not make the export verify against the SIEM's anchors; the service cannot
    append the merge at all, and the full-trail command finds the edit too."""
    svc = _five_events(pg_role_conn)
    anchors = [{"head_id": e["id"], "head_hash": e["entry_hash"]}
               for e in _export(pg_store, since_id=1).events if e["id"] in (4, 5)]
    assert len(anchors) == 2
    before = _hashes(pg_role_conn)

    dba = _dba(pg_role_conn)
    if tamper == "altered":
        db_head = _dba_rewrite_subject(dba, 3)
    else:
        dba.execute("DELETE FROM audit.event WHERE id = 3")
        db_head = before[2][1]
    assert not siem.verify_chain(_export(pg_store, since_id=1).events, anchors)

    merge = {"db_head_hash": db_head, "file_base_hash": before[4][0], "file_base_id": "1",
             "file_head_hash": before[5][1]}
    # the tamperer writes the merge; the verifier must still refuse a base it cannot see
    _dba_append_merge(dba, merge)
    assert not siem.verify_chain(_export(pg_store, since_id=1).events, anchors)
    # and the service may not append the owner's kind at all
    _refused(svc, "42501", "audit.chain_merge", names=sorted(merge), values=[merge[k] for k in sorted(merge)])
    assert not admin_ops.audit_verify(anchors=anchors, helper_store=pg_store["helper"]).ok


# ---------------------------------------------------------------- writers and attribution

def test_kinds_and_actors_are_bound_to_the_writer_role(pg_store, pg_role_conn):
    """The owner's kinds are never appended through the API; root's kinds and the command line's actor only by the
    root helper; the writer role is exported with every event."""
    svc = _svc(pg_role_conn)
    for kind in ("audit.chain_merge", "audit.pruned", "audit.restored", "enterprise.context_key_rotated",
                 "enterprise.db_upgraded", "enterprise.db_drill", "enterprise.break_glass"):
        _refused(svc, "42501", kind)
    _refused(svc, "42501", "auth.login", actor=("cli", "0", "root"))
    svc_id = _append(svc, "auth.login", actor=("hub", "", ""))

    with pg_store["helper"].write.helper() as tx:
        helper_id = events_repo.append_via_api(
            tx, at=_now(), kind="enterprise.db_drill", severity="ok", subject=("hub", "enterprise", ""),
            actor=("cli", "0", "root"), data={"ok": "true"},
        )
    with pytest.raises(Exception) as excinfo:
        with pg_store["helper"].write.helper() as tx:
            events_repo.append_via_api(tx, at=_now(), kind="audit.chain_merge", severity="warn",
                                       subject=("hub", "audit", ""), actor=("hub", "", ""))
    assert getattr(excinfo.value, "sqlstate", None) == "42501"

    by_id = {e["id"]: e for e in _export(pg_store).events}
    assert by_id[svc_id]["written_by"] == "sw_service_w"
    assert by_id[helper_id]["written_by"] not in ("", "sw_service_w")
    assert by_id[helper_id]["actor"]["type"] == "cli"


def test_a_kind_raises_or_clears_only_its_own_condition(pg_store, pg_role_conn):
    """A kind raises or clears only conditions of its own base, in its own direction; security kinds carry none.
    The database's catalogue matches event_kinds.py."""
    svc = _svc(pg_role_conn)
    assert _append(svc, "print.paused", condition=("print-paused:p1", "raised")) is not None
    _refused(svc, "22023", "spool.ok", condition=("print-paused:p1", "cleared"))
    _refused(svc, "22023", "print.paused", condition=("print-paused:p1", "cleared"))
    _refused(svc, "22023", "print.paused", condition=("print-pausedx", "raised"))
    _refused(svc, "22023", "auth.denied", condition=("print-paused:p1", "cleared"))
    _refused(svc, "22023", "enterprise.admin_login_lost", condition=("admin-login-lost", "raised"))
    assert _append(svc, "storage.low", condition=("storage-low", "raised")) is not None

    with pg_role_conn("sw_owner") as conn, conn.cursor() as cur:
        cur.execute("SELECT key FROM audit.condition ORDER BY key")
        assert [r[0] for r in cur.fetchall()] == ["print-paused:p1", "storage-low"]
        cur.execute("SELECT name, condition, condition_base FROM audit.kind")
        db = {n: (c, b) for n, c, b in cur.fetchall()}
    assert db == {k.name: (k.condition, k.base) for k in event_kinds.KINDS.values()}

    assert _append(svc, "condition.cleared", condition=("print-paused:p1", "cleared"),
                   names=["key"], values=["print-paused:p1"]) is not None
    with pg_role_conn("sw_owner") as conn, conn.cursor() as cur:
        cur.execute("SELECT key FROM audit.condition")
        assert [r[0] for r in cur.fetchall()] == ["storage-low"]


# ---------------------------------------------------------------- what the chain hashes

def test_duplicate_value_names_break_verification(pg_store, pg_role_conn):
    """A's proof: a duplicated value name is refused, so an honest chain always verifies; the event time is
    bounded."""
    svc = _svc(pg_role_conn)
    assert _append(svc, "auth.denied", names=["method"], values=["x"]) == 1
    with pytest.raises(Exception) as excinfo:
        _append(svc, "auth.denied", names=["a", "a"], values=["1", "2"])
    assert getattr(excinfo.value, "sqlstate", None) == "23514"
    assert _append(svc, "auth.denied", names=["method"], values=["y"]) == 2
    assert siem.verify_chain(_export(pg_store).events)

    _refused(svc, "22023", "auth.denied", at=datetime(1999, 12, 31, tzinfo=timezone.utc))
    _refused(svc, "22023", "auth.denied", at=_now() + timedelta(days=2))
    assert _append(svc, "auth.denied", at=_now() + timedelta(hours=1)) == 3
    assert admin_ops.audit_verify(helper_store=pg_store["helper"]).ok


def test_spool_ids_are_per_writer(pg_store, pg_role_conn):
    """A spool id the service claims first does not drop root's spooled event with the same id."""
    sid = uuid.uuid4()
    svc = _svc(pg_role_conn)
    assert _append(svc, "auth.denied", spool_id=sid) is not None
    assert _append(svc, "auth.denied", spool_id=sid) is None
    for expected_new in (True, False):
        with pg_store["helper"].write.helper() as tx:
            got = events_repo.append_via_api(tx, at=_now(), kind="enterprise.break_glass", severity="warn",
                                             subject=("hub", "break_glass", ""), actor=("cli", "0", "root"),
                                             data={"state": "on"}, spool_id=sid)
        assert (got is not None) is expected_new


def test_csv_export_of_database_events_verifies(pg_store):
    """Whole-second events: the CSV and JSON lines exports verify as written."""
    with pg_store["service"].write.task("maintenance") as tx:
        for i in range(3):
            events_repo.append_via_api(tx, at=_now() - timedelta(minutes=3 - i), kind="auth.login",
                                       severity="info", subject=("hub", f"u{i}", f"User {i}"),
                                       actor=("hub", "", ""), data={"method": "local", "surface": "hub"})
    rows = list(csv.DictReader(io.StringIO(_export(pg_store, fmt="csv").text)))
    assert len(rows) == 3
    assert siem.verify_chain(rows)
    assert all(".000000Z" not in r["at"] for r in rows)
    assert siem.verify_chain(_export(pg_store).events)


# ---------------------------------------------------------------- the verify command and the chain start

def test_audit_verify_command_checks_the_chain_start_and_anchors(pg_store, pg_role_conn, monkeypatch, capsys,
                                                                  tmp_path):
    """`enterprise audit verify`: an honest trail verifies with the SIEM's anchors; a wrong anchor fails; deleting the
    oldest rows without a prune entry fails; a recorded prune is accepted, with anchors it removed."""
    from filament_kit.enterprise.auth import helper_client

    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    res = admin_ops.audit_verify(helper_store=pg_store["helper"])
    assert res.ok and res.count == 5 and (res.first_id, res.last_id) == (1, 5) and res.anchors == 1

    monkeypatch.setattr(cli, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    good = tmp_path / "anchors.jsonl"
    good.write_text(json.dumps({"kind": "siem.anchor", "data": {"head_id": "4", "head_hash": h[4][1]}}) + "\n",
                    encoding="utf-8")
    assert cli.main(["enterprise", "audit", "verify", "--anchors", str(good)]) == 0
    assert "Audit chain verified: 5 chained event(s)" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"head_id": 4, "head_hash": h[3][1]}]), encoding="utf-8")
    assert cli.main(["enterprise", "audit", "verify", "--anchors", str(bad)]) == 1
    assert "FAILED" in capsys.readouterr().err

    dba = _dba(pg_role_conn)
    dba.execute("DELETE FROM audit.event WHERE id IN (1, 2)")
    assert not admin_ops.audit_verify(helper_store=pg_store["helper"]).ok
    # a partial export (no start given) still verifies on its own
    assert siem.verify_chain(_export(pg_store).events)

    with dba.cursor() as cur:
        cur.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                    "VALUES ('audit.event_test', 2, %s, 2, 365)", (bytes.fromhex(h[2][1]),))
        cur.execute("UPDATE audit.chain_head SET pruned_below = 2, pruned_anchor_hash = %s",
                    (bytes.fromhex(h[2][1]),))
    pruned = [{"head_id": 2, "head_hash": h[2][1]}, {"head_id": 4, "head_hash": h[4][1]}]
    assert admin_ops.audit_verify(anchors=pruned, helper_store=pg_store["helper"]).ok
    assert cli.main(["enterprise", "audit", "verify", "--anchors", str(good)]) == 0


def test_audit_verify_accepts_an_imported_file_trail_whose_start_was_pruned(pg_store, pg_role_conn, tmp_path):
    """First enable of a file trail whose oldest month was pruned: the import records the hash the trail starts from,
    so the verify command accepts it."""
    ev_dir = tmp_path / "events-pruned"
    fstore = events.EventStore(ev_dir)
    t_old = datetime(2026, 8, 3, 12, 0, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    fstore.write("auth.login", {"type": "hub", "id": "u1"}, {"type": "hub"}, {"method": "local"}, now=t_old)
    fstore.write("auth.login", {"type": "hub", "id": "u2"}, {"type": "hub"}, {"method": "local"}, now=t_new)
    fstore.write("auth.logout", {"type": "hub", "id": "u2"}, {"type": "hub"}, {"surface": "hub"},
                 now=t_new + timedelta(minutes=1))
    assert fstore.prune(keep_days=30, now=t_new)

    with pg_role_conn("sw_owner") as owner_conn:
        assert event_import.import_from_files(owner_conn, events_dir=ev_dir) == 2
    res = admin_ops.audit_verify(helper_store=pg_store["helper"])
    assert res.ok and res.count == 2 and res.pruned_below == 1
