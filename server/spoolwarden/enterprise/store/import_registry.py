"""Which adapter imports which store (T06-1). Every store that moves to PostgreSQL is accounted for exactly once: by
an adapter, by a reason it needs no rows, or as waiting for the batch that moves it. Order is import order.

Only the census and its reconciliation live here; the adapters are in `inventory/import_rows.py` and
`import_adapters/`, which read their sources and nothing else."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from ...import_adapters import core, delivery, devices, events, intake, payload, state
from ...inventory import import_rows

REGISTRY_VERSION = 1        # raised when a store is added, removed or given another disposition

CENSUS: dict[str, str] = {      # batch that moves the store -> its store codes
    "T03": "I01 I02 I03 I05 I14 I15 I16 I22 I23 I24 I25 I26 I27 I28 S16 I30",
    "T04-2": "I06 I08 I18 I19 M13 M14 M15 M19 M20 M21 O01 O02 O03 O04b M10 M11 E13a",
    "T04-4": "O06 O07 O08 O09 O10 O11 O12 O13 O14 O15 O23 O24 O25 O26 O27 O28 O29",
    "T04-5": "O16 O18 O19 O20 O21 O22 C34 O42",
    "T04-7": "O40 O41a C02 C04 C10",
    "T04-6": "C01 C03 C05 C06 C07 C08 C09 C11 M18 C12 C13 C14 C15 C16 C17 C18 C19 C21 C36 S04",
    "T04-8": "S10 S12 S13 S14 S15 M03 M04 M05 M07 M08 M12 M16 M22 M26 M27 O17 C35 O43 S08 S09 S26 C29",
}

NO_ROWS: dict[str, str] = {     # store -> why it has no adapter of its own
    "I14": "staging pair of the old importer: nothing is kept from it",
    "O43": "the key that only opens secrets, which the O42 adapter seals anew",
    "S16": "the same save receipt and spool effect as I01",
    "O18": "the web unit's event outbox stays its own file (T04-5); a repeated hand-over makes no second event",
    "O19": "the web unit's event outbox stays its own file (T04-5), as O18",
}

# Stores whose batch is not on the line yet; their adapters come with it. (C09 and M18 moved early with T04-7.)
PENDING: tuple[str, ...] = ()

# one table, several stores: the row's `store` column, or its name in ops.hub_document, tells them apart
SHARED_TABLES = ("ops.sealed_secret", "ops.hub_document")

ADAPTERS: tuple[core.Adapter, ...] = (      # parents before children
    *import_rows.ADAPTERS, *events.ADAPTERS, *state.ADAPTERS, *delivery.ADAPTERS, *payload.ADAPTERS,
    *devices.ADAPTERS, *intake.ADAPTERS)


# Files of the source folders that no adapter reads, each with why it is not imported: (folder of core.Source, pattern
# of the path below it, reason). A file of a store is read by an adapter or named here (test_w01_t06_8_usage).
_FOLDERS = ("etc", "state", "web", "inventory")       # the folders of core.Source that are walked
LEFT_OUT: tuple[tuple[str, str, str], ...] = (        # (folder of core.Source, path pattern, reason)
    *((name, r"(.*/)?[^/]*[.-]lock", "a lock file holds no record") for name in _FOLDERS),
    ("etc", r"config\.(json|xml)", "the Hub's settings stay a file, which the converted Hub reads"),
    ("etc", r"enterprise/database\.xml", "the wiring to the database, which is read before the database is"),
    ("etc", r"(cert|key)\.pem", "the Hub's certificate and its key stay files"),
    ("state", r"events/db-high\.xml",
     "O04a: the database's highest event id, written from the database for the day it cannot be reached"),
)


def left_out(folder: str, path: str) -> str | None:
    """Why the file `path` below `folder` is not imported; None when LEFT_OUT does not name it."""
    return next((why for name, pattern, why in LEFT_OUT if name == folder and re.fullmatch(pattern, path)), None)


# Rows a first install writes itself before the apply that may activate Enterprise (plan DB-01-T07 5.2): the census
# (conversion_preflight.read_sources) does not count them as user data. Matched row by row, never by table, since the
# same tables hold the user's own rows; they are still imported. (store, the row, where it is written)
SEEDED: tuple[tuple[str, str, str], ...] = (
    ("I02", "a built-in field definition as it was written",
     "apply `native_init` -> native_inventory_service.init_empty -> inventory_meta.create (KIT_FIELDS)"),
    ("M12", "the Getting started list: shown, not finished, no step done",
     "install.sh `firstrun new` -> firstrun.install_first; apply `_server_setup` -> firstrun.mark"),
    ("C13", "the web unit's own pairing: name web.slots.DEVICE_NAME, role pairing.WEB_ROLE, no scope; one only",
     "apply `web_state` -> web_access.pair -> web.slots.pair_token -> pairing.issue"),
    ("C14", "the used code of that pairing: a spent.json entry made when the web unit claimed it",
     "web.slots.pair_token -> pairing.check -> pairing.authorize, which moves the code to spent.json"),
    ("O01", "the one `device.paired` event of that pairing (in the database too: conversion_preflight WEB_EVENT)",
     "pairing.authorize -> event_sink.emit, the file event store under `modules apply` as root with Enterprise off; "
     "with Enterprise on (a first install) it waits in root's audit spool, which the census does not read"),
    ("O01", "every `hub.started` event, and the `backup.finished` / `backup.failed` events of the nightly backup, as "
            "the program writes them (OWN_EVENTS)", "__main__._report_start; backup.__main__ (install/backup.sh)"),
    ("O04b", "the chain starts written with those events: each starts at the id of one of them",
     "event_sink.StoreSink.write -> record_chain_start, before the first security event"),
    ("I08", "the storage list made from the default settings, unchanged, with no set-aside copy",
     "the Hub's start -> storage.migrate_at_start"),
    ("C12", "the Hub's pairing id: random, 32 hex digits", "the first call that reads it -> pairing.hub_id"),
    ("C05", "the build state of a build that found no system presets yet, and nothing else",
     "apply `first_build` (and any later build before a PC sync) -> builds.run_build"),
)
WEB_EVENT = "device.paired"     # the event kind the web unit's claim writes (pairing.authorize)
# events an untouched Hub writes by itself: kind -> (severity, the names of its values); a backup's are the nightly's
OWN_EVENTS: dict[str, tuple[str, frozenset[str]]] = {
    "hub.started": ("info", frozenset({"version"})),
    "backup.finished": ("ok", frozenset({"file", "bytes", "encrypted", "nightly"})),
    "backup.failed": ("warn", frozenset({"reason", "nightly"})),
}


class Seeded:
    """Tells the rows and refusals of SEEDED from user data in one census pass over `source`. What it cannot match
    exactly, or cannot read, is user data. C13 is read before C14 (ADAPTERS order); in another order C14 is data.
    O01 and O04b are read before C13: the pairing's event and the chain starts are held and decided by `settle` after
    the pass."""

    def __init__(self, source: core.Source | None):
        self.source = source                    # the stores being read (only C14 is read again here)
        self.web_claims: set = set()            # claimed_at of the web unit's pairing, once its C13 row is seen
        self.web_devices = 0                    # how many C13 rows looked like the web unit's pairing
        self.lines: set[str] = set()            # the census lines of seeded refusals (read_sources fills it)
        self._codes: dict | None = None         # place -> entry of spent.json, read when first asked
        self.web_ids: list[str] = []            # device ids of the C13 rows that looked like the web unit's pairing
        self._events: list[dict] = []           # O01 rows that may be that pairing's event, decided by settle()
        self._starts: list[dict] = []           # O04b chain-start rows, decided by settle()
        self.device: str | None = None          # the web unit's device id once settle() matched its event
        self._own: set[int] = set()             # ids of the O01 rows that are the Hub's own (OWN_EVENTS)
        self.events: frozenset[int] = frozenset()     # those ids, once settle() found every held row the install's

    def row(self, row: core.Row) -> bool:
        """Whether `row` is one an install writes itself."""
        v = row.values
        if row.table == "inventory.field":
            return v in _kit_fields()
        if row.table == "ops.hub_document":
            doc = v.get("doc")
            return (row.key == ("firstrun",) and v.get("unreadable") is False and isinstance(doc, dict)
                    and doc == {"hidden": False, "finished": False, "answered": doc.get("answered"), "done": []})
        if row.table == "devices.paired_device":
            from ... import pairing
            from ...web import slots
            if v.get("name") != slots.DEVICE_NAME or v.get("role") != pairing.WEB_ROLE or v.get("scope") is not None:
                return False
            self.web_devices += 1
            self.web_ids.append(v.get("device_id"))
            if v.get("claimed_at") is not None:
                self.web_claims.add(v["claimed_at"])
            return self.web_devices == 1
        if row.table == "audit.event":
            from ...web import slots
            if _own_event(v):
                self._own.add(v["id"])
                return True
            if (v.get("kind") != WEB_EVENT or v.get("subject_type") != "device"
                    or v.get("subject_name") != slots.DEVICE_NAME):
                return False
            self._events.append(v)
            return True                         # held: settle() decides
        if row.table == "audit.chain_start":
            self._starts.append(v)
            return True                         # held: settle() decides
        if row.table == "ops.storage_layout":
            return v == {"singleton": True, "document": {"xml": _default_storage()}}
        if row.table == "devices.hub":
            hub = v.get("hub_id")
            return (set(v) == {"singleton", "hub_id"} and v["singleton"] is True and isinstance(hub, str)
                    and devices.HEX32.fullmatch(hub) is not None)
        if row.table == "profiles.document":
            return v.get("name") == "build_state" and _waiting_build(v.get("body"))
        return False

    def settle(self) -> bool:
        """After the pass: whether every held O01/O04b row is the install's. At most one event of a pairing, that of the
        one web pairing matched in C13, and chain starts that all begin at that event or at one of the Hub's own."""
        if len(self._events) > 1 or (self._events and (
                len(self.web_ids) != 1 or self._events[0].get("subject_id") != self.web_ids[0])):
            return False
        held = self._own | {event.get("id") for event in self._events}
        if any(s.get("from_id") not in held for s in self._starts):
            return False
        if self._events:
            self.device = self.web_ids[0]
        self.events = frozenset(self._own)
        return True

    def refusal(self, item: core.Refused) -> bool:
        """Whether `item` is the left-out used code of the web unit's own pairing."""
        if item.code != "C14" or item.reason != devices.PAIRING_CODE or not self.web_claims or item.stops:
            return False
        entry = self._spent().get(item.place)
        try:
            return (isinstance(entry, dict) and set(entry) == {"hash", "at"}
                    and devices._at(entry["at"]) in self.web_claims)
        except Exception:  # noqa: BLE001 - a time that cannot be read is not the install's
            return False

    def _spent(self) -> dict:
        if self._codes is None:
            self._codes = {}
            try:
                for item in devices._entries("C14", self.source.state / "spent.json"):   # as the C14 adapter reads it
                    if not isinstance(item, core.Refused):
                        name, number, entry = item
                        self._codes[f"{name} entry number {number}"] = entry
            except Exception:  # noqa: BLE001 - unread: nothing in it is the install's
                self._codes = {}
        return self._codes


