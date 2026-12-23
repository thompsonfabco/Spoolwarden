"""Import adapters for the inventory stores: I01, I02, I03, I15, I16 and I22 to I28.

They read the files HOME and LEGACY_SPLIT keep and yield the rows of schema `inventory`, ids kept. Nothing here writes,
locks or guards. The modules that own the file formats are imported inside the readers, for their parsing only.

No adapter: I14 is the importer's staging pair (no target
table) and S16 is the save receipt and spool effect of I01."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat

from ..import_adapters import core

_DATABASE = "inventory.db"                              # the v1 store in the inventory folder (I01)
_META = "inventory-meta.db"                             # field definitions and settings beside it (I02)
_OBSERVATIONS = "inventory-observations.sqlite3"        # tare and rating file in the Hub's state folder (I03)
_REPORT = "inventory-import-report.xml"                 # the import report in the state folder (I16)
_PENDING_REPORT = "report.pending.xml"                  # the report in a staging folder (I15)
_STAGE = ".native-import-"                              # start of a staging folder's name
_META_FORMAT = "spoolwarden-meta-v1"                    # format stamp of the meta file
_SEALED = ".moved-to-postgresql"                        # end of a seal's name: not a record

_MONTH = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")         # a month a usage entry is listed under
_CREDIT = re.compile(r"credit-(.+)\.json")              # a credit intent of one entry
_PLAN = re.compile(r"settle-([0-9a-f]{32})\.json")      # a print's settlement plan

_NOTE_ADVICE = "the printer's next print writes it anew, or move the file away"     # what mends a note that stops
_STATE_LIMIT = 4194304                                  # longest body ops.hub_usage_state takes (0071)

# column -> (kind, required): what a value must be for the column to take it
_FIELD_COLUMNS = {
    "entity": ("text", True), "key": ("text", True), "name": ("text", True), "order": ("int", True),
    "unit": ("text", False), "field_type": ("text", True), "default_value": ("text", False),
    "choices": ("text", False), "multi_choice": ("int", False),
}
_SETTING_COLUMNS = {"key": ("text", True), "value": ("text", True)}    # inventory.setting
_TARE_COLUMNS = {                                                      # inventory.tare_v1
    "authority": ("text", True), "spool": ("int", True), "registered": ("text", True), "vendor": ("text", False),
    "line": ("text", False), "construction": ("text", False), "revision": ("text", False), "grams": ("float", False),
    "uncertainty": ("float", False),
}
_RATING_COLUMNS = {                                                    # inventory.rating_v1
    "authority": ("text", True), "product": ("text", False), "entry": ("text", True), "facts": ("text", False),
}
_USAGE_TEXT = (     # text columns of inventory.usage_entry that an entry carries under the same name
    "job", "file", "status", "slot", "material", "vendor", "name", "color_hex", "printer_name", "error",
    "inventory_authority", "spool_registered", "price_currency", "price_source", "print_id",
)
_USAGE_FLOAT = ("filament_mm", "grams", "price_amount", "price_weight_g")   # its number columns, same names

_SQL_PARENT = {"vendor": None, "filament": "vendor", "spool": "filament"}   # the parent of each record kind


def _problem(value, kind: str, required: bool) -> bool:
    """Whether a column of this kind cannot take `value`."""
    if value is None:
        return required
    if kind == "text":
        return not _storable(value) or not isinstance(value, str)
    if kind == "int":
        return type(value) is not int or not -2**63 <= value < 2**63
    return type(value) not in (int, float) or not math.isfinite(value)


def _storable(value) -> bool:
    """Whether PostgreSQL text and jsonb can hold every text in `value`, and every number is finite."""
    if isinstance(value, str):
        if "\x00" in value:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_storable(k) and _storable(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_storable(v) for v in value)
    return True


def _checked(values: dict, columns: dict) -> str | None:
    """The first column that cannot take its value, or None."""
    return next((name for name, (kind, required) in columns.items() if _problem(values[name], kind, required)), None)


def _no_constant(_):
    raise ValueError("not a JSON number")


def _object(text) -> dict | None:
    """The object a JSON text holds, or None when the database could not keep it."""
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and _storable(value) else None


def _mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(core.mtime(path), timezone.utc)


# ---------------------------------------------------------------- SQLite stores

@contextmanager
def _database(path: Path):
    """A connection that cannot change the file or its folder; None when the file is not there."""
    try:
        found = core.lstat(path)
    except OSError:
        raise core.Unreadable("cannot be opened") from None
    if found is None:
        yield None
        return
    if not stat.S_ISREG(found.st_mode):
        raise core.Unreadable("not a regular file")
    if core.journal_beside(path, ("-wal", "-journal")):     # immutable reading would miss what these hold
        raise core.Unreadable("has an unfinished journal beside it")
    with core.database_file(path) as file:
        db = sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)
        db.text_factory = lambda raw: raw.decode("utf-8", "surrogateescape")    # bad text is refused by its record
        try:
            yield db
        except sqlite3.Error:
            raise core.Unreadable("damaged or not the expected database") from None
        finally:
            db.close()


def _columns(db, table: str) -> tuple:
    return tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})"))


def _read_inventory(source: core.Source):
    path = source.inventory / _DATABASE
    try:
        with _database(path) as db:
            if db is None:
                return
            if (db.execute("PRAGMA user_version").fetchone()[0] != 1
                    or _columns(db, "vendor") != ("id", "payload")
                    or _columns(db, "filament") != ("id", "vendor_id", "payload")
                    or _columns(db, "spool") != ("id", "filament_id", "payload")):
                raise core.Unreadable("not a version 1 inventory")
            yield from _records(db)
    except core.Unreadable as exc:
        yield core.Refused("I01", path.name, str(exc))


def _records(db):
    kept = {"vendor": set(), "filament": set()}     # ids yielded, for the references of the next table
    saves = set()                                   # (save, number) marks seen: the target holds each once
    for kind, parent in _SQL_PARENT.items():
        link = f"{parent}_id" if parent else None
        columns = ("id", link, "payload") if link else ("id", "payload")
        for found in db.execute(f"SELECT {', '.join(columns)} FROM {kind} ORDER BY id"):
            values = dict(zip(columns, found))
            key = values["id"]
            place = f"{_DATABASE} {kind} {key if type(key) is int else '?'}"
            payload = _object(values["payload"])
            reason = None
            if _problem(key, "int", True) or key < 1:
                reason = "the id is not a positive whole number"
            elif payload is None:
                reason = "the record is not a JSON object the database can hold"
            elif link and (values[link] is not None or kind == "spool") and values[link] not in kept[parent]:
                reason = f"its {parent} is not imported"
            elif kind == "spool" and isinstance(mark := payload.get("_sw_save"), dict):
                pair = tuple(None if mark.get(n) is None else json.dumps(mark[n]).strip('"')
                             for n in ("save", "number"))
                if pair[0] is not None and pair[1] is not None:
                    if pair in saves:
                        reason = "a second spool with the same save mark"
                    saves.add(pair)
            if reason:
                yield core.Refused("I01", place, reason)
                continue
            if kind in kept:
                kept[kind].add(key)
            yield core.Row(f"inventory.{kind}", (key,), values)


def sequences(source: core.Source) -> dict[str, int]:
    """{table: highest id ever used} of the v1 store, so that a deleted top id is not used again."""
    with _database(source.inventory / _DATABASE) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
            return {}
        return {f"inventory.{name}": seq
                for name, seq in db.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name")
                if name in _SQL_PARENT and type(seq) is int}


def _table_rows(db, code: str, name: str, table: str, columns: dict, keys: tuple, order: str):
    """The rows of one SQLite table whose columns are the target's."""
    source_table = table.partition(".")[2]
    names = ", ".join(f'"{column}"' for column in columns)
    for number, found in enumerate(db.execute(f"SELECT {names} FROM {source_table} ORDER BY {order}"), 1):
        values = dict(zip(columns, found))
        bad = _checked(values, columns)
        if bad:
            yield core.Refused(code, f"{name} {source_table} record {number}",
                               f"the column {bad} holds a value the database cannot take")
            continue
        yield core.Row(table, tuple(values[k] for k in keys), values)


