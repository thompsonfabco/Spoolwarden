"""Alert rules and thresholds, the Hub's disk measurement (section 6) and the running-low list (section 7).

`alerts.xml` lives in the Hub's STATE folder, written with the state folder's owner and mode
and never through a symbolic link (the same atomic write as the event store). It holds the eight alert switches, the
running-low threshold, the "only when it is the last spool" switch and the two storage limits; no per-device entries
(a device keeps its own switch). A start never fails because of it: a file that cannot be read gives the
defaults, one that cannot be written keeps the new values in memory; `problem()` says which, for the Checks row.
In ENTERPRISE_PG the settings are the one row of `monitoring.alert_settings`: when the database does not answer, the
last good values stay (with none, `load` raises) and `save` raises without keeping anything.

Every event is written whatever the switches say; `is_alert` tells whether an alert type that is on covers an event.
No texts are built here (EA3): functions return kinds, keys and numbers.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
import shutil
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

from .core.registry import ContributionRegistry

from . import config, datastore_mode, demo, events, moved_store

log = logging.getLogger("spoolwarden.alerts")

FILE = "alerts.xml"
VERSION = "1"
# (key, the event kinds the type covers, on at the start): the keys are fixed
TYPES = (("runout", ("print.runout",), True),
         ("paused", ("print.paused",), True),
         ("failed", ("print.failed",), True),
         ("printer_error", ("printer.error",), True),
         ("finished", ("print.finished",), False),
         ("storage", ("storage.low",), True),
         ("running_low", ("spool.low",), True),
         ("device_down", ("device.down", "printer.offline"), False),
         ("humidity", ("humidity.high",), True),
         # F-006 / I4: the setup code taken in place of (or to confirm) an enterprise sign-in, on by default
         ("setup_code", ("auth.setup_code_used",), True),
         # deprovisioning took away the last administrator able to sign in, on by default
         ("admin_login_lost", ("enterprise.admin_login_lost",), True),
         ("rule", ("rule.alert",), True))     # what a saved rule sends (hub.send_alert)
KEYS = tuple(t[0] for t in TYPES)
LOW_G_MIN, LOW_G_MAX, LOW_G = 10, 2000, 150
WARN_PERCENT, BAD_PERCENT = 85, 95
HUMIDITY_PCT_MIN, HUMIDITY_PCT_MAX, HUMIDITY_HIGH_PCT = 10, 95, 55
GB = 1000 ** 3
FREE_BAD_BYTES = GB                      # always bad under 1 GB free, whatever the percentages say


class AlertsError(ValueError):
    """A value that is not allowed (the message says which and what is allowed)."""


@dataclass(frozen=True)
class AlertType:
    """An opt-in operational alert over module-owned events."""

    key: str
    title: str
    kinds: tuple[str, ...]
    hub_only: bool = False
    message: Callable[[dict], tuple[str, str]] | None = None


def contributed_types() -> dict[str, AlertType]:
    """Installed definitions survive module disablement; security alerts cannot be redefined."""
    from . import event_kinds
    from .core.plugins import discover_plugins

    specs = event_kinds.contributed_kinds()
    out = {}
    seen = {kind for _, kinds, _ in TYPES for kind in kinds}
    for owner, plugin in sorted(discover_plugins(include_entry_points=False).items()):
        if not plugin.trusted:
            continue
        for spec in plugin.alert_types:
            if (type(spec) is not AlertType or not spec.key.startswith(f"extension.{owner}.")
                    or not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)+", spec.key)
                    or spec.key in out or not spec.title.strip() or len(spec.title) > 100
                    or type(spec.hub_only) is not bool or (spec.message is not None and not callable(spec.message))
                    or not spec.kinds or len(set(spec.kinds)) != len(spec.kinds)
                    or any(kind not in specs or not kind.startswith(f"extension.{owner}.")
                           or kind in seen or event_kinds.is_security(kind) for kind in spec.kinds)):
                raise AlertsError("invalid or duplicate contributed alert type")
            out[spec.key] = spec
            seen.update(spec.kinds)
    return out


def all_types() -> tuple:
    return (*TYPES, *((spec.key, spec.kinds, False) for spec in contributed_types().values()))


def all_keys() -> tuple[str, ...]:
    return tuple(key for key, _, _ in all_types())


def defaults() -> dict:
    return {"types": {k: on for k, _kinds, on in all_types()}, "last_spool_only": False, "running_low_g": LOW_G,
            "storage_warn_percent": WARN_PERCENT, "storage_bad_percent": BAD_PERCENT,
            "humidity_high_pct": HUMIDITY_HIGH_PCT}


def _number(v, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) or not lo <= v <= hi:
        raise AlertsError(f"{name} must be a whole number from {lo} to {hi}.")
    return int(v)


def check(values: dict) -> dict:
    """The settings `values` (the shape of `defaults()`) as stored, or AlertsError."""
    if not isinstance(values, dict):
        raise AlertsError("The alert settings must be a set of named values.")
    out = defaults()
    types = values.get("types", out["types"])
    if not isinstance(types, dict) or set(types) - set(out["types"]):
        raise AlertsError(f"Alert types are: {', '.join(out['types'])}.")
    for k, v in types.items():
        if not isinstance(v, bool):
            raise AlertsError(f"The alert type {k} is on or off.")
        out["types"][k] = v
    if "last_spool_only" in values:
        if not isinstance(values["last_spool_only"], bool):
            raise AlertsError("last_spool_only is on or off.")
        out["last_spool_only"] = values["last_spool_only"]
    if "running_low_g" in values:
        out["running_low_g"] = _number(values["running_low_g"], "running_low_g", LOW_G_MIN, LOW_G_MAX)
    if "storage_warn_percent" in values:
        out["storage_warn_percent"] = _number(values["storage_warn_percent"], "storage_warn_percent", 1, 99)
    if "storage_bad_percent" in values:
        out["storage_bad_percent"] = _number(values["storage_bad_percent"], "storage_bad_percent", 2, 100)
    if "humidity_high_pct" in values:
        out["humidity_high_pct"] = _number(values["humidity_high_pct"], "humidity_high_pct",
                                           HUMIDITY_PCT_MIN, HUMIDITY_PCT_MAX)
    if out["storage_warn_percent"] >= out["storage_bad_percent"]:
        raise AlertsError("The storage warning must be lower than the storage limit that makes it bad.")
    return out


def to_xml(values: dict) -> bytes:
    root = ET.Element("alerts", version=VERSION)
    for k in all_keys():
        ET.SubElement(root, "type", key=k, on="yes" if values["types"].get(k, False) else "no")
    ET.SubElement(root, "running-low", grams=str(values["running_low_g"]),
                  **{"last-spool-only": "yes" if values["last_spool_only"] else "no"})
    ET.SubElement(root, "storage", warn=str(values["storage_warn_percent"]), bad=str(values["storage_bad_percent"]))
    ET.SubElement(root, "humidity", high=str(values["humidity_high_pct"]))
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def from_xml(raw: bytes) -> dict:
    """The settings in `raw`; a value that is missing keeps its default. Raises AlertsError for XML that is broken or
    holds a value that is not allowed."""
    from defusedxml.ElementTree import ParseError, fromstring
    try:
        root = fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, ValueError) as e:
        raise AlertsError(f"it is not valid XML ({e})") from None
    if root.tag != "alerts":
        raise AlertsError("it is not an alerts file")
    out = defaults()
    try:
        for el in root.findall("type"):
            k = el.get("key")
            if k in out["types"]:                        # a key a later version added is skipped, not an error
                if el.get("on") not in ("yes", "no"):
                    raise AlertsError(f"the alert type {k} must be yes or no")
                out["types"][k] = el.get("on") == "yes"
        low, st, hum = root.find("running-low"), root.find("storage"), root.find("humidity")
        if low is not None:
            if low.get("last-spool-only") is not None:
                out["last_spool_only"] = low.get("last-spool-only") == "yes"
            if low.get("grams") is not None:
                out["running_low_g"] = int(low.get("grams"))
        if st is not None:
            if st.get("warn") is not None:
                out["storage_warn_percent"] = int(st.get("warn"))
            if st.get("bad") is not None:
                out["storage_bad_percent"] = int(st.get("bad"))
        if hum is not None:
            if hum.get("high") is not None:
                out["humidity_high_pct"] = int(hum.get("high"))
    except ValueError as e:
        raise AlertsError(f"a value is not a number ({e})") from None
    return check(out)


# ---------------------------------------------------------------- the file

_lock = threading.RLock()
_state: dict = {"values": None, "stamp": None, "problem": None}     # what is in force; the stat of the file read


def _path() -> Path:
    return demo.where(config.paths().state / FILE, FILE)      # the demo keeps its own switches


def _stamp(f: Path):
    try:
        st = os.stat(f)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _reason(e: BaseException) -> str:
    return getattr(e, "strerror", None) or str(e) or e.__class__.__name__


def together() -> threading.RLock:
    """For several reads that ask the settings more than once: take them inside this, before holding a database
    connection. Its holder may be waiting for one, so it is never taken while one is held."""
    return _lock


def load() -> dict:
    """The settings in force: the file's when there is a good one, else the last good ones, else the defaults.
    Windows can report the same stamp after an equal-size rewrite, so read the file again there.
    Settings that could not be written stay in force from memory."""
    if moved_store.in_database("O14"):
        return _load_database()
    f = _path()
    with _lock:
        datastore_mode.guard_store("O14", f)
        stamp = _stamp(f)
        if _state["problem"] == "unwritten" and _state["values"] is not None:
            return _copy(_state["values"])
        if os.name != "nt" and _state["values"] is not None and stamp == _state["stamp"]:
            return _copy(_state["values"])
        if stamp is None:
            _state.update(values=defaults(), stamp=None, problem=None)
            return _copy(_state["values"])
        try:
            values = from_xml(events._read_bytes(f))
        except (AlertsError, events.EventError, OSError) as e:
            if _state["problem"] != f"unreadable: {_reason(e)}":
                log.error("alerts.xml cannot be used (%s); the defaults apply until it is fixed", _reason(e))
            _state.update(values=_state["values"] or defaults(), stamp=stamp, problem=f"unreadable: {_reason(e)}")
            return _copy(_state["values"])
        _state.update(values=values, stamp=stamp, problem=None)
        return _copy(values)


def _settings_table():
    from .enterprise.store.repos import forms
    return forms.Records("monitoring.alert_settings", ("singleton",), json_columns=("document",))


def _from_document(document) -> dict:
    """The stored settings, checked as the file's are; a type this Hub does not know is skipped."""
    if not isinstance(document, dict) or not isinstance(document.get("types", {}), dict):
        raise AlertsError("it is not a set of alert settings")
    known = defaults()["types"]
    return check({**document, "types": {k: v for k, v in document.get("types", {}).items() if k in known}})


