"""Turning the module on and the audit verifier: the import makes the partition of any month it needs and the
off-to-on revocation survives a failed import (RG-010), a file trail's missing start is a prune only when the file
store accounts for it (RG-057), the verifier takes merges, prunes and restores only from rows the database chained
and never crashes on a prune's values (RG-058), and an anchored id a same-host restore erased is accepted inside the
restore's recorded range (RG-013)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden import events
from spoolwarden.enterprise import siem
from spoolwarden.enterprise.store import admin_ops, event_import

ZERO = events.ZERO_HASH
_AT = "2026-11-29T12:00:00Z"


# ---------------------------------------------------------------- rows built in Python (no database)

def _row(rid: int, prev: str, kind: str = "auth.denied", data: dict | None = None, *, v2: bool = True) -> dict:
    """One chained row: chain_version 2 hashed as `audit.payload_v2`, or chain_version 1 as the file store does."""
    r = {"id": rid, "at": _AT, "kind": kind, "severity": "info", "subject": {"type": "hub", "id": f"e{rid}",
         "name": ""}, "actor": {"type": "hub", "id": "", "name": ""}, "data": dict(data or {}), "condition": None,
         "chain_version": 2 if v2 else 1, "prev_hash": prev}
    r["entry_hash"] = (siem.chain_hash_v2(prev, siem.payload_v2(r)) if v2
                       else events.chain_hash(prev, events.chain_payload(r)))
    return r


def _chain(start_id: int, count: int, prev: str = ZERO, *, v2: bool = True) -> list[dict]:
    out = []
    for i in range(start_id, start_id + count):
        out.append(_row(i, prev, v2=v2))
        prev = out[-1]["entry_hash"]
    return out


def _forked_trail(merge_v2: bool) -> list[dict]:
    """Rows 1 and 2, then a branch 3 based on row 1's hash (row 2 forked away), closed by merge 4 naming both heads."""
    r1, r2 = _chain(1, 2, v2=False)
    r3 = _row(3, r1["entry_hash"], v2=False)
    merge = _row(4, r3["entry_hash"], "audit.chain_merge", {
        "db_head_id": "2", "db_head_hash": r2["entry_hash"], "file_base_id": "1", "file_base_hash": r1["entry_hash"],
        "file_head_id": "3", "file_head_hash": r3["entry_hash"], "imported": "1"}, v2=merge_v2)
    return [r1, r2, r3, merge]


def test_rg058_a_merge_the_file_store_chained_closes_no_branch():
    """A chain_version 1 `audit.chain_merge` (what the service can write into the file store, and the import carries
    in) must not account for a fork; the same merge chained by the database does."""
    assert siem.verify_chain(_forked_trail(merge_v2=True))
    assert not siem.verify_chain(_forked_trail(merge_v2=False))
    assert not siem.verify_chain(_forked_trail(merge_v2=False), whole=True)


@pytest.mark.parametrize("v2", [True, False])
def test_rg058_a_prune_the_file_store_chained_accounts_for_no_start(v2):
    """An imported file trail's start record (`events-files`) counts only as a row the database chained."""
    start = "ab" * 32
    rows = _chain(5, 2, start, v2=False)
    rows.append(_row(7, rows[-1]["entry_hash"], "audit.pruned", {
        "anchor_hash": start, "below_id": "4", "keep_days": "0", "partition": "events-files", "removed": "0"}, v2=v2))
    assert siem.verify_chain(rows, whole=True) is v2


@pytest.mark.parametrize("partition,keep", [
    ("audit.event_y9999m12", "400"),
    ("audit.event_y0000m01", "400"),
    ("audit.event_y2024m01", "99999999999"),
])
def test_rg058_an_extreme_prune_record_fails_verify_without_crashing(partition, keep):
    start = "cd" * 32
    rows = _chain(5, 2, start)
    rows.append(_row(7, rows[-1]["entry_hash"], "audit.pruned", {
        "anchor_hash": start, "below_id": "4", "keep_days": keep, "partition": partition, "removed": "4"}))
    assert siem.verify_chain(rows, whole=True) is False


def _restored_trail(*, live_hash: str | None = None, v2: bool = True) -> tuple[list[dict], list[dict]]:
    """Five rows, then a restore of a dump taken at 3: rows 1 to 3 and the restore's `audit.restored` at 6, chained
    after the dump's head. Returns the rows and the SIEM's anchor at 5 (the live head)."""
    live = _chain(1, 5)
    rows = live[:3]
    restored = _row(6, rows[-1]["entry_hash"], "audit.restored", {
        "dump_last_id": "3", "dump_chain_id": "3", "dump_chain_hash": rows[-1]["entry_hash"],
        "live_last_id": "5", "live_chain_id": "5", "live_chain_hash": live_hash or live[4]["entry_hash"],
        "erased_from_id": "4", "erased_to_id": "5"}, v2=v2)
    rows.append(restored)
    rows.append(_row(7, restored["entry_hash"]))
    return rows, [{"head_id": 5, "head_hash": live[4]["entry_hash"]}]


