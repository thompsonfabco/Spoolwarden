"""The intake, printer, small-document, secret and connector stores (T06-1): S10 S12 S13 S14 S15 M03 M04 M05 M07 M08
M12 M16 M22 M26 M27 O17 C35 S08 S09 S26 C29.

Each row is what the PostgreSQL branch of the module that owns the store would have written. State files are chosen as
statexml chooses them (see `devices`), without the program's writes. Where a source holds no time and the column needs
one, the time of the file or folder is used, so the copies given to the conversion must keep their times. Nothing
expired is left out here: there is no clock, and the program sweeps what is old.

O43 (print-management/webhooks.key) has no adapter: it only opens the secrets of the file records, which the O42
adapter reads and seals again; in the database nothing reads it."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path

from . import core
from .devices import (BAD_FILE, BAD_RECORD, BAD_VALUE, TWICE, _at, _Bad, _place, _secret, _state, _storable)

MAX_SAVE = 4_000_000                                     # bytes: a save record, or the list of removed ones
HISTORY = "intake-history"                               # intake_history.HISTORY (that module needs defusedxml)
PENDING = "pending"                                      # intake_history.PENDING
RECORD_ID = re.compile(r"[0-9a-f]{12}")                  # intake_history.ID
READ_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")             # intake_history.READ_ID
PRINTER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")          # bridge.registry.SERIAL
PHOTO_NAME = re.compile(r"photo([0-9]{1,4})\.jpg")       # a kept photo; the group is its number
MAX_PHOTO = 3 * 1024 * 1024                              # the photo tables' limit
MAX_SMALL = 64 * 1024                                    # a small document or a one-line file
MAX_STATE = 64 << 20                                     # no other state file read here is larger
MAX_RENAME = 2 << 20                                     # bridge.registry._RENAME_MAX_BYTES
BIGINT = 2**63                                           # bigint columns hold values below this
ORDER_STAMP = "%Y-%m-%dT%H:%M:%SZ"                       # the form of an order's `imported_at`
TOKEN_KINDS = {"codes": "code", "access": "access", "refresh": "refresh", "used": "used"}  # state name: stored kind

UNKNOWN_FIELD = "holds a field that is not known"        # more than the program writes
NO_NOTE = "a folder without a readable record"           # its photos are not imported either
BAD_NOTE = "not a readable note: the read is kept without its hint"  # S13
BAD_PHOTO = "a photo number or size the database does not take"      # S13 S14 S15
BAD_PRINTER = "the folder name is not a printer id"      # M stores
CORRUPT = "not readable: imported as unreadable, as the program treats it"  # M07 M08 M12 M16 M22
BAD_SECRET = "not a secret this store holds"             # O17 S08 S09 S26


def _refuse(code: str, place: str, why: Exception | str) -> core.Refused:
    return core.Refused(code, place, str(why))


def _mtime(path: Path) -> datetime:
    """The time of a file or folder, for a source that holds none."""
    return datetime.fromtimestamp(core.mtime(path), timezone.utc)


def _value(value):
    """`value` when the database can hold it."""
    if not _storable(value):
        raise _Bad(BAD_VALUE)
    return value


def _folders(code: str, root: Path, label: str) -> Iterator[tuple[int, Path] | core.Refused]:
    """(position, folder) of every folder in `root`; a link or a folder that cannot be listed is refused."""
    try:
        found = core.entries(root)
    except core.Unreadable as error:
        yield _refuse(code, label, error)
        return
    for number, folder in enumerate(found, 1):
        if core.is_link(folder):
            yield _refuse(code, f"{label} folder number {number}", "a link instead of a folder")
        elif core.is_dir(folder):
            yield number, folder


def _photos(code: str, folder: Path, place: str, first: int) -> Iterator[tuple[int, bytes] | core.Refused]:
    """(number, bytes) of the photos in `folder`, in number order; numbers run from `first`, eight of them."""
    try:
        names = core.entries(folder)
    except core.Unreadable as error:
        yield _refuse(code, place, error)
        return
    numbered = sorted((int(m[1]), p.name, p) for p in names if (m := PHOTO_NAME.fullmatch(p.name)))
    for n, name, path in numbered:
        if not first <= n < first + 8:
            yield _refuse(code, f"{place} {name}", BAD_PHOTO)
            continue
        try:
            data = core.read_bytes(path, MAX_PHOTO)
        except core.Unreadable as error:
            yield _refuse(code, f"{place} {name}", error)
            continue
        if data is not None:
            yield n, data


def _form(code: str, path: Path, place: str, *, keep_version: bool = False):
    """What `_state` finds for `path`, then the Refused for a damaged XML form it passed over."""
    found = _state(path, keep_version=keep_version)
    notes = [_refuse(code, f"{place} {found.torn.name}", core.TORN)] if found and found.torn else []
    return found, notes


# ---- S10: reads.xml, or the reads.json an older release writes

def _read_stamps(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "reads.json"
    try:
        found = _state(path, kind=list)
    except core.Unreadable as error:
        yield _refuse("S10", path.name, error)
        return
    if found is None:
        return
    if found.torn:
        yield _refuse("S10", found.torn.name, core.TORN)
    items, holder = found
    tickets = set()
    for number, item in enumerate(items, 1):
        entry = {"t": item} if type(item) in (int, float) else item
        try:
            if not isinstance(entry, dict):
                raise _Bad(BAD_RECORD)
            if set(entry) - {"t", "ticket", "device"}:
                raise _Bad(UNKNOWN_FIELD)
            ticket, device = entry.get("ticket"), entry.get("device")
            if not all(v is None or isinstance(v, str) for v in (ticket, device)):
                raise _Bad(BAD_RECORD)
            if ticket is not None and ticket in tickets:
                raise _Bad(TWICE)
            values = {"taken_at": _at(entry.get("t")), "ticket_hash": _value(ticket),
                      "device": _value(device)}
        except _Bad as bad:
            yield _refuse("S10", f"{holder.name} entry number {number}", bad)
            continue
        tickets.add(ticket)
        yield core.Row("intake.read_stamp", (number,), values)


# ---- S12: orders.json

def _order(rec, holder: Path) -> dict:
    """The columns of one order line, as `orders_import._to_row` makes them."""
    from .. import orders_import
    if not isinstance(rec, dict):
        raise _Bad(BAD_RECORD)
    if set(rec) - {"date", "imported_at", *orders_import._COLUMNS}:
        raise _Bad(UNKNOWN_FIELD)
    stamped = "imported_at" in rec
    try:
        row = orders_import._to_row(rec if stamped else {**rec, "imported_at": _mtime(holder).strftime(ORDER_STAMP)})
    except (KeyError, TypeError, ValueError):
        raise _Bad(BAD_RECORD) from None
    texts = ("id", "ordered_on", "seller", "material", "color", "currency", "notes")
    if not (isinstance(row["id"], str) and row["id"]
            and all(row[k] is None or isinstance(row[k], str) for k in texts)
            and all(row[k] is None or type(row[k]) in (int, float) for k in ("weight_g", "price"))
            and type(row["qty"]) is int and -BIGINT <= row["qty"] < BIGINT
            and (row["spool_id"] is None or type(row["spool_id"]) is int and -BIGINT <= row["spool_id"] < BIGINT)):
        raise _Bad(BAD_RECORD)
    return _value(row)


def _read_orders(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "orders.json"
    try:
        data = core.read_json(path, MAX_STATE)
    except core.Unreadable as error:
        yield _refuse("S12", path.name, error)
        return
    if data is None:
        return
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        data = data["orders"]
    if not isinstance(data, list):
        yield _refuse("S12", path.name, BAD_FILE)
        return
    seen = set()
    for number, rec in enumerate(data, 1):
        try:
            row = _order(rec, path)
            if row["id"] in seen:
                raise _Bad(TWICE)
        except _Bad as bad:
            yield _refuse("S12", f"{path.name} order number {number}", bad)
            continue
        seen.add(row["id"])
        yield core.Row("intake.order_line", (row["id"],), row)


# ---- S13: failed reads of the Hub (state/failed) and of the web unit (web/failed)

def _note(folder: Path) -> tuple[dict, bool]:
    """(hint and tag of a kept read, whether a note that is there was passed over), as `intake._kept_meta`."""
    damaged = False
    for name in ("meta.xml", "meta.json"):
        try:
            raw = core.read_bytes(folder / name, MAX_SMALL)
            if raw is None:
                continue
            if name == "meta.xml":
                from ..profiles import statexml     # not at the top: it needs defusedxml
                try:
                    meta = statexml.loads(raw, "meta")
                except statexml.StateXmlError:
                    raise core.Unreadable(BAD_FILE) from None
            else:
                meta = json.loads(raw.decode("utf-8"))
        except (core.Unreadable, ValueError, RecursionError):
            damaged = True
            continue
        if isinstance(meta, dict):
            return meta, damaged
        damaged = True
    return {}, damaged


def _read_failed(source: core.Source) -> Iterator[core.Row | core.Refused]:
    # The web unit's own failed reads are listed, not imported: in the database only the Hub's are ever swept away.
    held = 0                        # they live 24 hours (D471.2): the report only counts them
    for item in _folders("S13", source.web / "failed", "web failed"):
        if isinstance(item, core.Refused):
            yield item
        else:
            held += 1
    if held:
        yield _refuse("S13", "web failed", f"failed reads the web unit keeps are not carried over: {held}")
    holder, label = "hub", "failed"
    for item in _folders("S13", source.state / "failed", label):
        if isinstance(item, core.Refused):
            yield item
            continue
        number, folder = item
        place = _place(label, "read", folder.name, number)
        meta, damaged = _note(folder)
        try:
            if not READ_ID.fullmatch(folder.name):
                raise _Bad("the folder name is not a read id")
            hint, tag = meta.get("hint") or "", meta.get("tag_uid")
            if not isinstance(hint, str) or not (tag is None or isinstance(tag, str)):
                raise _Bad(BAD_RECORD)
            values = {"holder": holder, "read_id": folder.name, "hint": _value(hint), "tag_uid": _value(tag),
                      "created_at": _mtime(folder)}
        except _Bad as bad:
            yield _refuse("S13", place, bad)
            continue
        if damaged:
            yield _refuse("S13", f"{place} note", BAD_NOTE)
        yield core.Row("intake.failed_read", (folder.name,), values)
        for photo in _photos("S13", folder, place, 0):
            if isinstance(photo, core.Refused):
                yield photo
                continue
            n, data = photo
            yield core.Row("intake.failed_read_photo", (folder.name, n),
                           {"holder": holder, "read_id": folder.name, "n": n, "jpeg": data})


# ---- S14: intake-history/pending/<read_id>

def _read_pending(source: core.Source) -> Iterator[core.Row | core.Refused]:
    for item in _folders("S14", source.state / HISTORY / PENDING, PENDING):
        if isinstance(item, core.Refused):
            yield item
            continue
        number, folder = item
        place = _place(PENDING, "read", folder.name, number)
        try:
            if not READ_ID.fullmatch(folder.name):
                raise _Bad("the folder name is not a read id")
            found, notes = _form("S14", folder / "read.json", place)
            if found is None:
                raise _Bad(NO_NOTE)
            values = {"read_id": folder.name, "body": _value(found[0]), "created_at": _mtime(folder)}
        except (core.Unreadable, _Bad) as bad:
            yield _refuse("S14", place, bad)
            continue
        yield from notes
        yield core.Row("intake.pending_read", (folder.name,), values)
        for photo in _photos("S14", folder, place, 1):
            if isinstance(photo, core.Refused):
                yield photo
                continue
            n, data = photo
            yield core.Row("intake.pending_read_photo", (folder.name, n),
                           {"read_id": folder.name, "n": n, "jpeg": data})


# ---- S15: intake-history/<id>

def _published(folder: Path) -> datetime:
    """When the record was listed: the `made` mark, else the folder's time, as `intake_history._ids_newest_first`."""
    mark = core.read_bytes(folder / "made", MAX_SMALL)
    if mark is None:
        return _mtime(folder)
    try:
        return _at(float(mark.decode("ascii") or 0))
    except (UnicodeDecodeError, ValueError):
        raise _Bad("the publication mark is not a time") from None