def _read_meta(source: core.Source):
    path = source.inventory / _META
    try:
        with _database(path) as db:
            if db is None:
                return
            if (db.execute("PRAGMA user_version").fetchone()[0] != 1
                    or _columns(db, "meta") != ("key", "value")
                    or _columns(db, "field") != tuple(_FIELD_COLUMNS)
                    or _columns(db, "setting") != ("key", "value")
                    or db.execute("SELECT value FROM meta WHERE key='format'").fetchone() != (_META_FORMAT,)):
                raise core.Unreadable("not an inventory meta file")
            # `format` is the file's own stamp, checked above; the program keeps none in the database
            for number, (key,) in enumerate(db.execute("SELECT key FROM meta ORDER BY key"), 1):
                if key != "format":
                    yield core.Refused("I02", f"{_META} meta record {number}", "an unknown fact about the file")
            yield from _table_rows(db, "I02", _META, "inventory.field", _FIELD_COLUMNS, ("entity", "key"),
                                   "entity, key")
            yield from _table_rows(db, "I02", _META, "inventory.setting", _SETTING_COLUMNS, ("key",), "key")
    except core.Unreadable as exc:
        yield core.Refused("I02", path.name, str(exc))


def _read_observations(source: core.Source):
    path = source.state / _OBSERVATIONS
    try:
        with _database(path) as db:
            if db is None:
                return
            for table, columns, keys in (("tare_v1", _TARE_COLUMNS, ("authority", "spool", "registered")),
                                         ("rating_v1", _RATING_COLUMNS, ("authority", "entry"))):
                found = _columns(db, table)
                if not found:
                    continue
                if found != tuple(columns):
                    raise core.Unreadable("not an observation file")
                # in the order they were added: the target numbers ratings as they arrive
                yield from _table_rows(db, "I03", _OBSERVATIONS, f"inventory.{table}", columns, keys, "rowid")
    except core.Unreadable as exc:
        yield core.Refused("I03", path.name, str(exc))


