"""6-step crash-safe in-place Enterprise PostgreSQL restore orchestration."""
from __future__ import annotations

import contextlib
import hmac
import logging
import os
import secrets
import shutil
import stat
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .... import config, safe_fs
from ....station.page import catalogue_text
from .. import migrate, render
from ..errors import RestorePendingError, StoreError, StoreUnavailable
from ..types import DumpManifest, RestoreResult
from .live_state import (
    _capture_live_state,
    _file_store_last_id,
    _identity_values,
    _raise_saved_ids,
    _read_live_state,
    _write_disaster_live_state,
)
from . import locks
from .models import (
    DATASTORE_SINGLETON,
    _ISO_YM_RE,
    _MONTH_PART_RE,
    _SEEDED_TABLES,
    WORK_KEEP_DAYS,
    _atomic_write_bytes,
    _build_conninfo_for_role,
    _connect,
    _default_role_name,
    _marker_present,
    _params_from_conninfo,
    _psycopg,
    _read_marker,
    _sha256_file,
    _to_bytes,
    _unlink_path,
    _utc_iso,
    _utc_now,
    _write_marker,
    default_marker_path,
    find_pg_binary,
    manifest_sidecar_path,
    read_dump_manifest,
)
from .never_wider import (
    _EMPTY_LIVE_BOUND,
    _EMPTY_LIVE_REFUSAL,
    _EMPTY_LIVE_RESUMED,
    _NO_ADMIN_LEFT,
    _NO_ADMIN_LEFT_RESUMED,
    _NO_ADMIN_LEFT_STEP_4,
    _accounts_after_never_wider,
    _apply_disaster_invalidation,
    _apply_never_wider,
    _canon,
    _carry_live_sets,
    _dump_principals,
    _empty_live_needs_disaster,
    _refuse_preflight,
    _revoke_all_restored_sessions,
    _takes_admin_sign_in_to_zero,
    _write_fresh_ctx_key,
)
from .pg_dump_restore import (
    _copy_dump_in,
    _infer_dump_version,
    _load_restore_data,
    _prepare_restore_load,
    _schema_only_tables,
    _secret_table_cols,
    _take_pre_restore_dump,
    refuse_bound_archive,
)

log = logging.getLogger(__name__)    # restore events


def _month_bounds(year: int, month: int) -> tuple[str, str]:
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return start.strftime("%Y-%m-%dT00:00:00Z"), end.strftime("%Y-%m-%dT00:00:00Z")


def _iter_months(lo_text: str | None, hi_text: str | None) -> list[tuple[int, int]]:
    if not lo_text or not hi_text:
        return []
    m_lo = _ISO_YM_RE.match(lo_text.strip())
    m_hi = _ISO_YM_RE.match(hi_text.strip())
    if not m_lo or not m_hi:
        return []
    y, m = int(m_lo.group(1)), int(m_lo.group(2))
    ey, em = int(m_hi.group(1)), int(m_hi.group(2))
    out: list[tuple[int, int]] = []
    while (y, m) <= (ey, em):
        out.append((y, m))
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return out


def _ensure_restore_partitions(
    cur: Any,
    toc_tables: set[tuple[str, str]],
    dump_manifest: DumpManifest | None,
) -> None:
    """Create every monthly range partition needed by the dump's data and ranges."""
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute(
        "SELECT n.nspname, c.relname "
        "FROM pg_catalog.pg_partitioned_table pt "
        "JOIN pg_catalog.pg_class c ON c.oid = pt.partrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "ORDER BY n.nspname, c.relname"
    )
    parents = {(str(sch), str(tbl)) for sch, tbl in cur.fetchall()}

    needed: set[tuple[str, str, int, int]] = set()
    for sch, rel in toc_tables:
        m = _MONTH_PART_RE.match(rel)
        if m and (sch, m.group(1)) in parents:
            needed.add((sch, m.group(1), int(m.group(2)), int(m.group(3))))

    if dump_manifest is not None:
        for fq, (lo, hi) in dump_manifest.partition_ranges.items():
            if "." not in fq:
                continue
            sch, parent = fq.split(".", 1)
            if (sch, parent) not in parents:
                continue
            for yr, mo in _iter_months(lo, hi):
                needed.add((sch, parent, yr, mo))

    now = _utc_now()
    next_mo_y, next_mo = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    for sch, parent in parents:
        needed.add((sch, parent, now.year, now.month))
        needed.add((sch, parent, next_mo_y, next_mo))

    for sch, parent, yr, mo in sorted(needed):
        part_name = f"{parent}_y{yr:04d}m{mo:02d}"
        lo_iso, hi_iso = _month_bounds(yr, mo)
        cur.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {sch}.{part} PARTITION OF {sch}.{parent} "
                "FOR VALUES FROM ({lo}) TO ({hi})"
            ).format(
                sch=sql.Identifier(sch),
                part=sql.Identifier(part_name),
                parent=sql.Identifier(parent),
                lo=sql.Literal(lo_iso),
                hi=sql.Literal(hi_iso),
            )
        )


def _ensure_restore_state_table(cur: Any) -> None:
    cur.execute("CREATE SCHEMA IF NOT EXISTS restore_state")
    cur.execute("REVOKE ALL ON SCHEMA restore_state FROM PUBLIC")
    cur.execute(
        "CREATE TABLE IF NOT EXISTS restore_state.restore_pending ("
        "singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), "
        "restore_id text NOT NULL, "
        "step text NOT NULL CHECK (step IN ('started', 'schema', 'loaded')), "
        "dump_sha256 bytea NOT NULL, "
        "started_at timestamptz NOT NULL DEFAULT now())"
    )


_ROLE_TABLES = {("policy", "role"), ("policy", "role_grant")}     # the tables of the built-in roles
_ENABLE = {"O": "ENABLE", "R": "ENABLE REPLICA", "A": "ENABLE ALWAYS"}    # pg_trigger.tgenabled -> how it is set back
# the triggers of ours on the tables named (two arrays: schemas, names) and on their partitions, with how each is set;
# PostgreSQL's own (foreign keys) are internal, and a constraint trigger has a constraint
_TRIGGERS_SQL = """WITH RECURSIVE loaded(relid) AS (
    SELECT pg_catalog.to_regclass(pg_catalog.format('%%I.%%I', s, t))::oid
    FROM unnest(%s::text[], %s::text[]) AS named(s, t)
  UNION
    SELECT i.inhrelid FROM pg_catalog.pg_inherits i JOIN loaded l ON i.inhparent = l.relid
)
SELECT n.nspname::text, c.relname::text, g.tgname::text, g.tgenabled::text
FROM loaded l
JOIN pg_catalog.pg_trigger g ON g.tgrelid = l.relid AND NOT g.tgisinternal AND g.tgconstraint = 0
JOIN pg_catalog.pg_class c ON c.oid = l.relid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
ORDER BY 1, 2, 3"""


def _delete_migration_seeded_rows(cur: Any, toc_tables: set[tuple[str, str]]) -> None:
    """Delete migration-seeded rows right before step 3's data-only pg_restore. The caller has the triggers off."""
    _psycopg_mod, sql, _ts = _psycopg()
    for sch, tbl in _SEEDED_TABLES:
        if (sch, tbl) not in toc_tables:
            continue
        cur.execute("SELECT to_regclass(%s)", (f"{sch}.{tbl}",))
        if cur.fetchone()[0] is None:
            continue
        cur.execute(
            sql.SQL("DELETE FROM {}.{}").format(sql.Identifier(sch), sql.Identifier(tbl))
        )


