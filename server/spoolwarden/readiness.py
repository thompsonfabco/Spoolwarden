"""Public Hub readiness without opening a store or consulting the caller's session."""
from __future__ import annotations

import logging
from threading import Lock
from time import monotonic
import urllib.request

from . import datastore_mode as dm, hostlayout

_log = logging.getLogger(__name__)  # Server-side probe diagnostics.
_probe_lock = Lock()  # Share one PostgreSQL probe across concurrent callers.
_NATIVE_WAIT = 2.0  # Seconds the native inventory service has to answer.
_cache: tuple[dm.Record, float, dict[str, str | bool]] | None = None  # Binding, expiry and last public result.
_KEPT_SECONDS = 2  # How long `probe` gives the same answer again.
_LAST_SECONDS = 10  # How long `last` still tells a check's answer.
STORE_ACTIONS = {       # what to do about a database that answers and cannot be used
    "schema_mismatch": "update this Hub, or finish the database update: sudo spoolwarden update",
    "privilege_missing": "rights of the database were changed: run `sudo spoolwarden modules apply`",
    "restore_pending": "finish the restore: sudo spoolwarden enterprise db restore --resume (or --abandon)",
    "write_unavailable": "the database takes no writes: make it writable (a standby or a read-only setting)",
}
LISTENER_ACTION = ("wait a few seconds for the printer listener to restart with the new settings; if it stays pending, "
                   "run `sudo spoolwarden modules apply`")  # What to do while the listener serves an older policy.
READY_REASONS = {       # the reasons only the readiness check gives -> one plain sentence
    "database_unreachable": "The database does not answer.",
    "database_binding_mismatch": "The database that answers is not the one this installation is bound to.",
    "schema_mismatch": "The database schema does not fit this release.",
    "privilege_missing": "The Hub's database account lacks rights it needs.",
    "restore_pending": "A database restore is unfinished.",
    "write_unavailable": "The database takes no writes.",
    "listener_pending": "The printer listener has not yet taken the new settings.",
    "inventory_unavailable": "The inventory service does not answer.",
}
READY_ACTIONS = {       # every reason /api/ready can add to the mode's own -> the one action that helps
    **STORE_ACTIONS,
    "database_unreachable": "check the database connection and run `sudo spoolwarden datastore verify`",
    "database_unreachable.local": "run `sudo spoolwarden enterprise db start`",    # an action id, not a reason
    "database_binding_mismatch": dm.ACTIONS["identity_mismatch"],
    "listener_pending": LISTENER_ACTION,
    "inventory_unavailable": f"check `systemctl status {hostlayout.INVENTORY_UNIT}` and run "
                             "`sudo spoolwarden datastore verify`",
    "cutover_unreadable": dm.ACTIONS["cutover_unreadable"],
    "stale_dataset": dm.ACTIONS["stale_dataset"],
}


def probe() -> dict[str, str | bool]:
    """Only report the mode, readiness and safe recovery instructions."""
    global _cache
    with _probe_lock:
        state = dm.read_mode()
        if not state.ok or state.mode != dm.ENTERPRISE_PG:
            _cache = None
            if not state.ok:
                return {"ready": False, "mode": state.mode, "reason": state.reason, "action": state.action}
            split = {"action": dm.SPLIT_ACTION} if state.mode == dm.LEGACY_SPLIT else {}
            return _sealed() or {"ready": True, "mode": state.mode, **split}

        # read_mode reuses the same record object only while the file is unchanged.
        if _cache is not None and _cache[0] is state.record and monotonic() < _cache[1]:
            return _cache[2].copy()
        result = _probe_database()
        if result["ready"] and _listener_pending():
            result = {"ready": False, "mode": dm.ENTERPRISE_PG, "reason": "listener_pending", "action": READY_ACTIONS["listener_pending"]}
        if result["ready"]:
            result = _probe_inventory() or result
        if state.record is not None:
            _cache = (state.record, monotonic() + _KEPT_SECONDS, result.copy())
        return result


def _sealed() -> dict[str, str | bool] | None:
    """The refusal when the record says the stores are files and a seal says they moved (an older record was put back
    and no boot check ran since): every store refuses this process, so it is not ready. Only the store folders' own
    entries are listed; nothing is opened."""
    if dm.windows():
        return None
    for root in dm.seal_roots():
        try:
            if dm.find_seals([root], max_depth=0):
                return {"ready": False, "mode": dm.RECOVERY_REQUIRED, "reason": "sealed_source",
                        "action": dm.RECORD_ACTIONS["sealed_source"]}
        except OSError:     # a folder this process may not list: the stores' own guard still refuses them
            continue
    return None


def checking() -> bool:
    """A check is running now: `probe` then waits for it and gives its answer."""
    return _probe_lock.locked()


def last() -> dict[str, str | bool] | None:
    """The answer of this record's last check while it is at most _LAST_SECONDS old, else None. Never waits."""
    kept = _cache
    if kept is None or kept[0] is not dm.read_mode().record or monotonic() > kept[1] - _KEPT_SECONDS + _LAST_SECONDS:
        return None
    return kept[2].copy()


def _listener_pending() -> bool:
    """The printer listener has not yet reported the policy generation its installed drop-in names. A stale
    policy is its own reason, never an unavailable inventory. No store is opened."""
    from . import moonraker_takeover

    return moonraker_takeover.listener_pending()


def unreachable_id() -> str:
    """The action id for a database that does not answer: its own when the Hub can start that database."""
    from . import database_ask

    return "database_unreachable" + (".local" if database_ask.hubs_own_database() else "")


def _probe_database() -> dict[str, str | bool]:
    mode = dm.ENTERPRISE_PG
    try:
        from .enterprise.store import datastore_probe

        problem = datastore_probe.check_service_binding()
    except dm.DatastoreRefused as exc:
        if exc.reason in ("cutover_unreadable", "stale_dataset"):
            return {"ready": False, "mode": mode, "reason": exc.reason, "action": dm.ACTIONS[exc.reason]}
        return {"ready": False, "mode": mode, "reason": "database_binding_mismatch",
                "action": READY_ACTIONS["database_binding_mismatch"]}
    except Exception as exc:  # Driver errors may contain connection details.
        _log.warning("Database readiness probe failed (%s)", type(exc).__name__)
        return {"ready": False, "mode": mode, "reason": "database_unreachable",
                "action": READY_ACTIONS[unreachable_id()]}
    if problem:
        return {"ready": False, "mode": mode, "reason": problem, "action": STORE_ACTIONS[problem]}
    return {"ready": True, "mode": mode}


def _probe_inventory() -> dict[str, str | bool] | None:
    """The refusal when the native inventory is configured and does not answer ready; None otherwise. An external
    backend is not asked. No store is opened here: the service checks its own. The backend is a bootstrap key, so the
    files hold it: the database's settings are not read and no guard is called."""
    try:
        from . import config, inventory_backends

        if config.load_files_raw().get("inventory_backend") != "native":
            return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback: no proxy
        with opener.open(inventory_backends.NATIVE_URL + "/ready", timeout=_NATIVE_WAIT) as response:
            if response.status == 200:
                return None
    except Exception as exc:  # A refused connection, a 503 or settings that cannot be read.
        _log.warning("Native inventory readiness probe failed (%s)", type(exc).__name__)
    return {"ready": False, "mode": dm.ENTERPRISE_PG, "reason": "inventory_unavailable",
            "action": READY_ACTIONS["inventory_unavailable"]}
