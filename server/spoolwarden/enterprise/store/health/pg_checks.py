"""Enterprise PostgreSQL retention, partition pruning, cleanup, and maintenance pass."""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .... import config, datastore_mode, iso_time
from .. import audit_spool
from ..types import DrillResult, MaintenanceReport
from .probes import _fmt_utc, _last_drill_safe, _measure_disk_percent, _read_database_xml

log = logging.getLogger("spoolwarden.enterprise.health")

AUDIT_KEEP_FLOOR_DAYS = 365
AUDIT_KEEP_CAP_DAYS = 3650
CLEANUP_BATCH_LIMIT = 1000
CLEANUP_MAX_BATCHES = 50
ANALYZE_INTERVAL_DAYS = 7
DRILL_INTERVAL_DAYS = 30
BLOAT_MIN_DEAD_ROWS = 1000  # a table's dead rows count as bloat only above this; a healthy small table keeps fewer

_PART_MONTH_RE = re.compile(r"_y(\d{4})m(\d{2})$")
_PART_BOUND_TO_RE = re.compile(r"TO\s*\('([^']+)'\)")

# Batched DELETE statements for expired helper-secret auth and identity rows.
_EXPIRED_ROW_QUERIES: tuple[str, ...] = (
    "DELETE FROM auth.code_grant WHERE ref_hash IN ("
    "SELECT ref_hash FROM auth.code_grant WHERE expires_at < now() LIMIT %s)",
    "DELETE FROM auth.signin_proof WHERE ref_hash IN ("
    "SELECT ref_hash FROM auth.signin_proof WHERE expires_at < now() LIMIT %s)",
    "DELETE FROM auth.challenge WHERE id_hash IN ("
    "SELECT id_hash FROM auth.challenge WHERE expires_at < now() LIMIT %s)",
    "DELETE FROM identity.enrol_code WHERE user_id IN ("
    "SELECT user_id FROM identity.enrol_code WHERE expires_at < now() LIMIT %s)",
    "DELETE FROM identity.credential WHERE id IN ("
    "SELECT id FROM identity.credential WHERE state = 'pending' AND expires_at < now() LIMIT %s)",
)


def effective_audit_keep_days(
    events_keep_days: int | None = None,
    siem_retention_days: int | None = None,
) -> int:
    """Compute effective Enterprise audit retention in days (revision 5 §6.3, D-07).

    Takes `siem.retention_days` when it is non-zero, else `events.keep_days`,
    raising any value below the Enterprise 365-day floor to 365 and capping at 3650.
    """
    from ... import policy      # the one rule
    base = config.keep_days(config.load()) if events_keep_days is None else int(events_keep_days)
    pol = {"siem": {"retention_days": siem_retention_days or 0}}
    return policy.effective_audit_keep_days(pol, events_keep_days=base)[0]


def _manifest_partitioned_tables() -> list[tuple[str, str, int | None]]:
    """Return `(schema, table, retention_days_or_none)` for every `partition="month"` table of the manifest `render`
    applies and makes partitions for (`render.MANIFEST_PATH`)."""
    from .. import render

    manifest_path = Path(render.MANIFEST_PATH)
    if not manifest_path.is_file():
        return [("audit", "event", None), ("identity", "service_account_use", 90)]
    try:
        root = DET.fromstring(manifest_path.read_bytes())
    except (OSError, ET.ParseError, DefusedXmlException) as exc:
        log.warning("manifest.xml could not be parsed for retention: %s", exc)
        return [("audit", "event", None), ("identity", "service_account_use", 90)]
    tables: list[tuple[str, str, int | None]] = []
    for el in root.findall("table"):
        if (el.get("partition") or "").strip().lower() != "month":
            continue
        schema = (el.get("schema") or "").strip()
        name = (el.get("name") or "").strip()
        if not schema or not name:
            continue
        raw_ret = (el.get("retention-days") or "").strip()
        ret_days = int(raw_ret) if raw_ret.isdigit() else None
        tables.append((schema, name, ret_days))
    return tables or [("audit", "event", None)]


