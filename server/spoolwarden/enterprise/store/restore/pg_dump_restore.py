"""Manifest-driven pg_dump, TOC verification, and safe COPY-stream restore loading."""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Iterator

from .... import __version__, backup_io, config, datastore_mode, safe_fs
from .. import datastore_epoch, migrate, render
from ..datastore_identity import verify_target
from ..errors import StoreError
from ..types import BackupSpec, ChainHeadRecord, DumpManifest
from .models import (
    DATASTORE_SINGLETON,
    _MONTH_PART_RE,
    _SCRIPT_COPY_RE,
    _SCRIPT_GUARD_RE,
    _SCRIPT_SEARCH_PATH,
    _SCRIPT_SET_RE,
    _SCRIPT_SETTINGS,
    _SEEDED_TABLES,
    _TOC_ENTRY_RE,
    _atomic_write_bytes,
    _build_conninfo_for_role,
    _connect,
    _default_role_name,
    _libpq_env,
    _params_from_conn,
    _params_from_conninfo,
    _pg_tool_major,
    _psycopg,
    _sha256_file,
    _to_bytes,
    _unlink_path,
    find_pg_binary,
    manifest_sidecar_path,
    read_dump_manifest,
    write_dump_manifest,
)
from . import stall

log = logging.getLogger(__name__)  # this module's logger
_DUMP_LOCK_WAIT_MS = 10000  # longest pg_dump waits for a table lock in ENTERPRISE_PG (sw_backup has no lock_timeout)
_DIGEST_SETTINGS = (  # the session settings that decide a value's text, fixed so every cluster writes the same
    "SET LOCAL search_path = pg_catalog",
    "SET LOCAL datestyle = 'ISO, YMD'",
    "SET LOCAL intervalstyle = 'postgres'",
    "SET LOCAL timezone = 'UTC'",
    "SET LOCAL extra_float_digits = 1",
    "SET LOCAL bytea_output = 'hex'",
    "SET LOCAL lc_monetary = 'C'",
)


def _dump_lock_wait_args() -> list[str]:
    """pg_dump's lock wait limit, in ENTERPRISE_PG only; a LEGACY_SPLIT dump waits as long as it takes."""
    if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG:
        return []
    return [f"--lock-wait-timeout={_DUMP_LOCK_WAIT_MS}"]