def _read_history(source: core.Source) -> Iterator[core.Row | core.Refused]:
    saves = set()
    for item in _folders("S15", source.state / HISTORY, HISTORY):
        if isinstance(item, core.Refused):
            yield item
            continue
        number, folder = item
        if folder.name == PENDING:
            continue
        place = _place(HISTORY, "record", folder.name, number)
        try:
            if not RECORD_ID.fullmatch(folder.name):
                raise _Bad("the folder name is not a record id (an unfinished record, perhaps)")
            found, notes = _form("S15", folder / "record.json", place, keep_version=True)
            if found is None:
                raise _Bad(NO_NOTE)
            rec = found[0]
            if rec.get("id") != folder.name:
                raise _Bad("the record's id is not its folder's name")
            version = rec.get("version") if type(rec.get("version")) is int else 0
            save = rec.get("save")
            if not (save is None or isinstance(save, str)) or not -2**31 <= version < 2**31:
                raise _Bad(BAD_RECORD)
            if save is not None and save in saves:
                raise _Bad(TWICE)
            values = {"record_id": folder.name, "published_at": _published(folder), "save_key": save,
                      "version": version, "body": _value({**rec, "version": version})}
        except (core.Unreadable, _Bad) as bad:
            yield _refuse("S15", place, bad)
            continue
        saves.add(save)
        yield from notes
        yield core.Row("intake.history_record", (folder.name,), values)
        for photo in _photos("S15", folder, place, 1):
            if isinstance(photo, core.Refused):
                yield photo
                continue
            n, data = photo
            yield core.Row("intake.history_photo", (folder.name, n), {"record_id": folder.name, "n": n, "jpeg": data})