def _parse_partition_upper_bound(part_name: str, bound_expr: str | None) -> datetime | None:
    """Extract the exclusive UTC upper bound of a monthly range partition."""
    if bound_expr:
        m = _PART_BOUND_TO_RE.search(bound_expr)
        if m:
            raw = m.group(1).strip()
            dt = iso_time.parse_utc(raw.replace(" ", "T"))
            if dt is not None:
                return dt
    m_name = _PART_MONTH_RE.search(part_name)
    if m_name:
        year, month = int(m_name.group(1)), int(m_name.group(2))
        if 1 <= month <= 12:
            next_year = year + (1 if month == 12 else 0)
            next_month = (month % 12) + 1
            return datetime(next_year, next_month, 1, tzinfo=timezone.utc)
    return None


def _owner_connect_kwargs() -> dict[str, Any]:
    """Build libpq keyword arguments for the `sw_owner` role from `database.xml` (fails closed without it)."""
    from .. import conninfo

    cfg = conninfo.require_config(process="owner")
    params: dict[str, Any] = dict(conninfo.build_conninfo_params(cfg, "owner"))
    params["port"] = int(params["port"])
    params["application_name"] = "spoolwarden-owner"
    kwargs = conninfo.build_connect_kwargs(cfg, "owner")
    return {**params, **kwargs}


def _open_owner_conn():
    """Open a direct PostgreSQL connection as `sw_owner` (lazy `psycopg` import)."""
    import psycopg
    from .. import pool
    from ..errors import RestorePendingError, StoreUnavailable
    from .... import database_ask

    pool.check_restore_pending_file()
    database_ask.check()
    kwargs = _owner_connect_kwargs()    # outside the try: a missing database.xml keeps its own reason
    try:
        conn = psycopg.connect(**kwargs)
    except RestorePendingError:
        raise
    except Exception as exc:  # noqa: BLE001
        failed = StoreUnavailable(f"owner database connection failed: {exc}")
        database_ask.missed(failed)
        raise failed from exc

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            row = cur.fetchone()
        conn.rollback()
        if row and row[0]:
            raise RestorePendingError(
                "a restore has not finished: "
                "sudo spoolwarden enterprise db restore --resume (or --abandon)"
            )
    except RestorePendingError:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        sqlstate = getattr(exc, "sqlstate", None)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        if sqlstate not in ("42P01", "3F000"):
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise StoreUnavailable(f"owner restore-pending check failed: {exc}") from exc
    # Autocommit: every write below runs in its own `conn.transaction()` and commits there. Without it, the
    # first bare read opens an implicit transaction, every later block becomes a savepoint inside it, and
    # close() rolls back all of the pass (dropped partitions, cleaned rows, notes).
    conn.autocommit = True
    return conn


def _list_child_partitions(cur: Any, schema: str, table: str) -> list[tuple[str, datetime]]:
    cur.execute(
        "SELECT c.relname, pg_catalog.pg_get_expr(c.relpartbound, c.oid) "
        "FROM pg_catalog.pg_inherits i "
        "JOIN pg_catalog.pg_class p ON p.oid = i.inhparent "
        "JOIN pg_catalog.pg_namespace pn ON pn.oid = p.relnamespace "
        "JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid "
        "WHERE pn.nspname = %s AND p.relname = %s "
        "ORDER BY c.relname ASC",
        (schema, table),
    )
    out: list[tuple[str, datetime]] = []
    for relname, bound_expr in cur.fetchall():
        upper = _parse_partition_upper_bound(str(relname), bound_expr)
        if upper is not None:
            out.append((str(relname), upper))
    out.sort(key=lambda item: item[1])
    return out


