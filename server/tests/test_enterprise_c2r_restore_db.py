"""Rework cycle 2, builder restore: the same-host database restore's never-wider rules for service accounts (RG-042,
RG-044), the --allow-wider preview pinned to the dump it showed (RG-043), live key material and audit state over the
dump's (RG-055), and an interrupt inside step 2's COMMIT (RG-059).

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from test_enterprise_pg_backup_restore import (_conninfo, _dump_as_backup, _release, _seed_local_user, _seed_policy,
                                               _seed_service_account)

from spoolwarden.enterprise.store import drill, restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.types import DrillResult

BOSS = "usr_boss0000000001"
ANN = "usr_ann00000000001"
BEN = "usr_ben00000000001"
SA = "sa_bot0000000001"


def _base(pg_role_conn) -> None:
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner, user_id=BOSS, username="boss", role_id="administrator")
    _seed_local_user(owner, user_id=ANN, username="ann", role_id="operator")
    _seed_local_user(owner, user_id=BEN, username="ben", role_id="operator")
    _seed_service_account(owner, sa_id=SA, name="bot", role_id="operator", token_seed=b"k1")
    with owner.cursor() as cur:
        cur.execute("UPDATE identity.service_account SET owner_id = %s, created_by = %s WHERE id = %s",
                    (ANN, ANN, SA))
        cur.execute("INSERT INTO identity.service_account_cidr (service_account_id, cidr) VALUES (%s, '10.0.0.0/8')",
                    (SA,))
    owner.commit()
    _release(owner)


def _sa(pg_role_conn) -> tuple:
    conn = pg_role_conn("sw_owner")
    try:
        return conn.execute("SELECT owner_id, created_by, active, role_id FROM identity.service_account WHERE id = %s",
                            (SA,)).fetchone()
    finally:
        _release(conn)


def _run(pg_cluster, pg_db, tmp_path, dump, **kw):
    ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    return restore.run(dump, target_conninfo=ci, live_conninfo=ci, marker_path=tmp_path / "restore-pending.xml",
                       work_dir=tmp_path / f"work-{uuid.uuid4().hex[:6]}", **kw)


# ---------------------------------------------------------------- RG-044: the live owner binding stands


def test_rg044_never_wider_carries_the_live_owner_and_creator(pg_cluster, pg_db, pg_role_conn, tmp_path):
    """Before: the dump's owner_id and created_by stood (ann), although the live key belonged to ben."""
    _base(pg_role_conn)
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    owner = pg_role_conn("sw_owner")
    owner.execute("UPDATE identity.service_account SET owner_id = %s, created_by = %s WHERE id = %s", (BEN, BEN, SA))
    owner.commit()
    _release(owner)
    res = _run(pg_cluster, pg_db, tmp_path, dump)
    assert _sa(pg_role_conn)[:3] == (BEN, BEN, True)
    assert "sa_owner_carried:bot" in res.kept_live_keys


def test_rg044_a_live_owner_missing_from_the_dump_leaves_the_key_off_never_ownerless_and_on(
        pg_cluster, pg_db, pg_role_conn, tmp_path):
    """Before: the key came back active with the dump's owner (ann) although live it belonged to an account the dump
    does not hold."""
    _base(pg_role_conn)
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    owner = pg_role_conn("sw_owner")
    _seed_local_user(owner, user_id="usr_new00000000001", username="newcomer", role_id="operator")
    owner.execute("UPDATE identity.service_account SET owner_id = 'usr_new00000000001' WHERE id = %s", (SA,))
    owner.commit()
    _release(owner)
    res = _run(pg_cluster, pg_db, tmp_path, dump)
    owner_id, _created_by, active, _role = _sa(pg_role_conn)
    assert active is False and owner_id is None
    assert "sa_owner_missing:bot" in res.kept_live_keys


# ---------------------------------------------------------------- RG-042: every service-account change is listed