# ---- M03 M04 M05 M08 M26 M27: one file for each printer, in state/printers/<serial>

def _per_printer(code: str, names: tuple[str, ...], rows: Callable) -> Callable:
    """The reader of a per-printer store: `rows(serial, folder, place)` for each folder that holds one of `names`."""
    def read(source: core.Source) -> Iterator[core.Row | core.Refused]:
        for item in _folders(code, source.state / "printers", "printers"):
            if isinstance(item, core.Refused):
                yield item
                continue
            number, folder = item
            if not any(core.exists(folder / name) for name in names):
                continue
            place = _place("printers", "printer", folder.name, number) + f" {names[0]}"
            if not PRINTER_ID.fullmatch(folder.name):
                yield _refuse(code, place, BAD_PRINTER)
                continue
            try:
                yield from rows(folder.name, folder, place)
            except (core.Unreadable, _Bad) as bad:
                yield _refuse(code, place, bad)
    return read


def _slot_map(serial: str, folder: Path, place: str):
    found, notes = _form("M03", folder / "slotmap.json", place)
    yield from notes
    if found is None:
        return
    data = found[0]
    slots, updated = data.get("slots", {}), data.get("updated")
    if not isinstance(slots, dict) or not (updated is None or type(updated) in (int, float)):
        raise _Bad(BAD_RECORD)
    yield core.Row("printer.slot_map", (serial,), {"serial": serial, "updated": _value(updated),
                                                   "doc": _value({**data, "slot_order": list(slots)})})


