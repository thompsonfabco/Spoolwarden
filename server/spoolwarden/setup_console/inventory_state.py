"""What the inventory screens of the console, `status` and the inventory commands read, in one place.

Every part is read through the interface its package publishes (INTERFACES-wave1.md: the import report and the set-aside
stores of inventory_migration, the listener state of moonraker_takeover, the fail-closed state of inventory_backends).
A part that cannot be read (a file is missing or malformed, a service does not answer) is None or empty: this module
never raises, as the Hub's GET inventory/state never fails for one part.
"""
from __future__ import annotations

import datetime as dt
import stat
import logging
from pathlib import Path

from .. import config, demo, inventory_backends, inventory_migration, moonraker_takeover, moved_store, safe_fs

log = logging.getLogger("spoolwarden.inventory_state")   # this module's log: a part that cannot be read is logged, never raised

OLD_DATA_DIR = Path("/var/lib/spoolman")    # the managed Spoolman's data folder, kept by the update until "Remove old Spoolman data"
SCREENS = {                                 # deep-link key -> console hash (INTERFACES-wave1-builder2.md section 1)
    "import": "#inventory/import", "report": "#inventory/report", "old_data": "#inventory/old-data",
    "restore": "#backup/restore", "klipper": "#inventory/klipper", "fields": "#inventory/fields",
    "currency": "#inventory/currency", "vendors": "#inventory/vendors",
}
ENTITIES = ("spool", "filament", "vendor")  # the field-definition owners


def _plain(value):
    """`value` as JSON-ready data: dataclasses and tuples become dicts and lists, paths become text."""
    import dataclasses
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


def report():
    """The newest import report (`ImportReport`), or None when there is none or it cannot be read."""
    try:
        return inventory_migration.read_report()
    except (ValueError, OSError) as e:
        log.warning("import report not read: %s", e)
        return None


def report_dict() -> dict | None:
    r = report()
    if r is None:
        return None
    try:
        data = _plain(r.to_dict())
        data["printers_pending"] = printers_pending(r)      # the listener as it is now, not as the cutover recorded it
        return data
    except moved_store.Unreachable:
        raise                   # not "there is no report"
    except Exception as e:      # noqa: BLE001 - a report that cannot be shown is no report
        log.warning("import report not shown: %s", e)
        return None


def printers_pending(rep=None) -> list[dict]:
    """The printers the import left on a Spoolman address: `{printer_id, name, server, reason}`, from the report."""
    rep = rep if rep is not None else report()
    out = []
    for p in inventory_migration.pending_now(getattr(rep, "printers_pending", None)):   # the listener as it is now
        out.append({"printer_id": getattr(p, "printer_id", ""), "name": getattr(p, "name", ""),
                    "server": getattr(p, "server", None), "reason": getattr(p, "reason", "")})
    return out


def printers_off_hub(cfg: dict) -> list[dict]:
    """Live check of the Klipper printers' own settings (NI-2 `printers_off_hub`; each printer is asked): same shape as
    `printers_pending`. Empty when the interface is not there or nothing can be read."""
    try:
        return [{"printer_id": o.printer_id, "name": o.name, "server": o.server, "reason": o.reason}
                for o in moonraker_takeover.printers_off_hub(cfg)]
    except Exception as e:      # noqa: BLE001 - one printer that does not answer must not hide the rest
        log.warning("printers off the Hub not read: %s", e)
        return []