def _dump_compression(pg_dump_bin: Path) -> str:
    """The dump's compression option: zstd level 1, or level 6 gzip where this pg_dump was built without zstd. Asked
    of the client with a connection that cannot be made, so no dump is started to find out."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(LC_ALL="C", PGCONNECT_TIMEOUT="2")
    try:
        res = subprocess.run(
            [str(pg_dump_bin), "--format=custom", "--compress=zstd:1", "--host=127.0.0.1", "--port=1",
             "--dbname=postgres", "--file", os.devnull],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "--compress=6"
    said = res.stderr.lower()
    return "--compress=6" if b"zstd" in said or b"compress" in said else "--compress=zstd:1"


def _secret_table_cols(cur: Any, sch: str, tbl: str) -> list[str]:
    cur.execute(
        "SELECT a.attname "
        "FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s "
        "  AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
        "ORDER BY a.attnum",
        (sch, tbl),
    )
    return [str(r[0]) for r in cur.fetchall()]


def table_digest(cur: Any, schema: str, table: str) -> str:
    """The canonical SHA-256 (hex) of one table's rows, equal for equal rows on any cluster.

    Hashes the column names in name order, then each row's hash (the row as text, in that column order) in hash
    order; generated columns are left out, as the dump leaves them out. ``cur`` must be inside a transaction: the
    ``SET LOCAL`` settings above last to its end. The role must see every row."""
    _psycopg_mod, sql, TransactionStatus = _psycopg()
    for setting in _DIGEST_SETTINGS:
        cur.execute(setting)
    if cur.connection.info.transaction_status == TransactionStatus.IDLE:
        raise StoreError("a table digest needs a transaction: its session settings would not hold")
    cols = sorted(_secret_table_cols(cur, schema, table))
    if not cols:
        raise StoreError(f"no columns to digest in {schema}.{table}")
    query = sql.SQL(
        "SELECT h FROM (SELECT encode(sha256(convert_to(ROW({cols})::text, 'UTF8')), 'hex') AS h "
        "FROM {sch}.{tbl}) AS hashed ORDER BY h COLLATE \"C\""
    ).format(
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
        sch=sql.Identifier(schema),
        tbl=sql.Identifier(table),
    )
    total = hashlib.sha256("\0".join(cols).encode("utf-8") + b"\n")
    for row in cur.stream(query):
        total.update(row[0].encode("ascii") + b"\n")
    return total.hexdigest()


def _query_dump_origin(cur: Any) -> tuple[tuple[tuple[int, str, str], ...], str, str]:
    """The applied migrations in order, the database's name and the hash of its cluster's system identifier ("" when
    the role may not read it)."""
    cur.execute("SELECT version, name, encode(sha256, 'hex') FROM ops.schema_migration ORDER BY version")
    migrations = tuple((int(version), str(name), str(digest)) for version, name, digest in cur.fetchall())
    cur.execute(
        "SELECT pg_catalog.current_database(), pg_catalog.has_function_privilege("
        "pg_catalog.to_regprocedure('pg_catalog.pg_control_system()'), 'EXECUTE')"
    )
    database, can_read_system = cur.fetchone()
    identifier_hash = ""
    if can_read_system:
        cur.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()")
        identifier_hash = hashlib.sha256(str(cur.fetchone()[0]).encode("ascii")).hexdigest()
    return migrations, str(database), identifier_hash


def _take_pre_restore_dump(live_conninfo: str, out_path: Path, *, from_config: bool) -> None:
    """Step 1's pre-restore dump (11.1 format), taken as the backup role like every other dump.

    Never as the owner: sw_owner allows two connections (bootstrap.sql), and the snapshot connection plus
    pg_dump would be two more beside the restore's own. ``from_config`` takes the backup role's connection
    from database.xml; otherwise the live server's parameters are kept with the backup role's name and without
    the given password (it belongs to the given role).
    """
    if from_config:
        conninfo_str, _params, _role = _build_conninfo_for_role("backup")
    else:
        psycopg, _sql, _ts = _psycopg()
        params = _params_from_conninfo(live_conninfo)
        params.pop("password", None)
        params["user"] = _default_role_name("backup")
        params["application_name"] = "spoolwarden-backup"
        conninfo_str = psycopg.conninfo.make_conninfo(**params)
    conn = _connect(conninfo_str, autocommit=False)
    try:
        dump_to_file(out_path, conn=conn)
    finally:
        conn.close()


def _query_dump_metadata(
    cur: Any, spec: BackupSpec
) -> tuple[int, int, int, dict[str, int], ChainHeadRecord, dict[str, tuple[str | None, str | None]]]:
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute("SHOW server_version_num")
    ver_num = int(cur.fetchone()[0])
    pg_major = ver_num // 10000

    cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton")
    row = cur.fetchone()
    if row is None:
        raise StoreError("ops.schema_state has no row")
    schema_version, compatible_from = int(row[0]), int(row[1])

    cur.execute(
        "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash "
        "FROM audit.chain_head WHERE singleton"
    )
    ch_row = cur.fetchone()
    if ch_row is None:
        chain_head = ChainHeadRecord(
            last_id=0,
            chain_id=0,
            chain_hash=bytes(32),
            pruned_below=0,
            pruned_anchor_hash=None,
        )
    else:
        chain_head = ChainHeadRecord(
            last_id=int(ch_row[0]),
            chain_id=int(ch_row[1]),
            chain_hash=_to_bytes(ch_row[2]) or bytes(32),
            pruned_below=int(ch_row[3]),
            pruned_anchor_hash=_to_bytes(ch_row[4]),
        )

    excluded = set(spec.exclude_table_data)
    cur.execute(
        "SELECT n.nspname, c.relname "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY (%s) AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
        "ORDER BY n.nspname, c.relname",
        (list(spec.schemas),),
    )
    row_counts: dict[str, int] = {}
    for sch, tbl in cur.fetchall():
        fq = f"{sch}.{tbl}"
        if fq in excluded:
            continue
        cur.execute(
            sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(sch), sql.Identifier(tbl))
        )
        row_counts[fq] = int(cur.fetchone()[0])

    cur.execute(
        "SELECT n.nspname, c.relname, a.attname "
        "FROM pg_catalog.pg_partitioned_table pt "
        "JOIN pg_catalog.pg_class c ON c.oid = pt.partrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = pt.partattrs[0] "
        "WHERE n.nspname = ANY (%s) "
        "ORDER BY n.nspname, c.relname",
        (list(spec.schemas),),
    )
    partition_ranges: dict[str, tuple[str | None, str | None]] = {}
    for sch, tbl, col in cur.fetchall():
        fq = f"{sch}.{tbl}"
        if fq in excluded:
            continue
        cur.execute(
            sql.SQL("SELECT min({col})::text, max({col})::text FROM {sch}.{tbl}").format(
                col=sql.Identifier(col),
                sch=sql.Identifier(sch),
                tbl=sql.Identifier(tbl),
            )
        )
        lo, hi = cur.fetchone()
        partition_ranges[fq] = (str(lo) if lo is not None else None, str(hi) if hi is not None else None)

    return pg_major, schema_version, compatible_from, row_counts, chain_head, partition_ranges


def _row_security_filtered(cur: Any, schemas: Iterable[str]) -> list[str]:
    """The tables of `schemas`, partitions too, in which row level security can hide rows from this role."""
    cur.execute(
        "SELECT n.nspname, c.relname "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY (%s) AND c.relkind IN ('r', 'p') AND pg_catalog.row_security_active(c.oid) "
        "AND (NOT EXISTS (SELECT 1 FROM pg_catalog.pg_policy p WHERE p.polrelid = c.oid AND p.polpermissive "
        "       AND p.polcmd IN ('r', '*') AND pg_catalog.pg_get_expr(p.polqual, p.polrelid) = 'true' "
        "       AND (0::oid = ANY (p.polroles) OR current_user::regrole::oid = ANY (p.polroles))) "
        "  OR EXISTS (SELECT 1 FROM pg_catalog.pg_policy p WHERE p.polrelid = c.oid AND NOT p.polpermissive "
        "       AND p.polcmd IN ('r', '*') "
        "       AND (0::oid = ANY (p.polroles) OR current_user::regrole::oid = ANY (p.polroles)))) "
        "ORDER BY n.nspname, c.relname",
        (list(schemas),),
    )
    return [f"{sch}.{tbl}" for sch, tbl in cur.fetchall()]


def _refuse_filtered_tables(cur: Any, spec: BackupSpec) -> None:
    """Refuse a dump that row level security would shorten: ``--enable-row-security`` leaves the hidden rows out
    without an error. Every table whose data is dumped, and each partition, must show this role all its rows."""
    excluded = set(spec.exclude_table_data)
    hidden = [name for name in _row_security_filtered(cur, spec.schemas) if name not in excluded]
    if hidden:
        raise StoreError(f"row level security would leave rows out of the dump: {', '.join(hidden)}")


def _refuse_active_staging(cur: Any, spec: BackupSpec) -> None:
    """Refuse a dump of a converted Hub unless the conversion's staging is verified inactive: its rows are not
    exported (the schema comes back from the migrations), no run is open and none is waiting."""
    cur.execute("SELECT to_regclass('sw_meta.import_pending') IS NOT NULL")
    if not cur.fetchone()[0]:
        return      # a schema from before the staging table
    if "sw_meta.import_pending" not in spec.exclude_table_data:
        raise StoreError("the conversion's staging rows are not excluded from the dump")
    if "sw_meta.import_pending" in _row_security_filtered(cur, ("sw_meta",)):    # the count below could read zero
        raise StoreError("the conversion's staging is not verified inactive: row level security can hide rows of "
                         "sw_meta.import_pending; no dump was made")
    cur.execute(
        "SELECT (SELECT count(*) FROM sw_meta.migration_run WHERE state IN ('running', 'stopped')), "
        "(SELECT count(*) FROM sw_meta.import_pending)"
    )
    runs, rows = cur.fetchone()
    if runs or rows:
        raise StoreError(f"a conversion's staging is active ({runs} open runs, {rows} waiting rows); no dump was made")


def _verify_dump_toc(pg_restore_bin: Path, dump_path: Path) -> list[str]:
    """Run ``pg_restore --list`` to verify the custom-format archive TOC and return TOC lines."""
    try:
        res = subprocess.run(
            [str(pg_restore_bin), "--list", str(dump_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoreError(f"pg_restore --list failed: {exc}") from exc
    if res.returncode != 0:
        raise StoreError(f"dump archive failed pg_restore --list verification: {(res.stderr or '').strip()}")
    return (res.stdout or "").splitlines()


def _toc_data_tables(toc_lines: list[str]) -> set[tuple[str, str]]:
    """Parse ``TABLE DATA <schema> <relname> ...`` entries from ``pg_restore --list`` output."""
    out: set[tuple[str, str]] = set()
    for line in toc_lines:
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        marker = "TABLE DATA "
        idx = s.find(marker)
        if idx < 0:
            continue
        parts = s[idx + len(marker):].split()
        if len(parts) >= 2:
            out.add((parts[0], parts[1]))
    return out


def restore_data_tables() -> frozenset[str]:
    """``schema.table`` of every table whose data a restore loads: the manifest's ``backup="data"`` tables."""
    spec = render.backup_spec()
    excluded = set(spec.exclude_table_data)
    schemas = set(spec.schemas)
    return frozenset(
        f"{sch}.{tbl}"
        for (sch, tbl) in render._load_manifest().tables
        if sch in schemas and f"{sch}.{tbl}" not in excluded
    )