def _manual_offer(serial: str, folder: Path, place: str):
    raw = core.read_bytes(folder / "manual-map-offered", MAX_SMALL)
    if raw is None:
        return
    answer = raw.strip()
    if answer not in (b"yes", b"no"):
        raise _Bad("not an answer this store holds")
    yield core.Row("printer.manual_map_offer", (serial,), {"serial": serial, "share": answer == b"yes"})


def _mapping_status(serial: str, folder: Path, place: str):
    found, notes = _form("M05", folder / "mapping.json", place)
    yield from notes
    if found is None:
        return
    data, holder = found      # `saved_at`: what the file's time says
    yield core.Row("printer.mapping_status", (serial,),
                   {"serial": serial, "doc": _value({**data, "saved_at": core.mtime(holder)})})


def _snapshot(serial: str, folder: Path, place: str):
    """A snapshot that cannot be read is still a pending restore: it is imported as corrupt, and reported."""
    try:
        found, notes = _form("M08", folder / "slottest-snapshot.json", place)
        if found is None:
            return
        data, holder = found
        at, kind = data.get("at"), str(data.get("kind") or "")
        values = {"serial": serial, "corrupt": False, "kind": _value(kind),
                  "doc": _value({k: v for k, v in data.items() if k != "kind"}),
                  "saved_at": _at(at) if type(at) in (int, float) else _mtime(holder)}
    except (core.Unreadable, _Bad):
        there = [folder / n for n in ("slottest-snapshot.xml", "slottest-snapshot.json")]
        holder = next(p for p in there if core.exists(p))
        notes = [_refuse("M08", place, CORRUPT)]
        values = {"serial": serial, "corrupt": True, "kind": None, "doc": None,
                  "saved_at": datetime.fromtimestamp(core.mtime(holder), timezone.utc)}
    yield from notes
    yield core.Row("printer.slot_snapshot", (serial,), values)