def _effective_db_audit_keep_days(cur: Any) -> int | None:
    """The audit retention by the settings that hold now: the newest policy document and `events.keep_days`, not the
    `audit_keep_days` column an earlier save wrote. None when either cannot be read: nothing is deleted then."""
    try:
        from ... import policy
        cur.execute("SELECT document FROM policy.document ORDER BY version DESC LIMIT 1")
        row = cur.fetchone()
        if row is None:
            raise LookupError("there is no policy document")
        return effective_audit_keep_days(config.keep_days(config.load()),
                                         policy._parse_xml(row[0])["siem"]["retention_days"])
    except Exception:  # noqa: BLE001
        log.error("the audit retention could not be read: no audit record is removed", exc_info=True)
        return None


def _siem_active_targets(cur: Any) -> frozenset[str]:
    """The SIEM targets forwarding sends to under the newest policy document (`siem.syslog_host` -> syslog,
    `siem.webhook_url` -> webhook); empty while forwarding is off. A document that cannot be read counts as every
    target active, so retention waits rather than drops."""
    cur.execute("SELECT toggles_on, document FROM policy.document ORDER BY version DESC LIMIT 1")
    row = cur.fetchone()
    if row is None or row[0] is None or "siem_forwarding" not in row[0]:
        return frozenset()
    try:
        from ... import policy
        siem_cfg = policy._parse_xml(row[1]).get("siem") or {}
    except Exception as exc:  # noqa: BLE001
        log.warning("SIEM targets could not be read from the policy document: %s", exc)
        return frozenset({"syslog", "webhook"})
    targets = set()
    if str(siem_cfg.get("syslog_host") or "").strip():
        targets.add("syslog")
    if str(siem_cfg.get("webhook_url") or "").strip():
        targets.add("webhook")
    return frozenset(targets)


