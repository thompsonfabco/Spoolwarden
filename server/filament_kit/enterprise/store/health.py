"""Enterprise PostgreSQL health checks, Database panel summary, and scheduled maintenance.

Implements:
- `status_row()`: the `hub.enterprise-db` Checks row covering all 11 states of revision 5
  §10.4 using the exact string catalogue keys and verbatim English fallbacks of
  `CONTRACT.md` §8.3.
- `db_panel_summary()`: structured summary for the Enterprise "Database" panel.
- `run_maintenance(include_drill=False)`: root maintenance pass (`spoolwarden enterprise db
  maintain`) draining the root audit spool, ensuring future partitions via
  `render.ensure_partitions()`, running single-transaction plain `DETACH PARTITION` + `DROP TABLE`
  retention under `lock_timeout='5s'` with the effective 365-day Enterprise floor and SIEM
  lag guard, batch-deleting expired flow rows and code grants (<= 1,000 per batch), checking
  dead-tuple bloat and data-folder disk usage, running weekly `ANALYZE`, and triggering the
  monthly restore drill via `drill.run_drill()`.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config, iso_time
from ...station.page import catalogue_text
from . import audit_spool, break_glass
from .types import DrillResult, MaintenanceReport

log = logging.getLogger("filament_kit.enterprise.health")

CHECK_KEY = "hub.enterprise-db"
AUDIT_KEEP_FLOOR_DAYS = 365
AUDIT_KEEP_CAP_DAYS = 3650
DISK_WARN_PERCENT = 80.0
BLOAT_WARN_PERCENT = 30.0
CLEANUP_BATCH_LIMIT = 1000
CLEANUP_MAX_BATCHES = 50
ANALYZE_INTERVAL_DAYS = 7
DRILL_INTERVAL_DAYS = 30

_PART_MONTH_RE = re.compile(r"_y(\d{4})m(\d{2})$")
_PART_BOUND_TO_RE = re.compile(r"TO\s*\('([^']+)'\)")
_UBUNTU_DEFAULT_PG = {
    "24.04": 16,
    "24.10": 16,
    "25.04": 17,
    "25.10": 17,
    "26.04": 18,
}

_STATE_LOCK = threading.Lock()
_UNREACHABLE_SINCE: datetime | None = None


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reset_health_state_for_tests() -> None:
    global _UNREACHABLE_SINCE
    with _STATE_LOCK:
        _UNREACHABLE_SINCE = None


def _note_unreachable(now: datetime | None = None) -> str:
    global _UNREACHABLE_SINCE
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    with _STATE_LOCK:
        if _UNREACHABLE_SINCE is None:
            _UNREACHABLE_SINCE = ts
        since = _UNREACHABLE_SINCE
    return _fmt_utc(since)


def _clear_unreachable() -> None:
    global _UNREACHABLE_SINCE
    with _STATE_LOCK:
        _UNREACHABLE_SINCE = None


def _default_process() -> str:
    return "helper" if getattr(os, "geteuid", lambda: -1)() == 0 else "service"


def _database_xml_path() -> Path:
    return config.paths().etc / "enterprise" / "database.xml"


def _restore_pending_path() -> Path:
    return config.paths().etc / "enterprise" / "restore-pending.xml"


def _read_database_xml() -> dict[str, Any]:
    """Parse `/etc/filament-kit/enterprise/database.xml`, returning server and roles dicts."""
    path = _database_xml_path()
    if not path.is_file():
        return {"mode": "local", "server": {}, "roles": {}}
    try:
        root = DET.fromstring(path.read_bytes())
    except (OSError, ET.ParseError, DefusedXmlException) as exc:
        log.warning("database.xml could not be parsed: %s", exc)
        return {"mode": "local", "server": {}, "roles": {}}
    srv = root.find("server")
    roles_el = root.find("roles")
    server_attrs = dict(srv.attrib) if srv is not None else {}
    roles_attrs = dict(roles_el.attrib) if roles_el is not None else {}
    mode = str(server_attrs.get("mode") or "local").strip().lower()
    if mode not in ("local", "remote"):
        mode = "local"
    return {"mode": mode, "server": server_attrs, "roles": roles_attrs}


def _restore_pending_file_step() -> str | None:
    """Return the restore step if `/etc/filament-kit/enterprise/restore-pending.xml` exists."""
    from . import conninfo

    path = _restore_pending_path()
    if conninfo.read_restore_pending_file(path) is None:     # only "no such file" is absent (an unreadable path is not)
        return None
    try:
        root = DET.fromstring(path.read_bytes())
        step = (root.get("step") or "").strip()
        return step or "unknown"
    except (OSError, ET.ParseError, DefusedXmlException):
        return "unknown"


def _distro_default_pg_major() -> int | None:
    """Best-effort Ubuntu/Debian default PostgreSQL major version, or None when unknown."""
    supported = Path("/usr/share/postgresql-common/supported-versions")
    if supported.is_file():
        try:
            import subprocess
            res = subprocess.run(
                [str(supported)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            versions = [int(v) for v in res.stdout.split() if v.isdigit()]
            if versions:
                return max(versions)
        except (OSError, ValueError):
            pass

    os_release = Path("/etc/os-release")
    if os_release.is_file():
        try:
            kv: dict[str, str] = {}
            for line in os_release.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip().strip('"')
            if kv.get("ID", "").lower() == "ubuntu":
                ver = kv.get("VERSION_ID", "")
                if ver in _UBUNTU_DEFAULT_PG:
                    return _UBUNTU_DEFAULT_PG[ver]
        except OSError:
            pass
    return None


def _last_drill_safe() -> DrillResult | None:
    try:
        from . import drill
        return drill.last_result()
    except Exception:  # noqa: BLE001 - health check must never crash on missing drill state
        return None


def _schema_requirement_safe() -> tuple[int, int]:
    try:
        from . import migrate
        return migrate.schema_requirement()
    except Exception:  # noqa: BLE001 - fallback to base schema version 4
        return (4, 4)


def _cluster_info_safe() -> Any | None:
    try:
        from . import cluster
        return cluster.cluster_info()
    except Exception:  # noqa: BLE001
        return None


def _read_ops_note_float(store: Any, name: str) -> float | None:
    try:
        from .repos import ops as ops_repo
        proc = _default_process()
        ctx_cm = store.read.helper() if proc == "helper" else store.read.task("status")
        with ctx_cm as tx:
            row = ops_repo.note_get(tx, name)
        if row is not None:
            return float(row[1])
    except Exception:  # noqa: BLE001
        return None
    return None


def _measure_disk_percent(mode: str, data_dir: Path | None = None) -> float | None:
    if mode != "local":
        return None
    candidates: list[Path] = []
    if data_dir is not None:
        candidates.append(data_dir)
        candidates.append(data_dir.parent)
    cinfo = _cluster_info_safe()
    if cinfo is not None and getattr(cinfo, "data_dir", None) is not None:
        d = Path(cinfo.data_dir)
        candidates.append(d)
        candidates.append(d.parent)
    candidates.append(Path("/var/lib/postgresql"))
    candidates.append(config.paths().state)
    for target in candidates:
        try:
            if target.exists():
                usage = shutil.disk_usage(target)
                if usage.total > 0:
                    return round((usage.used / usage.total) * 100.0, 2)
        except OSError:
            continue
    return None


def _drill_text(res: DrillResult) -> str:
    if res.ok:
        return catalogue_text(
            "ent_db_check_drill_ok",
            "Last Enterprise restore drill passed ({at})",
            at=_fmt_utc(res.at),
        )
    return catalogue_text(
        "ent_db_check_drill_failed",
        "Enterprise restore drill failed ({failures} in a row; last: {reason})",
        failures=str(res.failures_in_a_row),
        reason=str(res.reason or "unknown"),
    )


def _collect_health_snapshot() -> dict[str, Any]:
    """Gather all Enterprise DB health signals without raising."""
    from .errors import RestorePendingError, RoleCheckError, SchemaIncompatibleError, StoreUnavailable

    db_cfg = _read_database_xml()
    mode = db_cfg["mode"]
    restore_step = _restore_pending_file_step()
    bg_active = break_glass.is_active()
    backlog = audit_spool.backlog_count(source="all")
    refused = audit_spool.refused_count(source="all")
    last_drill = _last_drill_safe()
    req_ver, _ = _schema_requirement_safe()

    connected = False
    pg_major: int | None = None
    schema_version: int | None = None
    compatible_from: int | None = None
    pool_used = 0
    pool_max = 0
    role_failed: str | None = None
    schema_old: tuple[int, int] | None = None
    schema_new: tuple[int, int] | None = None
    unreachable_since: str | None = None
    disk_percent: float | None = None
    bloat_percent: float | None = None

    raw_major = db_cfg["server"].get("major")
    if isinstance(raw_major, str) and raw_major.isdigit():
        pg_major = int(raw_major)

    try:
        from . import get as get_store
        store = get_store(_default_process())
        info = store.health() or {}
        if info.get("restore_incomplete"):
            restore_step = restore_step or str(info.get("restore_step") or info.get("restore_incomplete") or "unknown")
        if info.get("role_check_failed"):
            role_failed = str(info.get("role_check_failed"))
        if info.get("pg_major") is not None:
            pg_major = int(info["pg_major"])
        if info.get("schema_version") is not None:
            schema_version = int(info["schema_version"])
        if info.get("compatible_from") is not None:
            compatible_from = int(info["compatible_from"])
        pool_used = int(info.get("pool_used") or 0)
        pool_max = int(info.get("pool_max") or 0)
        connected = bool(info.get("connected", True))
        if info.get("disk_percent") is not None:
            disk_percent = float(info["disk_percent"])
        if info.get("bloat_percent") is not None:
            bloat_percent = float(info["bloat_percent"])

        if connected:
            _clear_unreachable()
            if disk_percent is None:
                disk_percent = _read_ops_note_float(store, "db_disk_percent")
            if bloat_percent is None:
                bloat_percent = _read_ops_note_float(store, "db_bloat_percent")
            if schema_version is not None:
                if schema_version < req_ver:
                    schema_old = (schema_version, req_ver)
                elif compatible_from is not None and compatible_from > req_ver:
                    schema_new = (schema_version, compatible_from)
        else:
            unreachable_since = str(info.get("unreachable_since") or _note_unreachable())
    except RestorePendingError as exc:
        restore_step = restore_step or str(getattr(exc, "step", None) or "unknown")
    except RoleCheckError as exc:
        role_failed = str(getattr(exc, "check", None) or str(exc) or "unknown")
    except SchemaIncompatibleError as exc:
        actual = getattr(exc, "actual", None)
        required = getattr(exc, "required", req_ver)
        compat = getattr(exc, "compatible_from", None)
        if actual is not None and required is not None and int(actual) < int(required):
            schema_old = (int(actual), int(required))
            schema_version = int(actual)
        else:
            schema_new = (int(actual) if actual is not None else req_ver + 1, int(compat) if compat is not None else req_ver + 1)
            schema_version = schema_new[0]
            compatible_from = schema_new[1]
    except (StoreUnavailable, OSError, RuntimeError, ImportError) as exc:
        log.debug("enterprise DB health check unreachable: %s", exc)
        connected = False
        unreachable_since = _note_unreachable()

    if disk_percent is None and mode == "local":
        disk_percent = _measure_disk_percent(mode)

    default_major = _distro_default_pg_major() if mode == "local" else None

    return {
        "mode": mode,
        "connected": connected,
        "pg_major": pg_major,
        "default_major": default_major,
        "schema_version": schema_version,
        "compatible_from": compatible_from,
        "pool_used": pool_used,
        "pool_max": pool_max,
        "restore_step": restore_step,
        "restore_incomplete": restore_step is not None,
        "break_glass": bg_active,
        "role_failed": role_failed,
        "schema_old": schema_old,
        "schema_new": schema_new,
        "unreachable_since": unreachable_since,
        "spool_backlog": backlog,
        "spool_refused": refused,
        "last_drill": last_drill,
        "disk_percent": disk_percent,
        "bloat_percent": bloat_percent,
    }


def _row_from_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Build the single `hub.enterprise-db` Checks row from a collected health snapshot."""
    if snap["restore_incomplete"]:
        return {
            "state": "fail",
            "text": catalogue_text(
                "ent_db_check_restore_incomplete",
                "An Enterprise database restore did not finish (step: {step})",
                step=str(snap["restore_step"] or "unknown"),
            ),
            "fix": catalogue_text(
                "ent_db_check_restore_incomplete_fix",
                "Finish or abandon the restore: sudo {command} enterprise db restore --resume (or --abandon)",
            ),
            "key": CHECK_KEY,
        }

    if snap["break_glass"]:
        return {
            "state": "warn",
            "text": catalogue_text(
                "ent_db_check_break_glass",
                "Enterprise break-glass override is active (login enforcement paused)",
            ),
            "fix": catalogue_text(
                "ent_db_check_break_glass_fix",
                "Clear break-glass once access is restored: sudo {command} enterprise break-glass clear",
            ),
            "key": CHECK_KEY,
        }

    if snap["role_failed"]:
        return {
            "state": "fail",
            "text": catalogue_text(
                "ent_db_check_role_failed",
                "Enterprise database role check failed ({check})",
                check=str(snap["role_failed"]),
            ),
            "fix": catalogue_text(
                "ent_db_check_role_failed_fix",
                "Re-apply database roles and permissions: sudo {command} modules apply",
            ),
            "key": CHECK_KEY,
        }

    if snap["schema_old"] is not None:
        actual, required = snap["schema_old"]
        return {
            "state": "fail",
            "text": catalogue_text(
                "ent_db_check_schema_old",
                "Enterprise database schema ({actual}) is older than this Hub requires ({required})",
                actual=str(actual),
                required=str(required),
            ),
            "fix": catalogue_text(
                "ent_db_check_schema_old_fix",
                "Run migrations: sudo {command} enterprise db migrate",
            ),
            "key": CHECK_KEY,
        }

    if snap["schema_new"] is not None:
        actual, compat = snap["schema_new"]
        return {
            "state": "fail",
            "text": catalogue_text(
                "ent_db_check_schema_new",
                "Enterprise database schema ({actual}) is newer than this Hub supports (compatible from {compatible_from})",
                actual=str(actual),
                compatible_from=str(compat),
            ),
            "fix": catalogue_text(
                "ent_db_check_schema_new_fix",
                "Update the Hub to match the database schema",
            ),
            "key": CHECK_KEY,
        }

    if not snap["connected"]:
        since = snap["unreachable_since"] or _fmt_utc(datetime.now(timezone.utc))
        return {
            "state": "fail",
            "text": catalogue_text(
                "ent_db_check_unreachable",
                "Enterprise database unreachable since {since}",
                since=str(since),
            ),
            "fix": catalogue_text(
                "ent_db_check_unreachable_fix",
                "Check the database service: sudo {command} enterprise db status",
            ),
            "key": CHECK_KEY,
        }

    last_drill: DrillResult | None = snap["last_drill"]
    if last_drill is not None and not last_drill.ok:
        state = "fail" if last_drill.failures_in_a_row >= 2 else "warn"
        return {
            "state": state,
            "text": _drill_text(last_drill),
            "fix": catalogue_text(
                "ent_db_check_drill_failed_fix",
                "Run a drill to inspect the failure: sudo {command} enterprise db drill",
            ),
            "key": CHECK_KEY,
        }

    disk_pct = snap["disk_percent"]
    if disk_pct is not None and disk_pct > DISK_WARN_PERCENT:
        return {
            "state": "fail" if disk_pct >= 90.0 else "warn",
            "text": catalogue_text(
                "ent_db_check_disk_high",
                "Enterprise database data folder is {percent}% full",
                percent=str(round(disk_pct)),
            ),
            "fix": catalogue_text(
                "ent_db_check_disk_high_fix",
                "Free disk space or check audit retention in Enterprise > SIEM Forwarding",
            ),
            "key": CHECK_KEY,
        }

    bloat_pct = snap["bloat_percent"]
    if bloat_pct is not None and bloat_pct > BLOAT_WARN_PERCENT:
        return {
            "state": "warn",
            "text": catalogue_text(
                "ent_db_check_bloat",
                "Enterprise database has {percent}% dead tuples",
                percent=str(round(bloat_pct)),
            ),
            "fix": catalogue_text(
                "ent_db_check_bloat_fix",
                "Run database maintenance: sudo {command} enterprise db maintain",
            ),
            "key": CHECK_KEY,
        }

    if snap.get("spool_refused", 0) > 0:
        return {
            "state": "warn",
            "text": catalogue_text(
                "ent_db_check_spool_refused",
                "Enterprise audit spool holds {count} events the database refused; they are not in the audit trail",
                count=str(snap["spool_refused"]),
            ),
            "fix": catalogue_text(
                "ent_db_check_spool_refused_fix",
                "Read the audit.spool_broken events and the .refused files in the audit spool folders, record what "
                "they hold, then remove the files",
            ),
            "key": CHECK_KEY,
        }

    if snap["spool_backlog"] > 0:
        return {
            "state": "warn",
            "text": catalogue_text(
                "ent_db_check_spool_backlog",
                "Enterprise audit spool has {count} events waiting to drain",
                count=str(snap["spool_backlog"]),
            ),
            "fix": catalogue_text(
                "ent_db_check_spool_backlog_fix",
                "Ensure the database is running and run: sudo {command} enterprise db maintain",
            ),
            "key": CHECK_KEY,
        }

    pg_major = snap["pg_major"]
    default_major = snap["default_major"]
    if snap["mode"] == "local" and pg_major is not None and default_major is not None and pg_major < default_major:
        return {
            "state": "warn",
            "text": catalogue_text(
                "ent_db_check_major_old",
                "PostgreSQL {major} is below this system's default ({default_major})",
                major=str(pg_major),
                default_major=str(default_major),
            ),
            "fix": catalogue_text(
                "ent_db_check_major_old_fix",
                "Upgrade the cluster before upgrading Ubuntu: sudo {command} enterprise db upgrade",
            ),
            "key": CHECK_KEY,
        }

    return {
        "state": "ok",
        "text": catalogue_text(
            "ent_db_check_ok",
            "Enterprise database connected (PostgreSQL {major}, schema {schema}, pool {used}/{max})",
            major=str(pg_major if pg_major is not None else "?"),
            schema=str(snap["schema_version"] if snap["schema_version"] is not None else "?"),
            used=str(snap["pool_used"]),
            max=str(snap["pool_max"]),
        ),
        "fix": "",
        "key": CHECK_KEY,
    }


