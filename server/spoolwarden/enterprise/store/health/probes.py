"""Enterprise PostgreSQL health probes and snapshot collection.

Collects local environment probes (``database.xml``, ``restore-pending.xml``,
distro default PostgreSQL major version, data-folder disk usage) and live store
health signals without raising, tracking unreachable-since timestamps across
calls.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .... import config, database_ask, datastore_mode, datastore_status, moved_store, pg_release
from .. import audit_spool, break_glass
from ..types import DrillResult

log = logging.getLogger("spoolwarden.enterprise.health")

CHECK_KEY = "hub.enterprise-db"
DISK_WARN_PERCENT = 80.0
BLOAT_WARN_PERCENT = 30.0

_STATE_LOCK = threading.Lock()
_UNREACHABLE_SINCE: datetime | None = None
ROLES_KEEP_S = 60.0    # how long a good answer about the other login roles serves
# (when asked, on time.monotonic(); the store, database.xml's server and roles it was asked for) of the last good answer
_roles_good: tuple[float, tuple] | None = None
_roles_not_good = 0    # how many checks ended without a good answer; guarded by _STATE_LOCK, as _roles_good's writes


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reset_health_state_for_tests() -> None:
    global _UNREACHABLE_SINCE
    with _STATE_LOCK:
        _UNREACHABLE_SINCE = None


def _unread_refusal(reason: str) -> dict[str, str]:
    """The `store_refusal` of a database that answers and could not be read: it is busy, or one read failed."""
    why, fix = database_ask.say_unread(reason)
    return {"reason": reason or database_ask.unread(),
            "message": f"The Enterprise database could not be read: {why}", "action": fix}


def _note_unreachable(now: datetime | None = None) -> str:
    global _UNREACHABLE_SINCE
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    with _STATE_LOCK:
        if _UNREACHABLE_SINCE is None:
            _UNREACHABLE_SINCE = ts
        since = _UNREACHABLE_SINCE
    return _fmt_utc(since)


def _unreachable_since(own: object = None) -> str:
    """Since when the database has not answered: the start of the outage the watcher noted, so that the page says what
    the events will; until there is a note, `own`, else the time this process first found it so."""
    from .... import watch
    first = _note_unreachable()     # kept also while the note is used
    began = watch.outage_began()
    return _fmt_utc(began) if began else str(own or first)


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
    from .. import conninfo

    path = _restore_pending_path()
    # Security invariant: only ENOENT ("no such file") counts as absent; an unreadable
    # marker file must fail closed as restore-pending so the store stays closed.
    if conninfo.read_restore_pending_file(path) is None:
        return None
    try:
        root = DET.fromstring(path.read_bytes())
        step = (root.get("step") or "").strip()
        return step or "unknown"
    except (OSError, ET.ParseError, DefusedXmlException):
        return "unknown"


def _distro_default_pg_major() -> int | None:
    """This system's default PostgreSQL major (pg_release), or None when unknown."""
    return pg_release.distro_major(timeout=5)


def _last_drill_safe() -> DrillResult | None:
    try:
        from .. import drill
        return drill.last_result()
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - health check must never crash on missing drill state
        return None


def _schema_requirement_safe() -> tuple[int, int]:
    try:
        from .. import migrate
        return migrate.schema_requirement()
    except Exception:  # noqa: BLE001 - fallback to base schema version 4
        return (4, 4)


def _cluster_info_safe() -> Any | None:
    try:
        from .. import cluster
        return cluster.cluster_info()
    except Exception:  # noqa: BLE001
        return None


def _read_ops_note_float(store: Any, name: str) -> float | None:
    try:
        from ..repos import ops as ops_repo
        proc = _default_process()
        ctx_cm = store.read.helper() if proc == "helper" else moved_store.task_read(store, "status")
        with ctx_cm as tx:
            row = ops_repo.note_get(tx, name)
        if row is not None:
            return float(row[1])
    except datastore_mode.DatastoreRefused:
        raise  # The mode may have changed since the successful health check.
    except Exception:  # noqa: BLE001
        return None
    return None


def _missing_optional_roles(store: Any, db_cfg: dict[str, Any]) -> list[str]:
    """The configured names of the optional roles a remote database does not have: its administrator has not run the
    role script of this version yet. A local database gets its roles from apply."""
    from .. import conninfo

    if db_cfg.get("mode") != "remote" or datastore_mode.read_mode().mode != datastore_mode.LEGACY_SPLIT:
        return []
    configured = db_cfg.get("roles") or {}
    names = [str(configured.get(key) or conninfo.DEFAULT_ROLES[key]) for key in conninfo.OPTIONAL_ROLE_KEYS]
    try:
        ctx_cm = store.read.helper() if _default_process() == "helper" else store.read.task("status")
        with ctx_cm as tx:
            tx.cur.execute("SELECT rolname::text FROM pg_catalog.pg_roles WHERE rolname::text = ANY(%s)", (names,))
            present = {row[0] for row in tx.cur.fetchall()}
    except datastore_mode.DatastoreRefused:
        raise  # The mode may have changed since the successful health check.
    except Exception:  # noqa: BLE001
        return []
    return [name for name in names if name not in present]