def test_rg013_an_anchor_a_restore_erased_verifies_with_a_note():
    rows, anchors = _restored_trail()
    notes: list[str] = []
    assert siem.verify_chain(rows, anchors, whole=True, notes=notes)
    assert any("anchored event 5 was erased by the restore recorded at event 6 (events 4 to 5)" in n for n in notes)


def test_rg013_the_erased_range_is_honoured_only_when_the_restore_agrees_with_the_siem():
    rows, anchors = _restored_trail(live_hash="ee" * 32)        # the restore names a live head the SIEM never had
    assert not siem.verify_chain(rows, anchors, whole=True)
    rows, anchors = _restored_trail(v2=False)                   # a restore record the file store chained
    assert not siem.verify_chain(rows, anchors, whole=True)
    rows, anchors = _restored_trail()
    later = [{"head_id": 6, "head_hash": "00" * 32}]            # past the restore: the rows must hold it
    assert not siem.verify_chain(rows, anchors + later, whole=True)
    above = [{"head_id": 3, "head_hash": rows[2]["entry_hash"]}]
    assert siem.verify_chain(rows, above + anchors, whole=True)


# ---------------------------------------------------------------- the database


def _fstore_write(fstore, kind, who, at, data=None):
    return fstore.write(kind, {"type": "hub", "id": who}, {"type": "hub"}, data or {"method": "local"}, now=at)


def _partition_exists(conn, at: datetime) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"audit.event_y{at.year:04d}m{at.month:02d}",))
        return bool(cur.fetchone()[0])


def test_rg010_the_import_makes_the_partition_of_a_month_the_database_lacks(pg_role_conn, tmp_path):
    """B's test: a file event dated two months back (and one in a December, the year's last bound) imports into a
    fresh database, the month partitions exist and the import counts them."""
    ev_dir = tmp_path / "events-old"
    fstore = events.EventStore(ev_dir)
    december = datetime(2025, 12, 15, 9, 0, 0, tzinfo=timezone.utc)
    two_back = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=62)
    _fstore_write(fstore, "auth.login", "u1", december)
    _fstore_write(fstore, "auth.login", "u2", two_back)

    with pg_role_conn("postgres", autocommit=True) as dba:
        assert not _partition_exists(dba, december) and not _partition_exists(dba, two_back)
    with pg_role_conn("sw_owner") as owner_conn:
        assert event_import.import_from_files(owner_conn, events_dir=ev_dir) == 2
    with pg_role_conn("postgres", autocommit=True) as dba:
        assert _partition_exists(dba, december) and _partition_exists(dba, two_back)
        with dba.cursor() as cur:
            cur.execute("SELECT count(*) FROM audit.event WHERE kind = 'auth.login'")
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT has_table_privilege('sw_service_w', 'audit.event_y2025m12', 'SELECT')")
            assert cur.fetchone()[0] is False


def test_rg010_an_import_that_fails_still_ends_every_session(pg_cluster, pg_db, pg_role_conn, monkeypatch, tmp_path):
    """Off to on: the revocation of everything signed in before is committed before the import, so an import that
    fails (as the partition statement did) cannot leave sessions from the module's last "on" period."""
    from spoolwarden.enterprise.store import cluster, migrate

    monkeypatch.setattr(cluster, "_owner_connect_kwargs", lambda db_cfg=None: {
        "host": pg_cluster.connect_host, "port": pg_cluster.port, "dbname": pg_db, "user": "sw_owner"})
    monkeypatch.setattr(migrate, "run_migrations", lambda conn, **kw: 4)

    def _fails(conn, **kw):
        raise RuntimeError("there is no parameter $1")

    monkeypatch.setattr(event_import, "import_from_files", _fails)
    with pg_role_conn("postgres", autocommit=True) as dba:
        assert dba.execute("SELECT count(*) FROM auth.session_revocation WHERE subject = '*'").fetchone()[0] == 0
    with pytest.raises(RuntimeError):
        cluster.migrate_and_import_events(events_dir=tmp_path / "ev", run_self_check=False, end_sessions=True)
    with pg_role_conn("postgres", autocommit=True) as dba:
        assert dba.execute("SELECT count(*) FROM auth.session_revocation WHERE subject = '*'").fetchone()[0] == 1