def _xml(raw: bytes, tag: str):
    """The root element of a printer or state file that must be `<tag>`."""
    from ..bridge import xmlfile              # not at the top: it needs defusedxml
    try:
        root = xmlfile.fromstring(raw)
    except (SyntaxError, ValueError, LookupError):
        raise _Bad(BAD_FILE) from None
    if root.tag != tag:
        raise _Bad(BAD_FILE)
    return root


def _detection(serial: str, folder: Path, place: str):
    raw = core.read_bytes(folder / "detected.xml", MAX_SMALL)
    if raw is None:
        return
    root = _xml(raw, "detected")
    if not root.get("model"):
        raise _Bad(BAD_RECORD)
    yield core.Row("printer.klipper_detection", (serial,), {
        "serial": serial, "model_key": root.get("model"), "system_key": root.get("system", "single"),
        "verified": root.get("verified") == "true", "hostname": root.get("hostname", ""),
        "reasons": [(r.text or "") for r in root.findall("reason")]})


def _klipper_map(serial: str, folder: Path, place: str):
    raw = core.read_bytes(folder / "slot-map.xml", MAX_SMALL)
    if raw is None:
        return
    entries: dict[str, dict] = {}
    for number, el in enumerate(_xml(raw, "slot-map"), 1):
        label, printer = el.get("label", ""), el.get("printer", "")
        if el.tag != "slot" or not label or not printer or label in entries:
            yield _refuse("M27", f"{place} entry number {number}", BAD_RECORD)
            continue
        by = el.get("by")
        entries[label] = {"printer": printer, **({"by": by, "at": el.get("at") or ""} if by else {})}
    yield core.Row("printer.klipper_slot_map", (serial,), {"serial": serial, "entries": entries})


# ---- M07: printer-slot-rename.json

def _read_rename(source: core.Source) -> Iterator[core.Row | core.Refused]:
    """A damaged intent blocks renames in the program, so it is imported as unreadable, and reported."""
    name = "printer-slot-rename.json"
    try:
        doc = core.read_json(source.state / name, MAX_RENAME)
        if doc is None:
            return
        damaged = not isinstance(doc, dict) or not _storable(doc)
    except (core.Unreadable, RecursionError):
        damaged = True
    if damaged:
        yield _refuse("M07", name, CORRUPT)
    yield core.Row("printer.slot_rename_intent", (True,),
                   {"singleton": True, "doc": None if damaged else doc, "unreadable": damaged})


