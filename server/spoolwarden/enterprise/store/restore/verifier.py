"""Post-restore drill verification helpers (row counts, audit chain, self-check, RLS samples)."""
from __future__ import annotations

import logging
import re
from pathlib import Path

from .. import migrate, render
from ..errors import RestorePendingError, RoleCheckError, StoreError
from ..types import DumpManifest, RestoreResult
from .models import (
    _NEVER_WIDER_REDUCIBLE_TABLES,
    _STEP4_GROWABLE_TABLES,
    _build_conninfo_for_role,
    _connect,
    _connect_with_role,
    _psycopg,
    _to_bytes,
)
from .pg_dump_restore import _query_dump_metadata, inspect_dumped_blobs, restore_data_tables
from .steps import _append_owner_security_event, _cutover_refusal

log = logging.getLogger(__name__)

DRILL_RUN_SETTING = "spoolwarden.drill_run"  # server setting a drill starts its own cluster with: that run's identity
_DRILL_RUN_ID_RE = re.compile(r"[0-9a-f]{32}")  # the only shape of a run identity (it is written into SQL text)
_NOT_THIS_RUNS = "drill target refused: this drill run did not create it"  # one reason, in SQL and in Python


def drill_identity_guard(run_id: str) -> str:
    """The statement a drill puts ahead of its bootstrap script: the same session stops, before the first write,
    on any server that was not started with this run's identity."""
    if not _DRILL_RUN_ID_RE.fullmatch(run_id):
        raise StoreError(_NOT_THIS_RUNS)
    return (f"DO $guard$ BEGIN IF current_setting('{DRILL_RUN_SETTING}', true) IS DISTINCT FROM '{run_id}' "
            f"THEN RAISE EXCEPTION '{_NOT_THIS_RUNS}'; END IF; END $guard$;\n")


def verify_drill_identity(target_conninfo: str, run_id: str) -> None:
    """Refuse a target this run did not create, by reading only: the server must hold the identity the run started
    its own cluster with, and must not be the live cluster under another address. No name is trusted."""
    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            _check_drill_identity(cur, run_id)
    finally:
        conn.close()


def _check_drill_identity(cur, run_id: str) -> None:
    """The reads of ``verify_drill_identity`` on an open connection."""
    from .... import datastore_mode

    record = datastore_mode.read_mode().record
    cur.execute("SELECT current_setting(%s, true)", (DRILL_RUN_SETTING,))
    held = cur.fetchone()[0]
    if not _DRILL_RUN_ID_RE.fullmatch(run_id) or held != run_id:
        raise StoreError(_NOT_THIS_RUNS)
    if record is not None:
        cur.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
        if str(cur.fetchone()[0]) == record.system_identifier:
            raise StoreError("drill target refused: it is the live database's cluster")


def verify_drill_target(target_conninfo: str, *, created: str = "") -> str:
    """Refuse a drill target that is, or may be, the live database, and return the target cluster's system identifier.

    Before the load (``created`` empty) the target must hold no cutover row. After it a copied row is expected, and the
    cluster must still be the one ``created`` names. The target is never bound: this only reads."""
    from .... import datastore_mode

    record = datastore_mode.read_mode().record
    live = record.system_identifier if record is not None else ""
    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
            system = str(cur.fetchone()[0])
            if not live or system == live:
                raise StoreError("drill target refused: it is not shown to be a cluster other than the live database's")
            if created and system != created:
                raise StoreError("drill target refused: it is not the cluster this drill loaded")
            if not created and _cutover_refusal(cur):
                raise StoreError("drill target refused: it already has a datastore cutover row")
    finally:
        conn.close()
    return system