def _schema_only_tables() -> tuple[tuple[str, str], ...]:
    """The backed-up schemas' tables a dump never carries data for, minus those the migrations seed."""
    spec = render.backup_spec()
    seeded = set(_SEEDED_TABLES)
    out: list[tuple[str, str]] = []
    for fq in spec.exclude_table_data:
        sch, tbl = fq.split(".", 1)
        if (sch, tbl) not in seeded:
            out.append((sch, tbl))
    return tuple(sorted(out))


def _load_table_allowed(sch: str, rel: str, allowed: frozenset[str]) -> bool:
    if f"{sch}.{rel}" in allowed:
        return True
    m = _MONTH_PART_RE.match(rel)
    return bool(m) and f"{sch}.{m.group(1)}" in allowed


def _select_restore_toc(toc_lines: list[str], list_path: Path) -> set[tuple[str, str]]:
    """Write the ``pg_restore --use-list`` file of the entries a restore loads and return their tables.

    Only TABLE DATA of the manifest's ``backup="data"`` tables (and their monthly partitions) is loaded. SEQUENCE
    SET entries are left out (step 4 sets the sequences from the loaded rows), and so is the data of the catalogs
    the migrations seed (an older dump carries some). Any other entry, or TABLE DATA of any other table, refuses
    the dump.
    """
    allowed = restore_data_tables()
    seeded = set(_SEEDED_TABLES)
    keep: list[str] = []
    # Physical bindings reference printer profiles, and gateway metadata references physical bindings.
    physical_bindings: list[str] = []
    gateway_endpoints: list[str] = []
    manual_order = (
        'artifact_reference', 'artifact_approval', 'artifact_blob_hold', 'profile_qualification', 'plate',
        'external_exclusion_qualification', 'automation_grant', 'automation_latch',
        'circuit_profile', 'circuit_binding', 'circuit_guard', 'printer_guard',
        'spool_guard', 'cost_basis_snapshot', 'attempt', 'readiness',
        'execution_claim', 'material_load_review', 'material_reservation', 'command_intent',
        'run_observation', 'command_outbox',
        'admission_context', 'idempotency_receipt', 'receipt_tombstone', 'usage_input',
        'submission_archive', 'submission_question', 'job_review', 'submission_review', 'run_inspection', 'lifecycle_fact',
        'inventory_authority', 'inventory_epoch_review', 'usage_source', 'usage_link',
        'gateway_client_binding', 'gateway_protocol_profile', 'gateway_endpoint_profile', 'gateway_virtual_file',
        'assignment_rule_set', 'assignment_decision', 'provisional_load_plan', 'reservation_reconciliation_event',
        'operator_task', 'shift_handoff',
        'meter_source', 'meter_binding', 'telemetry_sample', 'telemetry_ingest_loss', 'tariff_version',
        'energy_interval', 'energy_allocation',
        'maintenance_schedule', 'maintenance_counter', 'maintenance_due', 'maintenance_service_log',
        'report_rollup', 'export_job',
    )
    manual_tables: dict[str, str] = {}
    tables: set[tuple[str, str]] = set()
    for line in toc_lines:
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        m = _TOC_ENTRY_RE.match(s)
        if m is None:
            raise StoreError(f"the dump's table of contents has an entry a restore cannot read: {s[:200]!r}")
        rest = m.group(4)
        if rest.startswith("SEQUENCE SET "):
            continue
        if not rest.startswith("TABLE DATA "):
            raise StoreError(f"the dump holds an entry a restore never loads: {s[:200]!r}")
        parts = rest[len("TABLE DATA "):].split(" ")
        if parts[:2] == ["production", "lifecycle_edge"]:
            raise StoreError("a dump cannot supply the production lifecycle guard catalogue")
        if len(parts) == 3 and (parts[0], parts[1]) in seeded and not _load_table_allowed(parts[0], parts[1], allowed):
            continue        # a catalog the migrations seed (task grants, credential types...): never from a dump
        if len(parts) != 3 or not _load_table_allowed(parts[0], parts[1], allowed):
            raise StoreError(f"the dump holds data for a table a restore never loads: {s[:200]!r}")
        if (parts[0], parts[1]) in tables:
            raise StoreError(f"the dump holds two data entries for {parts[0]}.{parts[1]}")
        tables.add((parts[0], parts[1]))
        if parts[0] == "production" and parts[1] in manual_order:
            manual_tables[parts[1]] = s
        elif parts[:2] == ["production", "health_projection"]:
            # Shared health rows validate their opaque projection receipt during COPY.
            keep.insert(0, s)
        elif parts[:2] == ["production", "work_order"]:
            # production.job (in keep) and production.operator_task (in manual_order) reference work_order.
            keep.insert(0, s)
        elif parts[:2] == ["production", "gateway_endpoint"]:
            gateway_endpoints.append(s)
        elif parts[:2] == ["production", "endpoint_binding"]:
            physical_bindings.append(s)
        else:
            keep.append(s)
    keep.extend(physical_bindings)
    keep.extend(gateway_endpoints)
    keep.extend(manual_tables[t] for t in manual_order if t in manual_tables)
    _atomic_write_bytes(list_path, ("\n".join(keep) + "\n").encode("utf-8"), 0o600)
    return tables


