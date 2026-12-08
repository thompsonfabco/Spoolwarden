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

from spoolwarden import cli, event_kinds, events
from spoolwarden.enterprise import siem
from spoolwarden.enterprise.store import admin_ops, event_import
from spoolwarden.enterprise.store.repos import events as events_repo


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _dba_append_owner_event(dba, kind: str, data: dict[str, str]) -> int:
    """Append a chained owner event the way the owner's import and retention do (direct insert, chain head moved)."""
    names = sorted(data)
    vals = [data[n] for n in names]
    at = _now()
    with dba.cursor() as cur:
        cur.execute("SELECT last_id, chain_hash FROM audit.chain_head")
        last_id, head_hash = cur.fetchone()
        nid = int(last_id) + 1
        cur.execute(
            "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, 'warn', ARRAY['hub','audit',''], "
            "ARRAY['hub','',''], NULL, NULL, %s, %s))",
            (bytes(head_hash), nid, at, kind, names, vals),
        )
        new_hash = bytes(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
            "actor_type, actor_id, actor_name, security, value_names, value_values, chain_version, prev_hash, hash) "
            "VALUES (%s, %s, %s, %s, 'warn', 'hub', 'audit', '', 'hub', '', '', true, %s, %s, 2, %s, %s)",
            (nid, at, at, kind, names, vals, bytes(head_hash), new_hash),
        )
        cur.execute("UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s",
                    (nid, nid, new_hash))
    return nid


def _dba_append_merge(dba, data: dict[str, str]) -> int:
    return _dba_append_owner_event(dba, "audit.chain_merge", data)


_OLD_PART = "audit.event_y2024m01"      # a monthly partition long past the 365-day retention floor


def _prune_record(dba, below_id: int, anchor_hex: str) -> None:
    """What a database tamperer can write to fake a prune: a `prune_log` row and the chain head's prune fields."""
    with dba.cursor() as cur:
        cur.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                    "VALUES (%s, %s, %s, %s, 365)", (_OLD_PART, below_id, bytes.fromhex(anchor_hex), below_id))
        cur.execute("UPDATE audit.chain_head SET pruned_below = %s, pruned_anchor_hash = %s",
                    (below_id, bytes.fromhex(anchor_hex)))