def _unreadable(e: BaseException) -> None:
    if _state["problem"] != f"unreadable: {_reason(e)}":
        log.error("the alert settings cannot be read (%s)", _reason(e))
    _state["problem"] = f"unreadable: {_reason(e)}"


def _load_database() -> dict:
    with _lock:
        try:
            with moved_store.read() as tx:
                row = _settings_table().get(tx, True)
            values = defaults() if row is None else _from_document(row["document"])
        except moved_store.Unreachable as e:
            _unreadable(e)
            if _state["values"] is None:     # nothing read yet: the defaults would pass for the owner's choice
                raise
        except AlertsError as e:
            _unreadable(e)
            _state["values"] = _state["values"] or defaults()
        else:
            _state.update(values=values, problem=None)
        return _copy(_state["values"])


def _save_database(changes: dict) -> dict:
    """One transaction with the row locked, so the Hub and the command line do not lose each other's change."""
    with _lock:
        table = _settings_table()
        with moved_store.write() as tx:
            row = table.get(tx, True, lock=True)
            try:
                cur = defaults() if row is None else _from_document(row["document"])
            except AlertsError as e:         # as with a broken file: the last good values are written over it
                _unreadable(e)
                cur = _state["values"] or defaults()
            new = check(_merged(_copy(cur), changes))
            table.put(tx, {"singleton": True, "document": new})
        _state.update(values=new, problem=None)
    return _copy(new)