def _stale_units() -> str:
    """The units running with an older database credential: what cli_credentials found as root for this command, or
    this process's own look when it is root's (`enterprise db status`)."""
    from .... import cli_credentials
    named = os.environ.get(cli_credentials.STALE_ENV)
    if named is None and getattr(os, "geteuid", lambda: -1)() == 0:
        named = " ".join(cli_credentials.stale_units())
    return named or ""


def _login_role_refused(store: Any, db_cfg: dict[str, Any]) -> Any:
    """A login role other than this process's own that the server's catalogue shows to be refused (None when there is
    none, or it cannot be read): this process connects with its own role and would not see it. A GOOD answer serves for
    ROLES_KEEP_S as long as the store, the database and the role names stay; a refusal or an error is never kept."""
    global _roles_good, _roles_not_good
    from .. import conninfo, refused

    asked = (store, db_cfg.get("server"), db_cfg.get("roles"))
    held, now = _roles_good, time.monotonic()
    if held is not None and held[1] == asked and now - held[0] < ROLES_KEEP_S:
        return None
    with _STATE_LOCK:
        _roles_good, seen = None, _roles_not_good
    good = False
    try:
        ctx_cm = store.read.helper() if _default_process() == "helper" else store.read.task("status")
        with ctx_cm as tx:
            refusal = refused.login_role_refused(tx.cur, {**conninfo.DEFAULT_ROLES, **(db_cfg.get("roles") or {})})
        good = refusal is None
        return refusal
    except datastore_mode.DatastoreRefused:
        raise  # The mode may have changed since the successful health check.
    except Exception:  # noqa: BLE001
        return None
    finally:
        with _STATE_LOCK:
            if not good:     # also drops a good answer that an overlapping check stored meanwhile
                _roles_good, _roles_not_good = None, _roles_not_good + 1
            elif seen == _roles_not_good:     # none found fault while this one was asking
                _roles_good = now, asked


def _lock_limit_safe(store: Any) -> tuple[int, int] | None:
    """(max_locks_per_transaction, server major), or None when it cannot be read."""
    from ..restore import locks

    try:
        ctx_cm = store.read.helper() if _default_process() == "helper" else moved_store.task_read(store, "status")
        with ctx_cm as tx:
            return locks.lock_limit(tx.cur)
    except datastore_mode.DatastoreRefused:
        raise  # The mode may have changed since the successful health check.
    except Exception:  # noqa: BLE001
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