def status_row() -> dict[str, Any]:
    """Return the `hub.enterprise-db` Checks row (`state`, `text`, `fix`, `key`)."""
    return _row_from_snapshot(_collect_health_snapshot())


def db_panel_summary() -> dict[str, Any]:
    """Return the structured Database panel summary for the Hub Enterprise tab."""
    snap = _collect_health_snapshot()
    last_drill: DrillResult | None = snap["last_drill"]
    drill_dict: dict[str, Any] | None = None
    if last_drill is not None:
        drill_dict = {
            "ok": last_drill.ok,
            "at": _fmt_utc(last_drill.at),
            "duration_s": last_drill.duration_s,
            "failures_in_a_row": last_drill.failures_in_a_row,
            "removed_by_never_wider": dict(last_drill.removed_by_never_wider),
            "reason": last_drill.reason,
            "text": _drill_text(last_drill),
        }
    return {
        "mode": snap["mode"],
        "connected": snap["connected"],
        "pg_major": snap["pg_major"],
        "schema_version": snap["schema_version"],
        "pool_used": snap["pool_used"],
        "pool_max": snap["pool_max"],
        "last_drill": drill_dict,
        "spool_backlog": snap["spool_backlog"],
        "spool_refused": snap.get("spool_refused", 0),
        "restore_incomplete": snap["restore_incomplete"],
        "break_glass": snap["break_glass"],
    }