def _merged(cur: dict, changes: dict) -> dict:
    merged = {**cur, **{k: v for k, v in (changes or {}).items() if k != "types"}}
    merged["types"] = {**cur["types"], **((changes or {}).get("types") or {})}
    return merged


def _copy(v: dict) -> dict:
    return {**v, "types": {key: v["types"].get(key, on) for key, _, on in all_types()}}


def save(changes: dict) -> dict:
    """Change settings: `changes` holds any of the keys of `defaults()` (`types` may hold only the types to change).
    The whole set is checked first (AlertsError), then written. A write that fails is logged once and the new values
    stay in force in memory (the next change and the next start try again); `problem()` says so. Returns the settings."""
    if moved_store.in_database("O14"):
        return _save_database(changes)
    f = _path()
    with _lock:
        new = check(_merged(load(), changes))
        try:
            datastore_mode.guard_store("O14", f)
            f.parent.mkdir(parents=True, exist_ok=True)
            events.EventStore()._atomic(f, to_xml(new))
        except (OSError, events.EventError) as e:
            if _state["problem"] != "unwritten" or _state.get("why") != _reason(e):
                log.error("alerts.xml cannot be written (%s); the settings stay in memory", _reason(e))
            _state.update(values=new, stamp=_stamp(f), problem="unwritten")
            _state["why"] = _reason(e)
        else:
            _state.update(values=new, stamp=_stamp(f), problem=None)
    return _copy(new)