# identity columns of the tables a dump carries (and helper_attempt); their sequences follow the loaded rows
_IDENTITY_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("policy", "document", "version"),
    ("audit", "prune_log", "id"),
    ("identity", "helper_attempt", "id"),
    ("inventory", "vendor", "id"),
    ("inventory", "filament", "id"),
    ("inventory", "spool", "id"),
    ("inventory", "import_report", "id"),
    ("inventory", "rating_v1", "added"),
    ("ops", "follow_queue", "id"),
    ("ops", "rule_intent", "seq"),
    ("monitoring", "sample", "id"),
    ("delivery", "push_subscription", "seq"),
    ("delivery", "webhook_rule", "seq"),
    ("delivery", "webhook_delivery", "seq"),
    ("delivery", "pm_webhook_delivery", "seq"),
    ("printer", "registry", "seq"),
    ("printer", "care_entry", "seq"),
    ("devices", "station_request", "row_id"),
    ("intake", "read_stamp", "id"),
    ("intake", "order_line", "seq"),
    ("profiles", "line", "seq"),
)


ID_GAP = 1000  # how far new ids jump when the live database's own could not be read


def _ids_gap(live: dict[str, Any]) -> int:
    """The gap new ids leave: always in disaster mode, and whenever the live database's ids were not read."""
    return ID_GAP if live.get("mode") != "same_host" or live.get("identity_values") is None else 0


def _sync_identity_sequences(cur: Any, live_ids: dict[tuple[str, str, str], int] | None, gap: int) -> None:
    """After a data-only pg_restore: every identity sequence goes past the rows, its restored value and the value the
    live database had before the restore (`live_ids`), plus `gap`."""
    _psycopg_mod, sql, _ts = _psycopg()
    for sch, tbl, col, restored in _identity_values(cur):
        cur.execute(sql.SQL("SELECT max({}) FROM {}.{}").format(*map(sql.Identifier, (col, sch, tbl))))
        top = max(restored, int(cur.fetchone()[0] or 0), (live_ids or {}).get((sch, tbl, col), 0)) + gap
        if top > 0:
            cur.execute("SELECT pg_catalog.setval(pg_catalog.pg_get_serial_sequence(format('%%I.%%I', %s::text, "
                        "%s::text), %s), %s, true)", (sch, tbl, col, top))


def _raise_selection_generations(cur: Any, live: dict[str, int] | None, gap: int) -> None:
    """The built-in inventory's selection, whose data a restore brings back, goes one past the higher of the restored
    and the live generation; with no live value (None) only the restored one counts. `gap` is added. Another inventory's
    server was not restored (D472): it keeps the higher of the two, so that no rotation is taken back."""
    cur.execute("SELECT to_regclass('ops.inventory_selection') IS NOT NULL")
    if not cur.fetchone()[0]:
        return
    cur.execute("SELECT selection_key, generation FROM ops.inventory_selection")
    restored = {str(key): int(generation) for key, generation in cur.fetchall()}
    from ....inventory_backends import NATIVE_URL
    from ....inventory_identity import selection_key     # not at the top: it reaches back into the store package
    built_in = selection_key("native", NATIVE_URL, False)
    for key in sorted(restored.keys() | (live or {}).keys()):
        generation = max(restored.get(key, 0), (live or {}).get(key, 0))
        if key == built_in:
            generation += 1 + gap
        elif restored.get(key) == generation:
            continue        # nothing to take forward
        cur.execute("INSERT INTO ops.inventory_selection (selection_key, generation) VALUES (%s, %s) "
                    "ON CONFLICT (selection_key) DO UPDATE SET generation = excluded.generation", (key, generation))


def _ids_gap_text(live: dict[str, Any]) -> str:
    """What a restore's result says when it left a gap in the ids, else ""."""
    if not _ids_gap(live):
        return ""
    return catalogue_text(
        "ent_db_restore_id_gap",
        "The ids the database had given out could not all be read, so new ids start {gap} higher than the highest "
        "known.", gap=str(ID_GAP))


def _with_note(details: str, note: str) -> str:
    return f"{details}. {note}" if note else details


def _read_builtin_roles(cur: Any) -> tuple[list[str], list[tuple[Any, ...]], list[str], list[tuple[Any, ...]]]:
    """The built-in ``policy.role`` rows and their ``policy.role_grant`` rows as the migrations seeded them:
    ``(role columns, role rows, grant columns, grant rows)``."""
    _psycopg_mod, sql, _ts = _psycopg()
    role_cols = _secret_table_cols(cur, "policy", "role")
    grant_cols = _secret_table_cols(cur, "policy", "role_grant")
    cur.execute(
        sql.SQL("SELECT {} FROM policy.role WHERE builtin ORDER BY id").format(
            sql.SQL(", ").join(sql.Identifier(c) for c in role_cols)
        )
    )
    roles = [tuple(r) for r in cur.fetchall()]
    cur.execute(
        sql.SQL(
            "SELECT {} FROM policy.role_grant WHERE role_id IN (SELECT id FROM policy.role WHERE builtin) "
            "ORDER BY role_id, scope, name"
        ).format(sql.SQL(", ").join(sql.Identifier(c) for c in grant_cols))
    )
    grants = [tuple(r) for r in cur.fetchall()]
    return role_cols, roles, grant_cols, grants


def _reset_builtin_roles(
    cur: Any,
    seed: tuple[list[str], list[tuple[Any, ...]], list[str], list[tuple[Any, ...]]] | None,
) -> list[str]:
    """Step 4, before the role triggers are back on: the built-in roles and their grants become the shipped ones
    (read in step 2), whatever the dump held; a role the dump calls built-in that is not becomes a custom role (so
    the never-wider rules treat it as one). Returns ``builtin_role_reset:<id>`` for every role that differed."""
    if seed is None:
        raise StoreError("the shipped built-in roles were not read before the load")
    _psycopg_mod, sql, _ts = _psycopg()
    role_cols, seed_roles, grant_cols, seed_grants = seed
    id_at = role_cols.index("id")
    rid_at = grant_cols.index("role_id")
    seed_ids = {str(r[id_at]) for r in seed_roles}
    changes: list[str] = []

    cur.execute("SELECT id FROM policy.role WHERE builtin")
    for (rid,) in cur.fetchall():
        if str(rid) not in seed_ids:
            cur.execute("UPDATE policy.role SET builtin = false WHERE id = %s", (str(rid),))
            changes.append(f"builtin_role_reset:{rid}")

    role_keys = [role_cols.index(c) for c in ("id", "builtin", "device", "admin_class") if c in role_cols]
    grant_keys = [grant_cols.index(c) for c in ("role_id", "scope", "name", "level")]

    def canon_rows(rows: list[tuple[Any, ...]], keys: list[int]) -> set[tuple[Any, ...]]:
        return {tuple(_canon(r[i]) for i in keys) for r in rows}

    for role_row in seed_roles:
        rid = str(role_row[id_at])
        want_grants = [g for g in seed_grants if str(g[rid_at]) == rid]
        cur.execute(
            sql.SQL("SELECT {} FROM policy.role WHERE id = %s").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in role_cols)
            ),
            (rid,),
        )
        have_role = cur.fetchone()
        cur.execute(
            sql.SQL("SELECT {} FROM policy.role_grant WHERE role_id = %s").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in grant_cols)
            ),
            (rid,),
        )
        have_grants = [tuple(r) for r in cur.fetchall()]
        role_same = have_role is not None and canon_rows([tuple(have_role)], role_keys) == canon_rows(
            [role_row], role_keys
        )
        if role_same and canon_rows(have_grants, grant_keys) == canon_rows(want_grants, grant_keys):
            continue
        changes.append(f"builtin_role_reset:{rid}")
        if have_role is None:
            cur.execute(
                sql.SQL("INSERT INTO policy.role ({}) VALUES ({})").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in role_cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in role_cols),
                ),
                list(role_row),
            )
        elif not role_same:
            cur.execute(
                sql.SQL("UPDATE policy.role SET ({}) = ROW({}) WHERE id = %s").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in role_cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in role_cols),
                ),
                [*role_row, rid],
            )
        cur.execute("DELETE FROM policy.role_grant WHERE role_id = %s", (rid,))
        for g in want_grants:
            cur.execute(
                sql.SQL("INSERT INTO policy.role_grant ({}) VALUES ({})").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in grant_cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in grant_cols),
                ),
                list(g),
            )
    return changes