def _own_event(v: dict) -> bool:
    """Whether the audit.event row `v` is one of OWN_EVENTS as the Hub writes it about itself: nobody behind it, no
    other subject, its own severity and exactly its values; a backup's only from the nightly."""
    known = OWN_EVENTS.get(v.get("kind"))
    if known is None or v.get("severity") != known[0]:
        return False
    names, values = v.get("value_names"), v.get("value_values")
    if len(names) != len(known[1]) or set(names) != known[1]:
        return False
    data = dict(zip(names, values))
    if not all(isinstance(value, str) and value for value in values) or data.get("nightly", "true") != "true":
        return False
    return (all(v.get(f"{party}_type") == "hub" and not v.get(f"{party}_id") and not v.get(f"{party}_name")
                for party in ("subject", "actor"))
            and all(v.get(key) is None for key in ("actor_user_id", "condition_key", "condition_state", "undo_of"))
            and v.get("security") is False)


def _kit_fields() -> list[dict]:
    """The inventory.field rows of the built-in field definitions, as inventory_meta.create writes them."""
    from ... import inventory_meta
    return [{"entity": entity, "key": key, "name": key, "order": 0, "unit": None, "field_type": kind,
             "default_value": None, "choices": None, "multi_choice": None}
            for entity, key, kind in inventory_meta.KIT_FIELDS]