def _prune_audit_partition(conn: Any, schema: str, table: str, part_name: str, keep_days: int, now: datetime) -> bool:
    """Drop one expired `audit.event` partition in a single transaction under `lock_timeout='5s'`.

    Returns True if dropped, False if refused by SIEM lag guard or deferred due to lock timeout.
    """
    import psycopg
    from psycopg import sql

    part_fq = f"{schema}.{part_name}"
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")

                cur.execute(
                    sql.SQL("SELECT count(*), max(id) FROM {}.{}").format(
                        sql.Identifier(schema),
                        sql.Identifier(part_name),
                    )
                )
                count_row = cur.fetchone()
                removed = int(count_row[0] or 0) if count_row else 0
                max_id = int(count_row[1]) if (count_row and count_row[1] is not None) else None

                # SIEM lag guard: refuse to drop ahead of the cursor of any active forwarding target so
                # undelivered audit events are never pruned before SIEM receives them.
                if max_id is not None:
                    active = _siem_active_targets(cur)
                    cur.execute("SELECT target, last_id FROM audit.siem_target")
                    cursors = {str(t): int(lid) for t, lid in cur.fetchall()}
                    for target_name in sorted(active):
                        last_id = cursors.get(target_name)
                        if last_id is None:
                            log.info(
                                "retention refused for %s: SIEM target %s has no delivered cursor",
                                part_fq,
                                target_name,
                            )
                            return False
                        if last_id < max_id:
                            log.info(
                                "retention refused for %s: SIEM target %s at id %s < partition max %s",
                                part_fq,
                                target_name,
                                last_id,
                                max_id,
                            )
                            return False

                anchor_hash: bytes | None = None
                if max_id is not None:
                    cur.execute(
                        sql.SQL(
                            "SELECT hash FROM {}.{} WHERE security AND hash IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1"
                        ).format(sql.Identifier(schema), sql.Identifier(part_name))
                    )
                    arow = cur.fetchone()
                    if arow is not None and arow[0] is not None:
                        anchor_hash = bytes(arow[0])

                # the event's storage time: no earlier than the event before it (api.event_append's rule)
                cur.execute(
                    "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash, "
                    "greatest(clock_timestamp(), last_stored_at) "
                    "FROM audit.chain_head FOR UPDATE"
                )
                head = cur.fetchone()
                if head is None:
                    raise RuntimeError("audit.chain_head singleton row missing")
                last_id = int(head[0])
                chain_hash = bytes(head[2])
                pruned_below = int(head[3])
                pruned_anchor_hash = bytes(head[4]) if head[4] is not None else None
                stored_at = head[5]

                below_id = max(pruned_below, max_id) if max_id is not None else pruned_below
                new_anchor = anchor_hash if anchor_hash is not None else pruned_anchor_hash

                # Step 2: audit.prune_log
                cur.execute(
                    "INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (part_fq, below_id, anchor_hash, removed, keep_days),
                )

                # Step 3: update chain_head prune anchor
                cur.execute(
                    "UPDATE audit.chain_head SET pruned_below = %s, pruned_anchor_hash = %s",
                    (below_id, new_anchor),
                )

                # Step 4: plain DETACH PARTITION (transactional; never CONCURRENTLY)
                cur.execute(
                    sql.SQL("ALTER TABLE {}.{} DETACH PARTITION {}.{}").format(
                        sql.Identifier(schema),
                        sql.Identifier(table),
                        sql.Identifier(schema),
                        sql.Identifier(part_name),
                    )
                )

                # Step 5: DROP TABLE
                cur.execute(
                    sql.SQL("DROP TABLE {}.{}").format(
                        sql.Identifier(schema),
                        sql.Identifier(part_name),
                    )
                )

                # Step 6: append audit.pruned security event inside the same transaction
                nid = last_id + 1
                subject = ["hub", "audit", "audit"]
                actor = ["cli", "maintenance", "maintenance"]
                values_map = {
                    "below_id": str(below_id),
                    "keep_days": str(keep_days),
                    "partition": part_fq,
                    "removed": str(removed),
                }
                if new_anchor is not None:
                    # the hash the first kept chained event follows (this partition's last, else the earlier prune's):
                    # the chained record `enterprise audit verify` trusts for the start of the chain
                    values_map["anchor_hash"] = new_anchor.hex()
                names = sorted(values_map)
                vals = [values_map[k] for k in names]

                cur.execute(
                    "SELECT pg_catalog.sha256(%s::bytea || audit.payload_v2("
                    "%s::bigint, %s::timestamptz, %s::text, %s::text, "
                    "%s::text[], %s::text[], NULL::text[], NULL::bigint, "
                    "%s::text[], %s::text[]))",
                    (chain_hash, nid, now, "audit.pruned", "info", subject, actor, names, vals),
                )
                new_hash = bytes(cur.fetchone()[0])

                cur.execute(
                    "UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s, last_stored_at = %s",
                    (nid, nid, new_hash, stored_at),
                )
                cur.execute(
                    "INSERT INTO audit.event ("
                    "id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
                    "actor_type, actor_id, actor_name, actor_user_id, condition_key, condition_state, "
                    "undo_of, security, value_names, value_values, chain_version, prev_hash, hash"
                    ") VALUES ("
                    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, true, %s, %s, 2, %s, %s"
                    ")",
                    (
                        nid,
                        stored_at,
                        now,
                        "audit.pruned",
                        "info",
                        subject[0],
                        subject[1],
                        subject[2],
                        actor[0],
                        actor[1],
                        actor[2],
                        names,
                        vals,
                        chain_hash,
                        new_hash,
                    ),
                )
        return True
    except psycopg.errors.LockNotAvailable:
        log.warning("retention lock timeout on %s; will retry on next pass", part_fq)
        return False


def _prune_generic_partition(conn: Any, schema: str, table: str, part_name: str) -> bool:
    """Drop one expired non-audit monthly partition in a single transaction under `lock_timeout='5s'`."""
    import psycopg
    from psycopg import sql

    part_fq = f"{schema}.{part_name}"
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(
                    sql.SQL("ALTER TABLE {}.{} DETACH PARTITION {}.{}").format(
                        sql.Identifier(schema),
                        sql.Identifier(table),
                        sql.Identifier(schema),
                        sql.Identifier(part_name),
                    )
                )
                cur.execute(
                    sql.SQL("DROP TABLE {}.{}").format(
                        sql.Identifier(schema),
                        sql.Identifier(part_name),
                    )
                )
        return True
    except psycopg.errors.LockNotAvailable:
        log.warning("retention lock timeout on %s; will retry on next pass", part_fq)
        return False


