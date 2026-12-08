"""Proving tests for the PostgreSQL event store, in-DB hash chain, conditions, import/carry, and F-076."""
from __future__ import annotations

import concurrent.futures
import hashlib
import uuid
from datetime import datetime, timezone

import pytest

from spoolwarden import audit_read, config, event_kinds, event_sink, events
from spoolwarden.enterprise import siem
from spoolwarden.enterprise.store import event_import
from spoolwarden.enterprise.store.repos import events as events_repo


def _utc(year=2026, month=11, day=29, hour=12, minute=0, second=0, microsecond=0) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=timezone.utc)


def _event_record_to_verify_row(rec) -> dict:
    return {
        "id": rec.id,
        "at": rec.at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if rec.at.microsecond
        else rec.at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kind": rec.kind,
        "severity": rec.severity,
        "subject": {"type": rec.subject_type, "id": rec.subject_id, "name": rec.subject_name},
        "actor": {"type": rec.actor_type, "id": rec.actor_id, "name": rec.actor_name},
        "data": dict(rec.values),
        "condition": {"key": rec.condition_key, "state": rec.condition_state} if rec.condition_key else None,
        **({"undo_of": rec.undo_of} if rec.undo_of is not None else {}),
        "prev_hash": rec.prev_hash.hex() if rec.prev_hash is not None else events.ZERO_HASH,
        "entry_hash": rec.hash.hex() if rec.hash is not None else "",
        "chain_version": rec.chain_version,
    }


def test_audit_kind_matches_event_kinds_exactly(pg_role_conn):
    """CONTRACT.md §8.2 equality proof: DB `audit.kind` matches `event_kinds.KINDS` 1:1 (80 kinds)."""
    assert "audit." in event_kinds.SECURITY_PREFIXES
    assert len(event_kinds.KINDS) == 80
    assert event_kinds.SECURITY_KINDS | event_kinds.NON_SECURITY_KINDS == set(event_kinds.KINDS)
    assert not (event_kinds.SECURITY_KINDS & event_kinds.NON_SECURITY_KINDS)

    expected_new = {
        "auth.factor_enrolled",
        "auth.factor_revoked",
        "auth.step_up",
        "auth.passkey_cloned",
        "auth.recovery_under_phr",
        "audit.pruned",
        "audit.restored",
        "audit.spool_broken",
        "audit.chain_merge",
        "enterprise.db_state",
        "enterprise.db_drill",
        "enterprise.db_upgraded",
        "enterprise.break_glass",
        "enterprise.context_key_rotated",
    }
    assert expected_new <= event_kinds.SECURITY_KINDS

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name, security FROM audit.kind")
            db_kinds = {(str(name), bool(sec)) for name, sec in cur.fetchall()}

    py_kinds = {(k, event_kinds.is_security(k)) for k in event_kinds.catalogue_names()}
    assert db_kinds == py_kinds