def problem() -> tuple[str, str] | None:
    """(`unreadable` or `unsaved`, the reason) while alerts.xml cannot be read or cannot be written, else None: the
    Checks row "Alerts settings could not be saved ({reason})." is built from it (EA3)."""
    try:
        load()
    except moved_store.Unreachable as e:
        return "unreadable", _reason(e)
    with _lock:
        p = _state["problem"]
        if p == "unwritten":
            return "unsaved", _state.get("why", "")
        if p and p.startswith("unreadable: "):
            return "unreadable", p[len("unreadable: "):]
    return None


def reset() -> None:
    """Forget what is in force (tests; a changed state folder)."""
    with _lock:
        _state.update(values=None, stamp=None, problem=None)


# ---------------------------------------------------------------- what is an alert

def type_of(kind: str, *, hub=False) -> str | None:
    """The alert type key that covers an event kind, None for a kind no alert type covers."""
    for k, kinds, _on in TYPES:
        if kind in kinds:
            return k
    if kind.startswith("extension."):
        for spec in contributed_types().values():
            if kind in spec.kinds and (hub or not spec.hub_only):
                from .core.plugins import enabled_trusted_plugins

                if any(spec in getattr(plugin, "alert_types", ()) for plugin in enabled_trusted_plugins()):
                    return spec.key
    return None


AlertPredicate = Callable[[dict, dict], bool]


def _storage_alert(event: dict, settings: dict) -> bool:
    return (event.get("data") or {}).get("direction") != "down"


def _spool_alert(event: dict, settings: dict) -> bool:
    data = event.get("data") or {}
    return not settings["last_spool_only"] or str(data.get("in_stock", "0")) in ("0", "")