# ---- M12 M16 M22: the Hub's small documents, one row each in ops.hub_document

def _first_run(raw: bytes) -> tuple[dict, list[str]]:
    """(document, places of what is left out)."""
    from .. import firstrun                   # not at the top: it needs defusedxml
    root = _xml(raw, "firstrun")
    known = {"answered": firstrun.MARKS, "done": firstrun.DONE_STEPS}
    left = [f"element number {n}" for n, el in enumerate(root, 1) if el.get("what") not in known.get(el.tag, ())]
    return firstrun._to_doc(firstrun._from_xml(raw)), left


def _languages(raw: bytes) -> tuple[dict, list[str]]:
    root = _xml(raw, "language_state")
    hub = (root.get("hub") or "en").strip() or "en"
    removed = {c.strip() for c in (root.get("removed") or "").split(",")}
    return {"hub": hub, "removed": sorted(c for c in removed if c and c != "en")}, []


def _voice(raw: bytes) -> tuple[dict, list[str]]:
    from .. import voice_state                # not at the top: it needs defusedxml
    _xml(raw, "voice")
    got = voice_state._from_xml(raw)
    return {k: v for k, v in got.items() if v is not None}, [k for k, v in got.items() if v is None]


def _document(code: str, name: str, filename: str, parse: Callable) -> Callable:
    def read(source: core.Source) -> Iterator[core.Row | core.Refused]:
        try:
            raw = core.read_bytes(source.state / filename, MAX_SMALL)
            if raw is None:
                return
            doc, left = parse(raw)
            _value(doc)
        except (core.Unreadable, _Bad):
            yield _refuse(code, filename, CORRUPT)
            yield core.Row("ops.hub_document", (name,), {"name": name, "doc": None, "unreadable": True})
            return
        for what in left:
            yield _refuse(code, f"{filename} {what}", "not a value this store holds")
        yield core.Row("ops.hub_document", (name,), {"name": name, "doc": doc, "unreadable": False})
    return read


# ---- O17 (C35 is the same key) S08 S09 S26: one secret in one file

def _pem(text: str) -> bool:
    """Whether the text has the form of a private key in PEM. It is not opened."""
    found = re.fullmatch(r"-----BEGIN ((?:EC )?PRIVATE KEY)-----\s+([A-Za-z0-9+/=\s]+?)\s+-----END \1-----\s*", text)
    return found is not None and len("".join(found[2].split())) % 4 == 0


def _one_secret(code: str, place: Callable[[core.Source], Path], *, pem: bool = False) -> Callable:
    def read(source: core.Source) -> Iterator[core.Row | core.Refused]:
        path = place(source)
        try:
            raw = core.read_bytes(path, MAX_SMALL)
            if raw is None:
                return
            text = raw.decode("utf-8")
            value = text if pem else text.strip()
            if not value or not _storable(value) or (pem and not _pem(value)):
                raise _Bad(BAD_SECRET)
        except UnicodeDecodeError:
            yield _refuse(code, path.name, BAD_SECRET)
            return
        except (core.Unreadable, _Bad) as bad:
            yield _refuse(code, path.name, bad)
            return
        yield _secret(code, "", value)
    return read


# ---- C29: the web unit's oauth.xml, or the oauth.json of an older release

def _oauth_rows(kind: str, key: str, entry) -> list[core.Row]:
    """The rows of one client or token, as `repos.connector.change` writes them."""
    if not isinstance(entry, dict):
        raise _Bad(BAD_RECORD)
    _value([key, entry])
    if kind == "clients":
        secret = entry.get("client_secret")
        if not (secret is None or isinstance(secret, str)):
            raise _Bad(BAD_RECORD)
        metadata = {k: v for k, v in entry.items() if k != "client_secret"}
        rows = [core.Row("devices.connector_client", (key,), {"client_id": key, "metadata": metadata})]
        return rows + ([_secret("C29", key, secret)] if secret else [])
    if not isinstance(entry.get("client_id"), str):
        raise _Bad(BAD_RECORD)
    expires = entry.get("expires_at")
    return [core.Row("devices.connector_token", (key,), {
        "token_hash": key, "kind": TOKEN_KINDS[kind], "client_id": entry["client_id"],
        "expires_at": _at(expires) if expires else None, "body": entry})]