def _refuse_schema_only_rows(cur: Any) -> None:
    """Step 4 refuses a load that left rows in a table whose data no dump carries (sessions, seals, codes...)."""
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute("SELECT to_regclass('production.lifecycle_edge')")
    if cur.fetchone()[0] is not None:
        # The restore trusts only the pinned local transition guards, never the rows or expressions of a dump.
        cur.execute("SELECT encode(sha256(convert_to(string_agg(concat_ws('|',machine,from_state,to_state,guard),"
                    "chr(10) ORDER BY machine COLLATE \"C\",from_state COLLATE \"C\",to_state COLLATE \"C\"),'UTF8')),'hex') "
                    "FROM production.lifecycle_edge")
        if cur.fetchone()[0] != "7139667744d1eed8851789472965bfc78d9b981aa1011848e422659d173c4989":
            raise StoreError("the restored production lifecycle guard catalogue differs from the installed contract")
    for sch, tbl in _schema_only_tables():
        cur.execute("SELECT to_regclass(%s)", (f"{sch}.{tbl}",))
        if cur.fetchone()[0] is None:
            continue
        cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {}.{})").format(sql.Identifier(sch), sql.Identifier(tbl)))
        if bool(cur.fetchone()[0]):
            raise StoreError(f"the restored data holds rows in {sch}.{tbl}, which no dump carries; restore refused")


def _append_owner_security_event(
    cur: Any,
    *,
    kind: str,
    severity: str,
    subject: tuple[str, str, str],
    actor: tuple[str, str, str],
    values: dict[str, str],
) -> int:
    """Append a hash-chained security event as ``sw_owner`` using ``audit.payload_v2``."""
    at = _utc_now()
    # stored no earlier than the event before it (api.event_append's rule): ids and partitions advance together
    cur.execute(
        "SELECT last_id, chain_hash, greatest(clock_timestamp(), last_stored_at) "
        "FROM audit.chain_head WHERE singleton FOR UPDATE"
    )
    row = cur.fetchone()
    if row is None:
        cur.execute(
            "INSERT INTO audit.chain_head (singleton, last_id, chain_id, chain_hash) "
            "VALUES (true, 0, 0, decode(repeat('00', 32), 'hex'))"
        )
        prev_last, prev_hash, stored_at = 0, bytes(32), at
    else:
        prev_last = int(row[0])
        prev_hash = _to_bytes(row[1]) or bytes(32)
        stored_at = row[2] or at

    nid = prev_last + 1
    names = sorted(values.keys())
    vals = [str(values[k])[:4000] for k in names]
    subj_arr = [subject[0], subject[1][:1000], subject[2][:1000]]
    act_arr = [actor[0], actor[1][:1000], actor[2][:1000]]

    cur.execute(
        "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, %s, %s, %s, NULL::text[], NULL::bigint, %s, %s))",
        (prev_hash, nid, at, kind, severity, subj_arr, act_arr, names, vals),
    )
    ev_hash = _to_bytes(cur.fetchone()[0]) or bytes(32)

    cur.execute(
        "UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s, last_stored_at = %s "
        "WHERE singleton",
        (nid, nid, ev_hash, stored_at),
    )
    cur.execute(
        "INSERT INTO audit.event ("
        "id, stored_at, at, kind, severity, "
        "subject_type, subject_id, subject_name, "
        "actor_type, actor_id, actor_name, actor_user_id, "
        "condition_key, condition_state, undo_of, security, "
        "value_names, value_values, chain_version, prev_hash, hash"
        ") VALUES ("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, NULL, NULL, true, %s, %s, 2, %s, %s"
        ")",
        (
            nid,
            stored_at,
            at,
            kind,
            severity,
            subj_arr[0],
            subj_arr[1],
            subj_arr[2],
            act_arr[0],
            act_arr[1],
            act_arr[2],
            names,
            vals,
            prev_hash,
            ev_hash,
        ),
    )
    return nid


def _prune_old_work_dirs(parent: Path, *, keep: Path) -> None:
    cutoff = _utc_now() - timedelta(days=WORK_KEEP_DAYS)
    use_safe = safe_fs.supported()
    try:
        names = safe_fs.listdir(parent) if use_safe else os.listdir(parent)
    except OSError:
        return
    for name in names:
        if not name.startswith("restore-"):
            continue
        entry = parent / name
        if entry == keep:
            continue
        try:
            st = safe_fs.lstat(entry) if use_safe else os.lstat(entry)
            if st is None or not stat.S_ISDIR(st.st_mode):
                continue
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                if use_safe:
                    safe_fs.rmtree(entry)
                else:
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _remove_work_dir(work_dir: Path) -> None:
    """Remove a finished restore's work folder: its dumps and live.xml hold hashes and secrets in the clear."""
    try:
        if safe_fs.supported():
            safe_fs.rmtree(work_dir)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
    except OSError:
        log.warning("restore: could not remove the work folder %s", work_dir, exc_info=True)


def _restored_chain_values(
    dump_last_id: int,
    dump_chain_id: int,
    dump_chain_hash: bytes,
    live_ch: dict[str, Any] | None,
) -> dict[str, str]:
    """``audit.restored`` values tying the restored chain to the one it replaced."""
    vals = {
        "dump_last_id": str(dump_last_id),
        "dump_chain_id": str(dump_chain_id),
        "dump_chain_hash": dump_chain_hash.hex(),
        "live_last_id": "",
        "live_chain_id": "",
        "live_chain_hash": "",
        "erased_from_id": "",
        "erased_to_id": "",
    }
    if live_ch:
        live_last = int(live_ch.get("last_id") or 0)
        vals["live_last_id"] = str(live_last)
        vals["live_chain_id"] = str(int(live_ch.get("chain_id") or 0))
        vals["live_chain_hash"] = (_to_bytes(live_ch.get("chain_hash")) or bytes(32)).hex()
        if live_last > dump_last_id:
            vals["erased_from_id"] = str(dump_last_id + 1)
            vals["erased_to_id"] = str(live_last)
    return vals


class DestinationRefused(StoreError):
    """The current dump format cannot safely replace this datastore."""


# Current archives do not carry a verified datastore identity.
_REVERSE_EXPORT = (
    "Current dumps have no trusted datastore mode, cutover ID or epoch. "
    "Use the reverse export to return to a legacy datastore before restoring."
)


def _mode_refusal() -> str:
    from .... import datastore_mode

    state = datastore_mode.read_mode()
    if state.mode == datastore_mode.ENTERPRISE_PG:
        return f"Restore refused for ENTERPRISE_PG. {_REVERSE_EXPORT}"
    if not state.ok or state.mode not in datastore_mode.FILE_MODES:
        return (f"Restore refused in {state.mode} ({state.reason or 'transition pending'}). "
                f"{state.action or 'Complete datastore migration or recovery before restoring.'}")
    return ""