def build_predicate_registry(
    extra: tuple[tuple[str, AlertPredicate], ...] = (),
) -> ContributionRegistry[AlertPredicate]:
    predicates: ContributionRegistry[AlertPredicate] = ContributionRegistry()
    from .event_kinds import is_security

    if any(is_security(name) for name, _ in extra):
        raise ValueError("security alert predicates cannot be contributed")
    for name, predicate in (("storage.low", _storage_alert), ("spool.low", _spool_alert), *extra):
        if not callable(predicate):
            raise TypeError("expected an alert predicate")
        predicates.register(name, predicate)
    predicates.seal()
    return predicates


_PREDICATES = build_predicate_registry()


def configured_predicates() -> ContributionRegistry[AlertPredicate]:
    """Take one immutable predicate snapshot for an event feed."""
    from .core.plugins import enabled_trusted_plugins

    extra = tuple(item for plugin in enabled_trusted_plugins() for item in plugin.alert_predicates)
    return build_predicate_registry(extra) if extra else _PREDICATES


def is_alert(event: dict, settings: dict | None = None, *, hub=False,
             predicates: ContributionRegistry[AlertPredicate] | None = None) -> bool:
    """Whether an alert type that is switched on covers `event` (a dict as the store returns it). A `storage.low`
    with direction `down` (the disk fell from bad to warn) is never an alert; `spool.low` is an alert only
    for the last spool of its filament when "only when last spool" is on."""
    s = settings or load()
    condition = event.get("condition") or {}
    growth = (event.get("kind") == "check.failed" and isinstance(condition, dict) and condition.get("key") in
              ("check:extension.server.inventory-growth", "check:extension.server.telemetry-growth",
               "check:extension.server.postgres-growth"))
    key = "storage" if growth else type_of(event.get("kind", ""), hub=hub)
    if key is None or not s["types"].get(key):
        return False
    kind = event["kind"]
    from .event_kinds import is_security

    # A supplied predicate registry must not be able to suppress a security notification.
    if is_security(kind):
        return True
    if predicates is None:
        predicates = configured_predicates()
    if kind in predicates.keys():
        return predicates.get(kind)(event, s)
    return True


# ---------------------------------------------------------------- the Hub's disk

def _existing(path: Path) -> Path:
    """`path`, or the nearest folder above it that exists (a backups folder not made yet lives on its parent's disk)."""
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def disk_state(total: int, free: int, settings: dict | None = None) -> str:
    """`ok`, `warn` or `bad` for a disk: bad at the bad limit or with under 1 GB free, warn at the warn limit."""
    s = settings or load()
    used = 100.0 * (total - free) / total if total > 0 else 100.0
    if free < FREE_BAD_BYTES or used >= s["storage_bad_percent"]:
        return "bad"
    return "warn" if used >= s["storage_warn_percent"] else "ok"


def filesystems(settings: dict | None = None, *, rate: bool = True) -> list[dict]:
    """The Hub's disks: the one that holds the state folder and, when it is another one,
    the one that holds the backups folder. [{path_label: state|backups, path, total, free, percent_used, state}]
    (bytes; percent_used to one decimal; state ok|warn|bad). A folder that cannot be measured is left out.
    Without `rate` there is no `state` and no settings are read: for a caller that must hold no database connection
    while the disks are measured (a hung mount) and rates them later with `rated`."""
    s = (settings or load()) if rate else None
    paths = config.paths()
    out, seen = [], []
    for label, folder in (("state", paths.state), ("backups", paths.backups)):
        try:
            where = _existing(folder)
            dev = os.stat(where).st_dev
            use = shutil.disk_usage(where)
        except OSError as e:
            log.warning("cannot measure the disk of %s: %s", label, _reason(e))
            continue
        if dev in seen:
            continue
        seen.append(dev)
        out.append({"path_label": label, "path": str(where), "total": use.total, "free": use.free,
                    "percent_used": round(100.0 * (use.total - use.free) / use.total, 1) if use.total else 100.0})
    return rated(out, s) if rate else out