# ---------------------------------------------------------------- retention & maintenance

def effective_audit_keep_days(
    events_keep_days: int | None = None,
    siem_retention_days: int | None = None,
) -> int:
    """Compute effective Enterprise audit retention in days (revision 5 §6.3, D-07).

    Takes the smaller of `events.keep_days` and `siem.retention_days` (when non-zero),
    raising any value below the Enterprise 365-day floor to 365 and capping at 3650.
    """
    base = config.keep_days(config.load()) if events_keep_days is None else int(events_keep_days)
    days = base
    if siem_retention_days is not None and int(siem_retention_days) > 0:
        days = min(base, int(siem_retention_days))
    return max(AUDIT_KEEP_FLOOR_DAYS, min(AUDIT_KEEP_CAP_DAYS, days))


def _manifest_partitioned_tables() -> list[tuple[str, str, int | None]]:
    """Return `(schema, table, retention_days_or_none)` for every `partition="month"` table of the manifest `render`
    applies and makes partitions for (`render.MANIFEST_PATH`)."""
    from . import render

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
    from . import conninfo

    cfg = conninfo.require_config(process="owner")
    params: dict[str, Any] = dict(conninfo.build_conninfo_params(cfg, "owner"))
    params["port"] = int(params["port"])
    params["application_name"] = "spoolwarden-owner"
    kwargs = conninfo.build_connect_kwargs(cfg, "owner")
    return {**params, **kwargs}