def _cutover_refusal(cur: Any, *, lock: bool = False) -> str:
    cur.execute("SELECT pg_catalog.to_regclass('sw_meta.datastore_singleton')")
    if cur.fetchone()[0] is None:
        return ""
    if lock:
        # Keep even an empty table empty through the schema drop. Do not wait on a concurrent cutover.
        cur.execute("LOCK TABLE sw_meta.datastore_singleton IN ACCESS EXCLUSIVE MODE NOWAIT")
    cur.execute("SELECT EXISTS (SELECT 1 FROM sw_meta.datastore_singleton)")
    if cur.fetchone()[0] is False:
        return ""
    return f"The restore destination has a datastore cutover row. {_REVERSE_EXPORT}"


def _guard_restore_transaction(cur: Any) -> None:
    """Recheck on the connection that will drop schemas, after dump preparation."""
    try:
        refusal = _mode_refusal() or _cutover_refusal(cur, lock=True)
    except Exception:  # noqa: BLE001 - do not expose connection or driver details
        raise DestinationRefused(
            "Cannot verify or lock the restore destination. Check owner permissions and retry when idle."
        ) from None
    if refusal:
        raise DestinationRefused(refusal)


def destination_refusal(archive_database_xml: bytes | None = None, *, target_conninfo: str | None = None) -> str:
    """Check the destination before swapping files and again before applying a dump.

    An explicit owner connection is the actual target of a direct restore or drill.
    An archive may describe the configured destination but never supply credentials.
    """
    from .. import conninfo

    try:
        refusal = _mode_refusal()
        if refusal:
            return refusal
        if target_conninfo is None:
            live = conninfo.load_config()
            if archive_database_xml is not None:
                proposed = conninfo.parse_database_xml(archive_database_xml.decode("utf-8"))
                if proposed != live:
                    return ("The archived database.xml differs from the live configuration. "
                            "Restore without --with-host-files or verify and configure the destination first.")
            target_conninfo = conninfo.build_conninfo(live, "owner")
        elif archive_database_xml is not None:
            return "Cannot verify archived database.xml against an explicit target. Restore without --with-host-files."

        conn = _connect(target_conninfo, autocommit=True)
        try:
            with conn.cursor() as cur:
                return _cutover_refusal(cur)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - configuration and driver errors may contain secrets
        return ("Cannot verify the restore destination. Check datastore mode, database.xml, "
                "connectivity and the live owner's read permissions before retrying.")


def lock_refusal(*, target_conninfo: str | None = None) -> str:
    """Why the destination server's lock limit stops a restore, or "". A limit that cannot be read is not judged here:
    `destination_refusal` already refuses a destination that cannot be read."""
    try:
        if target_conninfo is None:
            from .. import conninfo
            target_conninfo = conninfo.build_conninfo(conninfo.load_config(), "owner")
        conn = _connect(target_conninfo, autocommit=True)
        try:
            with conn.cursor() as cur:
                return locks.refusal(locks.lock_limit(cur))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - configuration and driver errors may contain secrets
        return ""


def _require_destination(target_conninfo: str) -> None:
    refusal = destination_refusal(target_conninfo=target_conninfo) or lock_refusal(target_conninfo=target_conninfo)
    if refusal:
        raise DestinationRefused(refusal)


def _restore_pending_row_state(conninfo_str: str) -> bool | None:
    """True when ``restore_state.restore_pending`` holds a row, False when it does not, None when unreadable."""
    try:
        conn = _connect(conninfo_str, autocommit=True)
    except StoreUnavailable:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('restore_state.restore_pending')")
            if cur.fetchone()[0] is None:
                return False
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            return bool(cur.fetchone()[0])
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()


def restore_pending_row(conninfo_str: str | None = None) -> bool | None:
    """Whether the Enterprise database marks an unfinished restore (owner connection from database.xml by default);
    None when it cannot be read."""
    if conninfo_str is None:
        try:
            conninfo_str, _params, _role = _build_conninfo_for_role("owner")
        except StoreError:
            return None
    return _restore_pending_row_state(conninfo_str)


def _has_restore_pending_row(conninfo_str: str) -> bool:
    return bool(_restore_pending_row_state(conninfo_str))


def _record_refused_restore(reason: str, dump_sha256: str) -> None:
    """A refused dump is a security event: to the root audit spool (the database was not changed)."""
    try:
        from .. import audit_spool

        audit_spool.spool_event(
            kind="audit.restored",
            severity="high",
            subject={"type": "database", "id": "restore", "name": "enterprise"},
            actor={"type": "cli", "id": "restore", "name": "restore"},
            data={"outcome": "refused", "dump_sha256": dump_sha256, "reason": reason[:4000]},
            source="root",
        )
    except Exception:  # noqa: BLE001
        log.warning("could not record the refused restore", exc_info=True)


def _refuse_unpinned(expect_sha256: str | None, dump_sha256: str) -> None:
    """A dump that is not the one the --allow-wider preview listed is refused: the consent was for that one."""
    if expect_sha256 is not None and not hmac.compare_digest(str(expect_sha256), dump_sha256):
        raise StoreError(
            "the dump is not the one the --allow-wider preview listed (its sha256 changed since); "
            "nothing was changed"
        )


def _fire_step_hook(step_num: int, restore_id: str) -> None:
    from .. import restore as _restore_pkg
    from . import models

    hook = getattr(_restore_pkg, "_after_step_hook", None)
    if hook is None:
        hook = models._after_step_hook
    if hook is not None:
        hook(step_num, restore_id)


def _call_capture_live_state(live_conninfo: str, live_xml_path: Path) -> str:
    from .. import restore as _restore_pkg
    from . import live_state

    pkg_fn = getattr(_restore_pkg, "_capture_live_state", None)
    if pkg_fn is not None and pkg_fn is not _capture_live_state:
        return pkg_fn(live_conninfo, live_xml_path)
    return live_state._capture_live_state(live_conninfo, live_xml_path)


@contextlib.contextmanager
def _triggers_off(cur: Any, tables: set[tuple[str, str]]) -> Iterator[None]:
    """No trigger of ours fires on `tables` or their partitions: what is loaded is what was dumped. Found from the
    catalogue, and each is set back as it was and checked. Constraint triggers and foreign keys stay on.

    All in the caller's transaction, which must not commit inside: a failure or a kill rolls the switches back."""
    _psycopg_mod, sql, _ts = _psycopg()
    names = sorted(tables)

    def read() -> list[tuple[str, str, str, str]]:
        cur.execute(_TRIGGERS_SQL, ([schema for schema, _ in names], [table for _, table in names]))
        return [tuple(row) for row in cur.fetchall()]

    def switch(schema: str, table: str, trigger: str, how: str) -> None:
        cur.execute(sql.SQL("ALTER TABLE ONLY {} " + how + " TRIGGER {}").format(
            sql.Identifier(schema, table), sql.Identifier(trigger)))

    before = read()
    on = [row for row in before if row[3] != "D"]     # one that was off stays off
    for schema, table, trigger, _state in on:
        switch(schema, table, trigger, "DISABLE")
    yield
    cur.execute("SET CONSTRAINTS ALL IMMEDIATE")      # a table with a deferred check waiting cannot be altered
    for schema, table, trigger, state in on:
        switch(schema, table, trigger, _ENABLE[state])
    cur.execute("SET CONSTRAINTS ALL DEFERRED")       # as the schema declares its deferrable ones (all deferred)
    if read() != before:
        raise StoreError("the triggers of the loaded tables are not as they were before the load")