def rated(disks: list[dict], settings: dict | None = None) -> list[dict]:
    """`disks` as `filesystems(rate=False)` measured them, each with its `state`."""
    s = settings or load()
    return [{**d, "state": disk_state(d["total"], d["free"], s)} for d in disks]


def worst(fs: list[dict]) -> dict | None:
    """The disk to alert about: the one in the worst state, then the fullest."""
    rank = {"ok": 0, "warn": 1, "bad": 2}
    return max(fs, key=lambda f: (rank[f["state"]], f["percent_used"]), default=None)


def tree_size(path: Path, limit: int = 500_000) -> int:
    """Bytes of the files under `path` (links not followed, not counted); 0 when it is not there. Stops counting
    after `limit` entries so a huge tree cannot hold up the Hub."""
    total, todo, seen = 0, [Path(path)], 0
    while todo and seen < limit:
        d = todo.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    seen += 1
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            todo.append(Path(e.path))
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def items() -> list[dict]:
    """What Spoolwarden itself keeps: [{key, bytes}] for backups, photos (the recently added spools'), reader (the
    Label Reader on this Hub), events and logs (the Hub's own .log files; the journal is root's and not counted)."""
    from . import intake_history
    paths = config.paths()
    try:
        photos = intake_history._size()
    except moved_store.Unreachable:
        raise
    except OSError:
        photos = 0
    logs = sum(tree_size(d) for d in (paths.state / "logs",)) + sum(
        p.stat().st_size for p in paths.state.glob("*.log") if p.is_file() and not p.is_symlink())
    return [{"key": "backups", "bytes": tree_size(paths.backups)}, {"key": "photos", "bytes": photos},
            {"key": "reader", "bytes": tree_size(paths.opt / "local-intake")},
            {"key": "events", "bytes": tree_size(paths.state / "events")}, {"key": "logs", "bytes": logs}]


def storage_use(settings: dict | None = None) -> dict:
    """`GET api/storage-use`'s numbers: {filesystems: [...], items: [{key, bytes}]} (titles are EA3's)."""
    s = settings or load()
    return {"filesystems": filesystems(s), "items": items()}


# ---------------------------------------------------------------- running low

def running_low(spools: list[dict], settings: dict | None = None) -> dict:
    """`GET api/spools/low`'s content from Spoolman's spool list: {threshold_g, spools: [{id, filament, material,
    color, remaining_g, location, in_stock, last_one}]}, least filament first. A spool is low when it is opened (not
    sealed, not empty) and at or under the threshold. `in_stock`: the other spools of the same filament that are not
    empty (sealed ones count); `last_one`: there are none."""
    from . import inventory
    s = settings or load()
    limit = s["running_low_g"]
    stock: dict = {}
    for sp in spools:
        fid = (sp.get("filament") or {}).get("id")
        if inventory.state_of(sp) != "empty":
            stock.setdefault(fid, []).append(sp.get("id"))
    rows = []
    for sp in spools:
        left = sp.get("remaining_weight")
        if inventory.state_of(sp) != "opened" or isinstance(left, bool) or not isinstance(left, (int, float)) \
                or left > limit:
            continue
        f = sp.get("filament") or {}
        others = len([i for i in stock.get(f.get("id"), []) if i != sp.get("id")])
        name = " ".join(x for x in ((f.get("vendor") or {}).get("name"), f.get("name")) if x)
        rows.append({"id": sp.get("id"), "filament": name, "material": f.get("material"),
                     "color": f.get("color_hex"), "remaining_g": left, "location": sp.get("location"),
                     "in_stock": others, "last_one": others == 0})
    rows.sort(key=lambda r: (r["remaining_g"], r["id"] if isinstance(r["id"], int) else 0))
    return {"threshold_g": limit, "spools": rows}