def _cleanup_expired_rows(owner_conn: Any) -> int:
    """Batch-delete expired flow rows and code grants (<= 1,000 per batch)."""
    total = 0

    # 1. Service/API expired flow tables via api.cleanup_expired_flows (helper_w task 'maintenance')
    try:
        from .. import get as get_store
        from ..repos import ops as ops_repo
        helper_store = get_store("helper")
        if helper_store.write is not None:
            for _ in range(CLEANUP_MAX_BATCHES):
                with helper_store.write.helper() as tx:
                    deleted = int(ops_repo.cleanup_expired_flows(tx, limit=CLEANUP_BATCH_LIMIT))
                total += deleted
                if deleted < CLEANUP_BATCH_LIMIT:
                    break
    except Exception as exc:  # noqa: BLE001
        log.warning("api.cleanup_expired_flows skipped or failed: %s", exc)

    # 2. Helper-secret expired tables (code_grant, signin_proof, enrol_code, pending credential) in <= 1,000 batches
    for delete_sql in _EXPIRED_ROW_QUERIES:
        for _ in range(CLEANUP_MAX_BATCHES):
            with owner_conn.transaction():
                with owner_conn.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '5s'")
                    cur.execute(delete_sql, (CLEANUP_BATCH_LIMIT,))
                    n = max(0, int(cur.rowcount or 0))
            total += n
            if n < CLEANUP_BATCH_LIMIT:
                break

    return total


def _vacuum_bloated(owner_conn: Any) -> None:
    """VACUUM the tables whose dead rows count as bloat, so the command the Checks row names clears the row."""
    from psycopg import sql

    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT s.schemaname, s.relname FROM pg_catalog.pg_stat_user_tables s "
            "JOIN pg_catalog.pg_tables t ON t.schemaname = s.schemaname AND t.tablename = s.relname "
            "WHERE t.tableowner = current_user AND s.n_dead_tup > %s ORDER BY 1, 2",
            (BLOAT_MIN_DEAD_ROWS,),
        )
        tables = [(str(s), str(t)) for s, t in cur.fetchall()]
        for schema, table in tables:    # a table another session holds is left for the next pass
            cur.execute(sql.SQL("VACUUM (SKIP_LOCKED, ANALYZE) {}.{}").format(
                sql.Identifier(schema), sql.Identifier(table)))


def _measure_bloat_percent(owner_conn: Any) -> float:
    """Dead rows of the tables that have many, against those and every table's live rows. The live count of
    `pg_class` stands in for statistics a power cut lost."""
    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(s.n_dead_tup) FILTER (WHERE s.n_dead_tup > %s), 0), "
            "COALESCE(SUM(GREATEST(s.n_live_tup, c.reltuples::bigint, 0)), 0) "
            "+ COALESCE(SUM(s.n_dead_tup) FILTER (WHERE s.n_dead_tup > %s), 0) "
            "FROM pg_catalog.pg_stat_user_tables s JOIN pg_catalog.pg_class c ON c.oid = s.relid",
            (BLOAT_MIN_DEAD_ROWS, BLOAT_MIN_DEAD_ROWS),
        )
        row = cur.fetchone()
    if not row:
        return 0.0
    dead, total = int(row[0] or 0), int(row[1] or 0)
    if total <= 0:
        return 0.0
    return round((dead / total) * 100.0, 2)


def _get_ops_note(owner_conn: Any, name: str) -> tuple[datetime, str] | None:
    with owner_conn.cursor() as cur:
        cur.execute("SELECT at, value FROM ops.note WHERE name = %s", (name,))
        row = cur.fetchone()
    if row is None:
        return None
    return (row[0], str(row[1]))