def test_0004_function_ownership_grants_and_partitions(pg_role_conn):
    """Verify sw_api ownership, explicit EXECUTE grants, absence of api.condition_set and ops.partition_ensure,
    and render.ensure_partitions creating current + 3 months ahead with manifest-driven ACLs."""
    from spoolwarden.enterprise.store import render

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT n.nspname, p.proname, pg_get_userbyid(p.proowner) "
                "FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE (n.nspname = 'audit' AND p.proname IN ('_f', 'payload_v2')) "
                "   OR (n.nspname = 'api' AND p.proname IN ('kind_security', 'event_append', 'siem_target_update', 'condition_set')) "
                "   OR (n.nspname = 'ops' AND p.proname = 'partition_ensure')"
            )
            found = {(ns, fn): owner for ns, fn, owner in cur.fetchall()}

            assert ("api", "condition_set") not in found
            assert ("ops", "partition_ensure") not in found
            for key in (
                ("audit", "_f"),
                ("audit", "payload_v2"),
                ("api", "kind_security"),
                ("api", "event_append"),
                ("api", "siem_target_update"),
            ):
                assert found.get(key) == "sw_api", (key, found)

            # Verify PUBLIC has zero execute on sw_api audit functions
            for sig in (
                "audit._f(text)",
                "audit.payload_v2(bigint,timestamptz,text,text,text[],text[],text[],bigint,text[],text[])",
                "api.kind_security(text[])",
                "api.event_append(timestamptz,text,text,text[],text[],text[],bigint,text[],text[],uuid)",
                "api.siem_target_update(text,bigint,integer,integer,timestamptz,bigint,timestamptz,bigint,integer,text,bigint)",
            ):
                cur.execute("SELECT has_function_privilege('public', %s, 'EXECUTE')", (sig,))
                assert cur.fetchone()[0] is False, sig

        # Verify render.ensure_partitions creates current + 3 months ahead with manifest-driven ACLs
        render.ensure_partitions(conn)
        conn.commit()
        now_utc = datetime.now(timezone.utc)
        expected_months = []
        for offset in range(4):
            m0 = (now_utc.month - 1) + offset
            y = now_utc.year + m0 // 12
            m = (m0 % 12) + 1
            expected_months.append(f"y{y:04d}m{m:02d}")

        with conn.cursor() as cur:
            for schema_name, parent, allowed_grantees in (
                ("audit", "event", ("sw_owner", "sw_backup")),
                # backup="data" (revision 5 section 11.1 keeps service-account data): owner and backup only
                ("identity", "service_account_use", ("sw_owner", "sw_backup")),
            ):
                for suffix in expected_months:
                    part = f"{parent}_{suffix}"
                    cur.execute(
                        "SELECT c.relacl::text[] "
                        "FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = %s AND c.relname = %s",
                        (schema_name, part),
                    )
                    row = cur.fetchone()
                    assert row is not None, f"missing partition {schema_name}.{part}"
                    acl = row[0] or []
                    for entry in acl:
                        grantee = entry.split("=", 1)[0]
                        assert grantee in allowed_grantees, (schema_name, part, acl)


def test_event_append_gapless_parallel_chain(pg_store):
    """Concurrent appends under audit.chain_head FOR UPDATE produce gapless IDs and a valid v2 hash chain."""
    svc = pg_store["service"]

    def worker(idx: int) -> list[int]:
        ids = []
        for j in range(5):
            with svc.write.task("maintenance") as tx:
                eid = events_repo.append_via_api(
                    tx,
                    at=_utc(second=(idx * 5 + j) % 60),
                    kind="auth.login",
                    severity="info",
                    subject=("hub", f"u{idx}", f"User {idx}"),
                    actor=("user", f"usr_{idx:016x}", f"User {idx}"),
                    data={"method": "local", "surface": "hub", "ip": "192.0.2.10"},
                )
                assert eid is not None
                ids.append(eid)
        return ids

    all_ids: list[int] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for batch in pool.map(worker, range(8)):
            all_ids.extend(batch)

    assert sorted(all_ids) == list(range(1, 41))

    with svc.read.task("siem", consistency="fresh") as tx:
        recs = events_repo.read(tx, since_id=0, limit=100, order="asc")
        head = events_repo.chain_head(tx)

    assert len(recs) == 40
    assert [r.id for r in recs] == list(range(1, 41))
    assert all(r.security and r.chain_version == 2 and r.hash is not None for r in recs)
    assert head.last_id == 40
    assert head.chain_id == 40
    assert head.chain_hash == recs[-1].hash

    verify_rows = [_event_record_to_verify_row(r) for r in recs]
    assert siem.verify_chain(verify_rows, anchors=[{"head_id": 40, "head_hash": head.chain_hash.hex()}])