def _honest_prune(dba, below_id: int, anchor_hex: str) -> None:
    """The retention job's steps for ids 1 to `below_id`: rows removed, prune_log and chain head, chained
    `audit.pruned`."""
    dba.execute("DELETE FROM audit.event WHERE id <= %s", (below_id,))
    _prune_record(dba, below_id, anchor_hex)
    _dba_append_owner_event(dba, "audit.pruned", {"anchor_hash": anchor_hex, "below_id": str(below_id),
                                                  "keep_days": "365", "partition": _OLD_PART,
                                                  "removed": str(below_id)})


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
    for spelling in ("CLI", "cli ", "Cli", " cli"):
        _refused(svc, "22023", "auth.login", actor=(spelling, "0", "root"))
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
    _refused(svc, "22023", "extension.presets.export_failed", condition=("print-paused:p1", "raised"))
    _refused(svc, "22023", "enterprise.admin_login_lost", condition=("admin-login-lost", "raised"))
    assert _append(svc, "storage.low", condition=("storage-low", "raised")) is not None

    with pg_role_conn("sw_owner") as conn, conn.cursor() as cur:
        cur.execute("SELECT key FROM audit.condition ORDER BY key")
        assert [r[0] for r in cur.fetchall()] == ["print-paused:p1", "storage-low"]
        cur.execute("SELECT name, condition, condition_base FROM audit.kind")
        db = {n: (c, b) for n, c, b in cur.fetchall()}
    catalogue = event_kinds.KINDS | event_kinds.contributed_kinds()
    assert db == {name: (kind.condition, kind.base) for name, kind in catalogue.items()}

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
    oldest rows fails, also with a prune_log row and the chain head's prune fields written to match (a fake prune);
    a prune with its chained audit.pruned event is accepted, with an anchor it removed."""
    from spoolwarden.enterprise.auth import helper_client

    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    res = admin_ops.audit_verify(helper_store=pg_store["helper"])
    assert res.ok and res.count == 5 and (res.first_id, res.last_id) == (1, 5) and res.anchors == 0

    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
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

    _prune_record(dba, 2, h[2][1])
    # the SIEM's times: anchor 2 received long before the prune (its partition past retention), anchor 4 recently
    pruned = [{"head_id": 2, "head_hash": h[2][1], "at": "2024-01-15T00:00:00Z"},
              {"head_id": 4, "head_hash": h[4][1], "at": _iso(_now() - timedelta(hours=2))}]
    fake = admin_ops.audit_verify(anchors=pruned, helper_store=pg_store["helper"])
    assert not fake.ok and fake.prune_log_unmatched == 1

    p_id = _dba_append_owner_event(dba, "audit.pruned", {"anchor_hash": h[2][1], "below_id": "2",
                                                         "keep_days": "365", "partition": _OLD_PART, "removed": "2"})
    # anchor 2 is gone: only a prune the SIEM was told of (an anchor at or after its event) accounts for it
    assert not admin_ops.audit_verify(anchors=pruned, helper_store=pg_store["helper"]).ok
    p_hash = _hashes(pg_role_conn)[p_id][1]
    told = [*pruned, {"head_id": p_id, "head_hash": p_hash, "at": _iso(_now())}]
    res = admin_ops.audit_verify(anchors=told, helper_store=pg_store["helper"])
    assert res.ok and res.start_proven
    # the same through the command, as the SIEM forwarded them (siem.anchor events with their time)
    fwd = tmp_path / "siem-anchors.jsonl"
    fwd.write_text("".join(json.dumps({"kind": "siem.anchor", "at": a["at"],
                                       "data": {"head_id": str(a["head_id"]), "head_hash": a["head_hash"]}}) + "\n"
                           for a in told), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["enterprise", "audit", "verify", "--anchors", str(fwd)]) == 0
    assert "UNPROVEN" not in capsys.readouterr().err
    # without anchors: exit 0 for a consistent chain, with the stated warning
    assert cli.main(["enterprise", "audit", "verify"]) == 0
    assert "start of the chain is UNPROVEN" in capsys.readouterr().err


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
    assert res.ok and res.count == 3 and res.pruned_below == 1          # the two events and their audit.pruned


@pytest.mark.parametrize("planted", ["prune_log", "chain_head"])
@pytest.mark.parametrize("tamper", ["altered", "deleted"])
def test_a_start_hash_the_database_names_is_no_merge_base(pg_store, pg_role_conn, monkeypatch, capsys, tmp_path,
                                                          tamper, planted):
    """A's proof plus one more write: row 4's `prev_hash` planted as a prune anchor (prune_log or the chain head),
    then a merge naming it as its base. The whole-trail command must still fail, with the SIEM's anchors."""
    from spoolwarden.enterprise.auth import helper_client

    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    anchors = [{"head_id": i, "head_hash": h[i][1]} for i in (4, 5)]
    dba = _dba(pg_role_conn)
    if tamper == "altered":
        db_head = _dba_rewrite_subject(dba, 3)
    else:
        dba.execute("DELETE FROM audit.event WHERE id = 3")
        db_head = h[2][1]
    base = h[4][0]
    with dba.cursor() as cur:
        if planted == "prune_log":
            cur.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                        "VALUES ('audit.event_test', 0, %s, 0, 365)", (bytes.fromhex(base),))
        else:
            cur.execute("UPDATE audit.chain_head SET pruned_anchor_hash = %s", (bytes.fromhex(base),))
    _dba_append_merge(dba, {"db_head_hash": db_head, "file_base_hash": base, "file_base_id": "0",
                            "file_head_hash": h[5][1]})

    assert not admin_ops.audit_verify(anchors=anchors, helper_store=pg_store["helper"]).ok
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    path = tmp_path / "anchors.json"
    path.write_text(json.dumps(anchors), encoding="utf-8")
    assert cli.main(["enterprise", "audit", "verify", "--anchors", str(path)]) == 1