# ---------------------------------------------------------------- I05: the identity of each inventory selection

_HEX64 = re.compile(r"[0-9a-f]{64}")     # a selection key, and an identity


def _read_identities(source: core.Source) -> Iterator[core.Row | core.Refused]:
    """state/inventory-epochs/<selection key>. The loader writes each with `selection.keep_imported`, which binds it to
    the generation the database has then."""
    folder = source.state / "inventory-epochs"
    try:
        paths = list(core.entries(folder))
    except core.Unreadable as exc:
        yield core.Refused("I05", folder.name, str(exc), stops=True)
        return
    for path in paths:
        if not _HEX64.fullmatch(path.name):
            continue    # the lock beside them, and what a stopped write left
        try:
            value = (core.read_bytes(path, 65) or b"").decode("ascii")
        except (core.Unreadable, UnicodeDecodeError):
            value = ""
        if not _HEX64.fullmatch(value):     # without it, chained events and undo would no longer match their spools
            yield core.Refused("I05", f"{folder.name}/{path.name}", "not an inventory generation record", stops=True)
            continue
        yield core.Row("ops.inventory_selection", (path.name,),
                       {"selection_key": path.name, "imported_identity": value})


# ---------------------------------------------------------------- import reports

def _report(path: Path):
    """(the report, when it ended) of a report file; None when it is not there."""
    from .. import inventory_migration

    data = core.read_bytes(path)
    if data is None:
        return None
    try:
        report = inventory_migration.ImportReport.from_xml(data)
        finished = datetime.fromisoformat(report.finished.replace("Z", "+00:00"))
        values = report.to_dict()
    except Exception:  # noqa: BLE001 - whatever the parser raises, the file is damaged
        raise core.Unreadable("not an import report") from None
    identity = values["identity"]
    if (finished.tzinfo is None or not values["kind"] or not identity["kind"] or identity["version"] is None
            or not _storable(values)):
        raise core.Unreadable("an import report without a value the database needs")
    return report, finished


def _report_row(report, finished: datetime) -> core.Row:
    values = report.to_dict()
    identity, counts = values.pop("identity"), values.pop("counts")
    values.update({"finished": finished, **{f"source_{name}": identity[name]
                                            for name in ("kind", "url", "version", "cert_sha256", "file_sha256")}},
                  **counts)
    return core.Row("inventory.import_report", (finished, identity["kind"]), values)