def _unquote_ident(name: str) -> str:
    return name[1:-1] if name.startswith('"') and name.endswith('"') else name


def _restore_script_events(
    pg_restore_bin: Path,
    dump_path: Path,
    list_path: Path,
    tables: set[tuple[str, str]],
    read: list | None = None,
) -> Iterator[tuple[str, Any, Any]]:
    """Walk the text pg_restore makes of the listed entries (``pg_restore -f -``; nothing reaches a server) and yield
    ``("copy", (schema, table), columns)``, ``("row", line_bytes, None)`` and ``("end", (schema, table), None)``.

    Security invariant: only data rows are ever sent to a server, under a COPY the restore writes itself;
    an entry's COPY statement is free text from the archive, so any statement outside pg_restore's own
    settings/comments or any data row with the wrong column count is refused before execution.
    """
    err_fh = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(
            [str(pg_restore_bin), "--data-only", "--no-owner", "--no-privileges",
             f"--use-list={list_path}", "-f", "-", str(dump_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_fh,
        )
    except OSError as exc:
        err_fh.close()
        raise StoreError(f"the dump's load script could not be read: {exc}") from exc
    seen: set[tuple[str, str]] = set()
    lines = stall.watched_lines(proc, "reading the dump's load script", read)
    current: tuple[str, str] | None = None
    tabs = 0
    try:
        for raw in lines:
            # a line ends in "\n" or "\r\n" (pg_restore on Windows writes the latter); any other carriage return is
            # inside the line, and COPY text never holds one there (it writes the two characters backslash, r)
            body = raw[:-1] if raw.endswith(b"\n") else raw
            if body.endswith(b"\r") and raw.endswith(b"\n"):
                body = body[:-1]
            if current is not None:
                if body == b"\\.":
                    yield "end", current, None
                    current = None
                    continue
                if b"\r" in body:
                    raise StoreError(
                        f"the dump's load script holds a carriage return inside a row of {current[0]}.{current[1]}"
                    )
                if body.count(b"\t") != tabs:
                    raise StoreError(
                        f"the dump's load script holds a line in the data of {current[0]}.{current[1]} that is not a "
                        f"row of its columns: {body[:200]!r}"
                    )
                yield "row", body + b"\n", None
                continue
            try:
                line = body.decode("utf-8").rstrip("\r")
            except UnicodeDecodeError as exc:
                raise StoreError("the dump's load script is not UTF-8 text outside its data") from exc
            if not line or line.startswith("--") or line == _SCRIPT_SEARCH_PATH or _SCRIPT_GUARD_RE.fullmatch(line):
                continue
            m = _SCRIPT_SET_RE.fullmatch(line)
            if m is not None and m.group(1) in _SCRIPT_SETTINGS:
                if m.group(1) == "client_encoding" and m.group(2) != "'UTF8'":
                    raise StoreError(f"the dump's load script sets an encoding a restore refuses: {line[:200]!r}")
                continue
            m = _SCRIPT_COPY_RE.fullmatch(line)
            if m is not None and (m.group(1), m.group(2)) in tables and (m.group(1), m.group(2)) not in seen:
                current = (m.group(1), m.group(2))
                seen.add(current)
                cols = [_unquote_ident(c) for c in m.group(3).split(", ")]
                tabs = len(cols) - 1
                yield "copy", current, cols
                continue
            raise StoreError(f"the dump's load script holds a statement a restore never runs: {line[:200]!r}")
        try:
            rc = proc.wait(timeout=stall.LIMIT_S)
        except subprocess.TimeoutExpired as exc:
            raise StoreError("the dump's load script did not finish") from exc
        if rc != 0:
            err_fh.seek(0)
            raise StoreError(
                "the dump's load script could not be read: "
                + err_fh.read(2000).decode("utf-8", "replace").strip()
            )
        if current is not None or seen != tables:
            raise StoreError("the dump's load script does not match its table of contents")
    finally:
        lines.close()
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        if proc.stdout is not None:
            proc.stdout.close()
        err_fh.close()


def _check_restore_script(pg_restore_bin: Path, dump_path: Path, list_path: Path, tables: set[tuple[str, str]]) -> None:
    """Refuse the dump before anything changes unless its load is exactly one COPY per listed table, with data rows
    of that COPY's columns, and pg_restore's own settings (``_restore_script_events``)."""
    for _event in _restore_script_events(pg_restore_bin, dump_path, list_path, tables):
        pass


def _load_restore_data(
    conn: Any,
    pg_restore_bin: Path,
    dump_path: Path,
    list_path: Path,
    tables: set[tuple[str, str]],
) -> None:
    """Step 3: stream the listed entries' data rows into the target, each under a COPY written here from the
    table's own columns in the rebuilt schema. No statement from the archive reaches the server."""
    _psycopg_mod, sql, _ts = _psycopg()
    read = [0, False]  # the load script's lines read so far, and whether the next is awaited
    events_it = _restore_script_events(pg_restore_bin, dump_path, list_path, tables, read)
    copy_cm: Any = None
    copy: Any = None
    try:
        with stall.watched_load(conn, lambda: read[0], "the restore's load"), conn.cursor() as cur:
            cur.execute("SET LOCAL row_security = off")
            cur.execute("SET LOCAL statement_timeout = 0")
            for kind, a, b in events_it:
                if kind == "copy":
                    sch, tbl = a
                    if b != _secret_table_cols(cur, sch, tbl):
                        raise StoreError(f"the dump's columns of {sch}.{tbl} are not the table's: {', '.join(b)}")
                    copy_cm = cur.copy(
                        sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
                            sql.Identifier(sch),
                            sql.Identifier(tbl),
                            sql.SQL(", ").join(sql.Identifier(c) for c in b),
                        )
                    )
                    copy = copy_cm.__enter__()
                elif kind == "row":
                    copy.write(a)
                else:
                    cm, copy_cm, copy = copy_cm, None, None
                    cm.__exit__(None, None, None)
            cur.execute("SET LOCAL row_security = on")      # the rest of the transaction meets RLS as before
    except BaseException as exc:
        if copy_cm is not None:
            try:
                copy_cm.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        events_it.close()


def refuse_bound_archive(rows: int) -> None:
    """Refuse a dump that brings the identity row of a PostgreSQL dataset: loaded, it would bind this database to
    another installation's record."""
    if rows:
        raise StoreError(
            "the dump holds the datastore identity row of a Hub whose active database is PostgreSQL; "
            "an ordinary restore cannot load it"
        )


def _prepare_restore_load(pg_restore_bin: Path, dump_path: Path, work_dir: Path, *,
                          bound_allowed: bool = False) -> tuple[Path, set[tuple[str, str]]]:
    """Check the dump's table of contents and load script; return the ``--use-list`` file and its tables.

    A dump whose sidecar counts a datastore identity row is refused here, before anything is changed, unless
    `bound_allowed`: the isolated restore of a PostgreSQL dataset loads its own."""
    sidecar = manifest_sidecar_path(dump_path)
    if sidecar.is_file() and not bound_allowed:
        refuse_bound_archive(read_dump_manifest(sidecar).row_counts.get(".".join(DATASTORE_SINGLETON), 0))
    toc_lines = _verify_dump_toc(pg_restore_bin, dump_path)
    list_path = work_dir / "restore.list"
    tables = _select_restore_toc(toc_lines, list_path)
    _check_restore_script(pg_restore_bin, dump_path, list_path, tables)
    return list_path, tables


def inspect_dumped_blobs(dump_path: Path, expected: Iterable[tuple[str, int | None]], *,
                         pg_major: int) -> dict[str, str]:
    """The state of each expected ``(digest, byte_length)`` in a dump's ``production.artifact_chunk`` rows, named as
    ``artifact_snapshot.inspect_blob_dir`` names the state of a file. Reads the dump only; no database is touched."""
    expected = list(expected)
    if not expected:
        return {}
    wanted = {digest for digest, _length in expected if re.fullmatch(r"[0-9a-f]{64}", digest)}
    damaged: set[str] = set()     # blobs with a chunk that does not match its own digest
    results: dict[str, str] = {}
    with tempfile.TemporaryDirectory(dir=Path(dump_path).parent) as work:
        script = Path(work) / "chunks.sql"
        code, said = stall.run_watched(
            [str(find_pg_binary("pg_restore", preferred_major=pg_major)), "--data-only", "--schema=production",
             "--table=artifact_chunk", "--file", str(script), str(dump_path)],
            marks=lambda: stall.file_size(script), what="reading the dump's artifacts",
        )
        if code != 0:
            raise StoreError(f"pg_restore could not read the dump's artifacts: {said}")
        columns: list[str] = []
        with script.open("r", encoding="utf-8") as rows:
            for line in rows:
                if not columns:
                    head = re.match(r"COPY production\.artifact_chunk \((.*)\) FROM stdin;", line)
                    columns = [name.strip() for name in head.group(1).split(",")] if head else []
                    continue
                if line == "\\.\n":
                    break
                row = dict(zip(columns, line.rstrip("\n").split("\t")))
                if row["digest"] not in wanted:
                    continue
                data = bytes.fromhex(row["data"].removeprefix(r"\\x"))     # COPY text of a bytea
                if hashlib.sha256(data).hexdigest() != row["chunk_sha256"]:
                    damaged.add(row["digest"])
                (Path(work) / f"{row['digest']}.{int(row['seq'])}").write_bytes(data)
        for digest, byte_length in expected:
            if digest not in wanted:
                status = "unreadable_blob"
            elif digest in damaged:
                status = "digest_mismatch"
            else:
                hasher, length, seq = hashlib.sha256(), 0, 0      # rows are in no set order: join them by seq
                while (chunk := Path(work) / f"{digest}.{seq}").is_file():
                    data = chunk.read_bytes()
                    hasher.update(data)
                    length, seq = length + len(data), seq + 1
                if not seq:
                    status = "missing_blob"
                elif byte_length is not None and length != byte_length:
                    status = "size_mismatch"
                else:
                    status = "ok" if hasher.hexdigest() == digest else "digest_mismatch"
            if results.get(digest, "ok") == "ok":
                results[digest] = status
    return results


def _raise_before_snapshot(conn: Any, holder: datastore_mode.TransitionLock | None) -> None:
    """The first of a dump's two epoch raises (D516). The copy is taken at this epoch; the raise after the dump then
    makes it older than the record, so the product's own copy is refused as stale."""
    with conn.cursor() as cur:
        source = verify_target(cur, holder=holder)      # a wrong target raises nothing
    conn.rollback()                                     # the snapshot's transaction starts after the raise
    if source.mode == datastore_mode.ENTERPRISE_PG:
        datastore_epoch.record_epoch(source=source, required=True)


def _master_key_fingerprint() -> str:
    """"" when the key cannot be read: a backup is still made, and its restore proves the key on the loaded secrets."""
    from ... import secrets_store
    try:
        return secrets_store.key_fingerprint()
    except Exception as exc:  # noqa: BLE001 - never a reason to have no backup
        log.warning("dump: the master key fingerprint was not recorded (%s)", type(exc).__name__)
        return ""


_SEALED_NAMES = ("pre-migrate-", "pre-upgrade-")  # the kept dumps their callers seal (seal_dump_at_rest)


def _seal_password() -> str | None:
    """The backup password a kept dump is sealed with, None when none is set; a password file that is there and cannot
    be read raises."""
    from .... import backup
    from ....backup.policy import password_path

    password = backup.read_password()
    if password is None:
        try:
            held = backup_io.read_bytes(password_path(), 64 * 1024)
        except FileNotFoundError:
            return None
        if held.strip(b"\r\n"):
            raise StoreError("the backup password file cannot be read")
    return password


def _to_be_sealed() -> bool:
    try:
        return _seal_password() is not None
    except Exception:  # noqa: BLE001 - a password that cannot be read: the sealing fails, no plain dump is kept
        return True


def _remove_files(*paths: Path) -> list[Path]:
    """Each of `paths` removed; those that could not be."""
    left = []
    for path in paths:
        try:
            _unlink_path(path)
        except OSError:
            left.append(path)
    return left


def _not_kept(left: list[Path]) -> str:
    return f"these could not be removed: {', '.join(map(str, left))}" if left else "no dump was kept"


def dump_to_file(out_path: Path, *, conn: Any | None = None,
                 holder: datastore_mode.TransitionLock | None = None) -> DumpManifest:
    """Write a manifest-driven, snapshot-consistent data-only PostgreSQL custom dump.

    Opens a ``REPEATABLE READ, READ ONLY`` transaction, calls ``pg_export_snapshot()``,
    collects row counts, table digests, migrations, schema state, chain head, and partition
    ranges from the exact same snapshot, invokes ``pg_dump --snapshot=<id> --data-only --format=custom
    --compress=zstd:1 --enable-row-security``
    (``--compress=6`` with a client without zstd), verifies the TOC with ``pg_restore --list``,
    and writes a sibling ``.manifest.xml`` sidecar beside ``out_path``, before the dump gets its name.
    """
    datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, backend="postgresql", holder=holder)
    psycopg, _sql, TransactionStatus = _psycopg()
    out_path = Path(out_path)
    if safe_fs.supported():
        safe_fs.makedirs(out_path.parent)
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    spec = render.backup_spec()

    owned_conn = None
    prev_autocommit: bool | None = None
    if conn is None:
        conninfo_str, params, _role = _build_conninfo_for_role("backup")
        owned_conn = _connect(conninfo_str, autocommit=False)
        snap_conn = owned_conn
    else:
        params = _params_from_conn(conn)
        if conn.info.transaction_status == TransactionStatus.IDLE:
            snap_conn = conn
            prev_autocommit = conn.autocommit
            if prev_autocommit:
                conn.autocommit = False
        else:
            # Caller is already inside an open transaction (e.g. migrate holding a table lock).
            # Open a dedicated read-only connection so REPEATABLE READ + pg_export_snapshot() succeeds.
            conninfo_str = psycopg.conninfo.make_conninfo(**params)
            owned_conn = _connect(conninfo_str, autocommit=False)
            snap_conn = owned_conn

    tmp_path = out_path.with_name(f".{out_path.name}.{secrets.token_hex(6)}.tmp")
    unfinished = False  # the manifest is written and the dump may not be kept without what still follows
    backup_io.remove_dead_dumps(out_path.parent)
    to_seal = out_path.name.startswith(_SEALED_NAMES) and _to_be_sealed()
    try:
        backup_io.mark_dump(out_path, seal=to_seal)
        if not datastore_mode.windows():
            _raise_before_snapshot(snap_conn, holder)
        with snap_conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SELECT pg_export_snapshot()")
            snapshot_id = str(cur.fetchone()[0])
            source = None if datastore_mode.windows() else verify_target(cur, holder=holder)

            pg_major, schema_version, compatible_from, row_counts, chain_head, partition_ranges = (
                _query_dump_metadata(cur, spec)
            )
            cur.execute("SELECT last_stored_at FROM audit.chain_head WHERE singleton")   # of any kind of event
            row = cur.fetchone()
            last_stored_at = "" if row is None or row[0] is None else row[0].isoformat()
            _refuse_filtered_tables(cur, spec)
            if source is not None and source.mode == datastore_mode.ENTERPRISE_PG:
                _refuse_active_staging(cur, spec)
            from ....plugins.print_management import artifact_snapshot
            artifact_blobs = tuple(artifact_snapshot.query_db_artifacts(cur))
            migrations, database_name, identifier_hash = _query_dump_origin(cur)
            table_digests = {fq: table_digest(cur, *fq.split(".", 1)) for fq in row_counts}

            pg_dump_bin = find_pg_binary("pg_dump", preferred_major=pg_major)
            pg_restore_bin = find_pg_binary("pg_restore", preferred_major=pg_major)
            client_major = _pg_tool_major(pg_dump_bin)
            if client_major < pg_major:
                raise StoreError(
                    f"pg_dump major version {client_major} is older than server major version {pg_major}"
                )

            cmd = [
                str(pg_dump_bin),
                f"--snapshot={snapshot_id}",
                "--data-only",
                "--format=custom",
                "--no-sync",      # synced below, outside the watch: a long flush moves no mark
                _dump_compression(pg_dump_bin),
                "--enable-row-security",
                *_dump_lock_wait_args(),
            ]
            for sch in spec.schemas:
                cmd.append(f"--schema={sch}")
            for excl in spec.exclude_table_data:
                cmd.append(f"--exclude-table-data={excl}")
            cmd.extend(["--dbname", params.get("dbname", "spoolwarden"), "--file", str(tmp_path)])


        app_name = f"sw-dump-{secrets.token_hex(6)}"  # names pg_dump's server processes for the watch
        server = stall.ServerMarks(snap_conn, app_name)
        try:
            code, said = stall.run_watched(
                cmd,
                env={**_libpq_env(params), "PGAPPNAME": app_name},
                marks=lambda: (stall.file_size(tmp_path), server.value),
                what="the database dump",
            )
            if code != 0:
                server.close()                                    # its thread owns the connection until then
                stall.ask_once(snap_conn)                         # a lost connection shows only once it is used
                lost = snap_conn.broken or snap_conn.closed       # pg_dump needs the snapshot until it takes it
                why = "the connection that held the dump's snapshot was lost; " if lost else ""
                raise StoreError(f"{why}pg_dump failed (exit {code}): {said}")
        except BaseException:
            server.close()
            stall.end_sessions(snap_conn, app_name)
            raise
        server.close()

        with contextlib.suppress(psycopg.Error):      # pg_dump ended well: a connection lost since takes nothing
            snap_conn.rollback()

        _verify_dump_toc(pg_restore_bin, tmp_path)
        sha256 = _sha256_file(tmp_path)
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        unsaved = "the database dump was written but could not be saved to the disk"
        try:
            backup_io.sync_file(tmp_path)
        except OSError as exc:
            raise StoreError(f"{unsaved}: {exc}") from exc
        manifest = DumpManifest(
            sha256=sha256,
            pg_major=pg_major,
            schema_version=schema_version,
            compatible_from=compatible_from,
            row_counts=row_counts,
            chain_head=chain_head,
            partition_ranges=partition_ranges,
            artifact_blobs=artifact_blobs,
            mode="" if source is None else source.mode,
            cutover_id="" if source is None else source.cutover_id or "",     # verified against the record above
            epoch=0 if source is None else source.epoch or 0,
            migrations=migrations,
            source_package=__version__,
            database_name=database_name,
            system_identifier_sha256=identifier_hash,
            table_digests=table_digests,
            last_stored_at=last_stored_at,
            key_fingerprint=_master_key_fingerprint(),
        )
        if safe_fs.supported():
            try:
                safe_fs.fsync_dir(out_path.parent)      # a folder that cannot be synced is told as the dump not saved
            except OSError as exc:
                raise StoreError(f"{unsaved}: {exc}") from exc
        write_dump_manifest(manifest_sidecar_path(out_path), manifest)
        unfinished = True      # the manifest stands before the dump has its name: a kill leaves no dump without one
        if safe_fs.supported():
            safe_fs.rename(tmp_path, out_path)
            try:
                safe_fs.fsync_dir(out_path.parent)
            except OSError as exc:
                raise StoreError(f"{unsaved}: {exc}") from exc
        else:
            os.replace(tmp_path, out_path)
        unfinished = to_seal      # a dump that is to be sealed is not kept when the epoch record fails
        if source is not None:
            datastore_epoch.record_epoch(source=source, backup=out_path)
    except BaseException as exc:
        try:
            snap_conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        left = _remove_files(tmp_path, *((out_path, manifest_sidecar_path(out_path)) if unfinished else ()))
        backup_io.finish_dump(out_path, keep=bool(left))
        if to_seal and isinstance(exc, Exception):
            said = _not_kept(left)
            if isinstance(exc, datastore_mode.DatastoreRefused):      # its callers go by its type and reason
                exc.args = (f"{exc}; {said}",)
                raise
            raise StoreError(f"{exc}; {said}") from exc
        raise
    else:
        if not to_seal:      # else seal_dump_at_rest lets go of it
            backup_io.finish_dump(out_path)
        return manifest
    finally:
        if owned_conn is not None:
            owned_conn.close()
        elif prev_autocommit is not None:
            with contextlib.suppress(psycopg.Error):      # a lost connection: the first error stays the one raised
                conn.autocommit = prev_autocommit