def _open_owner_conn():
    """Open a direct PostgreSQL connection as `sw_owner` (lazy `psycopg` import)."""
    import psycopg
    from . import pool
    from .errors import RestorePendingError, StoreUnavailable

    pool.check_restore_pending_file()
    kwargs = _owner_connect_kwargs()    # outside the try: a missing database.xml keeps its own reason
    try:
        conn = psycopg.connect(**kwargs)
    except RestorePendingError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise StoreUnavailable(f"owner database connection failed: {exc}") from exc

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


def _effective_db_audit_keep_days(cur: Any) -> int:
    cur.execute("SELECT audit_keep_days FROM policy.document ORDER BY version DESC LIMIT 1")
    row = cur.fetchone()
    if row is not None and row[0] is not None:
        return max(AUDIT_KEEP_FLOOR_DAYS, min(AUDIT_KEEP_CAP_DAYS, int(row[0])))
    return effective_audit_keep_days()


def _siem_active_targets(cur: Any) -> frozenset[str]:
    """The SIEM targets forwarding sends to under the newest policy document (`siem.syslog_host` -> syslog,
    `siem.webhook_url` -> webhook); empty while forwarding is off. A document that cannot be read counts as every
    target active, so retention waits rather than drops."""
    cur.execute("SELECT toggles_on, document FROM policy.document ORDER BY version DESC LIMIT 1")
    row = cur.fetchone()
    if row is None or row[0] is None or "siem_forwarding" not in row[0]:
        return frozenset()
    try:
        from .. import policy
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

                # SIEM lag guard: refuse to drop ahead of the cursor of any target forwarding sends to now. A target
                # no longer set (or forwarding off) holds nothing back: its row is a cursor nobody moves any more.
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
        from . import get as get_store
        from .repos import ops as ops_repo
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

    # 2. Helper-secret expired tables (code_grant, signin_proof, enrol_code) in <= 1,000 batches
    for _ in range(CLEANUP_MAX_BATCHES):
        with owner_conn.transaction():
            with owner_conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(
                    "DELETE FROM auth.code_grant WHERE ref_hash IN ("
                    "SELECT ref_hash FROM auth.code_grant WHERE expires_at < now() LIMIT %s)",
                    (CLEANUP_BATCH_LIMIT,),
                )
                n = max(0, int(cur.rowcount or 0))
        total += n
        if n < CLEANUP_BATCH_LIMIT:
            break

    for _ in range(CLEANUP_MAX_BATCHES):
        with owner_conn.transaction():
            with owner_conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(
                    "DELETE FROM auth.signin_proof WHERE ref_hash IN ("
                    "SELECT ref_hash FROM auth.signin_proof WHERE expires_at < now() LIMIT %s)",
                    (CLEANUP_BATCH_LIMIT,),
                )
                n = max(0, int(cur.rowcount or 0))
        total += n
        if n < CLEANUP_BATCH_LIMIT:
            break

    for _ in range(CLEANUP_MAX_BATCHES):
        with owner_conn.transaction():
            with owner_conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(
                    "DELETE FROM identity.enrol_code WHERE user_id IN ("
                    "SELECT user_id FROM identity.enrol_code WHERE expires_at < now() LIMIT %s)",
                    (CLEANUP_BATCH_LIMIT,),
                )
                n = max(0, int(cur.rowcount or 0))
        total += n
        if n < CLEANUP_BATCH_LIMIT:
            break

    for _ in range(CLEANUP_MAX_BATCHES):
        with owner_conn.transaction():
            with owner_conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(
                    "DELETE FROM identity.credential WHERE id IN ("
                    "SELECT id FROM identity.credential "
                    "WHERE state = 'pending' AND expires_at < now() LIMIT %s)",
                    (CLEANUP_BATCH_LIMIT,),
                )
                n = max(0, int(cur.rowcount or 0))
        total += n
        if n < CLEANUP_BATCH_LIMIT:
            break

    return total