def _load_data(conn: Any, pg_restore_bin: Path, dump_file: Path, list_path: Path, toc_tables: set[tuple[str, str]],
               *, bound: bool) -> None:
    """Step 3 into a schema at the dump's version, in the caller's transaction: the rows the migrations seeded are
    removed and the dump's loaded, with no trigger of ours firing. `bound`: the archive of this PostgreSQL dataset,
    whose identity row is loaded with it."""
    _psycopg_mod, sql, _ts = _psycopg()
    # COPY cannot write a table whose owner is held to row security. The table is empty or the dump is refused.
    restore_singleton = DATASTORE_SINGLETON in toc_tables
    singleton_table = sql.SQL("{}.{}").format(*map(sql.Identifier, DATASTORE_SINGLETON))
    with conn.cursor() as cur, _triggers_off(cur, toc_tables):
        _delete_migration_seeded_rows(cur, toc_tables)
        if restore_singleton:
            cur.execute(sql.SQL("ALTER TABLE {} NO FORCE ROW LEVEL SECURITY").format(singleton_table))
        _load_restore_data(conn, pg_restore_bin, dump_file, list_path, toc_tables)
        if restore_singleton:
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(singleton_table))
            rows = int(cur.fetchone()[0])
            if not bound:
                refuse_bound_archive(rows)
            cur.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(singleton_table))


def _clear_gateway_reviews(cur: Any) -> None:
    """Endpoints and their bindings are off until reviewed again."""
    # A binding review describes the installation before the backup. Require a fresh review here.
    cur.execute("SELECT to_regclass('production.gateway_endpoint') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute(
            "WITH cleared AS (UPDATE production.gateway_endpoint "
            "SET enabled=false, binding_digest=NULL, revision=revision+1 "
            "WHERE enabled OR binding_digest IS NOT NULL RETURNING endpoint_id, revision) "
            "UPDATE production.endpoint_binding b SET enabled=false, revision=c.revision "
            "FROM cleared c WHERE b.endpoint_id=c.endpoint_id"
        )
        cur.execute("UPDATE production.endpoint_binding SET enabled=false, revision=revision+1 WHERE enabled")