def test_honest_merges_verify_after_a_partial_export_and_a_prune(pg_store, pg_role_conn, tmp_path):
    """An import merge based on the db-high note at id 2 (file branch 10003 and 10004, merge 10005) verifies on the
    whole trail, on an export that starts after the note, and after a prune with its chained audit.pruned event
    removed the note."""
    import xml.etree.ElementTree as ET

    ev_dir = tmp_path / "events-merge"
    fstore = events.EventStore(ev_dir)
    svc = _svc(pg_role_conn)
    for i in (1, 2):
        assert _append(svc, "auth.denied", subject=("hub", f"e{i}", "")) == i
    h = _hashes(pg_role_conn)
    fstore.write_note(events_repo.DB_HIGH_NOTE,
                      ET.Element("db-high", {"version": "1", "id": "2", "chain-id": "2", "hash": h[2][1]}))
    for i in (3, 4, 5):
        assert _append(svc, "auth.denied", subject=("hub", f"e{i}", "")) == i
    assert event_import.carry_to_files(conn=None, events_dir=ev_dir) == 2 + event_import.UNREACHABLE_CARRY_MARGIN
    fstore.write("auth.login", {"type": "hub", "id": "u1"}, {"type": "hub"}, {"method": "local"}, now=_now())
    fstore.write("auth.logout", {"type": "hub", "id": "u1"}, {"type": "hub"}, {"surface": "hub"}, now=_now())
    with pg_role_conn("sw_owner") as owner_conn:
        assert event_import.import_from_files(owner_conn, events_dir=ev_dir) == 2
    assert any(e["kind"] == "audit.chain_merge" for e in _export(pg_store).events)

    assert admin_ops.audit_verify(helper_store=pg_store["helper"]).ok
    assert siem.verify_chain(_export(pg_store, since_id=2).events)

    h = _hashes(pg_role_conn)
    _honest_prune(_dba(pg_role_conn), 3, h[3][1])
    assert admin_ops.audit_verify(helper_store=pg_store["helper"]).ok


def test_a_security_event_with_its_hash_taken_off_fails(pg_store, pg_role_conn):
    """The newest security event turned into an unhashed one (and the chain head moved back): the command fails."""
    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    dba = _dba(pg_role_conn)
    dba.execute("UPDATE audit.event SET security = false, prev_hash = NULL, hash = NULL WHERE id = 5")
    dba.execute("UPDATE audit.chain_head SET chain_id = 4, chain_hash = %s", (bytes.fromhex(h[4][1]),))
    assert not admin_ops.audit_verify(helper_store=pg_store["helper"]).ok


@pytest.mark.parametrize("with_anchors", [False, True])
@pytest.mark.parametrize("k", [2, 3])
def test_the_chain_head_is_no_start_for_the_chain(pg_store, pg_role_conn, k, with_anchors):
    """Deleting ids 1 to k and setting the chain head to row k (no prune record, no audit.pruned) must fail, with and
    without the SIEM's anchors: the chain head is written by the database alone."""
    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    dba = _dba(pg_role_conn)
    dba.execute("DELETE FROM audit.event WHERE id <= %s", (k,))
    dba.execute("UPDATE audit.chain_head SET chain_id = %s, chain_hash = %s", (k, bytes.fromhex(h[k][1])))
    anchors = [{"head_id": i, "head_hash": h[i][1]} for i in (4, 5)] if with_anchors else []
    assert not admin_ops.audit_verify(anchors=anchors, helper_store=pg_store["helper"]).ok