def _read_reports(source: core.Source):
    """One report: the newest pending one, as `write_missing_report` puts it over the final one; else the final one."""
    final, final_time = None, None      # the report the program wrote, and its file's time
    try:
        path = source.state / _REPORT
        found = _report(path)
        if found:
            final, final_time = found, core.mtime(path)
    except core.Unreadable as exc:
        yield core.Refused("I16", _REPORT, str(exc))
    pending = []    # (file time, place, report) of every pending report newer than the final one
    try:
        folders = [p for p in core.entries(source.inventory.parent)
                   if p.name.startswith(_STAGE) and not p.name.endswith(_SEALED)]
    except core.Unreadable as exc:
        yield core.Refused("I15", source.inventory.parent.name, str(exc))
        folders = []
    for folder in folders:
        place = f"{folder.name}/{_PENDING_REPORT}"
        try:
            if core.is_link(folder):
                raise core.Unreadable("a link instead of a folder")
            found = _report(folder / _PENDING_REPORT)
            if not found:
                continue
            if core.exists(folder / _DATABASE):     # a finished import has moved the store out
                yield core.Refused("I15", place, "the import it belongs to was not finished")
            elif final is not None and found[0].canonical_json() == final[0].canonical_json():
                yield core.Refused("I15", place, "the same import as the final report, which is imported")
            elif final_time is not None and core.mtime(folder / _PENDING_REPORT) <= final_time:
                yield core.Refused("I15", place, "older than the final report")
            else:
                pending.append((core.mtime(folder / _PENDING_REPORT), place, found))
        except core.Unreadable as exc:
            yield core.Refused("I15", place, str(exc))
    if not pending:
        if final is not None:
            yield _report_row(*final)
        return
    pending.sort(key=lambda item: item[:2])
    for _time, place, _found in pending[:-1]:
        yield core.Refused("I15", place, "older than another pending report, which is imported")
    if final is not None:
        yield core.Refused("I16", _REPORT, "older than a pending report, which is imported")
    yield _report_row(*pending[-1][2])


# ---------------------------------------------------------------- the Bambu usage log

def _printers(source: core.Source):
    """(printer id, its folder) of every printer with a folder, or (None, Refused)."""
    from ..bridge import registry

    try:
        folders = core.entries(source.state / "printers")
    except core.Unreadable as exc:
        yield None, core.Refused("I22", "printers", str(exc))
        return
    for folder in folders:
        if not registry.SERIAL.fullmatch(folder.name):
            if core.is_dir(folder) or core.is_link(folder):
                yield None, core.Refused("I22", f"printers/{folder.name}",
                                         "a printer folder whose name the program does not read")
            continue
        if core.is_link(folder):
            yield None, core.Refused("I22", f"printers/{folder.name}", "a link instead of a folder")
        elif core.is_dir(folder):
            yield folder.name, folder