def test_event_append_condition_raised_and_cleared_copy(pg_store, pg_role_conn):
    """Plan Review 2 change 2 & R5-03: api.event_append handles 'raised'/'cleared' directly and rejects 'raises'/'clears'."""
    svc = pg_store["service"]

    # Reject wrong kind-attribute words ('raises' / 'clears')
    with pytest.raises(Exception):
        with svc.write.task("maintenance") as tx:
            events_repo.append_via_api(
                tx,
                at=_utc(),
                kind="print.paused",
                severity="warn",
                subject=("printer", "p-1", "Voron"),
                actor=("hub", "", ""),
                condition=("print-paused:p-1", "raises"),  # type: ignore[arg-type]
                data={"job": "benchy.gcode"},
            )

    # Also prove raw SQL api.event_append rejects 'raises'
    with pg_role_conn("sw_service_w") as conn:
        with pytest.raises(Exception):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT api.event_append(%s, 'print.paused', 'warn', %s, %s, %s, NULL, %s, %s, NULL)",
                    (_utc(), ["printer", "p-1", "Voron"], ["hub", "", ""], ["print-paused:p-1", "raises"], ["job"], ["a"]),
                )
        conn.rollback()

    # Raise condition -> copied into audit.condition
    with svc.write.task("maintenance") as tx:
        id1 = events_repo.append_via_api(
            tx,
            at=_utc(minute=1),
            kind="print.paused",
            severity="warn",
            subject=("printer", "p-1", "Voron"),
            actor=("hub", "", ""),
            condition=("print-paused:p-1", "raised"),
            data={"job": "benchy.gcode", "percent": "42"},
        )
    assert id1 == 1

    with svc.read.task("siem", consistency="fresh") as tx:
        conds = events_repo.conditions(tx)
    assert len(conds) == 1
    assert conds[0].key == "print-paused:p-1"
    assert conds[0].state == "raised"
    assert conds[0].event_id == id1
    assert conds[0].event_kind == "print.paused"
    assert conds[0].subject_id == "p-1"
    assert conds[0].values == {"job": "benchy.gcode", "percent": "42"}

    # Newer raise replaces the stored copy
    with svc.write.task("maintenance") as tx:
        id2 = events_repo.append_via_api(
            tx,
            at=_utc(minute=2),
            kind="print.runout",
            severity="warn",
            subject=("printer", "p-1", "Voron"),
            actor=("hub", "", ""),
            condition=("print-paused:p-1", "raised"),
            data={"job": "benchy.gcode", "slot": "A1"},
        )
    assert id2 == 2

    with svc.read.task("siem", consistency="fresh") as tx:
        conds = events_repo.conditions(tx)
    assert len(conds) == 1
    assert conds[0].event_id == id2
    assert conds[0].event_kind == "print.runout"
    assert conds[0].values["slot"] == "A1"

    # Clearing event deletes the row from audit.condition
    with svc.write.task("maintenance") as tx:
        id3 = events_repo.append_via_api(
            tx,
            at=_utc(minute=3),
            kind="print.finished",
            severity="ok",
            subject=("printer", "p-1", "Voron"),
            actor=("hub", "", ""),
            condition=("print-paused:p-1", "cleared"),
            data={"job": "benchy.gcode"},
        )
    assert id3 == 3

    with svc.read.task("siem", consistency="fresh") as tx:
        assert events_repo.conditions(tx) == []


def test_event_append_unknown_kind_truncation_control_chars_and_spool_id(pg_store):
    """Unknown kind is refused; subject/actor text is truncated to 1,000 chars + ellipsis; spool_id is idempotent."""
    svc = pg_store["service"]

    with pytest.raises(Exception):
        with svc.write.task("maintenance") as tx:
            events_repo.append_via_api(
                tx,
                at=_utc(),
                kind="unknown.event_kind",
                severity="info",
                subject=("hub", "", ""),
                actor=("hub", "", ""),
            )

    with pytest.raises(ValueError):
        with svc.write.task("maintenance") as tx:
            events_repo.append_via_api(
                tx,
                at=datetime(2026, 11, 29, 12, 0, 0),  # naive datetime refused
                kind="spool.moved",
                severity="info",
                subject=("spool", "1", "PLA"),
                actor=("hub", "", ""),
            )

    long_text = ("A\x00B\x1b" * 400)
    spool_uid = uuid.uuid4()
    with svc.write.task("maintenance") as tx:
        eid = events_repo.append_via_api(
            tx,
            at=_utc(),
            kind="spool.moved",
            severity="info",
            subject=("spool", long_text, long_text),
            actor=("user", long_text, long_text),
            data={"spool": "1", "after_location": "Rack\x08 2"},
            spool_id=spool_uid,
        )
    assert eid == 1

    # Duplicate spool_id is a no-op returning None
    with svc.write.task("maintenance") as tx:
        dup = events_repo.append_via_api(
            tx,
            at=_utc(),
            kind="spool.moved",
            severity="info",
            subject=("spool", "1", "PLA"),
            actor=("hub", "", ""),
            spool_id=spool_uid,
        )
    assert dup is None

    with svc.read.task("siem", consistency="fresh") as tx:
        rec = events_repo.get_by_id(tx, 1)
        head = events_repo.chain_head(tx)
        sec_map = None
    with svc.write.task("maintenance") as tx:
        sec_map = events_repo.kind_security(tx, ["auth.login", "spool.moved", "audit.chain_merge"])

    assert head.last_id == 1
    assert rec is not None
    assert len(rec.subject_id) == 1000 and rec.subject_id.endswith("...")
    assert len(rec.subject_name) == 1000 and rec.subject_name.endswith("...")
    assert len(rec.actor_id) == 1000 and rec.actor_id.endswith("...")
    assert len(rec.actor_name) == 1000 and rec.actor_name.endswith("...")
    assert "\x00" not in rec.subject_id and "\x1b" not in rec.subject_name
    assert rec.values["after_location"] == "Rack  2"
    assert sec_map == {"auth.login": True, "spool.moved": False, "audit.chain_merge": True}