def _set_ops_note(owner_conn: Any, name: str, value: str, now: datetime) -> None:
    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ops.note (name, at, value) VALUES (%s, %s, %s) "
                "ON CONFLICT (name) DO UPDATE SET at = EXCLUDED.at, value = EXCLUDED.value",
                (name, now, value[:200]),
            )


def _run_weekly_analyze(owner_conn: Any, now: datetime) -> bool:
    from psycopg import sql

    note = _get_ops_note(owner_conn, "db_last_analyze")
    if note is not None:
        last_at = iso_time.parse_utc(note[1]) or note[0]
        if last_at is not None and (now - last_at.astimezone(timezone.utc)) < timedelta(days=ANALYZE_INTERVAL_DAYS):
            return False

    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT schemaname, tablename FROM pg_catalog.pg_tables "
            "WHERE tableowner = current_user ORDER BY schemaname, tablename"
        )
        tables = [(str(s), str(t)) for s, t in cur.fetchall()]

    for schema, table in tables:
        with owner_conn.transaction():
            with owner_conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(sql.SQL("ANALYZE {}.{}").format(sql.Identifier(schema), sql.Identifier(table)))

    _set_ops_note(owner_conn, "db_last_analyze", _fmt_utc(now), now)
    return True


def _monthly_drill_due(owner_conn: Any, now: datetime) -> bool:
    try:
        last_res = _last_drill_safe()
    except datastore_mode.DatastoreRefused:
        # The health probe reports the refusal. Keep scheduling from the database note.
        last_res = None
    if last_res is not None:
        return (now - last_res.at.astimezone(timezone.utc)) >= timedelta(days=DRILL_INTERVAL_DAYS)
    note = _get_ops_note(owner_conn, "db_last_drill")
    if note is not None:
        last_at = iso_time.parse_utc(note[1]) or note[0]
        if last_at is not None:
            return (now - last_at.astimezone(timezone.utc)) >= timedelta(days=DRILL_INTERVAL_DAYS)
    # Only auto-trigger an initial drill if a backup archive already exists on this host.
    backups_dir = config.paths().backups
    try:
        if backups_dir.is_dir() and any(backups_dir.glob("spoolwarden-backup-*")):
            return True
    except OSError:
        pass
    return False


def _emit_maintenance_event(report: MaintenanceReport, now: datetime) -> None:
    try:
        from .. import get as get_store
        helper_store = get_store("helper")
        if helper_store.write is None:
            return
        with helper_store.write.helper() as tx:
            tx.event(
                "enterprise.db_state",
                {"type": "hub", "id": "enterprise_db", "name": "Enterprise database"},
                {"type": "cli", "id": "maintenance", "name": "maintenance"},
                {
                    "action": "maintain",
                    "spool_drained": str(report.spool_drained),
                    "spool_broken": str(report.spool_broken),
                    "partitions_dropped": str(len(report.partitions_dropped)),
                    "flows_cleaned": str(report.flows_cleaned),
                    "bloat_percent": str(report.bloat_percent),
                    "disk_percent": str(report.disk_percent),
                    "analyzed": "1" if report.analyzed else "0",
                },
                severity="info",
                at=now,
                has_state_change=False,
            )
    except Exception as exc:  # noqa: BLE001 - maintenance report still succeeds
        log.warning("could not record maintenance audit event: %s", exc)


def _check_admin_sign_in() -> None:
    """`users.check_admin_sign_in` for the maintenance pass; never raises (the rest of the pass still reports)."""
    try:
        from ... import users
        users.check_admin_sign_in("maintenance")
    except Exception as exc:  # noqa: BLE001 - the next pass checks again
        log.error("could not check that an administrator can sign in: %s", exc)