def _measure_bloat_percent(owner_conn: Any) -> float:
    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(n_dead_tup), 0), COALESCE(SUM(n_live_tup + n_dead_tup), 0) "
            "FROM pg_catalog.pg_stat_user_tables"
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
    last_res = _last_drill_safe()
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
        from . import get as get_store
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
        from .. import users
        users.check_admin_sign_in("maintenance")
    except Exception as exc:  # noqa: BLE001 - the next pass checks again
        log.error("could not check that an administrator can sign in: %s", exc)


def run_maintenance(*, include_drill: bool = False) -> MaintenanceReport:
    """Run the scheduled Enterprise PostgreSQL maintenance pass (`spoolwarden enterprise db maintain`)."""
    from . import pool, render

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
        bloat_percent = _measure_bloat_percent(owner_conn)
        disk_percent = _measure_disk_percent(db_cfg["mode"]) or 0.0
        _set_ops_note(owner_conn, "db_bloat_percent", f"{bloat_percent:.2f}", now)
        _set_ops_note(owner_conn, "db_disk_percent", f"{disk_percent:.2f}", now)

        # 6. Weekly ANALYZE.
        analyzed = _run_weekly_analyze(owner_conn, now)

        # 7. Monthly restore drill (or explicit include_drill=True).
        drill_result: DrillResult | None = None
        if include_drill or _monthly_drill_due(owner_conn, now):
            from . import drill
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