def test_rg057_a_missing_start_the_file_store_never_pruned_is_no_prune(pg_store, pg_role_conn, tmp_path):
    """The oldest month file deleted by hand (no prune, so no high-water mark): the import records no prune and the
    verify command reports the start as unaccounted for. The same trail pruned by the store verifies, with a note."""
    t_new = datetime.now(timezone.utc).replace(microsecond=0)        # a month the database has a partition for
    t_old = t_new - timedelta(days=120)
    ev_dir = tmp_path / "events-cut"
    fstore = events.EventStore(ev_dir)
    _fstore_write(fstore, "auth.login", "u1", t_old)
    _fstore_write(fstore, "auth.login", "u2", t_new)
    (ev_dir / f"{t_old:%Y-%m}.xml").unlink()

    with pg_role_conn("sw_owner") as owner_conn:
        assert event_import.import_from_files(owner_conn, events_dir=ev_dir) == 1
    with pg_role_conn("postgres", autocommit=True) as dba:
        assert dba.execute("SELECT count(*) FROM audit.prune_log").fetchone()[0] == 0
    assert not admin_ops.audit_verify(helper_store=pg_store["helper"]).ok


def test_rg057_a_start_the_file_store_pruned_verifies_with_a_note(pg_store, pg_role_conn, tmp_path):
    t_new = datetime.now(timezone.utc).replace(microsecond=0)        # a month the database has a partition for
    t_old = t_new - timedelta(days=120)
    ev_dir = tmp_path / "events-pruned"
    fstore = events.EventStore(ev_dir)
    _fstore_write(fstore, "auth.login", "u1", t_old)
    _fstore_write(fstore, "auth.login", "u2", t_new)
    assert fstore.prune(keep_days=30, now=t_new)

    with pg_role_conn("sw_owner") as owner_conn:
        assert event_import.import_from_files(owner_conn, events_dir=ev_dir) == 1
    assert admin_ops.audit_verify(helper_store=pg_store["helper"]).ok
    rows = admin_ops.audit_export(fmt="jsonl", since_id=0, security_only=True, helper_store=pg_store["helper"]).events
    notes: list[str] = []
    assert siem.verify_chain(rows, whole=True, notes=notes)
    assert any("imported file-store history (event 2)" in n for n in notes), notes


@pytest.mark.parametrize("kind,data", [
    ("audit.pruned", {"partition": "events-files", "below_id": "0", "anchor_hash": ZERO, "keep_days": "0",
                      "removed": "0"}),
    ("audit.chain_merge", {"db_head_hash": ZERO, "file_base_hash": ZERO, "file_base_id": "0",
                           "file_head_hash": ZERO, "imported": "0"}),
])
def test_rg058_the_import_refuses_a_kind_only_the_database_writes(pg_role_conn, tmp_path, kind, data):
    ev_dir = tmp_path / "events-forged"
    fstore = events.EventStore(ev_dir)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    _fstore_write(fstore, "auth.login", "u1", now)
    fstore.write(kind, {"type": "hub", "id": "audit"}, {"type": "hub"}, data, now=now)
    with pg_role_conn("sw_owner") as owner_conn:
        with pytest.raises(ValueError, match="only the database writes"):
            event_import.import_from_files(owner_conn, events_dir=ev_dir)
    with pg_role_conn("postgres", autocommit=True) as dba:
        assert dba.execute("SELECT count(*) FROM audit.event").fetchone()[0] == 0


def test_rg013_verify_with_an_anchor_a_same_host_restore_erased(pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path):
    """B's test: five events, the SIEM's anchor at 5, a same-host restore of a dump taken at 3. `enterprise audit
    verify --anchors` passes, and the verifier names the restored range."""
    from test_enterprise_pg_audit_writer import _append
    from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _release(owner)
    svc = pg_role_conn("sw_service_w", autocommit=True)
    ids = [_append(svc, "auth.denied", subject=("hub", f"e{i}", "")) for i in (1, 2, 3)]
    dump = tmp_path / "at3.dump"
    _dump(pg_role_conn, dump)
    ids += [_append(svc, "auth.denied", subject=("hub", f"e{i}", "")) for i in (4, 5)]
    svc.close()
    with pg_role_conn("postgres", autocommit=True) as dba:
        h5 = bytes(dba.execute("SELECT hash FROM audit.event WHERE id = %s", (ids[-1],)).fetchone()[0]).hex()
    anchors = [{"head_id": ids[-1], "head_hash": h5}]

    assert _run(pg_cluster, pg_db, tmp_path, dump, "rg013").ok
    res = admin_ops.audit_verify(anchors=anchors, helper_store=pg_store["helper"])
    assert res.ok, res
    # `enterprise audit verify` says why it accepted the missing anchored event
    assert any(f"anchored event {ids[-1]} was erased by the restore" in n for n in res.notes), res.notes
    rows = admin_ops.audit_export(fmt="jsonl", since_id=0, security_only=True, helper_store=pg_store["helper"]).events
    notes: list[str] = []
    assert siem.verify_chain(rows, anchors, whole=True, notes=notes)
    assert any(f"anchored event {ids[-1]} was erased by the restore" in n for n in notes), notes
    forged = [{"head_id": ids[-1], "head_hash": "ee" * 32}]
    assert not admin_ops.audit_verify(anchors=forged, helper_store=pg_store["helper"]).ok