def verify_drill_archive(target_conninfo: str, dump_file: Path, manifest: DumpManifest, work_dir: Path, *,
                         run_id: str) -> None:
    """Load a converted Hub's archive into the drill's own cluster and prove it, without binding the target.

    ``target_conninfo`` is the throwaway cluster's superuser. The load is the restore's own, which checks the dump's
    SHA-256, every loaded table's count and digest and the migrations against the manifest. Then the copied cutover row
    must still hold the archive's cutover and epoch, and every artifact the manifest names must be whole in the dump.
    The loading connection itself must reach the server started with ``run_id``."""
    from . import load as restore_load

    created = verify_drill_target(target_conninfo)
    conn = _connect(target_conninfo, autocommit=False)
    try:
        with conn.cursor() as cur:
            _check_drill_identity(cur, run_id)  # a new connection: it may not reach the server checked before
        conn.rollback()  # the load starts with no transaction open
        restore_load.load(conn, dump_file, manifest, work_dir)
    finally:
        conn.close()
    verify_drill_target(target_conninfo, created=created)

    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT cutover_id, epoch FROM sw_meta.datastore_singleton")
            row = cur.fetchone()
    finally:
        conn.close()
    if row is None or (str(row[0]), int(row[1])) != (manifest.cutover_id, manifest.epoch):
        raise StoreError("drill check: the restored cutover row does not hold the archive's cutover and epoch")

    states = inspect_dumped_blobs(dump_file, manifest.artifact_blobs, pg_major=manifest.pg_major)
    bad = sorted(f"{digest}: {state}" for digest, state in states.items() if state != "ok")
    if bad:
        raise StoreError("drill check: artifacts are not whole in the dump: " + ", ".join(bad))


def verify_drill_counts(
    target_conninfo: str,
    manifest: DumpManifest,
    result: RestoreResult,
) -> dict[str, int]:
    """Compare restored table counts against ``manifest.row_counts``, allowing never-wider removals.

    Returns ``removed_by_never_wider`` mapping table name -> count removed; raises ``StoreError``
    on any unexpected row count mismatch.
    """
    _psycopg_mod, _sql, _ts = _psycopg()
    spec = render.backup_spec()
    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            _maj, _ver, _compat, actual_counts, _ch, _pr = _query_dump_metadata(cur, spec)
    finally:
        conn.close()

    removed: dict[str, int] = {}
    loaded = restore_data_tables()
    for tbl, expected in sorted(manifest.row_counts.items()):
        if tbl not in loaded:
            continue        # an older dump's table a restore no longer loads (the migrations seed it)
        actual = actual_counts.get(tbl)
        if actual is None:
            raise StoreError(f"drill count check: table {tbl} missing after restore")
        if actual == expected:
            continue
        if actual < expected:
            if tbl in _NEVER_WIDER_REDUCIBLE_TABLES or tbl.startswith("identity.credential_"):
                removed[tbl] = expected - actual
                continue
            raise StoreError(f"drill count check: table {tbl} lost rows ({expected} -> {actual})")
        if tbl in _STEP4_GROWABLE_TABLES or tbl.startswith("identity.credential_"):
            continue
        raise StoreError(f"drill count check: table {tbl} gained unexpected rows ({expected} -> {actual})")

    if result.mode == "same_host" and "audit.event" in manifest.row_counts:
        if actual_counts.get("audit.event", 0) < manifest.row_counts["audit.event"] + 1:
            raise StoreError("drill count check: audit.restored event not recorded")
    return removed