def _apply_live_rules(conn: Any, cur: Any, live: dict[str, Any], *, allow_wider: bool, serving_host: bool,
                      artifacts_dir: Path | None, keep_admin: bool, dump_accounts: list, restore_id: str,
                      dump_sha256: str, mode_label: str, removed_accounts: list[str], role_changes: list[str],
                      kept_live_keys: list[str]) -> tuple[tuple, bool]:
    """Step 4's rules for what was restored, in the caller's transaction as the owner: nothing comes back wider than
    `live` had it, then the privileges, the audit chain and the audit event. Shared by the ordinary restore and the
    bound one. The three lists are filled; (held payload blobs, whether the live policy was carried)."""
    live_mode = "disaster" if live["mode"] != "same_host" else "same_host"
    policy_carried = False
    # Restored guards cannot account for work admitted after the snapshot. Keep
    # drain clearance closed until a trusted reconciliation of the live installation.
    from ....plugins.print_management import admission_anchor
    # Rebuild derived spool totals from the restored commitments before classifying uncertain work.
    cur.execute("UPDATE production.spool_guard g SET (outstanding_g,uncertain_count)=(SELECT "
                "coalesce(sum(r.reserved_g-r.reconciled_g),0),count(*) FILTER(WHERE r.state='uncertain') "
                "FROM production.material_reservation r WHERE r.state IN ('held','uncertain') AND "
                "(r.authority_id,r.spool_id,r.registration_marker)=(g.authority_id,g.spool_id,g.registration_marker))")
    admission_anchor.restored(cur, serving_host=serving_host)
    if live_mode == "same_host":
        live_floors = live.get("production_printer_floors") or {}
        if live_floors:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='production.printer_profile'::regclass "
                "AND attname='configuration_floor' AND NOT attisdropped)"
            )
            if cur.fetchone()[0]:
                for printer_id, live_floor in live_floors.items():
                    cur.execute(
                        "UPDATE production.printer_profile "
                        "SET configuration_floor = greatest(configuration_floor, %s) "
                        "WHERE printer_id = %s AND configuration_floor < %s",
                        (int(live_floor), printer_id, int(live_floor)),
                    )
    from ....plugins.print_management import artifact_snapshot
    target_artifacts_dir = (
        Path(artifacts_dir)
        if artifacts_dir is not None
        else (config.paths().state / "production" / "artifacts")
    )
    held_artifact_blobs = tuple(artifact_snapshot.reconcile_restored_blobs(cur, target_artifacts_dir))
    # A dump cannot authorize membership. Previously scoped sites, unknown live states
    # and backups with a scoped deployment need a new explicit local policy decision.
    inventory = live.get("production_inventory")
    if inventory:
        cur.execute("INSERT INTO production.inventory_authority(authority_id,backend,generation,snapshot_digest,verified) "
                    "VALUES(%s,%s,%s,%s,false) ON CONFLICT(singleton) DO UPDATE SET verified=false,"
                    "generation=greatest(production.inventory_authority.generation+1,excluded.generation)",
                    (inventory["authority"],inventory["backend"],int(inventory["generation"])+1,inventory["digest"]))
    else:
        cur.execute("UPDATE production.inventory_authority SET verified=false,generation=generation+1")
    live_revision = live.get("production_scope_revision", -1)
    cur.execute("SELECT revision FROM production.scope_deployment WHERE singleton")
    scoped = cur.fetchone()
    if scoped or live_revision != 0:
        cur.execute("INSERT INTO production.scope_deployment (enabled,revision) VALUES (false,%s) "
                    "ON CONFLICT (singleton) DO UPDATE SET enabled=false,revision=excluded.revision",
                    (max(0, live_revision, scoped[0] if scoped else 0) + 1,))

    _clear_gateway_reviews(cur)
    _sync_identity_sequences(cur, live.get("identity_values"), _ids_gap(live))
    _raise_selection_generations(cur, live.get("selection_generations"), _ids_gap(live))

    if live_mode == "same_host":
        removed, nw_role_changes, kept, policy_carried = _apply_never_wider(
            cur, live, allow_wider=allow_wider
        )
        removed_accounts[:] = removed
        role_changes.extend(nw_role_changes)
        kept_live_keys[:] = kept + _carry_live_sets(cur, live)
        from . import never_wider as _never_wider
        if keep_admin and _takes_admin_sign_in_to_zero(
            live, _never_wider._accounts_after_never_wider(dump_accounts, live, allow_wider=allow_wider)
        ):
            raise StoreError(_NO_ADMIN_LEFT_STEP_4)
    else:
        kept_live_keys[:] = _apply_disaster_invalidation(cur)
    _revoke_all_restored_sessions(cur)

    cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head WHERE singleton FOR UPDATE")
    row = cur.fetchone()
    dump_last_id = int(row[0]) if row is not None else 0
    dump_chain_id = int(row[1]) if row is not None else 0
    dump_chain_hash = (_to_bytes(row[2]) or bytes(32)) if row is not None else bytes(32)
    live_ch = live.get("chain_head") or {}
    live_last_id = int(live_ch.get("last_id") or 0)
    file_last_id = max(int(live.get("file_last_id") or 0), _file_store_last_id())
    high_id = max(dump_last_id, live_last_id, file_last_id)
    if row is None:
        cur.execute(
            "INSERT INTO audit.chain_head (singleton, last_id, chain_id, chain_hash) "
            "VALUES (true, %s, 0, decode(repeat('00', 32), 'hex'))",
            (high_id,),
        )
    elif high_id > dump_last_id:
        cur.execute("UPDATE audit.chain_head SET last_id = %s WHERE singleton", (high_id,))

    # A restore never runs a planned rule action: pending intents are denied and planning starts at the event head.
    # Claimed and denied intents stay as evidence.
    cur.execute("SELECT to_regclass('ops.rule_intent') IS NOT NULL AND to_regclass('ops.rule_cursor') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("UPDATE ops.rule_intent SET status = 'denied', reason = 'restored' WHERE status = 'pending'")
        cur.execute("UPDATE ops.rule_cursor SET event_id = %s", (high_id,))

    _write_fresh_ctx_key(cur)
    render.apply_manifest(conn, additive=False)
    render.check_rls_gate(conn)
    render.ensure_partitions(conn)

    cur.execute("SELECT coalesce(max(version), 0) FROM policy.document")
    active_policy_ver = int(cur.fetchone()[0])

    _append_owner_security_event(
        cur,
        kind="audit.restored",
        severity="high",
        subject=("database", restore_id, "enterprise"),
        actor=("cli", "restore", "restore"),
        values={
            "mode": mode_label,
            "restore_id": restore_id,
            "dump_sha256": dump_sha256,
            "allow_wider": "true" if allow_wider else "false",
            "policy_carried": "true" if policy_carried else "false",
            "policy_version": str(active_policy_ver),
            "removed_accounts": ",".join(removed_accounts),
            "role_changes": ",".join(role_changes),
            "kept_live_keys": ",".join(kept_live_keys),
            "held_artifact_blobs": ",".join(f"{d}:{r}" for d, r in held_artifact_blobs),
            **_restored_chain_values(dump_last_id, dump_chain_id, dump_chain_hash, live.get("chain_head")),
        },
    )
    return held_artifact_blobs, policy_carried


def _refuse_without_manifest(said: object, src_dump: Path) -> None:
    """The refusal `said` of a dump that has no manifest beside it, with that told; nothing when it has one."""
    sidecar = manifest_sidecar_path(src_dump)
    if not sidecar.is_file():
        raise StoreError(f"{said}. The dump's manifest is missing: put {sidecar.name} beside the dump")


def _execute_steps_2_to_5(
    *,
    restore_id: str,
    started_at: str,
    dump_file: Path,
    dump_sha256: str,
    live_xml: Path,
    marker_path: Path,
    work_dir: Path,
    pre_restore_dump: Path | None,
    allow_wider: bool,
    target_conninfo: str,
    owner_role: str,
    serving_host: bool,
    result_mode_override: str | None = None,
    disaster: bool = False,
    keep_admin: bool = False,
    resumed: bool = False,
    artifacts_dir: Path | None = None,
    source_dump: Path | None = None,       # the file a fresh restore was given, to name its missing manifest
) -> RestoreResult:
    """Steps 2 to 5 of the 6-step crash-safe restore."""
    _psycopg_mod, sql, _ts = _psycopg()
    pg_restore_bin = find_pg_binary("pg_restore")
    list_path, toc_tables = _prepare_restore_load(pg_restore_bin, dump_file, work_dir)
    dump_ver, dump_manifest = _infer_dump_version(dump_file, pg_restore_bin)
    keep_admin = keep_admin and not disaster and result_mode_override is None
    dump_accounts: list = []
    if keep_admin:
        live_before = _read_live_state(live_xml)
        from . import never_wider as _never_wider
        if live_before["mode"] == "same_host":
            dump_accounts, has_service_accounts = _dump_principals(pg_restore_bin, dump_file, list_path, toc_tables)
            if _empty_live_needs_disaster(live_before, dump_accounts, has_service_accounts):
                reason = _EMPTY_LIVE_RESUMED if resumed else _EMPTY_LIVE_REFUSAL
                _refuse_preflight(marker_path, work_dir, dump_sha256, reason, resumed=resumed)
            left = _never_wider._accounts_after_never_wider(dump_accounts, live_before, allow_wider=allow_wider)
            if _takes_admin_sign_in_to_zero(live_before, left):
                reason = _NO_ADMIN_LEFT_RESUMED if resumed else _NO_ADMIN_LEFT
                _refuse_preflight(marker_path, work_dir, dump_sha256, reason, resumed=resumed)

    # Marker advances to `schema` before step 2 commits so a crash never re-runs step 1 against an emptied DB.
    _write_marker(
        marker_path,
        restore_id=restore_id,
        step="schema",
        dump_sha256=dump_sha256,
        dump_path=dump_file,
        work_dir=work_dir,
        pre_restore_dump=pre_restore_dump,
        allow_wider=allow_wider,
        started_at=started_at,
        disaster=disaster,
    )

    builtin_seed: tuple[list[str], list[tuple[Any, ...]], list[str], list[tuple[Any, ...]]] | None = None
    row_before: bool | None = None
    committing = False
    conn = _connect(target_conninfo, autocommit=False)
    try:
        with conn.cursor() as cur:
            _guard_restore_transaction(cur)
            _ensure_restore_state_table(cur)
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            row_before = bool(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO restore_state.restore_pending (singleton, restore_id, step, dump_sha256, started_at) "
                "VALUES (true, %s, 'schema', %s, now()) "
                "ON CONFLICT (singleton) DO UPDATE "
                "SET restore_id = EXCLUDED.restore_id, step = EXCLUDED.step, "
                "    dump_sha256 = EXCLUDED.dump_sha256, started_at = EXCLUDED.started_at",
                (restore_id, bytes.fromhex(dump_sha256)),
            )

            spec = render.backup_spec()
            known_drop = list(
                set(spec.schemas)
                | {"identity", "auth", "federation", "policy", "audit", "ops", "ctx", "api",
                   "v_self", "v_manager", "v_auditor", "v_admin"}
            )
            cur.execute(
                "SELECT n.nspname "
                "FROM pg_catalog.pg_namespace n "
                "JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast', 'restore_state') "
                "  AND n.nspname NOT LIKE 'pg_temp%%' "
                "  AND n.nspname NOT LIKE 'pg_toast_temp%%' "
                "  AND (r.rolname = current_user OR n.nspname = ANY (%s)) "
                "ORDER BY n.nspname",
                (known_drop,),
            )
            schemas = cur.fetchall()
            # Ids given out since step 1 are read once more, under locks, before anything is dropped. A restore that
            # was already pending has the reading made before its first drop.
            if not row_before and not disaster and live_xml.is_file():
                _raise_saved_ids(cur, live_xml)
            # A new sw_meta schema could have appeared after the initial lookup found no table to lock.
            if any(nsp == "sw_meta" for (nsp,) in schemas):
                _guard_restore_transaction(cur)
            for (nsp,) in schemas:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(str(nsp))))

            migrate.run_migrations(conn, to_version=dump_ver, render=False, pre_dump=False)
            _ensure_restore_partitions(cur, toc_tables, dump_manifest)
            builtin_seed = _read_builtin_roles(cur)
        _load_data(conn, pg_restore_bin, dump_file, list_path, toc_tables, bound=False)
        with conn.cursor() as cur:
            cur.execute("UPDATE restore_state.restore_pending SET step = 'loaded' WHERE singleton")
        committing = True
        conn.commit()
    except BaseException as exc:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        refused = isinstance(exc, (StoreError, _psycopg_mod.Error))
        commit_unknown = committing and not (
            isinstance(exc, _psycopg_mod.Error) and not isinstance(exc, _psycopg_mod.OperationalError))
        fresh_refusal = isinstance(exc, DestinationRefused) and not resumed and result_mode_override is None
        if fresh_refusal or (row_before is False and not isinstance(exc, _psycopg_mod.OperationalError)
                             and not commit_unknown):
            try:
                _unlink_path(marker_path)
            except OSError:
                pass
            _remove_work_dir(work_dir)
        if refused and not isinstance(exc, _psycopg_mod.OperationalError):
            reason = (
                f"the database refused the dump's data; nothing was changed: {exc}"
                if row_before is False
                else f"the database refused the dump's data: {exc}"
            )
            _record_refused_restore(reason, dump_sha256)
            if source_dump is not None and not isinstance(exc, DestinationRefused):
                _refuse_without_manifest(reason if isinstance(exc, _psycopg_mod.Error) else exc, source_dump)
            if isinstance(exc, _psycopg_mod.Error):
                raise StoreError(reason) from exc
        raise
    finally:
        conn.close()

    _fire_step_hook(2, restore_id)

    _write_marker(
        marker_path,
        restore_id=restore_id,
        step="loaded",
        dump_sha256=dump_sha256,
        dump_path=dump_file,
        work_dir=work_dir,
        pre_restore_dump=pre_restore_dump,
        allow_wider=allow_wider,
        started_at=started_at,
        disaster=disaster,
    )
    _fire_step_hook(3, restore_id)

    # ---------------- Step 4: migrate to current, never-wider, chain_head, ctx.key, render, RLS gate, audit, clear row
    live = _read_live_state(live_xml)
    live_mode = "disaster" if live["mode"] != "same_host" else "same_host"
    removed_accounts: list[str] = []
    role_changes: list[str] = []
    kept_live_keys: list[str] = []
    policy_carried = False

    conn = _connect(target_conninfo, autocommit=False)
    try:
        with conn.cursor() as cur:
            with _triggers_off(cur, _ROLE_TABLES):     # the built-in rows refuse every change
                role_changes.extend(_reset_builtin_roles(cur, builtin_seed))

            cur.execute("DELETE FROM policy.role_grant WHERE false")

            _refuse_schema_only_rows(cur)
            migrate.run_migrations(conn, to_version=None, render=False, pre_dump=False)
            held_artifact_blobs, policy_carried = _apply_live_rules(
                conn, cur, live, allow_wider=allow_wider, serving_host=serving_host, artifacts_dir=artifacts_dir,
                keep_admin=keep_admin, dump_accounts=dump_accounts, restore_id=restore_id, dump_sha256=dump_sha256,
                mode_label=result_mode_override or live_mode, removed_accounts=removed_accounts,
                role_changes=role_changes, kept_live_keys=kept_live_keys)

            cur.execute("DELETE FROM restore_state.restore_pending WHERE singleton")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

    _fire_step_hook(4, restore_id)

    # ---------------- Step 5: delete marker file, this restore's work files and old restore-* work dirs (> 7 days)
    try:
        _unlink_path(marker_path)
    except OSError as exc:
        raise StoreError(f"restore succeeded in database but marker could not be removed: {exc}") from exc
    _remove_work_dir(work_dir)
    _prune_old_work_dirs(work_dir.parent, keep=work_dir)

    _fire_step_hook(5, restore_id)

    final_mode: Any = result_mode_override if result_mode_override in ("same_host", "disaster", "abandoned") else live_mode
    return RestoreResult(
        ok=True,
        mode=final_mode,
        restore_id=restore_id,
        removed_accounts=tuple(removed_accounts),
        role_changes=tuple(role_changes),
        kept_live_keys=tuple(kept_live_keys),
        policy_carried=policy_carried,
        held_artifact_blobs=held_artifact_blobs,
        details=_with_note(f"restored ({final_mode})", _ids_gap_text(live)),
        note=_ids_gap_text(live),
    )