def _read_oauth(source: core.Source) -> Iterator[core.Row | core.Refused]:
    """A damaged oauth.xml yields nothing: the program never goes back to the JSON form then, which could bring back a
    sign-in revoked since."""
    path = source.web / "oauth.json"
    try:
        found = _state(path)
    except core.Unreadable as error:
        yield _refuse("C29", "oauth.xml", error)
        return
    if found is None:
        return
    if found.torn:
        yield _refuse("C29", found.torn.name, BAD_FILE)
        return
    data, holder = found
    for number, kind in enumerate(data, 1):
        if kind not in ("clients", *TOKEN_KINDS) and kind != "version":
            yield _refuse("C29", f"{holder.name} section number {number}", "a section the program does not keep")
    for kind in ("clients", *TOKEN_KINDS):
        section = data.get(kind, {})
        if not isinstance(section, dict):
            yield _refuse("C29", f"{holder.name} {kind}", BAD_RECORD)
            continue
        for number, (key, entry) in enumerate(section.items(), 1):
            try:
                rows = _oauth_rows(kind, key, entry)
            except _Bad as bad:
                yield _refuse("C29", f"{holder.name} {kind} number {number}", bad)
                continue
            yield from rows


# ---- I30: intake-saves/<key>.xml, so that a save from before the move is answered as before and makes no second spool

def _save_row(records, key: str, digest: str, spool_id: int, registered: str | None, uid: str = "",
              keep_sealed: bool = False, linked: bool = False, stamp: int = 0) -> core.Row:
    """One finished save as an intent. `spool_id` 0: it is not one spool with its tag, and `registered` says what it is."""
    return core.Row("inventory.save_intent", (records.IMPORTED, key), {
        "producer": records.IMPORTED, "save_id": key, "request_digest": digest, "dataset_generation": 0,
        "spool_id": spool_id, "spool_registered": registered, "pending_uid": uid, "keep_sealed": keep_sealed,
        "link_state": "linked" if linked else "conflict", "created_at": datetime.fromtimestamp(stamp, timezone.utc)})


def _ended(**facts) -> str:
    """What `save_intent` answers a repeat from, when the row is not one spool with its tag."""
    return json.dumps(facts, sort_keys=True, separators=(",", ":"))


def _read_saves(source: core.Source) -> Iterator[core.Row | core.Refused]:
    from ..inventory import save_records as records     # not at the top: it needs defusedxml

    folder = source.state / records.FOLDER
    try:
        names = [path.name for path in core.entries(folder)]
    except core.Unreadable as error:
        yield core.Refused("I30", records.FOLDER, str(error), stops=True)
        return
    recorded = set()                    # the keys of the saves that still have a record
    for name in names:
        if records.ASIDE_FILE.fullmatch(name):
            yield _refuse("I30", name, "a damaged record that was set aside: a repeat of its save is answered from its "
                                       "spools, without what became of its tag")
            continue
        match = records.FILE.fullmatch(name)
        if not match:
            continue    # tag reservations, the list of removed records and what a stopped write left
        recorded.add(match[1])
        try:
            rec = records._parse(core.read_bytes(folder / name, MAX_SAVE), match[1])
        except (core.Unreadable, ValueError) as error:
            why = str(error) if isinstance(error, core.Unreadable) else BAD_RECORD
            yield core.Refused("I30", name, why, stops=True)     # a station may repeat it
            continue
        if rec["phase"] != records.CLOSED:
            yield core.Refused("I30", name, "this save is not finished: let the Hub finish it, or give it up",
                               stops=True)
            continue
        rows, outcome = rec["rows"], rec["outcome"]
        if (len(rows) == 1 and rec["uid"] and rec["tag"] in ("linked", "refused")
                and outcome not in ("partly", "given up", "replaced")):
            yield _save_row(records, match[1], rec["digest"], rows[0]["id"], rows[0]["registered"], rec["uid"],
                            rec["keep_sealed"], rec["tag"] == "linked", rec["stamp"])
        else:
            yield _save_row(records, match[1], rec["digest"], 0, _ended(
                ended=outcome, authority=rec["authority"], rows=rows, total=rec["total"], refusal=rec["refusal"]),
                stamp=rec["stamp"])
    try:
        removed = {key.decode("ascii", "replace")
                   for key in (core.read_bytes(folder / records.FINISHED, MAX_SAVE) or b"").split()}
    except core.Unreadable as error:
        yield _refuse("I30", records.FINISHED, error)
        removed = set()
    for key in sorted(removed - recorded):
        if records.FILE.fullmatch(f"{key}.xml"):        # not a line that a stop cut off
            yield _save_row(records, key, "", 0, _ended(ended=records.REMOVED_RECORD))