def verify_drill_audit_chain(target_conninfo: str) -> None:
    """Verify the security event hash chain in the restored cluster from anchor to head."""
    conn = _connect(target_conninfo, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash "
                "FROM audit.chain_head WHERE singleton"
            )
            head = cur.fetchone()
            if head is None:
                raise StoreError("drill audit verify: audit.chain_head row missing")
            last_id = int(head[0])
            chain_id = int(head[1])
            chain_hash = _to_bytes(head[2]) or bytes(32)
            pruned_below = int(head[3])
            pruned_anchor = _to_bytes(head[4])

            cur.execute(
                "SELECT id, at, kind, severity, "
                "ARRAY[subject_type, subject_id, subject_name], "
                "ARRAY[actor_type, actor_id, actor_name], "
                "CASE WHEN condition_key IS NULL THEN NULL ELSE ARRAY[condition_key, condition_state] END, "
                "undo_of, value_names, value_values, chain_version, prev_hash, hash "
                "FROM audit.event "
                "WHERE security AND id > %s "
                "ORDER BY id ASC",
                (pruned_below,),
            )
            rows = cur.fetchall()
            if not rows:
                if chain_id != 0:
                    raise StoreError("drill audit verify: chain_head references events missing from audit.event")
                return

            expected_prev = pruned_anchor if pruned_anchor is not None else bytes(32)
            last_seen_id = 0
            last_seen_hash = expected_prev
            for r in rows:
                ev_id = int(r[0])
                ver = int(r[10])
                prev_h = _to_bytes(r[11]) or b""
                ev_h = _to_bytes(r[12]) or b""
                if last_seen_id > 0 and prev_h != last_seen_hash:
                    raise StoreError(f"drill audit verify: broken chain link at event {ev_id}")
                if ver == 2:
                    cur.execute(
                        "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s))",
                        (prev_h, ev_id, r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9]),
                    )
                    calc = _to_bytes(cur.fetchone()[0]) or b""
                    if calc != ev_h:
                        raise StoreError(f"drill audit verify: hash mismatch at event {ev_id}")
                last_seen_id = ev_id
                last_seen_hash = ev_h

            if last_seen_id != chain_id or last_seen_hash != chain_hash:
                raise StoreError("drill audit verify: chain_head does not match last security event")
            if last_id < chain_id:
                raise StoreError("drill audit verify: chain_head.last_id < chain_id")
    finally:
        conn.close()


def verify_drill_self_check(target_conninfo: str) -> None:
    """Run the §7.7 start-up self-check across every login role against the throwaway DB."""
    login_roles = (
        ("owner", "sw_owner"),
        ("service_r", "sw_service_r"),
        ("service_w", "sw_service_w"),
        ("web_r", "sw_web_r"),
        ("helper_r", "sw_helper_r"),
        ("helper_w", "sw_helper_w"),
        ("backup", "sw_backup"),
        ("inventory_r", "sw_inventory_r"),
        ("inventory_w", "sw_inventory_w"),
    )
    for proc_key, role_name in login_roles:
        conn = _connect_with_role(target_conninfo, role_name, autocommit=True)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, session_user")
                cu, su = cur.fetchone()
                if str(cu) != role_name or str(su) != role_name:
                    raise RoleCheckError(f"role identity mismatch: expected {role_name}, got {cu}/{su}")

                cur.execute(
                    "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
                    "FROM pg_catalog.pg_roles WHERE rolname = current_user"
                )
                attrs = cur.fetchone()
                if attrs is None or any(bool(a) for a in attrs):
                    raise RoleCheckError(f"role {role_name} has forbidden attributes")

                cur.execute("SHOW server_version_num")
                if int(cur.fetchone()[0]) < 160000:
                    raise RoleCheckError("server version below PostgreSQL 16")

                cur.execute("SHOW server_encoding")
                if str(cur.fetchone()[0]).upper() != "UTF8":
                    raise RoleCheckError("server encoding is not UTF8")

                if proc_key != "owner":
                    cur.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_roles r ON r.oid = c.relowner WHERE r.rolname = current_user) "
                        "OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p "
                        "JOIN pg_catalog.pg_roles r ON r.oid = p.proowner WHERE r.rolname = current_user)"
                    )
                    if bool(cur.fetchone()[0]):
                        raise RoleCheckError(f"runtime role {role_name} owns database objects")

                cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
                if bool(cur.fetchone()[0]):
                    raise RestorePendingError("restore_state.restore_pending row still present after restore")

                cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton")
                st_row = cur.fetchone()
                if st_row is None:
                    raise RoleCheckError("ops.schema_state missing")
                migrate.check_compatibility(int(st_row[0]), int(st_row[1]))
        finally:
            conn.close()