def run(
    dump_path: Path | None,
    *,
    allow_wider: bool = False,
    resume: bool = False,
    abandon: bool = False,
    disaster: bool = False,
    target_conninfo: str | None = None,
    live_conninfo: str | None = None,
    marker_path: Path | None = None,
    work_dir: Path | None = None,
    live_state_xml: Path | None = None,
    expect_sha256: str | None = None,
    artifacts_dir: Path | None = None,
) -> RestoreResult:
    """Execute the 6-step crash-safe in-place Enterprise PostgreSQL restore (§11.5)."""
    if resume and abandon:
        raise StoreError("cannot combine --resume and --abandon")
    if disaster and (resume or abandon):
        raise StoreError("--disaster applies to a fresh restore only (an unfinished one keeps its own mode)")
    if disaster and allow_wider:
        raise StoreError("--disaster cannot be combined with --allow-wider: disaster mode applies no never-wider rule")

    marker = Path(marker_path) if marker_path is not None else default_marker_path()

    if target_conninfo is None:
        t_conninfo, _t_params, owner_role = _build_conninfo_for_role("owner")
    else:
        t_conninfo = target_conninfo
        owner_role = _params_from_conninfo(t_conninfo).get("user") or _default_role_name("owner")

    # Abandon may only clear a marker. Check its destination below if it actually replays a dump.
    if not abandon:
        _require_destination(t_conninfo)

    l_conninfo = live_conninfo if live_conninfo is not None else t_conninfo
    from_config = target_conninfo is None and live_conninfo is None

    # Only the configured serving target owns this host's epoch. Explicit targets,
    # including drills, remain closed until activated on their own host.
    serving_host = False
    if target_conninfo is None:
        flags = config.load_bootstrap().get("modules")     # no database read: its store refuses to open here
        serving_host = (os.path.lexists(config.paths().etc / config.PRINT_ADMISSION_ANCHOR)
                        or (isinstance(flags, dict) and flags.get("print_management") is True))

    # ---------------- --abandon
    if abandon:
        if not _marker_present(marker):
            raise StoreError("no restore-pending marker file found to abandon")
        state = _read_marker(marker)
        restore_id = state["restore_id"]
        step = state["step"]
        wdir = state["work_dir"]
        pre_dump = state["pre_restore_dump"]
        live_xml = wdir / "live.xml"

        row = _restore_pending_row_state(t_conninfo)
        if row is None:
            raise StoreUnavailable("the Enterprise database cannot be read, so the restore cannot be abandoned yet")
        if step in ("started", "schema") and not row:
            _unlink_path(marker)
            _remove_work_dir(wdir)
            return RestoreResult(
                ok=True,
                mode="abandoned",
                restore_id=restore_id,
                details="abandoned before schema change; database untouched",
            )

        if pre_dump is not None and pre_dump.is_file() and live_xml.is_file():
            _require_destination(t_conninfo)
            pre_sha = _sha256_file(pre_dump)
            return _execute_steps_2_to_5(
                restore_id=restore_id,
                started_at=state["started_at"],
                dump_file=pre_dump,
                dump_sha256=pre_sha,
                live_xml=live_xml,
                marker_path=marker,
                work_dir=wdir,
                pre_restore_dump=pre_dump,
                allow_wider=False,
                target_conninfo=t_conninfo,
                owner_role=owner_role,
                serving_host=serving_host,
                result_mode_override="abandoned",
                disaster=state["disaster"],
                artifacts_dir=artifacts_dir,
            )

        # Security invariant: --abandon in disaster mode removes only restore-pending.xml, keeping
        # restore_state.restore_pending intact so the store stays closed until a clean restore finishes.
        _unlink_path(marker)
        _remove_work_dir(wdir)
        return RestoreResult(
            ok=True,
            mode="abandoned",
            restore_id=restore_id,
            details="abandoned in disaster mode: marker removed; restore_state.restore_pending kept closed",
        )

    # ---------------- --resume
    if resume:
        if not _marker_present(marker):
            row = _restore_pending_row_state(t_conninfo)
            if row is None:
                raise StoreUnavailable("the Enterprise database cannot be read, so the restore state is unknown")
            if row:
                raise RestorePendingError(
                    "restore marker file is missing while restore_state.restore_pending is present; "
                    "run a fresh restore with a dump file and --disaster"
                )
            return RestoreResult(ok=True, mode="same_host", restore_id="", details="no restore pending")

        state = _read_marker(marker)
        restore_id = state["restore_id"]
        step = state["step"]
        wdir = state["work_dir"]
        dump_file = state["dump_path"]
        dump_sha256 = state["dump_sha256"]
        pre_dump = state["pre_restore_dump"]
        started_at = state["started_at"]
        was_disaster = state["disaster"]
        live_xml = wdir / "live.xml"
        if state["allow_wider"] and not allow_wider:
            raise StoreError(
                f"restore {restore_id} was started with --allow-wider: resume it with --allow-wider, "
                "which lists again what would come back before asking"
            )

        row = _restore_pending_row_state(t_conninfo)
        if row is None:
            raise StoreUnavailable("the Enterprise database cannot be read, so the restore cannot resume yet")

        if step == "loaded" and not row:
            conn = _connect(t_conninfo, autocommit=True)
            try:
                render.check_rls_gate(conn)
            except Exception:  # noqa: BLE001
                pass
            else:
                _unlink_path(marker)
                mode_val = "same_host"
                gap_text = ""  # the result still says so when the live ids were not read
                if live_xml.is_file():
                    saved = _read_live_state(live_xml)
                    mode_val = "disaster" if saved["mode"] != "same_host" else "same_host"
                    gap_text = _ids_gap_text(saved)
                _remove_work_dir(wdir)
                _prune_old_work_dirs(wdir.parent, keep=wdir)
                return RestoreResult(
                    ok=True,
                    mode=mode_val,  # type: ignore[arg-type]
                    restore_id=restore_id,
                    details=_with_note("resumed after step 4: verified RLS gate and removed marker", gap_text),
                    note=gap_text,
                )
            finally:
                conn.close()

        if not dump_file.is_file():
            raise StoreError(f"cannot resume restore {restore_id}: saved dump {dump_file} is missing")
        if _sha256_file(dump_file) != dump_sha256:
            raise StoreError(f"cannot resume restore {restore_id}: saved dump sha256 mismatch")
        _refuse_unpinned(expect_sha256, dump_sha256)

        if step in ("started", "schema") and not row:
            if was_disaster:
                _write_disaster_live_state(live_xml, l_conninfo)
            else:
                _call_capture_live_state(l_conninfo, live_xml)
                if l_conninfo == t_conninfo and (pre_dump is None or not pre_dump.is_file()):
                    pre_dump = wdir / "pre-restore.dump"
                    _take_pre_restore_dump(l_conninfo, pre_dump, from_config=from_config)
                    _write_marker(
                        marker,
                        restore_id=restore_id,
                        step="started",
                        dump_sha256=dump_sha256,
                        dump_path=dump_file,
                        work_dir=wdir,
                        pre_restore_dump=pre_dump,
                        allow_wider=allow_wider,
                        started_at=started_at,
                        disaster=was_disaster,
                    )
            _fire_step_hook(1, restore_id)
        elif not live_xml.is_file():
            raise StoreError(
                f"cannot resume restore {restore_id}: its live state ({live_xml}) is missing and the database has "
                "already been changed; abandon it with --abandon"
            )

        return _execute_steps_2_to_5(
            restore_id=restore_id,
            started_at=started_at,
            dump_file=dump_file,
            dump_sha256=dump_sha256,
            live_xml=live_xml,
            marker_path=marker,
            work_dir=wdir,
            pre_restore_dump=pre_dump,
            allow_wider=allow_wider,
            target_conninfo=t_conninfo,
            owner_role=owner_role,
            serving_host=serving_host,
            disaster=was_disaster,
            keep_admin=l_conninfo == t_conninfo,
            resumed=True,
            artifacts_dir=artifacts_dir,
        )

    # ---------------- Fresh restore (steps 0 -> 5)
    if _marker_present(marker):
        raise RestorePendingError("a restore has not finished: run with --resume or --abandon")
    if dump_path is None:
        raise StoreError("dump_path is required")
    src_dump = Path(dump_path)
    if not src_dump.is_file():
        raise StoreError(f"dump file not found: {src_dump}")
    row = _restore_pending_row_state(t_conninfo)
    if row is None:
        raise StoreUnavailable("the Enterprise database cannot be read; nothing was changed")
    if row and not disaster:
        raise RestorePendingError(
            "a restore has not finished (restore_state.restore_pending is present): run with --resume or --abandon; "
            "without its marker file only a restore with --disaster can follow"
        )

    restore_id = secrets.token_hex(8)
    started_at = _utc_iso()
    wdir = Path(work_dir) if work_dir is not None else (config.paths().backups / f"restore-{restore_id}")
    if safe_fs.supported():
        safe_fs.makedirs(wdir)
        safe_fs.chmod(wdir, 0o700)
    else:
        wdir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(wdir, 0o700)

    saved_dump = wdir / "target.dump"
    dump_sha256 = ""
    try:
        src_sidecar = _copy_dump_in(src_dump, saved_dump)
        dump_sha256 = _sha256_file(saved_dump)
        _refuse_unpinned(expect_sha256, dump_sha256)
        if src_sidecar.is_file():
            dm = read_dump_manifest(src_sidecar)
            if dm.sha256 and dm.sha256 != dump_sha256:
                raise StoreError("dump file sha256 does not match its manifest")
            dst_sidecar = manifest_sidecar_path(saved_dump)
            shutil.copyfile(src_sidecar, dst_sidecar)
            if os.name != "nt":
                os.chmod(dst_sidecar, 0o600)
        _prepare_restore_load(find_pg_binary("pg_restore"), saved_dump, wdir)
    except BaseException as exc:
        _remove_work_dir(wdir)
        if isinstance(exc, StoreError):
            _record_refused_restore(str(exc), dump_sha256)
            _refuse_without_manifest(exc, src_dump)
            raise
        if isinstance(exc, (OSError, ValueError, ET.ParseError)):
            refused = StoreError(f"the dump or its manifest cannot be read: {exc}")
            _record_refused_restore(str(refused), dump_sha256)
            raise refused from exc
        raise

    _write_marker(
        marker,
        restore_id=restore_id,
        step="started",
        dump_sha256=dump_sha256,
        dump_path=saved_dump,
        work_dir=wdir,
        pre_restore_dump=None,
        allow_wider=allow_wider,
        started_at=started_at,
        disaster=disaster,
    )
    _fire_step_hook(0, restore_id)

    live_xml = wdir / "live.xml"
    pre_dump: Path | None = None
    try:
        if disaster:
            _write_disaster_live_state(live_xml, l_conninfo)
        elif live_state_xml is not None:
            if l_conninfo == t_conninfo:
                raise StoreError("a saved live state is only for a drill onto another database")
            raw = safe_fs.read_bytes(Path(live_state_xml)) if safe_fs.supported() else Path(live_state_xml).read_bytes()
            _atomic_write_bytes(live_xml, raw, 0o600)
        else:
            _call_capture_live_state(l_conninfo, live_xml)
            if l_conninfo == t_conninfo:
                pre_dump = wdir / "pre-restore.dump"
                _take_pre_restore_dump(l_conninfo, pre_dump, from_config=from_config)
                _write_marker(
                    marker,
                    restore_id=restore_id,
                    step="started",
                    dump_sha256=dump_sha256,
                    dump_path=saved_dump,
                    work_dir=wdir,
                    pre_restore_dump=pre_dump,
                    allow_wider=allow_wider,
                    started_at=started_at,
                )
    except BaseException:
        _unlink_path(marker)
        _remove_work_dir(wdir)
        raise
    _fire_step_hook(1, restore_id)

    return _execute_steps_2_to_5(
        restore_id=restore_id,
        started_at=started_at,
        dump_file=saved_dump,
        dump_sha256=dump_sha256,
        live_xml=live_xml,
        marker_path=marker,
        work_dir=wdir,
        pre_restore_dump=pre_dump,
        allow_wider=allow_wider,
        target_conninfo=t_conninfo,
        owner_role=owner_role,
        serving_host=serving_host,
        disaster=disaster,
        keep_admin=l_conninfo == t_conninfo,
        artifacts_dir=artifacts_dir,
        source_dump=src_dump,
    )