def run_maintenance(*, include_drill: bool = False) -> MaintenanceReport:
    """Run the scheduled Enterprise PostgreSQL maintenance pass (`spoolwarden enterprise db maintain`)."""
    from .. import pool, render

    pool.check_restore_pending_file()
    now = datetime.now(timezone.utc)

    dropped: list[str] = []
    db_cfg = _read_database_xml()

    owner_conn = _open_owner_conn()
    try:
        # 1. Ensure monthly partitions three months ahead, first: spooled events need this month's partition, and
        #    nothing the drain meets may hold it back.
        with owner_conn.transaction():
            with owner_conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
            render.ensure_partitions(owner_conn)

        # 2. Drain the root audit spool (a file the store refuses is set aside, see audit_spool.drain).
        try:
            spool_drained, spool_broken = audit_spool.drain(source="root")
        except Exception as exc:  # noqa: BLE001 - the rest of maintenance still runs; the backlog stays in Checks
            log.error("root audit spool could not be drained: %s", exc)
            spool_drained, spool_broken = 0, 0

        # 3. Manifest-driven partition retention.
        with owner_conn.cursor() as cur:
            audit_keep = _effective_db_audit_keep_days(cur)

        for schema, table, manifest_ret in _manifest_partitioned_tables():
            if (schema, table) == ("audit", "event"):
                if audit_keep is None:
                    continue
                keep_days = audit_keep
            elif manifest_ret is not None and manifest_ret > 0:
                keep_days = manifest_ret
            else:
                continue

            cutoff = now - timedelta(days=keep_days)
            with owner_conn.cursor() as cur:
                parts = _list_child_partitions(cur, schema, table)

            for part_name, upper_bound in parts:
                if upper_bound > cutoff:
                    continue
                if (schema, table) == ("audit", "event"):
                    if _prune_audit_partition(owner_conn, schema, table, part_name, keep_days, now):
                        dropped.append(f"{schema}.{part_name}")
                else:
                    if _prune_generic_partition(owner_conn, schema, table, part_name):
                        dropped.append(f"{schema}.{part_name}")

        # 4. Batch-delete expired flow rows and code grants (<= 1,000 per batch).
        flows_cleaned = _cleanup_expired_rows(owner_conn)

        # 5. Bloat & disk checks, persisted in ops.note for non-root readers.
        _vacuum_bloated(owner_conn)
        bloat_percent = _measure_bloat_percent(owner_conn)
        disk_percent = _measure_disk_percent(db_cfg["mode"]) or 0.0
        _set_ops_note(owner_conn, "db_bloat_percent", f"{bloat_percent:.2f}", now)
        _set_ops_note(owner_conn, "db_disk_percent", f"{disk_percent:.2f}", now)
        if db_cfg["mode"] == "remote":     # the Hub cannot open a CA file that is root's alone
            from .. import server_ca
            differs = server_ca.differs(str(db_cfg["server"].get("sslrootcert") or ""))
            _set_ops_note(owner_conn, "db_ca_differs", "1" if differs else "0", now)

        # 6. Weekly ANALYZE.
        analyzed = _run_weekly_analyze(owner_conn, now)

        # 7. Monthly restore drill (or explicit include_drill=True).
        drill_result: DrillResult | None = None
        if include_drill or _monthly_drill_due(owner_conn, now):
            from .. import drill
            drill_result = drill.run_drill()
            _set_ops_note(owner_conn, "db_last_drill", _fmt_utc(drill_result.at), now)
    finally:
        owner_conn.close()

    # 8. The admin-login-lost condition: raised while multi-user login is on and no administrator can sign in,
    #    cleared when one can.
    _check_admin_sign_in()

    report = MaintenanceReport(
        spool_drained=spool_drained,
        spool_broken=spool_broken,
        partitions_dropped=tuple(dropped),
        flows_cleaned=flows_cleaned,
        bloat_percent=bloat_percent,
        disk_percent=disk_percent,
        analyzed=analyzed,
        drill=drill_result,
    )
    _emit_maintenance_event(report, now)
    return report