def verify_drill_rls_samples(target_conninfo: str, *, restore_event: bool = True) -> int:
    """Execute 5 sample RLS checks against the restored throwaway database. Returns checks passed (5).

    ``restore_event`` False: the database was loaded without a restore run, so no ``audit.restored`` event was
    written; sample 4 then asks for any event."""
    psycopg, _sql, _ts = _psycopg()
    passed = 0

    conn = _connect_with_role(target_conninfo, "sw_service_r", autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM v_self.app_user")
            c1 = int(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM v_admin.app_user")
            c2 = int(cur.fetchone()[0])
            if c1 != 0 or c2 != 0:
                raise RoleCheckError(f"RLS sample 1 failed: unauthenticated service_r saw {c1}/{c2} rows")
            passed += 1

            cur.execute("SELECT version, toggles_on, admins_local_only, active_admin_exists FROM ctx.public_policy()")
            cur.fetchall()
            passed += 1

            cur.execute("SAVEPOINT rls_s3")
            try:
                cur.execute("SELECT count(*) FROM identity.credential_password")
            except psycopg.errors.InsufficientPrivilege:
                cur.execute("ROLLBACK TO SAVEPOINT rls_s3")
                passed += 1
            else:
                raise RoleCheckError("RLS sample 3 failed: sw_service_r read identity.credential_password")

            cur.execute("SELECT ctx.begin_task('siem')")
            if not bool(cur.fetchone()[0]):
                raise RoleCheckError("RLS sample 4 failed: ctx.begin_task('siem') refused")
            wanted = " WHERE kind = 'audit.restored'" if restore_event else ""
            cur.execute("SELECT count(*) FROM v_auditor.event" + wanted)
            if int(cur.fetchone()[0]) < 1:
                raise RoleCheckError("RLS sample 4 failed: v_auditor.event missing "
                                     + ("audit.restored" if restore_event else "events"))
            passed += 1
        conn.rollback()
    finally:
        conn.close()

    conn = _connect_with_role(target_conninfo, "sw_web_r", autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version, toggles_on, admins_local_only, active_admin_exists FROM ctx.public_policy()")
            cur.fetchall()
            cur.execute("SAVEPOINT rls_s5")
            try:
                cur.execute("SELECT count(*) FROM auth.session")
            except psycopg.errors.InsufficientPrivilege:
                cur.execute("ROLLBACK TO SAVEPOINT rls_s5")
                passed += 1
            else:
                raise RoleCheckError("RLS sample 5 failed: sw_web_r read auth.session directly")
        conn.rollback()
    finally:
        conn.close()

    return passed


def record_drill_event(
    *,
    ok: bool,
    duration_s: float,
    failures_in_a_row: int,
    removed_by_never_wider: dict[str, int],
    reason: str,
    conninfo: str | None = None,
) -> None:
    """Append an ``enterprise.db_drill`` security event (or spool if DB unreachable)."""
    summary_removed = ",".join(f"{k}={v}" for k, v in sorted(removed_by_never_wider.items()))
    values = {
        "ok": "true" if ok else "false",
        "duration_s": f"{duration_s:.2f}",
        "failures_in_a_row": str(failures_in_a_row),
        "removed_by_never_wider": summary_removed,
        "reason": reason[:4000],
    }
    severity = "info" if ok else ("high" if failures_in_a_row >= 2 else "warn")
    try:
        if conninfo is None:
            cinfo, _params, _role = _build_conninfo_for_role("owner")
        else:
            cinfo = conninfo
        conn = _connect(cinfo, autocommit=False)
        try:
            render.ensure_partitions(conn)
            with conn.cursor() as cur:
                _append_owner_security_event(
                    cur,
                    kind="enterprise.db_drill",
                    severity=severity,
                    subject=("database", "drill", "enterprise"),
                    actor=("system", "db-maint", "drill"),
                    values=values,
                )
            conn.commit()
            return
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - fall back to root audit spool if DB unavailable
        try:
            from .. import audit_spool

            audit_spool.spool_event(
                kind="enterprise.db_drill",
                severity=severity,
                subject={"type": "database", "id": "drill", "name": "enterprise"},
                actor={"type": "system", "id": "db-maint", "name": "drill"},
                data=values,
                source="root",
            )
        except Exception:  # noqa: BLE001
            log.warning("could not record enterprise.db_drill event", exc_info=True)