def test_sql_and_python_payload_v2_vectors_byte_identical(pg_role_conn):
    """PostgreSQL `audit.payload_v2` and Python `siem.payload_v2` produce byte-identical output across vectors."""
    vectors = [
        {
            "id": 1,
            "at": _utc(2026, 11, 29, 14, 5, 9, 0),
            "kind": "auth.login",
            "severity": "info",
            "subject": {"type": "hub", "id": "boss", "name": "Boss"},
            "actor": {"type": "user", "id": "usr_0123456789abcdef", "name": "Alice"},
            "condition": None,
            "undo_of": None,
            "data": {"surface": "hub", "method": "local", "ip": "203.0.113.5"},
        },
        {
            "id": 42,
            "at": _utc(2026, 11, 29, 23, 59, 59, 654321),
            "kind": "print.paused",
            "severity": "warn",
            "subject": {"type": "printer", "id": "p-9", "name": "Prusa MK4 — café"},
            "actor": {"type": "user", "id": "usr_abcdef0123456789", "name": "Jürgen"},
            "condition": {"key": "print-paused:p-9", "state": "raised"},
            "undo_of": 41,
            "data": {"z_key": "héllo", "a_key": "val:with:colons", "m_key": ""},
        },
        {
            "id": 99,
            "at": _utc(2026, 1, 1, 0, 0, 0, 12),
            "kind": "audit.chain_merge",
            "severity": "warn",
            "subject": {"type": "hub", "id": "audit", "name": ""},
            "actor": {"type": "hub", "id": "", "name": ""},
            "condition": None,
            "undo_of": None,
            "data": {},
        },
    ]

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            for vec in vectors:
                sub = vec["subject"]
                act = vec["actor"]
                cond = vec["condition"]
                names = list(vec["data"].keys())
                vals = list(vec["data"].values())
                cur.execute(
                    "SELECT audit.payload_v2(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        vec["id"],
                        vec["at"],
                        vec["kind"],
                        vec["severity"],
                        [sub["type"], sub["id"], sub["name"]],
                        [act["type"], act["id"], act["name"]],
                        [cond["key"], cond["state"]] if cond else None,
                        vec["undo_of"],
                        names,
                        vals,
                    ),
                )
                sql_bytes = bytes(cur.fetchone()[0])
                py_bytes = siem.payload_v2(vec)
                assert sql_bytes == py_bytes, (vec["id"], sql_bytes, py_bytes)

                # Verify sha256(prev || pay) also matches
                prev_b = hashlib.sha256(b"prev-seed").digest()
                cur.execute("SELECT sha256(%s || %s)", (prev_b, sql_bytes))
                sql_hash = bytes(cur.fetchone()[0]).hex()
                assert siem.chain_hash_v2(prev_b.hex(), py_bytes) == sql_hash