def _iso(unix: float) -> str:
    return dt.datetime.fromtimestamp(unix, dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def _tree_size(root: Path) -> int | None:
    """The bytes under `root` (links counted as themselves, never followed), read through safe_fs; None when the folder cannot
    be read (the Hub's user usually cannot list the old service's folder)."""
    total = 0
    try:
        names = safe_fs.listdir(root)
    except OSError:
        return None
    for name in names:
        st = safe_fs.lstat(root / name)
        if st is None:
            continue
        if stat.S_ISDIR(st.st_mode):
            sub = _tree_size(root / name)
            if sub is None:
                return None
            total += sub
        else:
            total += st.st_size
    return total


def old_data() -> list[dict]:
    """The old inventory data kept on this machine, by name only (never a path): the set-aside stores of a restore or an
    import (`aside_stores()`), and the managed Spoolman's data folder while it is there. `{name, kind, date, size}`."""
    out: list[dict] = []
    try:
        for a in inventory_migration.aside_stores():
            out.append({"name": Path(str(a.path)).name, "kind": a.kind, "date": a.date, "size": int(a.size)})
    except Exception as e:      # noqa: BLE001 - names and sizes are a convenience
        log.warning("set-aside stores not read: %s", e)
    try:
        st = safe_fs.lstat(OLD_DATA_DIR)
        if st is not None and stat.S_ISDIR(st.st_mode):
            out.append({"name": OLD_DATA_DIR.name, "kind": "folder", "date": _iso(st.st_mtime),
                        "size": _tree_size(OLD_DATA_DIR)})       # None: size unknown
    except OSError as e:
        log.warning("old data folder not read: %s", e)
    return out


def fail_closed(cfg: dict) -> dict | None:
    """`{case, text, fix, action}` while the inventory is in a state that 2.5/2.7 fail closed in; None otherwise. `action`
    is the console's own button for it (`apply` for the two cases a repair fixes), or "" (the recovery line is typed)."""
    try:
        f = inventory_backends.fail_closed(cfg)
    except Exception as e:      # noqa: BLE001 - the state is read from config and units only
        log.warning("fail-closed state not read: %s", e)
        return None
    if f is None:
        return None
    case = str(getattr(f, "case", ""))
    return {"case": case, "text": str(getattr(f, "text", "")), "fix": str(getattr(f, "fix", "")),
            "action": "apply" if case in ("native_off", "listener_off") else ""}


def listener(cfg: dict) -> dict | None:
    """The 7912 listener as the config and the unit say (NI-2 `state`; no printer is asked), or None."""
    try:
        s = moonraker_takeover.state(cfg)
        if s is None:
            return None
        policy = moonraker_takeover.for_config(cfg)
        return {"on": bool(s.on), "armed": bool(s.armed), "port_holder": str(s.port_holder),
                "nfc_readers": list(policy.nfc_readers) if policy is not None else [],
                "reader_only": moonraker_takeover.reader_only(cfg),
                "port_reason": str(s.port_reason),
                "printer_edits": bool(moonraker_takeover.printer_edits(cfg)),      # the one reading of the key
                "clients": list(s.clients), "api_clients": int(s.api_clients),
                "api_unread": bool(getattr(s, "api_unread", False)), **_readers(cfg)}
    except Exception as e:      # noqa: BLE001 - one row less, not an error
        log.warning("listener state not read: %s", e)
        return None


def _readers(cfg: dict) -> dict:
    """`readers` for `listener`: what the tag readers admitted by address may do; no key without one or when unreadable."""
    try:
        got = moonraker_takeover.reader_rights(cfg)
    except Exception as e:      # noqa: BLE001 - fewer rows, the listener's own state stays
        log.warning("tag reader rights not read: %s", e)
        return {}
    return {} if got is None else {"readers": got}


def _usage_unread(what: str, error: Exception) -> None:
    """An inventory that does not answer yet (a move has just started the Hub) has a row of its own and is no warning."""
    level = logging.DEBUG if str(error).endswith("_unreachable") else logging.WARNING
    log.log(level, "%s not read: %s", what, error)


def failed_usage(limit: int = 20) -> list[dict]:
    """Usage entries the Hub could not write (F48), newest first: `{job, printer, grams, at}`."""
    try:
        return [{"job": f.job, "printer": f.printer, "grams": f.grams, "at": f.at} for f in list(inventory_migration.failed_usage())[:limit]]
    except Exception as e:      # noqa: BLE001 - a list beside the rows
        _usage_unread("failed usage", e)
        return []


def open_usage(limit: int = 20) -> list[dict]:
    """Usage entries whose deduction is not confirmed yet, newest first: `{job, printer, grams, at}`."""
    try:
        return [{"job": f.job, "printer": f.printer, "grams": f.grams, "at": f.at} for f in list(inventory_migration.open_usage())[:limit]]
    except Exception as e:      # noqa: BLE001 - a list beside the rows
        _usage_unread("open usage", e)
        return []


def sources(cfg: dict) -> list[dict]:
    """What the import offers, by kind and label (no address: the import form asks for one)."""
    try:
        return [{"kind": s.kind, "label": s.label} for s in inventory_migration.sources(cfg)]
    except Exception as e:      # noqa: BLE001 - the form still works with the two plain ones
        log.warning("import sources not read: %s", e)
        return [{"kind": "url", "label": "a URL"}, {"kind": "file", "label": "a file"}]


def has_spools(cfg: dict) -> bool | None:
    """Whether the inventory holds a spool; None when it cannot be asked."""
    from .. import getting_started
    return getting_started._has_spools(cfg)


def recovery_text(cfg: dict) -> str:
    """The line for an unfinished update, or "" when there is none: `RECOVERY_LINE` for a config that still names
    the old backend, the repair command for the two cases a repair fixes."""
    f = fail_closed(cfg)
    return f["fix"] if f else ""


def view(cfg: dict | None = None) -> dict:
    """The reply of `GET inventory/state` (INTERFACES-wave1-builder2.md section 2), plus `sources` and `can_klipper`."""
    cfg = cfg if cfg is not None else config.load()
    rep = report()
    try:
        rep_dict = _plain(rep.to_dict()) if rep is not None else None
    except Exception:      # noqa: BLE001 - see report_dict
        rep_dict = None
    has = has_spools(cfg)
    return {"empty": has is False, "demo": demo.is_on(), "report": rep_dict, "printers_pending": printers_pending(rep),
            "old_data": old_data(), "fail_closed": fail_closed(cfg), "listener": listener(cfg),
            "sources": sources(cfg), "console": {"screens": dict(SCREENS)}}