def test_rg042_the_preview_lists_every_service_account_change_since_the_backup(
        pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    """Before: a service account disabled, expired, narrowed or given to another owner since the backup was not in
    the --allow-wider preview."""
    _base(pg_role_conn)
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute("UPDATE identity.service_account SET active = false, role_id = 'viewer', owner_id = %s, "
                    "expires_at = %s WHERE id = %s",
                    (BEN, datetime.now(timezone.utc) - timedelta(days=1), SA))
        cur.execute("INSERT INTO identity.service_account_disable (service_account_id, reason) VALUES (%s, 'test')",
                    (SA,))
        cur.execute("DELETE FROM identity.service_account_cidr WHERE service_account_id = %s", (SA,))
        cur.execute("INSERT INTO identity.service_account_cidr (service_account_id, cidr) "
                    "VALUES (%s, '10.1.0.0/16')", (SA,))
    owner.commit()
    _release(owner)
    res = _run(pg_cluster, pg_db, tmp_path, dump)
    for key in ("sa_disabled_carried:bot", "sa_expiry_carried:bot", "sa_role_carried:bot:operator->viewer",
                "sa_cidrs_carried:bot", "sa_owner_carried:bot"):
        assert key in res.kept_live_keys, (key, res.kept_live_keys)
    ok = DrillResult(ok=True, at=datetime.now(timezone.utc), duration_s=0.0, failures_in_a_row=0,
                     removed_by_never_wider={})
    monkeypatch.setattr(drill, "_drill", lambda *a, **k: (ok, res))
    _result, rows = drill.never_wider_preview(dump)
    text = "\n".join(rows)
    for want in ("service account bot (disabled since the backup)",
                 "service account bot: its expiry from the backup",
                 "service account role bot:operator->viewer",
                 "service account bot: its address limits from the backup",
                 "service account bot: its owner from the backup"):
        assert want in text, (want, rows)


# ---------------------------------------------------------------- RG-043: the restore is of the dump the preview saw


def test_rg043_a_dump_changed_after_the_preview_is_refused(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    """Before: the preview and the restore each read the path; the restore took whatever was there by then."""
    _base(pg_role_conn)
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    seen: dict = {}
    ok = DrillResult(ok=True, at=datetime.now(timezone.utc), duration_s=0.0, failures_in_a_row=0,
                     removed_by_never_wider={})

    def fake_drill(path, **kw):
        seen.update(kw)
        return ok, None
    monkeypatch.setattr(drill, "_drill", fake_drill)
    _res, _rows, sha = drill.never_wider_preview_pinned(dump)
    assert sha == hashlib.sha256(dump.read_bytes()).hexdigest() == restore.dump_sha256(dump)
    assert seen["expect_sha256"] == sha                 # the drill itself refuses any other content

    owner = pg_role_conn("sw_owner")                    # the file is replaced after the operator said yes
    owner.execute("DELETE FROM identity.service_account")
    owner.commit()
    _release(owner)
    _dump_as_backup(pg_role_conn, dump)
    with pytest.raises(StoreError, match="not the one the --allow-wider preview listed"):
        _run(pg_cluster, pg_db, tmp_path, dump, allow_wider=True, expect_sha256=sha)
    assert not (tmp_path / "restore-pending.xml").exists()
    assert _sa_count(pg_role_conn) == 0                 # nothing changed
    res = _run(pg_cluster, pg_db, tmp_path, dump, allow_wider=True, expect_sha256=restore.dump_sha256(dump))
    assert res.ok is True


def _sa_count(pg_role_conn) -> int:
    conn = pg_role_conn("sw_owner")
    try:
        return int(conn.execute("SELECT count(*) FROM identity.service_account").fetchone()[0])
    finally:
        _release(conn)


# ---------------------------------------------------------------- RG-055: live key material and audit state stand


def _audit_rows(pg_role_conn) -> dict:
    conn = pg_role_conn("sw_owner")
    try:
        return {
            "acme": conn.execute("SELECT directory_url, key_enc FROM ops.acme_account ORDER BY 1").fetchall(),
            "condition": conn.execute("SELECT key, state FROM audit.condition ORDER BY 1").fetchall(),
            "siem": conn.execute("SELECT target, last_id FROM audit.siem_target ORDER BY 1").fetchall(),
            "start": conn.execute("SELECT kind, from_id FROM audit.chain_start ORDER BY 1").fetchall(),
            "seen": conn.execute("SELECT spool_id::text FROM audit.spool_seen ORDER BY 1").fetchall(),
        }
    finally:
        _release(conn)


def _condition(cur, key: str, state: str) -> None:
    cur.execute(
        "INSERT INTO audit.condition (key, state, event_id, event_at, event_kind, event_severity, subject_type, "
        "subject_id, subject_name, actor_type, actor_id, actor_name, value_names, value_values) "
        "VALUES (%s, %s, 1, now(), 'check.failed', 'high', 'hub', 'h', 'h', 'hub', 'h', 'h', '{}', '{}') "
        "ON CONFLICT (key) DO UPDATE SET state = EXCLUDED.state",
        (key, state),
    )


def test_rg055_acme_keys_and_audit_state_come_from_the_live_database(pg_cluster, pg_db, pg_role_conn, tmp_path):
    """Before: ops.acme_account, audit.condition, audit.siem_target, audit.chain_start and audit.spool_seen were the
    dump's after a same-host restore."""
    _base(pg_role_conn)
    old_seen, new_seen = str(uuid.uuid4()), str(uuid.uuid4())
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute("INSERT INTO ops.acme_account (directory_url, account_url, key_enc) "
                    "VALUES ('https://acme.example/dir', 'a1', 'enc:v1:old')")
        _condition(cur, "check.disk", "raised")
        cur.execute("INSERT INTO audit.siem_target (target, last_id) VALUES ('syslog', 5)")
        cur.execute("INSERT INTO audit.chain_start (kind, from_id) VALUES ('hub.started', 3)")
        cur.execute("INSERT INTO audit.spool_seen (spool_id, event_id) VALUES (%s, 1)", (old_seen,))
    owner.commit()
    _release(owner)
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute("UPDATE ops.acme_account SET key_enc = 'enc:v1:rotated'")
        _condition(cur, "check.disk", "cleared")
        _condition(cur, "check.cert", "raised")
        cur.execute("UPDATE audit.siem_target SET last_id = 42")
        cur.execute("DELETE FROM audit.chain_start")
        cur.execute("INSERT INTO audit.spool_seen (spool_id, event_id) VALUES (%s, 2)", (new_seen,))
    owner.commit()
    _release(owner)
    live = _audit_rows(pg_role_conn)
    res = _run(pg_cluster, pg_db, tmp_path, dump)
    after = _audit_rows(pg_role_conn)
    for name in ("acme", "condition", "siem", "start"):
        assert after[name] == live[name], (name, after[name], live[name])
    assert {r[0] for r in after["seen"]} == {old_seen, new_seen}
    for table in ("ops.acme_account", "audit.condition", "audit.siem_target", "audit.chain_start"):
        assert f"live_carried:{table}" in res.kept_live_keys


# ---------------------------------------------------------------- RG-059: an interrupt inside step 2's COMMIT


def test_rg059_an_interrupt_inside_step_2s_commit_keeps_the_marker_and_the_pre_restore_dump(
        pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    """Before: the COMMIT landed, the interrupt was then taken as "nothing changed": the marker and the work folder
    with the pre-restore dump were deleted, while the database held the dump's data and the pending row."""
    _base(pg_role_conn)
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    owner = pg_role_conn("sw_owner")
    _seed_local_user(owner, user_id="usr_later000000001", username="later", role_id="viewer")
    _release(owner)
    real_commit = psycopg.Connection.commit
    fired: list[int] = []

    def commit_then_interrupt(self):
        loaded = False
        if not self.autocommit and not fired:
            if self.execute("SELECT to_regclass('restore_state.restore_pending') IS NOT NULL").fetchone()[0]:
                row = self.execute("SELECT step FROM restore_state.restore_pending").fetchone()
                loaded = row is not None and row[0] == "loaded"
        real_commit(self)
        if loaded:
            fired.append(1)
            raise KeyboardInterrupt
    monkeypatch.setattr(psycopg.Connection, "commit", commit_then_interrupt)
    ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    marker, wdir = tmp_path / "restore-pending.xml", tmp_path / "work"
    with pytest.raises(KeyboardInterrupt):
        restore.run(dump, target_conninfo=ci, live_conninfo=ci, marker_path=marker, work_dir=wdir)
    monkeypatch.setattr(psycopg.Connection, "commit", real_commit)
    assert fired == [1]
    assert restore._has_restore_pending_row(ci)                 # the COMMIT landed
    assert marker.exists() and (wdir / "pre-restore.dump").is_file()
    res = restore.run(None, abandon=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    assert res.ok is True and res.mode == "abandoned"
    conn = pg_role_conn("sw_owner")
    try:
        names = sorted(r[0] for r in conn.execute("SELECT username FROM identity.app_user").fetchall())
    finally:
        _release(conn)
    assert "later" in names                                     # the pre-restore database is back