def _same(one, other) -> bool:
    """Equal as the program compares two records of one id: every field, with its type."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


class _Log:
    """What one printer's usage files hold, merged in the order the program reads them."""

    def __init__(self, serial: str, folder: Path):
        from .. import datastore_mode
        from ..bridge import settlement, usage

        self.usage = usage          # the module that owns the formats
        # errors of an entry whose deduction was refused: what bridge/settlement.py gives `_refuse`
        self.refusals = {settlement.BACKEND_REFUSED, usage.SpoolChanged.code, *datastore_mode.REASONS}
        self.serial = serial        # the printer
        self.folder = folder        # its state folder
        self.entries = {}           # entry id -> (record, listed month or None, store code, place, file)
        self.undone = {}            # entry id -> (undo time as stored, store code, place, file)
        self.plans = {}             # entry id -> (plan, plan row)
        self.credits = {}           # entry id -> (intent, place)
        self.refused = []           # what is not imported
        self.kept = []              # rows of ops.hub_usage_state: the settlement plans and the last print's note

    def refuse(self, code: str, place: str, reason: str) -> None:
        self.refused.append(core.Refused(code, f"printers/{self.serial}/{place}", reason))

    def add(self, record, code: str, place: str, path: Path, month: str | None = None) -> None:
        key = record.get("id") if isinstance(record, dict) else None
        if not isinstance(key, str) or not key or not _storable(key):
            self.refuse(code, place, "a record without an entry id")
        elif key not in self.entries:
            self.entries[key] = (record, month, code, place, path)
        elif not _same(self.entries[key][0], record):
            self.refuse(code, place, "another record with this entry id says otherwise")

    def months(self, names: list) -> None:
        from ..profiles import statexml

        usage = self.usage
        for path in names:
            month = path.name.removesuffix(".xml")
            if not _MONTH.fullmatch(month) or month == path.name:
                continue
            place = f"usage/{path.name}"
            try:
                data = statexml.loads(core.read_bytes(path) or b"", usage.TAG)
                if any(not isinstance(data.get(k, []), list) for k in ("entries", "undone")):
                    raise statexml.StateXmlError("not lists")
            except core.Unreadable as exc:
                self.refuse("I22", place, str(exc))
                continue
            except statexml.StateXmlError:
                self.refuse("I22", place, "a damaged month file")
                continue
            for number, record in enumerate(data.get("entries", []), 1):
                self.add(record, "I22", f"{place} entry {number}", path, month)
            for number, record in enumerate(data.get("undone", []), 1):
                if isinstance(record, dict) and isinstance(record.get("entry"), str):
                    self.undone.setdefault(record["entry"],
                                           (record.get("at"), "I22", f"{place} undone {number}", path))
                else:
                    self.refuse("I22", f"{place} undone {number}", "an undo record without an entry id")

    def lines(self, path: Path, code: str, place: str, raw: bytes):
        """(offset, place, record) of every readable line."""
        offset = 0      # where the line begins
        for number, line in enumerate(raw.splitlines(keepends=True), 1):
            start, offset = offset, offset + len(line)
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                record = None
            if isinstance(record, dict):
                yield start, f"{place} line {number}", record
            else:
                self.refuse(code, f"{place} line {number}", "not a readable line")

    def queued(self) -> list:
        """(code, place, path, record) of the pending lines, the ones being appended first."""
        found = []
        for name, code in ((self.usage.DRAINING, "I26"), (self.usage.PENDING, "I25")):
            path, place = self.folder / "usage" / name, f"usage/{name}"
            try:
                raw = core.read_bytes(path)
            except core.Unreadable as exc:
                self.refuse(code, place, str(exc))
                continue
            found += [(code, where, path, record) for _, where, record in self.lines(path, code, place, raw or b"")]
        return found

    def old_log(self, queued: list) -> tuple[list, list]:
        """(entries, undo operations) of usage.jsonl that the month files have not taken in."""
        usage = self.usage
        path, marker = self.folder / usage.FILE, self.folder / "usage" / usage.MIGRATED
        try:
            raw = core.read_bytes(path)
        except core.Unreadable as exc:
            self.refuse("I23", usage.FILE, str(exc))
            return [], []
        taken = None
        try:
            text = core.read_bytes(marker)
            if text is not None:
                found = usage.TAKEN.fullmatch(text.decode("ascii", errors="replace"))
                taken = (int(found[1]), found[2]) if found else (0, None)
                if not found:
                    self.refuse("I24", f"usage/{usage.MIGRATED}", "a marker without numbers: the log is read whole")
        except core.Unreadable as exc:
            self.refuse("I24", f"usage/{usage.MIGRATED}", str(exc))
        if raw is None:
            return [], []
        start = usage._start(raw, taken)
        fresh, ops, earlier = [], [], []
        for offset, place, record in self.lines(path, "I23", usage.FILE, raw):
            operation = next((k for k in ("undo", "undo_failed") if k in record), None)
            if offset < start:      # taken in before: the month files are the record of it
                if not operation:
                    earlier.append((place, record))
            elif operation:
                ops.append((operation, str(record[operation]), record.get("at"), place, path))
            elif isinstance(record.get("id"), str):
                fresh.append((place, record))
            else:
                self.refuse("I23", place, "a record without an entry id")
        held = {key: item[0] for key, item in self.entries.items()}
        disputed = False
        for record in [r for _, r in fresh] + [r for *_, r in queued if isinstance(r.get("id"), str)]:
            disputed |= not _same(held.setdefault(record["id"], record), record)
        for place, record in earlier:
            if not isinstance(record.get("id"), str) or record["id"] not in held:
                self.refuse("I23", place, "taken in earlier, but no month file holds its entry")
        if disputed:    # the program takes in none of them
            for place in [p for p, _ in fresh] + [op[3] for op in ops]:
                self.refuse("I23", place, "records of one entry id disagree: the new lines are not taken in")
            return [], []
        return [(place, path, record) for place, record in fresh], ops

    def undo(self, operation: str, key: str, at, code: str, place: str, path: Path) -> None:
        if operation == "undo":
            self.undone.setdefault(key, (at, code, place, path))
        else:
            self.undone.pop(key, None)

    def plan_files(self, names: list) -> None:
        from ..bridge import settlement

        for path in names:
            found = _PLAN.fullmatch(path.name)
            place = f"usage/{path.name}"
            if settlement.LEFT_FILE.fullmatch(path.name):
                self.refuse("I27", place, "what a stopped write of a settlement left: not imported")
            if not found:
                continue
            try:
                plan = core.read_json(path)
            except core.Unreadable as exc:
                self.refuse("I27", place, str(exc))
                continue
            if settlement._is_newer(plan):
                self.refuse("I27", place, "a settlement of a newer release")
            elif not settlement._is_sound(plan) or plan["print_id"] != found[1]:
                self.refuse("I27", place, "a damaged settlement")
            elif "rows" not in plan:
                if any(item[0].get("print_id") == plan["print_id"] for item in self.entries.values()):
                    self.refuse("I27", place, "a settlement without rows for a print already in the log: not imported")
                    continue
                self.refuse("I27", place, "a print that stopped before its amounts were known: finish it in the Hub")
            else:
                self.carry("plan", plan["print_id"], _carried(plan), place)
                for row in plan["rows"]:
                    self.plans[row["id"]] = (plan, row)
                    if row["id"] not in self.entries:
                        self.entries[row["id"]] = (row["entry"], None, "I27", f"{place} row {row['id']}", path)

    def carry(self, kind: str, name: str, body: dict, place: str) -> None:
        """A row of the Hub's own usage state (ops.hub_usage_state), its body in the text `hub_state.put` writes."""
        try:
            text = json.dumps(body, allow_nan=False, separators=(",", ":"))
        except (ValueError, RecursionError):
            text = None
        if text is None or len(text) > _STATE_LIMIT:
            self.refuse("I27", place, "a value the database cannot take")
            return
        self.kept.append(core.Row("ops.hub_usage_state", (kind, self.serial, name),
                                  {"kind": kind, "printer": self.serial, "name": name, "body": text}))

    def note_file(self) -> None:
        """The note of the printer's last print: without it, that print reported again would be billed again."""
        from ..bridge import last_print

        place = f"usage/{last_print.FILE}"
        try:
            note = core.read_json(self.folder / "usage" / last_print.FILE)
        except core.Unreadable as exc:
            self.refused.append(core.Refused("I27", f"printers/{self.serial}/{place}",
                                             f"{exc}; {_NOTE_ADVICE}", stops=True))
            return
        if note is None:
            return
        if not last_print._is_sound(note):
            self.refused.append(core.Refused("I27", f"printers/{self.serial}/{place}",
                                             f"a damaged note of the last print; {_NOTE_ADVICE}", stops=True))
            return
        self.carry("last_print", "", note, place)

    def credit_files(self, names: list) -> None:
        for path in names:
            found = _CREDIT.fullmatch(path.name)
            if not found:
                continue
            place = f"usage/{path.name}"
            try:
                intent = core.read_json(path)
            except core.Unreadable as exc:
                self.refuse("I27", place, str(exc))
                continue
            record = self.entries.get(found[1], (None,))[0]
            if (not isinstance(intent, dict) or intent.get("state") not in ("pending", "refused", "confirmed")
                    or not isinstance(intent.get("identity"), dict)):
                self.refuse("I27", place, "a damaged credit intent")
            elif record is None:
                self.refuse("I27", place, "a credit intent for an entry that is not there")
            elif any(record.get(k) != v for k, v in intent["identity"].items()):
                self.refuse("I27", place, "a credit intent that does not match its entry")
            else:
                self.credits[found[1]] = (intent, place)

    def read(self) -> None:
        try:
            names = core.entries(self.folder / "usage")
        except core.Unreadable as exc:
            self.refuse("I22", "usage", str(exc))
            names = []
        for path in names:
            if ".unreadable" in path.name and not path.name.endswith(_SEALED):
                self.refuse("I27" if path.name.startswith(("settle-", "credit-")) else "I22", f"usage/{path.name}",
                            "a damaged file that was set aside")
        self.months(names)
        queued = self.queued()
        fresh, ops = self.old_log(queued)
        for place, path, record in fresh:
            self.add(record, "I23", place, path)
        for operation, key, at, place, path in ops:
            self.undo(operation, key, at, "I23", place, path)
        for code, place, path, record in queued:
            operation = next((k for k in ("undo", "undo_failed") if k in record), None)
            if operation:
                self.undo(operation, str(record[operation]), record.get("at"), code, place, path)
            else:
                self.add(record, code, place, path)
        self.plan_files(names)
        self.credit_files(names)
        self.note_file()

    def rows(self):
        from ..bridge import settlement

        for key, (record, month, code, place, path) in self.entries.items():
            row = self.plans.get(key, (None, None))[1]
            if row is not None and row["state"] not in settlement.FINAL:
                continue    # an open deduction has no ledger row until it ends: the carried plan holds it
            values, reason = self.values(key, record, month, path)
            if reason:
                self.refuse(code, place, reason)
                continue
            yield core.Row("inventory.usage_entry", (self.serial, key), values)
        for key, (_, code, place, _path) in self.undone.items():
            if key not in self.entries:
                self.refuse(code, place, "an undo of an entry that is not there")

    def values(self, key: str, record: dict, month: str | None, path: Path) -> tuple[dict | None, str | None]:
        """The row of one entry, or why there is none."""
        usage = self.usage
        plan, row = self.plans.get(key, (None, None))
        values = _usage_values("bambu", self.serial, key, record)
        if values is None:
            return None, "a value the database cannot take"
        if record.get("at") is not None:
            at = usage._epoch(record["at"])
            if at is None:
                return None, "its time cannot be read"
            values["at"] = datetime.fromtimestamp(at, timezone.utc)
        if month is None:
            try:
                month = usage._entry_month(record) or _mtime(path).strftime("%Y-%m")     # no time: the file's
            except (ValueError, OverflowError, OSError):
                month = ""
        if not _MONTH.fullmatch(month):
            return None, "no month to list it under"
        values["month"] = month
        charged = values["spool_id"] is not None and (values["grams"] or 0) > 0
        if row is not None:
            state = row["state"]
            if (_problem(row.get("n"), "int", False) or _problem(plan.get("run"), "text", False)
                    or _problem(row.get("material"), "text", False) or _problem(row["attempt"], "int", True)
                    or _problem(row.get("used_before"), "float", False)):
                return None, "a value of its settlement the database cannot take"
            why = row.get("why", values["why"])
            earlier = values["earlier"] if values["earlier"] is not None else plan.get("earlier")
            if _problem(why, "text", False) or not _print_ids(earlier):
                return None, "a value of its settlement the database cannot take"
            values.update(why=why, earlier=earlier)
            values.update(print_row=row.get("n"), run=plan.get("run"), attempt=row["attempt"],
                          used_before=row.get("used_before"), event_published=row["published"],
                          event_material=row.get("material"))
        else:
            # A final entry without a plan: its plan went only after every event was out.
            if record.get("error") in self.refusals and charged:
                state = "refused"
            elif record.get("error") == usage.UNCERTAIN and charged:
                state = "uncertain"
            else:
                state = "confirmed" if usage._written(record) else "noted"
            values["event_published"] = state == "confirmed"
        if state != "noted" and not charged:
            return None, "a deduction without a spool or a weight"
        values["state"] = state
        if key in self.undone:
            at, _, _, undo_path = self.undone[key]
            when = usage._epoch(at)
            values["undone_at"] = (_mtime(undo_path) if when is None        # no time: the file's
                                   else datetime.fromtimestamp(when, timezone.utc))
        if key in self.credits:
            values["credit_state"] = self.credits[key][0]["state"]
        return values, None