def test_events_pg_dispatch_and_f076_enforcement(pg_store, monkeypatch):
    """With Enterprise enabled, events.store() uses PgEventStore and enforces F-076 on all reads."""
    config.save({"modules": {"enterprise": True}})
    assert isinstance(events.store(), events.PgEventStore)

    ev_sec = events.write("auth.login", {"type": "hub", "id": "u1"}, {"type": "user", "id": "u1"}, {"method": "local"})
    ev_non = events.write("spool.moved", {"type": "spool", "id": "7"}, {"type": "hub"}, {"spool": "7"})
    assert ev_sec.get("entry_hash") and ev_sec.get("chain_version") == 2
    assert "entry_hash" not in ev_non

    # Without audit decision -> security event hidden (F-076)
    res_plain = events.read(newest=50)
    assert [e["kind"] for e in res_plain["events"]] == ["spool.moved"]
    assert events.get(ev_sec["id"]) is None
    assert events.get(ev_non["id"]) is not None

    # With allowing audit decision -> both returned
    res_auth = events.read(newest=50, audit=audit_read.decide(None, unlocked=True))
    assert [e["kind"] for e in res_auth["events"]] == ["auth.login", "spool.moved"]
    assert events.get(ev_sec["id"], audit=audit_read.decide(None, unlocked=True)) is not None

    # Inner _events_after still rejects everything=True
    with pytest.raises(TypeError):
        events.store()._events_after(0, (), everything=True)


def test_db_high_note_throttled(pg_store, monkeypatch):
    """events/db-high.xml is written on append and throttled to at most once every 10 seconds."""
    svc = pg_store["service"]
    events_repo.reset_high_note_throttle()

    clock = [100.0]
    monkeypatch.setattr(events_repo.time, "monotonic", lambda: clock[0])

    with svc.write.task("maintenance") as tx:
        id1 = events_repo.append_via_api(
            tx, at=_utc(), kind="spool.moved", severity="info",
            subject=("spool", "1", "PLA"), actor=("hub", "", ""), data={"spool": "1"},
        )
    assert id1 == 1
    note1 = events.EventStore().read_note(events_repo.DB_HIGH_NOTE)
    assert note1 is not None and int(note1.get("id")) == 1

    # Second append within 10 s does NOT rewrite db-high.xml
    clock[0] = 105.0
    with svc.write.task("maintenance") as tx:
        id2 = events_repo.append_via_api(
            tx, at=_utc(), kind="spool.moved", severity="info",
            subject=("spool", "2", "PLA"), actor=("hub", "", ""), data={"spool": "2"},
        )
    assert id2 == 2
    note2 = events.EventStore().read_note(events_repo.DB_HIGH_NOTE)
    assert note2 is not None and int(note2.get("id")) == 1

    # After 10 s elapses, db-high.xml updates
    clock[0] = 111.0
    with svc.write.task("maintenance") as tx:
        id3 = events_repo.append_via_api(
            tx, at=_utc(), kind="spool.moved", severity="info",
            subject=("spool", "3", "PLA"), actor=("hub", "", ""), data={"spool": "3"},
        )
    assert id3 == 3
    note3 = events.EventStore().read_note(events_repo.DB_HIGH_NOTE)
    assert note3 is not None and int(note3.get("id")) == 3