@pytest.mark.parametrize("partition, with_anchors", [(_OLD_PART, True), ("audit.event_y2026m11", False)])
def test_a_forged_prune_does_not_remove_anchored_or_recent_events(pg_store, pg_role_conn, partition, with_anchors):
    """Ids 1 to 4 deleted (2 and 4 anchored at the SIEM), with a prune_log row and a forged chained audit.pruned dated
    now: a prune appended after the anchors cannot remove anchored ids, and a prune of a partition younger than the
    retention floor is no prune."""
    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    dba = _dba(pg_role_conn)
    dba.execute("DELETE FROM audit.event WHERE id <= 4")
    with dba.cursor() as cur:
        cur.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                    "VALUES (%s, 4, %s, 4, 365)", (partition, bytes.fromhex(h[4][1])))
    _dba_append_owner_event(dba, "audit.pruned", {"anchor_hash": h[4][1], "below_id": "4", "keep_days": "365",
                                                  "partition": partition, "removed": "4"})
    anchors = [{"head_id": i, "head_hash": h[i][1]} for i in (2, 4, 5)] if with_anchors else []
    res = admin_ops.audit_verify(anchors=anchors, helper_store=pg_store["helper"])
    assert not res.ok and res.prune_log_unmatched == 0


@pytest.mark.parametrize("with_prune_log", [False, True])
@pytest.mark.parametrize("partition, dated", [(_OLD_PART, None), ("audit.event_y2001m01", "2003-01-01T00:00:00Z")])
def test_a_forged_prune_anchored_by_the_next_heartbeat_removes_nothing(pg_store, pg_role_conn, partition, dated,
                                                                       with_prune_log):
    """Ids 1 to 4 deleted (2 and 4 anchored at the SIEM within retention), a forged chained audit.pruned naming an old
    partition (dated now, or dated 2003 after events of today), then the service's next heartbeat anchors the forged
    prune: the SIEM's own times show the anchored events were not past retention, so the prune removes nothing."""
    svc = _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    recent = _iso(_now() - timedelta(hours=1))
    anchors = [{"head_id": i, "head_hash": h[i][1], "at": recent} for i in (2, 4, 5)]
    dba = _dba(pg_role_conn)
    dba.execute("DELETE FROM audit.event WHERE id <= 4")
    if with_prune_log:
        with dba.cursor() as cur:
            cur.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                        "VALUES (%s, 4, %s, 4, 365)", (partition, bytes.fromhex(h[4][1])))
    p_id = _dba_append_owner_event(dba, "audit.pruned", {"anchor_hash": h[4][1], "below_id": "4", "keep_days": "365",
                                                         "partition": partition, "removed": "4"})
    if dated:
        # the event's own time, rewritten with its hash (the tamperer writes both)
        with dba.cursor() as cur:
            cur.execute("UPDATE audit.event SET at = %s, hash = sha256(prev_hash || audit.payload_v2(id, %s::timestamptz, "
                        "kind, severity, ARRAY[subject_type, subject_id, subject_name], "
                        "ARRAY[actor_type, actor_id, actor_name], NULL, undo_of, value_names, value_values)) "
                        "WHERE id = %s RETURNING hash", (dated, dated, p_id))
            new_hash = bytes(cur.fetchone()[0])
            cur.execute("UPDATE audit.chain_head SET chain_hash = %s", (new_hash,))
    heartbeat_id = _append(svc, "siem.anchor", severity="info")       # normal traffic goes on; the heartbeat follows
    heartbeat = {"head_id": heartbeat_id, "head_hash": _hashes(pg_role_conn)[heartbeat_id][1], "at": _iso(_now())}
    res = admin_ops.audit_verify(anchors=[*anchors, heartbeat], helper_store=pg_store["helper"])
    assert not res.ok