def _collect_health_snapshot() -> dict[str, Any]:
    """Gather all Enterprise DB health signals without raising."""
    from ..errors import RestorePendingError, RoleCheckError, SchemaIncompatibleError, StoreUnavailable

    db_cfg = _read_database_xml()
    mode = db_cfg["mode"]
    restore_step = _restore_pending_file_step()
    bg_active = break_glass.is_active()
    backlog = audit_spool.backlog_count(source="all")
    refused = audit_spool.refused_count(source="all")
    drill_refusal = None
    try:
        last_drill = _last_drill_safe()
    except datastore_mode.DatastoreRefused as exc:
        last_drill = None
        drill_refusal = datastore_status.refusal_fields(exc)
    req_ver, _ = _schema_requirement_safe()

    store_refusal = None
    connected = False
    pg_major: int | None = None
    schema_version: int | None = None
    compatible_from: int | None = None
    pool_used = 0
    pool_max = 0
    role_failed: str | None = None
    role_why: str | None = None    # the refused check's own words: the role and the right
    schema_old: tuple[int, int] | None = None
    schema_new: tuple[int, int] | None = None
    unreachable_since: str | None = None
    disk_percent: float | None = None
    bloat_percent: float | None = None
    roles_missing: list[str] = []
    lock_limit: tuple[int, int] | None = None

    raw_major = db_cfg["server"].get("major")
    if isinstance(raw_major, str) and raw_major.isdigit():
        pg_major = int(raw_major)

    try:
        from .. import get as get_store
        store = get_store(_default_process())
        info = store.health() or {}
        if info.get("restore_incomplete"):
            restore_step = restore_step or str(info.get("restore_step") or info.get("restore_incomplete") or "unknown")
        if info.get("role_check_failed"):
            role_failed = str(info.get("role_check_failed"))
            role_why = str(info.get("role_check_detail") or "") or None
        bad_schema = info.get("schema_incompatible")
        if isinstance(bad_schema, dict):        # the store answered with a schema it refused: read as the refusal below
            raise SchemaIncompatibleError(str(info.get("error") or "schema_incompatible"),
                                          actual=bad_schema.get("actual"),
                                          required=bad_schema.get("required") or req_ver,
                                          compatible_from=bad_schema.get("compatible_from"))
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
            with moved_store.shared():    # the two notes and the lock limit
                if disk_percent is None:
                    disk_percent = _read_ops_note_float(store, "db_disk_percent")
                if bloat_percent is None:
                    bloat_percent = _read_ops_note_float(store, "db_bloat_percent")
                lock_limit = _lock_limit_safe(store)
            roles_missing = _missing_optional_roles(store, db_cfg)
            refusal = _login_role_refused(store, db_cfg)
            if refusal is not None:
                role_failed, role_why = refusal.check, str(refusal)
            if schema_version is not None:
                if schema_version < req_ver:
                    schema_old = (schema_version, req_ver)
                elif compatible_from is not None and compatible_from > req_ver:
                    schema_new = (schema_version, compatible_from)
        elif role_failed is None and not info.get("restore_incomplete"):     # a refusal is not an outage
            reason = str(info.get("reason") or "")
            if not database_ask.away() and (reason == "pool_exhausted" or database_ask.timed_out(reason)
                                            or database_ask.answers()):
                store_refusal = _unread_refusal(reason)      # busy, or one read failed: not unreachable
            else:
                unreachable_since = _unreachable_since(info.get("unreachable_since"))
    except datastore_mode.DatastoreRefused as exc:
        connected = False
        store_refusal = datastore_status.refusal_fields(exc)
    except RestorePendingError as exc:
        restore_step = restore_step or str(getattr(exc, "step", None) or "unknown")
    except RoleCheckError as exc:
        role_failed = str(getattr(exc, "check", None) or str(exc) or "unknown")
        role_why = str(exc) or None
    except SchemaIncompatibleError as exc:
        actual = getattr(exc, "actual", None)
        required = getattr(exc, "required", req_ver)
        compat = getattr(exc, "compatible_from", None)
        if actual is None:    # no schema to read (an empty database): there is no number to tell
            store_refusal = datastore_status.refusal_fields(
                datastore_mode.DatastoreRefused("enterprise_unfinished", str(exc)))
        elif required is not None and int(actual) < int(required):
            schema_old = (int(actual), int(required))
            schema_version = int(actual)
        else:
            schema_new = (
                int(actual) if actual is not None else req_ver + 1,
                int(compat) if compat is not None else req_ver + 1,
            )
            schema_version = schema_new[0]
            compatible_from = schema_new[1]
    except (StoreUnavailable, OSError, RuntimeError, ImportError) as exc:
        log.debug("enterprise DB health check unreachable: %s", exc)
        connected = False
        reason = str(getattr(exc, "reason", ""))
        # a lock while the store opens: the server answered; a refused login is no outage either
        if database_ask.timed_out(reason) or database_ask.shut():
            store_refusal = _unread_refusal(reason)
        else:
            unreachable_since = _unreachable_since()

    if unreachable_since is not None:
        try:
            audit_spool.check_service_spool_parent()
        except datastore_mode.DatastoreRefused as exc:
            store_refusal = datastore_status.refusal_fields(exc)

    if connected and not (role_failed or schema_old or schema_new or store_refusal):
        datastore_mode.settle_switch_on()    # a switch-on that a reset cut after its work was done
    switch = datastore_mode.switch_on_refusal()
    if switch is not None and (not connected or role_failed or schema_old or schema_new or store_refusal):
        store_refusal = datastore_status.refusal_fields(switch)    # why the database is not there, in one row
        role_failed = role_why = schema_old = schema_new = None

    if disk_percent is None and mode == "local":
        disk_percent = _measure_disk_percent(mode)

    ca_problem: str | None = None
    ca_differs = False
    if mode == "remote":
        from .. import server_ca
        ca_problem = server_ca.problem()
        differs = server_ca.differs(str(db_cfg["server"].get("sslrootcert") or ""))
        if differs is None and connected:     # the named file is root's alone: root's maintenance run compared
            differs = _read_ops_note_float(store, "db_ca_differs") == 1
        ca_differs = bool(differs)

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
        "role_why": role_why,
        "schema_old": schema_old,
        "schema_new": schema_new,
        "unreachable_since": unreachable_since,
        "spool_backlog": backlog,
        "spool_refused": refused,
        "last_drill": last_drill,
        "drill_refusal": drill_refusal,
        "store_refusal": store_refusal,
        "disk_percent": disk_percent,
        "bloat_percent": bloat_percent,
        "roles_missing": roles_missing,
        "lock_limit": lock_limit,
        "ca_problem": ca_problem,
        "ca_differs": ca_differs,
        "stale_units": _stale_units(),
    }