def test_import_and_carry_reachable_and_unreachable_chain_merge(pg_store, pg_role_conn, tmp_path):
    """Enable import, reachable disable carry, and unreachable disable carry + audit.chain_merge all verify."""
    ev_dir = tmp_path / "events-continuity"
    fstore = events.EventStore(ev_dir)

    # 1. Pre-enable XML file events (v1 chain)
    fstore.write("auth.login", {"type": "hub", "id": "u1"}, {"type": "hub"}, {"method": "local"}, now=_utc(minute=1))
    fstore.write("spool.moved", {"type": "spool", "id": "5"}, {"type": "hub"}, {"spool": "5"}, now=_utc(minute=2))
    fstore.write("auth.logout", {"type": "hub", "id": "u1"}, {"type": "hub"}, {"surface": "hub"}, now=_utc(minute=3))

    with pg_role_conn("sw_owner") as owner_conn:
        imported = event_import.import_from_files(owner_conn, events_dir=ev_dir)
    assert imported == 3

    # 2. DB appends v2 event continuing from v1 head
    svc = pg_store["service"]
    with svc.write.task("maintenance") as tx:
        id4 = events_repo.append_via_api(
            tx, at=_utc(minute=4), kind="auth.login", severity="info",
            subject=("hub", "u2", ""), actor=("hub", "", ""), data={"method": "local"},
        )
    assert id4 == 4

    # 3. Reachable disable carry -> file continues cleanly at id 5 chained to v2 head
    with pg_role_conn("sw_owner") as owner_conn:
        carried = event_import.carry_to_files(conn=owner_conn, events_dir=ev_dir)
    assert carried == 4

    ev5 = fstore.write("auth.logout", {"type": "hub", "id": "u2"}, {"type": "hub"}, {"surface": "hub"}, now=_utc(minute=5))
    assert ev5["id"] == 5

    # Re-enable imports ONLY id > 4, linear chain (no merge needed)
    with pg_role_conn("sw_owner") as owner_conn:
        imported2 = event_import.import_from_files(owner_conn, events_dir=ev_dir)
    assert imported2 == 1

    # 4. Now simulate unreachable disable: write DB event 6 (noted in db-high.xml), then DB event 7 (not noted)
    with svc.write.task("maintenance") as tx:
        id6 = events_repo.append_via_api(
            tx, at=_utc(minute=6), kind="auth.login", severity="info",
            subject=("hub", "u3", ""), actor=("hub", "", ""), data={"method": "local"},
        )
    assert id6 == 6

    with svc.read.task("siem", consistency="fresh") as tx:
        head6 = events_repo.chain_head(tx)

    # Write db-high.xml at head 6 inside ev_dir
    import xml.etree.ElementTree as ET
    fstore.write_note(
        events_repo.DB_HIGH_NOTE,
        ET.Element("db-high", {"version": "1", "id": "6", "chain-id": "6", "hash": head6.chain_hash.hex()}),
    )

    # DB advances to event 7 before becoming unreachable
    with svc.write.task("maintenance") as tx:
        id7 = events_repo.append_via_api(
            tx, at=_utc(minute=7), kind="auth.logout", severity="info",
            subject=("hub", "u3", ""), actor=("hub", "", ""), data={"surface": "hub"},
        )
    assert id7 == 7

    # Disable with DB unreachable (conn=None): carries max(5, 6) + 10000 = 10006
    carried_unreach = event_import.carry_to_files(conn=None, events_dir=ev_dir)
    assert carried_unreach == 6 + event_import.UNREACHABLE_CARRY_MARGIN

    ev_off1 = fstore.write("auth.login", {"type": "hub", "id": "u4"}, {"type": "hub"}, {"method": "local"}, now=_utc(minute=8))
    ev_off2 = fstore.write("auth.logout", {"type": "hub", "id": "u4"}, {"type": "hub"}, {"surface": "hub"}, now=_utc(minute=9))
    assert ev_off1["id"] == 10007
    assert ev_off2["id"] == 10008

    # Re-enable: imports 10007 & 10008 and emits audit.chain_merge at 10009
    with pg_role_conn("sw_owner") as owner_conn:
        imported3 = event_import.import_from_files(owner_conn, events_dir=ev_dir)
    assert imported3 == 2

    # Subsequent DB event 10010 chains from audit.chain_merge
    with svc.write.task("maintenance") as tx:
        id_post = events_repo.append_via_api(
            tx, at=_utc(minute=10), kind="auth.login", severity="info",
            subject=("hub", "u5", ""), actor=("hub", "", ""), data={"method": "local"},
        )
    assert id_post == 10010

    with svc.read.task("siem", consistency="fresh") as tx:
        all_recs = events_repo.read(tx, since_id=0, limit=100, order="asc")
    sec_rows = [_event_record_to_verify_row(r) for r in all_recs if r.security]
    kinds_present = [r["kind"] for r in sec_rows]
    assert "audit.chain_merge" in kinds_present
    assert siem.verify_chain(sec_rows)

    # Removing audit.chain_merge must fail verification
    without_merge = [r for r in sec_rows if r["kind"] != "audit.chain_merge"]
    assert not siem.verify_chain(without_merge)

    # Tampering with pre-fork DB event 7 must fail verification
    tampered = [
        ({**r, "data": {"surface": "tampered"}} if r["id"] == 7 else r)
        for r in sec_rows
    ]
    assert not siem.verify_chain(tampered)