@pytest.mark.parametrize("with_anchors", [True, False])
def test_an_imported_file_record_cannot_wipe_the_trail(pg_store, pg_role_conn, monkeypatch, capsys, with_anchors):
    """Every row deleted and one forged `events-files` audit.pruned written after the zero hash: with the SIEM's
    anchors (plus a heartbeat that anchors the forged record) it fails; without anchors the command says the start is
    unproven."""
    from spoolwarden.enterprise.auth import helper_client

    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    dba = _dba(pg_role_conn)
    dba.execute("DELETE FROM audit.event")
    dba.execute("UPDATE audit.chain_head SET chain_id = 0, chain_hash = %s", (bytes(32),))
    f_id = _dba_append_owner_event(dba, "audit.pruned", {"anchor_hash": h[5][1], "below_id": "5", "keep_days": "0",
                                                         "partition": "events-files", "removed": "0"})
    if with_anchors:
        recent = _iso(_now() - timedelta(hours=1))
        anchors = [{"head_id": i, "head_hash": h[i][1], "at": recent} for i in (2, 4, 5)]
        anchors.append({"head_id": f_id, "head_hash": _hashes(pg_role_conn)[f_id][1], "at": _iso(_now())})
        assert not admin_ops.audit_verify(anchors=anchors, helper_store=pg_store["helper"]).ok
    else:
        res = admin_ops.audit_verify(helper_store=pg_store["helper"])
        assert not res.start_proven
        monkeypatch.setattr(cli.context, "_is_root", lambda: True)
        monkeypatch.setattr(helper_client, "root_process", lambda: True)
        capsys.readouterr()
        cli.main(["enterprise", "audit", "verify"])
        assert "start of the chain is UNPROVEN" in capsys.readouterr().err


@pytest.mark.parametrize("planted", ["at+400d", "at+1d", "received_at"])
def test_a_planted_future_anchor_time_removes_nothing(pg_store, pg_role_conn, monkeypatch, capsys, tmp_path, planted):
    """Ids 1 to 4 deleted (2 and 4 anchored an hour ago), a forged audit.pruned, and a chained siem.anchor row the
    database writer planted for it with `at` 400 days ahead, which the forwarder sends as stored: the planted time is
    unusable, so the prune removes nothing. Controls: the same at only one day ahead, and the SIEM's own received_at."""
    from spoolwarden.enterprise.auth import helper_client

    _five_events(pg_role_conn)
    h = _hashes(pg_role_conn)
    recent = _iso(_now() - timedelta(hours=1))
    dba = _dba(pg_role_conn)
    dba.execute("DELETE FROM audit.event WHERE id <= 4")
    p_id = _dba_append_owner_event(dba, "audit.pruned", {"anchor_hash": h[4][1], "below_id": "4", "keep_days": "365",
                                                         "partition": "audit.event_y2020m01", "removed": "4"})
    p_hash = _hashes(pg_role_conn)[p_id][1]
    _dba_append_owner_event(dba, "siem.anchor", {"head_hash": p_hash, "head_id": str(p_id)})
    future = _iso(_now() + timedelta(days=400 if planted == "at+400d" else 1))
    forwarded = [{"kind": "siem.anchor", "at": recent, "data": {"head_id": str(i), "head_hash": h[i][1]}}
                 for i in (2, 4, 5)]
    planted_ev = {"kind": "siem.anchor", "at": future, "data": {"head_id": str(p_id), "head_hash": p_hash}}
    if planted == "received_at":
        planted_ev["received_at"] = _iso(_now())
    forwarded.append(planted_ev)
    path = tmp_path / "siem-anchors.jsonl"
    path.write_text("".join(json.dumps(ev) + "\n" for ev in forwarded), encoding="utf-8")

    assert not admin_ops.audit_verify(anchors=admin_ops.read_anchors_file(path), helper_store=pg_store["helper"]).ok
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    assert cli.main(["enterprise", "audit", "verify", "--anchors", str(path)]) == 1
