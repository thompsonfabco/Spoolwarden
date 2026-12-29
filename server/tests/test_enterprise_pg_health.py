"""Proving tests for Enterprise DB health checks (all 12 states), panel summary, status wiring,
effective §6.3 retention + SIEM lag guard, and scheduled maintenance (S11)."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from spoolwarden import config, status
from spoolwarden.enterprise.store import audit_spool, break_glass, health
from spoolwarden.enterprise.store.errors import (
    RestorePendingError,
    RoleCheckError,
    SchemaIncompatibleError,
    StoreUnavailable,
)
from spoolwarden.enterprise.store.types import DrillResult, MaintenanceReport
from spoolwarden.helper import ops_enterprise_policy


@pytest.fixture
def env_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    backups = tmp_path / "backups"
    etc.mkdir()
    state.mkdir()
    backups.mkdir()
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
    monkeypatch.setenv("FK_BACKUPS", str(backups))
    health._reset_health_state_for_tests()
    return {"etc": etc, "state": state, "backups": backups}


def _base_snapshot(**overrides: Any) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "mode": "local",
        "connected": True,
        "pg_major": 16,
        "default_major": 16,
        "schema_version": 4,
        "compatible_from": 4,
        "pool_used": 2,
        "pool_max": 6,
        "restore_step": None,
        "restore_incomplete": False,
        "break_glass": False,
        "role_failed": None,
        "schema_old": None,
        "schema_new": None,
        "unreachable_since": None,
        "spool_backlog": 0,
        "last_drill": None,
        "disk_percent": 35.0,
        "bloat_percent": 4.0,
    }
    snap.update(overrides)
    return snap


# ---------------------------------------------------------------- all 12 Checks states (§10.4 & §8.3)

def test_all_12_enterprise_db_check_states_match_contract_strings(
    env_paths: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Connected (healthy)
    r_ok = health._row_from_snapshot(_base_snapshot())
    assert r_ok == {
        "state": "ok",
        "text": "Enterprise database connected (PostgreSQL 16, schema 4, pool 2/6)",
        "fix": "",
        "key": "hub.enterprise-db",
    }

    # 2. Unreachable since T
    r_down = health._row_from_snapshot(_base_snapshot(connected=False, unreachable_since="2026-11-29T14:00:00Z"))
    assert r_down == {
        "state": "fail",
        "text": "Enterprise database unreachable since 2026-11-29T14:00:00Z",
        "fix": "Start the database: sudo spoolwarden enterprise db start",    # this machine's cluster
        "key": "hub.enterprise-db",
    }

    # 2b. The same for a database on another machine, where a changed server CA looks like an outage
    r_far = health._row_from_snapshot(_base_snapshot(
        connected=False, unreachable_since="2026-11-29T14:00:00Z", mode="remote"))
    assert r_far == {**r_down, "fix": "Check the database service: sudo spoolwarden enterprise db status. "
                     "If the server's CA certificate was changed: sudo spoolwarden features apply"}

    # 3a. Schema too old
    r_old = health._row_from_snapshot(_base_snapshot(schema_version=3, schema_old=(3, 4)))
    assert r_old == {
        "state": "fail",
        "text": "Enterprise database schema (3) is older than this Hub requires (4)",
        "fix": "Finish the database update: sudo spoolwarden update",
        "key": "hub.enterprise-db",
    }

    # 3b. Schema too new
    r_new = health._row_from_snapshot(_base_snapshot(schema_version=7, compatible_from=6, schema_new=(7, 6)))
    assert r_new == {
        "state": "fail",
        "text": "Enterprise database schema (7) is newer than this Hub supports (compatible from 6)",
        "fix": "Update the Hub to match the database schema",
        "key": "hub.enterprise-db",
    }

    # 4. Role check failed
    why = "role sw_service_w has forbidden privilege(s): BYPASSRLS"    # the refused check's own words
    r_role = health._row_from_snapshot(_base_snapshot(role_failed="role_privileges", role_why=why))
    assert r_role == {
        "state": "fail",
        "text": f"The Enterprise database answers, but a rights check refused: {why}",
        "fix": "Ask the database administrator to take that right away (ALTER ROLE <role> NOSUPERUSER NOCREATEROLE "
               "NOCREATEDB NOREPLICATION NOBYPASSRLS), then try again.",
        "key": "hub.enterprise-db",
    }

    # 5. Break-glass active
    r_bg = health._row_from_snapshot(_base_snapshot(break_glass=True))
    assert r_bg == {
        "state": "warn",
        "text": "The legacy break-glass file is ignored. Sign-in is unchanged.",
        "fix": "Remove the ignored file: sudo spoolwarden enterprise break-glass clear",
        "key": "hub.enterprise-db",
    }

    # 6. Restore incomplete
    r_rest = health._row_from_snapshot(_base_snapshot(restore_incomplete=True, restore_step="loaded"))
    assert r_rest == {
        "state": "fail",
        "text": "An Enterprise database restore did not finish (step: loaded)",
        "fix": "Finish or abandon the restore: sudo spoolwarden enterprise db restore --resume (or --abandon)",
        "key": "hub.enterprise-db",
    }

    # 7. Spool backlog N
    r_spool = health._row_from_snapshot(_base_snapshot(spool_backlog=5))
    assert r_spool == {
        "state": "warn",
        "text": "Enterprise audit spool has 5 events waiting to drain",
        "fix": "Ensure the database is running and run: sudo spoolwarden enterprise db maintain",
        "key": "hub.enterprise-db",
    }

    # 12. Optional roles missing on a remote database: a note beside the row, which keeps its own state
    missing = {"mode": "remote", "roles_missing": ["hub_inventory_r"]}
    note = {
        "state": "info",
        "text": "Remote database roles missing: ask your database administrator to rerun the role script",
        "fix": "Print the role script: sudo spoolwarden enterprise db dba-script",
        "key": "hub.enterprise-db-roles",
    }
    assert health._row_from_snapshot(_base_snapshot(**missing))["notes"] == [note]
    for other in ({"disk_percent": 99.0, "bloat_percent": 99.0}, {"connected": False, "unreachable_since": "x"}):
        alone = health._row_from_snapshot(_base_snapshot(mode="remote", **other))       # the same machine layout as below
        assert "notes" not in alone
        assert health._row_from_snapshot(_base_snapshot(**other, **missing)) == {**alone, "notes": [note]}

    # 8. Last drill result (1 failure -> warn; >= 2 failures -> fail; ok text via _drill_text)
    drill_at = datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc)
    drill_ok = DrillResult(ok=True, at=drill_at, duration_s=4.2, failures_in_a_row=0, removed_by_never_wider={})
    assert health._drill_text(drill_ok) == "Last Enterprise restore drill passed (2026-11-28T03:00:00Z)"

    drill_warn = DrillResult(
        ok=False, at=drill_at, duration_s=1.1, failures_in_a_row=1, removed_by_never_wider={}, reason="count mismatch"
    )
    r_drill1 = health._row_from_snapshot(_base_snapshot(last_drill=drill_warn))
    assert r_drill1 == {
        "state": "warn",
        "text": "Enterprise restore drill failed (1 in a row; last: count mismatch)",
        "fix": "Run a drill to inspect the failure: sudo spoolwarden enterprise db drill",
        "key": "hub.enterprise-db",
    }

    drill_fail = DrillResult(
        ok=False, at=drill_at, duration_s=1.1, failures_in_a_row=2, removed_by_never_wider={}, reason="chain broken"
    )
    r_drill2 = health._row_from_snapshot(_base_snapshot(last_drill=drill_fail))
    assert r_drill2["state"] == "fail"
    assert r_drill2["text"] == "Enterprise restore drill failed (2 in a row; last: chain broken)"

    # 9. Cluster major below distro default
    r_major = health._row_from_snapshot(_base_snapshot(pg_major=16, default_major=18))
    assert r_major == {
        "state": "warn",
        "text": "PostgreSQL 16 is below this system's default (18)",
        "fix": "Install PostgreSQL 18: sudo apt install postgresql-18, then: sudo spoolwarden enterprise db upgrade",
        "key": "hub.enterprise-db",
    }

    # 10. Data-folder disk above 80%
    r_disk = health._row_from_snapshot(_base_snapshot(disk_percent=84.6))
    assert r_disk == {
        "state": "warn",
        "text": "Enterprise database data folder is 85% full",
        "fix": "Free disk space or check audit retention in Enterprise > SIEM Forwarding",
        "key": "hub.enterprise-db",
    }

    # 11. Dead tuples above 30%
    r_bloat = health._row_from_snapshot(_base_snapshot(bloat_percent=37.4))
    assert r_bloat == {
        "state": "warn",
        "text": "Enterprise database has 37% dead tuples",
        "fix": "Run database maintenance: sudo spoolwarden enterprise db maintain",
        "key": "hub.enterprise-db",
    }


def test_status_row_maps_store_exceptions_and_marker_files(
    env_paths: dict[str, Path],
    provision_audit_parent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import spoolwarden.enterprise.store as store_mod

    provision_audit_parent()
    # Unreachable store -> StoreUnavailable
    monkeypatch.setattr(store_mod, "get", lambda proc="service": (_ for _ in ()).throw(StoreUnavailable("down")))
    r1 = health.status_row()
    assert r1["state"] == "fail" and "Enterprise database unreachable since " in r1["text"]

    # RoleCheckError
    monkeypatch.setattr(store_mod, "get", lambda proc="service": (_ for _ in ()).throw(RoleCheckError("superuser")))
    r2 = health.status_row()
    assert r2["state"] == "fail"
    assert r2["text"] == "The Enterprise database answers, but a rights check refused: superuser"

    # RestorePendingError
    err = RestorePendingError("pending")
    err.step = "schema"  # type: ignore[attr-defined]
    monkeypatch.setattr(store_mod, "get", lambda proc="service": (_ for _ in ()).throw(err))
    r3 = health.status_row()
    assert r3["state"] == "fail" and r3["text"] == "An Enterprise database restore did not finish (step: schema)"

    # SchemaIncompatibleError (old)
    old_err = SchemaIncompatibleError("too old")
    old_err.actual = 3  # type: ignore[attr-defined]
    old_err.required = 4  # type: ignore[attr-defined]
    monkeypatch.setattr(store_mod, "get", lambda proc="service": (_ for _ in ()).throw(old_err))
    r4 = health.status_row()
    assert r4["state"] == "fail" and r4["text"] == "Enterprise database schema (3) is older than this Hub requires (4)"

    # restore-pending.xml takes precedence even when store raises StoreUnavailable
    ent_dir = env_paths["etc"] / "enterprise"
    ent_dir.mkdir(parents=True, exist_ok=True)
    (ent_dir / "restore-pending.xml").write_text(
        '<restore-pending restore_id="r1" step="started"/>\n', encoding="utf-8"
    )
    monkeypatch.setattr(store_mod, "get", lambda proc="service": (_ for _ in ()).throw(StoreUnavailable("down")))
    r5 = health.status_row()
    assert r5["state"] == "fail" and r5["text"] == "An Enterprise database restore did not finish (step: started)"


def test_db_panel_summary_contains_contracted_keys_local_and_remote(
    env_paths: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ent_dir = env_paths["etc"] / "enterprise"
    ent_dir.mkdir(parents=True, exist_ok=True)
    (ent_dir / "database.xml").write_text(
        '<enterprise-database version="1">'
        '<server mode="remote" host="pg.corp.example" port="5432" dbname="sw"/>'
        "</enterprise-database>\n",
        encoding="utf-8",
    )

    class _FakeStore:
        def health(self) -> dict[str, Any]:
            return {
                "connected": True,
                "pg_major": 17,
                "schema_version": 4,
                "compatible_from": 4,
                "pool_used": 1,
                "pool_max": 6,
            }

    import spoolwarden.enterprise.store as store_mod
    monkeypatch.setattr(store_mod, "get", lambda proc="service": _FakeStore())
    drill_at = datetime(2026, 11, 29, 2, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        health.probes,
        "_last_drill_safe",
        lambda: DrillResult(ok=True, at=drill_at, duration_s=3.5, failures_in_a_row=0, removed_by_never_wider={}),
    )

    summary = health.db_panel_summary()
    expected_keys = {
        "mode",
        "connected",
        "pg_major",
        "schema_version",
        "pool_used",
        "pool_max",
        "last_drill",
        "spool_backlog",
        "restore_incomplete",
        "break_glass",
    }
    assert expected_keys <= set(summary.keys())
    assert summary["mode"] == "remote"
    assert summary["connected"] is True
    assert summary["pg_major"] == 17
    assert summary["schema_version"] == 4
    assert summary["pool_used"] == 1 and summary["pool_max"] == 6
    assert summary["last_drill"]["ok"] is True
    assert summary["last_drill"]["text"] == "Last Enterprise restore drill passed (2026-11-29T02:00:00Z)"
    assert summary["spool_backlog"] == 0
    assert summary["restore_incomplete"] is False
    assert summary["break_glass"] is False


# ---------------------------------------------------------------- status.py wiring (Module ON vs OFF)

def test_status_enterprise_db_rows_untouched_when_enterprise_off(
    env_paths: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": False}
    called = False

    def _boom():
        nonlocal called
        called = True
        raise AssertionError("health.status_row must not be called when Enterprise is off")

    monkeypatch.setattr(health, "status_row", _boom)
    assert list(status.enterprise_db_rows(cfg)) == []
    assert called is False


def test_status_enterprise_db_rows_wired_when_enterprise_on(
    env_paths: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}

    monkeypatch.setattr(
        health,
        "status_row",
        lambda: {
            "state": "ok",
            "text": "Enterprise database connected (PostgreSQL 16, schema 4, pool 1/6)",
            "fix": "",
            "key": "hub.enterprise-db",
        },
    )
    rows_ok = list(status.enterprise_db_rows(cfg))
    assert len(rows_ok) == 1
    assert rows_ok[0] == status.Row(
        status.OK,
        "Enterprise database connected (PostgreSQL 16, schema 4, pool 1/6)",
        "",
        group="Hub",
        key="hub.enterprise-db",
    )

    monkeypatch.setattr(
        health,
        "status_row",
        lambda: {
            "state": "warn",
            "text": "The legacy break-glass file is ignored. Sign-in is unchanged.",
            "fix": "Remove the ignored file: sudo spoolwarden enterprise break-glass clear",
            "key": "hub.enterprise-db",
        },
    )
    rows_warn = list(status.enterprise_db_rows(cfg))
    assert len(rows_warn) == 1
    assert rows_warn[0].state == status.FAIL
    assert rows_warn[0].group == "Hub"
    assert rows_warn[0].key == "hub.enterprise-db"


# ---------------------------------------------------------------- effective §6.3 retention unit tests

def test_effective_audit_keep_days_enforces_enterprise_floor_and_cap() -> None:
    # siem.retention_days == 0 -> events.keep_days (400)
    assert health.effective_audit_keep_days(events_keep_days=400, siem_retention_days=0) == 400
    # siem.retention_days > 0 decides, shorter or longer than events.keep_days (F104)
    assert health.effective_audit_keep_days(events_keep_days=600, siem_retention_days=500) == 500
    assert health.effective_audit_keep_days(events_keep_days=400, siem_retention_days=730) == 730
    # Enterprise floor 365 raises values < 365
    assert health.effective_audit_keep_days(events_keep_days=90, siem_retention_days=0) == 365
    assert health.effective_audit_keep_days(events_keep_days=400, siem_retention_days=180) == 365
    # Cap 3650
    assert health.effective_audit_keep_days(events_keep_days=5000, siem_retention_days=0) == 3650


# ---------------------------------------------------------------- PostgreSQL maintenance integration tests

def test_pg_run_maintenance_retention_siem_guard_cleanup_analyze_and_drill(
    pg_db,
    pg_store: dict,
    pg_role_conn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove full run_maintenance() against PostgreSQL:
    - drains root spool;
    - ensures future partitions via render.ensure_partitions();
    - enforces effective §6.3 audit_keep_days (>= 365) and SIEM lag guard;
    - drops old partition in one tx (prune_log + chain_head anchor + DETACH + DROP + audit.pruned);
    - keeps recent (< 365 days) partitions;
    - batch-deletes expired auth.code_grant rows;
    - runs weekly ANALYZE on first pass and skips on immediate second pass;
    - invokes drill.run_drill() when include_drill=True.
    """
    from spoolwarden.enterprise.store.repos import events as events_repo

    now = datetime.now(timezone.utc)
    old_dt = datetime(2023, 1, 15, 12, 0, 0, tzinfo=timezone.utc)

    # Create an expired monthly partition (2023-01) and populate a security event + SIEM target behind it.
    with pg_role_conn("sw_owner") as oconn:
        with oconn.transaction():
            with oconn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS audit.event_y2023m01 "
                    "PARTITION OF audit.event FOR VALUES FROM ('2023-01-01 00:00:00+00') "
                    "TO ('2023-02-01 00:00:00+00')"
                )
                zero32 = b"\x00" * 32
                ev_hash = hashlib.sha256(b"old-sec-event-1").digest()
                cur.execute(
                    "INSERT INTO audit.event ("
                    "id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
                    "actor_type, actor_id, actor_name, security, value_names, value_values, "
                    "chain_version, prev_hash, hash"
                    ") VALUES ("
                    "10, %s, %s, 'auth.login', 'info', 'user', 'usr_old', 'old', "
                    "'user', 'usr_old', 'old', true, '{}', '{}', 2, %s, %s"
                    ")",
                    (old_dt, old_dt, zero32, ev_hash),
                )
                cur.execute(
                    "UPDATE audit.chain_head SET last_id = GREATEST(last_id, 10), "
                    "chain_id = GREATEST(chain_id, 10), chain_hash = %s",
                    (ev_hash,),
                )
                # SIEM target lagging at id 5 (< 10) -> must refuse drop!
                cur.execute(
                    "INSERT INTO audit.siem_target (target, last_id) VALUES ('syslog', 5) "
                    "ON CONFLICT (target) DO UPDATE SET last_id = 5"
                )
                # Insert one expired code_grant and one live code_grant.
                expired_hash = hashlib.sha256(b"expired-grant").digest()
                live_hash = hashlib.sha256(b"live-grant").digest()
                cur.execute(
                    "INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) "
                    "VALUES (%s, '127.0.0.1', true, %s, %s)",
                    (expired_hash, now - timedelta(seconds=120), now - timedelta(seconds=60)),
                )
                cur.execute(
                    "INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) "
                    "VALUES (%s, '127.0.0.1', true, %s, %s)",
                    (live_hash, now, now + timedelta(seconds=55)),
                )

    # Spool one root event to verify drain during maintenance.
    audit_spool.spool_event(
        kind="enterprise.break_glass",
        severity="warn",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "on"},
        at=now - timedelta(seconds=5),
        source="root",
    )

    # The syslog target is the one forwarding sends to (the guard waits for active targets only).
    from spoolwarden import helper as setup_helper
    from spoolwarden.enterprise import policy

    with pg_store["helper"].write.helper() as tx:
        pol = policy._normalize_policy(policy.DEFAULTS)
        pol["toggles"]["siem_forwarding"] = True
        pol["siem"]["syslog_host"] = "203.0.113.20"
        ops_enterprise_policy._pg_save_policy(tx, pol, actor_type="installer", actor_id="test", actor_name="test")

    # Pass 1: SIEM lags at id 5 -> old partition must NOT be dropped.
    rep1 = health.run_maintenance(include_drill=False)
    assert isinstance(rep1, MaintenanceReport)
    assert rep1.spool_drained == 1
    assert rep1.spool_broken == 0
    assert "audit.event_y2023m01" not in rep1.partitions_dropped
    assert rep1.flows_cleaned >= 1
    assert rep1.analyzed is True
    assert rep1.drill is None

    with pg_role_conn("sw_owner") as oconn:
        with oconn.cursor() as cur:
            # Partition still exists.
            cur.execute("SELECT to_regclass('audit.event_y2023m01')")
            assert cur.fetchone()[0] is not None
            # Expired grant deleted, live grant preserved.
            cur.execute("SELECT count(*) FROM auth.code_grant WHERE ref_hash = %s", (expired_hash,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM auth.code_grant WHERE ref_hash = %s", (live_hash,))
            assert cur.fetchone()[0] == 1
            # Advance SIEM target past partition max id (10).
            cur.execute("UPDATE audit.siem_target SET last_id = 10 WHERE target = 'syslog'")
            oconn.commit()

    # Pass 2: SIEM caught up -> old partition dropped atomically, weekly ANALYZE skipped, drill invoked.
    fake_drill = DrillResult(
        ok=True,
        at=now,
        duration_s=1.5,
        failures_in_a_row=0,
        removed_by_never_wider={},
    )
    import spoolwarden.enterprise.store.drill as drill_mod
    monkeypatch.setattr(drill_mod, "run_drill", lambda *, dump_path=None: fake_drill)

    rep2 = health.run_maintenance(include_drill=True)
    assert "audit.event_y2023m01" in rep2.partitions_dropped
    assert rep2.analyzed is False
    assert rep2.drill == fake_drill

    with pg_role_conn("sw_owner") as oconn:
        with oconn.cursor() as cur:
            # Partition dropped.
            cur.execute("SELECT to_regclass('audit.event_y2023m01')")
            assert cur.fetchone()[0] is None
            # prune_log recorded partition, below_id=10, anchor_hash, removed=1, keep_days >= 365.
            cur.execute(
                "SELECT partition_name, below_id, anchor_hash, removed, keep_days "
                "FROM audit.prune_log WHERE partition_name = 'audit.event_y2023m01'"
            )
            plog = cur.fetchone()
            assert plog is not None
            assert plog[1] == 10
            assert bytes(plog[2]) == ev_hash
            assert plog[3] == 1
            assert plog[4] >= 365
            # chain_head updated with pruned_below & pruned_anchor_hash.
            cur.execute("SELECT pruned_below, pruned_anchor_hash FROM audit.chain_head")
            ch = cur.fetchone()
            assert ch[0] >= 10
            assert bytes(ch[1]) == ev_hash

    helper_store = pg_store["helper"]
    with helper_store.read.helper() as tx:
        pruned_evs = [e for e in events_repo.read(tx, since_id=0, limit=100) if e.kind == "audit.pruned"]
    assert len(pruned_evs) == 1
    assert pruned_evs[0].security is True
    assert pruned_evs[0].values.get("partition") == "audit.event_y2023m01"
    assert pruned_evs[0].values.get("below_id") == "10"
    assert pruned_evs[0].values.get("removed") == "1"


def test_the_setup_pages_database_card_names_missing_roles():
    """The card's own code, run on what the overview route returns: a note with roles missing, none without."""
    node = shutil.which("node")
    if not node:
        pytest.fail("this test needs Node")
    js = (Path(health.__file__).parents[3] / "setup_static" / "setup_enterprise.js").read_text(encoding="utf-8")
    card = js[js.index("function entDatabaseCard("):js.index("function buildMfaSection(")]
    harness = """
const h = (tag, props, ...kids) => ({ tag, ...props, kids: kids.flat() });
const SW = { t: (k) => k, status: () => ({}) }, entFmtTime = String;
%s
const notes = (extra) => entDatabaseCard({ mode: "remote", connected: true, ...extra }).kids
  .filter((k) => (k.class || "").includes("banner--info")).map((k) => k.kids[0].textContent);
console.log(JSON.stringify([notes({ roles_missing: ["hub_inventory_r"] }), notes({ roles_missing: [] }), notes({})]));
""" % card
    done = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=60, check=True)
    assert json.loads(done.stdout) == [["ent_db_check_roles_missing"], [], []]


def test_a_note_never_lowers_the_state_of_the_database_row(env_paths, monkeypatch):
    """A failed drill and refused audit events stay the shown state; the missing roles are a note beside them."""
    drill = DrillResult(ok=False, at=datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc), duration_s=4.2,
                        failures_in_a_row=3, removed_by_never_wider={}, reason="restore failed")
    bad = {"last_drill": drill, "spool_refused": 5}
    alone = health._row_from_snapshot(_base_snapshot(**bad))
    assert alone["state"] == "fail" and alone["text"].startswith("Enterprise restore drill failed (3 in a row")
    row = health._row_from_snapshot(_base_snapshot(mode="remote", roles_missing=["hub_inventory_r"], **bad))
    assert {k: v for k, v in row.items() if k != "notes"} == alone
    assert [n["state"] for n in row["notes"]] == ["info"]
    healthy = health._row_from_snapshot(_base_snapshot(mode="remote", roles_missing=["hub_inventory_r"]))
    assert healthy["state"] == "ok" and [n["state"] for n in healthy["notes"]] == ["info"]

    cfg = config.load()
    cfg["modules"] = {**cfg.get("modules", {}), "enterprise": True}
    monkeypatch.setattr(health, "status_row", lambda: row)
    shown = [(r.state, r.key) for r in status.enterprise_db_rows(cfg)]
    assert shown == [(status.FAIL, "hub.enterprise-db"), (status.INFO, "hub.enterprise-db-roles")]