def _default_storage() -> str:
    """storage.xml as the Hub's first start writes it from the default settings."""
    from ... import config, storage
    return storage.to_xml(storage.migrate(config.DEFAULTS))


def _waiting_build(body) -> bool:
    """Whether `body` is a build-state.json that only says a build found no system presets; the times are free."""
    from ...profiles import builds
    if not isinstance(body, dict) or set(body) != {"last_attempt", "handled"}:
        return False
    last, handled = body["last_attempt"], body["handled"]
    return (isinstance(last, dict) and set(last) - {"wait"} == {"at", "ok", "error"} and type(last["at"]) is float
            and last["ok"] is False and isinstance(last["error"], str) and builds.is_waiting(last)
            and isinstance(handled, dict) and set(handled) == {"started"} and type(handled["started"]) is float)


class RegistryError(Exception):
    """The registry does not account for every store exactly once."""


def census() -> list[str]:
    return " ".join(CENSUS.values()).split()


def check(adapters: Iterable[core.Adapter] = ADAPTERS) -> None:
    """RegistryError naming each store that is missing, registered twice or unknown, and each table two adapters
    write."""
    adapters = tuple(adapters)
    claimed = Counter([code for a in adapters for code in a.codes] + list(NO_ROWS) + list(PENDING))
    known = set(census())
    faults = [f"{code}: not registered" for code in sorted(known - set(claimed))]
    faults += [f"{code}: registered {n} times" for code, n in sorted(claimed.items()) if n > 1]
    faults += [f"{code}: not in the census" for code in sorted(set(claimed) - known)]
    tables = Counter(t for a in adapters for t in a.tables if t not in SHARED_TABLES)
    faults += [f"{table}: written by {n} adapters" for table, n in sorted(tables.items()) if n > 1]
    if faults:
        raise RegistryError("; ".join(faults))


def import_tables() -> list[str]:
    """The target tables in import order: what --abandon empties, less the control tables."""
    control = {t for a in ADAPTERS for t in a.control}
    return list(dict.fromkeys(t for a in ADAPTERS for t in a.tables if t not in control))