def test_enterprise_off_keeps_xml_store_and_reply_sink(tmp_path, monkeypatch):
    """When Enterprise is OFF, events.store() stays XML EventStore and event_sink.ReplySink remains intact."""
    for name in ("etc", "state", "opt", "backups"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    config.save({"modules": {"enterprise": False}})

    assert isinstance(events.store(), events.EventStore)
    ev = events.write("spool.moved", {"type": "spool", "id": "3"}, {"type": "hub"}, {"spool": "3"})
    assert ev["id"] == 1
    assert any(p.suffix == ".xml" for p in events.store().root.iterdir())

    handed = []
    sink = event_sink.ReplySink(lambda kind, sub, data, actor: handed.append((kind, sub, data, actor)))
    sink.write("check.failed", {"type": "hub", "id": "c1"}, data={"text": "disk"})
    assert len(handed) == 1 and handed[0][0] == "check.failed"


def test_extension_namespace_feed_after_module_removal(pg_store, pg_role_conn, monkeypatch):
    config.save({"modules": {"enterprise": True}})
    names = ("extension.fixture.sample", "extension.fixture2.sample")
    specs = {name: event_kinds.Kind(name, ("info",), ("value",)) for name in names}
    monkeypatch.setattr(event_kinds, "contributed_kinds", lambda: specs)
    hub = {"type": "hub"}
    with pytest.raises(ValueError, match="not provisioned"):
        events.write(names[0], hub, hub, {"value": "before migration"})
    with pg_role_conn("sw_owner") as conn:
        for name in names:
            conn.execute("INSERT INTO audit.kind (name, security, writer) VALUES (%s, false, 'any')", (name,))
    first = events.write(names[0], hub, hub, {"value": "first"})
    events.write(names[1], hub, hub, {"value": "other module"})
    second = events.write(names[0], hub, hub, {"value": "second"})
    specs.clear()
    prefix = "extension.fixture."
    page = events.read(kinds=prefix, limit=1)
    assert [ev["id"] for ev in page["events"]] == [first["id"]]
    following = events.read(since=page["next"], kinds=prefix)
    assert [ev["id"] for ev in following["events"]] == [second["id"]]
    assert events.read(kinds=prefix, newest=1)["events"][0]["data"] == {"value": "second"}


def test_failed_preset_export_emits_migrated_operational_event(pg_store, monkeypatch, tmp_path):
    from spoolwarden import alerts_api
    from spoolwarden.profiles import exports

    config.save({"modules": {"enterprise": True, "presets": True}})
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())

    def failing_generator(filaments, models):
        raise ValueError("private inventory data")

    registry = exports.build_registry((exports.ExportTarget("fixture", "ini", 1, failing_generator),))
    assert exports.generate_all(tmp_path, [{"id": 1}], [], registry)
    observed = events.read(kinds="extension.presets.")["events"]
    assert len(observed) == 1
    assert observed[0]["kind"] == "extension.presets.export_failed"
    assert observed[0]["data"] == {"target": "fixture"}
    assert observed[0]["subject"]["type"] == "hub"
    key = observed[0]["kind"]
    query = {"since": observed[0]["id"] - 1, "kinds": key, "alert": True}
    assert alerts_api.events_answer(**query, hub=True)["events"] == []
    alerts_api.save({"types": {key: True}})
    notice, = alerts_api.events_answer(**query, hub=True)["events"]
    assert notice["id"] == observed[0]["id"]
    assert (notice["title"], notice["text"]) == ("fixture preset export failed", "The slicer presets may be out of date.")
    assert alerts_api.events_answer(**query)["events"] == []
    assert alerts_api.events_answer(**{**query, "since": notice["id"]}, hub=True)["events"] == []
    alerts_api.save({"types": {key: False}})
    assert alerts_api.events_answer(**query, hub=True)["events"] == []