ADAPTERS: tuple[core.Adapter, ...] = (  # parents before children inside each; none depends on another's rows
    core.Adapter(("I30",), 2, ("inventory.save_intent",), _read_saves),
    core.Adapter(("S10",), 1, ("intake.read_stamp",), _read_stamps),
    core.Adapter(("S12",), 1, ("intake.order_line",), _read_orders),
    core.Adapter(("S13",), 1, ("intake.failed_read", "intake.failed_read_photo"), _read_failed),
    core.Adapter(("S14",), 1, ("intake.pending_read", "intake.pending_read_photo"), _read_pending),
    core.Adapter(("S15",), 1, ("intake.history_record", "intake.history_photo"), _read_history),
    core.Adapter(("M03",), 1, ("printer.slot_map",), _per_printer("M03", ("slotmap.xml", "slotmap.json"), _slot_map)),
    core.Adapter(("M04",), 1, ("printer.manual_map_offer",),
                 _per_printer("M04", ("manual-map-offered",), _manual_offer)),
    core.Adapter(("M05",), 1, ("printer.mapping_status",),
                 _per_printer("M05", ("mapping.xml", "mapping.json"), _mapping_status)),
    core.Adapter(("M07",), 1, ("printer.slot_rename_intent",), _read_rename),
    core.Adapter(("M08",), 1, ("printer.slot_snapshot",),
                 _per_printer("M08", ("slottest-snapshot.xml", "slottest-snapshot.json"), _snapshot)),
    core.Adapter(("M26",), 1, ("printer.klipper_detection",), _per_printer("M26", ("detected.xml",), _detection)),
    core.Adapter(("M27",), 1, ("printer.klipper_slot_map",), _per_printer("M27", ("slot-map.xml",), _klipper_map)),
    core.Adapter(("M12",), 1, ("ops.hub_document",), _document("M12", "firstrun", "firstrun.xml", _first_run)),
    core.Adapter(("M16",), 1, ("ops.hub_document",), _document("M16", "languages", "languages.xml", _languages)),
    core.Adapter(("M22",), 1, ("ops.hub_document",), _document("M22", "voice", "voice.xml", _voice)),
    core.Adapter(("O17", "C35"), 1, ("ops.sealed_secret",),
                 _one_secret("O17", lambda s: s.web / "vapid.pem", pem=True)),
    core.Adapter(("S08",), 1, ("ops.sealed_secret",), _one_secret("S08", lambda s: s.etc / "anthropic_key")),
    core.Adapter(("S09",), 1, ("ops.sealed_secret",), _one_secret("S09", lambda s: s.etc / "local_intake_token")),
    core.Adapter(("S26",), 1, ("ops.sealed_secret",), _one_secret("S26", lambda s: s.etc / "github_token")),
    core.Adapter(("C29",), 1, ("devices.connector_client", "ops.sealed_secret", "devices.connector_token"),
                 _read_oauth),
)