def _infer_dump_version(dump_path: Path, pg_restore_bin: Path) -> tuple[int, DumpManifest | None]:
    sidecar = manifest_sidecar_path(dump_path)
    if sidecar.is_file():
        dm = read_dump_manifest(sidecar)
        return dm.schema_version, dm
    # Fallback for a bare dump file without a sidecar: extract ops.schema_state COPY text.
    try:
        res = subprocess.run(
            [str(pg_restore_bin), "--data-only", "--schema=ops", "--table=schema_state", "-f", "-", str(dump_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if res.returncode == 0:
            lines = (res.stdout or "").splitlines()
            for idx, ln in enumerate(lines):
                if ln.startswith("COPY ops.schema_state"):
                    if idx + 1 < len(lines) and lines[idx + 1] != "\\.":
                        cols = lines[idx + 1].split("\t")
                        if len(cols) >= 2 and cols[1].isdigit():
                            return int(cols[1]), None
    except (OSError, subprocess.SubprocessError):
        pass
    req_ver, _compat = migrate.schema_requirement()
    return req_ver, None


def _copy_dump_in(src_dump: Path, saved_dump: Path) -> Path:
    """Copy the dump into the root-only work folder (decrypting a dump sealed with this Hub's backup password) and
    return the sidecar manifest beside the source, which may not exist."""
    from .... import backup_crypt

    if backup_crypt.is_encrypted(src_dump):
        from .... import backup

        password = backup.read_password()
        if password is None:
            raise StoreError(f"{src_dump} is encrypted and this Hub has no backup password to open it")
        try:
            backup_crypt.decrypt_file(src_dump, saved_dump, password)
        except Exception as exc:  # noqa: BLE001
            raise StoreError(f"{src_dump} could not be decrypted with this Hub's backup password: {exc}") from exc
        return manifest_sidecar_path(src_dump)
    shutil.copyfile(src_dump, saved_dump)
    if os.name != "nt":
        os.chmod(saved_dump, 0o600)
    return manifest_sidecar_path(src_dump)


def dump_sha256(dump_path: Path) -> str:
    """The sha256 of the dump a restore of `dump_path` loads (a dump sealed with this Hub's backup password is opened
    first, in a private scratch folder removed again): what a preview shows is pinned by it (`run(expect_sha256=)`)."""
    from .... import backup_crypt

    src = Path(dump_path)
    if not backup_crypt.is_encrypted(src):
        return _sha256_file(src)
    base = config.paths().backups
    scratch = Path(tempfile.mkdtemp(prefix=".dump-sha-", dir=str(base) if base.is_dir() else None))
    try:
        _copy_dump_in(src, scratch / "dump")
        return _sha256_file(scratch / "dump")
    finally:
        try:
            if safe_fs.supported():
                safe_fs.rmtree(scratch)
            else:
                shutil.rmtree(scratch, ignore_errors=True)
        except OSError:
            pass


def seal_dump_at_rest(dump_path: Path) -> Path:
    """Encrypt a dump kept in the backups folder (pre-migrate, pre-upgrade) with this Hub's backup password, as the
    nightly backups are (revision 5 §11.3), and remove the plain file. Returns the file now holding the dump: the
    plain one, with a warning, when no backup password is set. ``run`` opens either. A dump that is to be sealed and
    is not is removed with its manifests, and StoreError says so."""
    from .... import backup_crypt

    sealed = dump_path.with_name(dump_path.name + ".enc")
    plain_sidecar = manifest_sidecar_path(dump_path)
    try:
        password = _seal_password()
        if password is None:
            log.warning("no backup password is set: %s stays unencrypted (owner only)", dump_path)
            backup_io.finish_dump(dump_path)
            return dump_path
        # the manifest goes beside the sealed file under its name (`<name>.enc.manifest.xml`), where the drill and
        # run look, before anything is removed: written (and synced) first, the old name removed last, so a crash at
        # any point leaves a manifest by each dump file that exists
        sidecar_bytes = (
            (safe_fs.read_bytes(plain_sidecar) if safe_fs.supported() else plain_sidecar.read_bytes())
            if plain_sidecar.is_file()
            else None
        )
        if sidecar_bytes is not None:
            _atomic_write_bytes(manifest_sidecar_path(sealed), sidecar_bytes, 0o600)
        backup_crypt.encrypt_file(dump_path, sealed, password)
        _unlink_path(dump_path)
    except BaseException as exc:
        left = _remove_files(dump_path, plain_sidecar, sealed, manifest_sidecar_path(sealed))
        backup_io.finish_dump(dump_path, keep=bool(left))
        if not isinstance(exc, Exception):
            raise
        raise StoreError(f"the dump could not be sealed with the backup password ({exc}); {_not_kept(left)}") from exc
    left = _remove_files(plain_sidecar) if sidecar_bytes is not None else []
    backup_io.finish_dump(dump_path, keep=bool(left))
    return sealed