def _carried(plan: dict) -> dict:
    """The plan as the converted Hub takes it up. Nothing is sent by itself after a conversion: a deduction that was
    due or on its way waits for the owner's answer, under the same entry id (so the same debit key) and attempt."""
    from ..bridge import settlement

    due = (settlement.PLANNED, settlement.SENDING)

    def taken_up(row: dict) -> dict:
        if row["state"] in due:
            return {**row, "state": settlement.UNCERTAIN}
        if row["state"] == settlement.CONFIRMED and not row["published"]:
            return {**row, "owed": True}        # its event is not out, and the import writes none
        return row

    return {**plan, "rows": [taken_up(row) for row in plan["rows"]]}


def _print_ids(value) -> bool:
    """None, or a list of print ids the database can take."""
    return value is None or isinstance(value, list) and all(isinstance(v, str) and _storable(v) for v in value)


def _usage_values(kind: str, printer: str, key: str, record: dict) -> dict | None:
    """Every column of inventory.usage_entry with what the record itself says; None when a value does not fit."""
    values = {"source_kind": kind, "printer_id": printer, "id": key, "month": None, "at": None, "started": None,
              "ended": None, "outcome": record.get("outcome"), "spool_id": record.get("spool_id"),
              "observe": record.get("observe", False), "print_row": None, "run": None, "state": "noted", "attempt": 0,
              "used_before": None, "event_published": False, "event_material": None, "undone_at": None,
              "credit_state": None,
              "why": record.get("why"), "earlier": record.get("earlier")}
    values.update({name: record.get(name) for name in (*_USAGE_TEXT, *_USAGE_FLOAT)})
    if any(_problem(values[n], "text", False) for n in _USAGE_TEXT) \
            or any(_problem(values[n], "float", False) for n in _USAGE_FLOAT) \
            or _problem(values["spool_id"], "int", False) or type(values["observe"]) is not bool \
            or _problem(values["why"], "text", False) or not _print_ids(values["earlier"]) \
            or values["outcome"] not in (None, "finished", "failed", "cancelled", "unknown"):
        return None
    for name in ("started", "ended"):
        when = record.get(name)
        if when is None:
            continue
        if _problem(when, "float", False):
            return None
        try:
            values[name] = datetime.fromtimestamp(when, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    return values


def _read_bambu(source: core.Source):
    for serial, folder in _printers(source):
        if serial is None:
            yield folder
            continue
        log = _Log(serial, folder)
        log.read()
        rows = list(log.rows())     # before the refusals: making a row may add one
        yield from log.refused
        yield from rows
        yield from log.kept


# ---------------------------------------------------------------- the Klipper usage log

def _klipper_record(element) -> dict:
    """An <entry> of usage.xml as the program reads it (`bridge.klipper.usage._read`): a number it cannot use is none,
    and an outcome it does not know is taken from the status."""
    from ..bridge.klipper import usage

    record = {name: element.get(name) for name in ("job", "file", "status")}
    for name, attribute in (("material", "material"), ("vendor", "vendor"), ("name", "name"),
                            ("color_hex", "color-hex"), ("printer_name", "printer-name"),
                            ("inventory_authority", "inventory_authority"), ("spool_registered", "spool_registered"),
                            ("price_currency", "price_currency"), ("price_source", "price_source")):
        record[name] = element.get(attribute) or None
    for name, attribute in (("started", "started"), ("ended", "ended"), ("filament_mm", "filament-mm"),
                            ("grams", "grams"), ("price_amount", "price_amount"),
                            ("price_weight_g", "price_weight_g")):
        record[name] = usage._num(element.get(attribute))
    spool = element.get("spool-id") or ""
    record["spool_id"] = int(spool) if spool.isascii() and spool.isdigit() else None
    outcome = element.get("outcome")
    record["outcome"] = outcome if outcome in usage._OUTCOMES else usage._outcome(element.get("status", ""))
    return record


def _read_klipper(source: core.Source):
    for serial, folder in _printers(source):
        if serial is None:      # the same folders: the Bambu reader has reported them
            continue
        path, place = folder / "usage.xml", f"printers/{serial}/usage.xml"
        try:
            data = core.read_bytes(path)
        except core.Unreadable as exc:
            yield core.Refused("I28", place, str(exc))
            continue
        if data is None:
            continue
        from defusedxml.ElementTree import fromstring

        try:
            root = fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
        except Exception:  # noqa: BLE001 - whatever the parser raises, the file is damaged
            root = None
        if root is None or root.tag != "usage":
            yield core.Refused("I28", place, "a damaged usage log")
            continue
        seen = {}       # entry id -> the attributes it had first
        for number, element in enumerate(root, 1):
            where = f"{place} entry {number}"
            key, record = element.get("id"), _klipper_record(element)
            values = _usage_values("moonraker", serial, key, record) if key else None
            if element.tag != "entry" or values is None:
                yield core.Refused("I28", where, "not an entry the database can take")
            elif values["ended"] is None:
                yield core.Refused("I28", where, "an entry without its end time")
            elif key in seen:
                if seen[key] != element.attrib:
                    yield core.Refused("I28", where, "another record with this entry id says otherwise")
            else:
                seen[key] = element.attrib
                values["month"] = values["ended"].strftime("%Y-%m")
                yield core.Row("inventory.usage_entry", (serial, key), values)


def _read_usage(source: core.Source):
    """Both printer families: one adapter, since they share the table."""
    yield from _read_bambu(source)
    yield from _read_klipper(source)


ADAPTERS: tuple[core.Adapter, ...] = (      # parents before children
    core.Adapter(("I01",), 1, ("inventory.vendor", "inventory.filament", "inventory.spool"), _read_inventory),
    core.Adapter(("I02",), 1, ("inventory.field", "inventory.setting"), _read_meta),
    core.Adapter(("I03",), 1, ("inventory.tare_v1", "inventory.rating_v1"), _read_observations),
    core.Adapter(("I05",), 1, ("ops.inventory_selection",), _read_identities, control=("ops.inventory_selection",)),
    core.Adapter(("I16", "I15"), 1, ("inventory.import_report",), _read_reports),
    core.Adapter(("I22", "I23", "I24", "I25", "I26", "I27", "I28"), 2,
                 ("inventory.usage_entry", "ops.hub_usage_state"), _read_usage),
)
