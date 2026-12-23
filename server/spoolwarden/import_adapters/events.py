"""Import adapters for the event store and the Hub's inventory side stores (T06-1): the event log (O01), the SIEM
cursor and chain starts (O04b), the chain head (O02, M11), the raised conditions (O03, M10), the client list (I06),
storage locations (I08), the follow queue (I18, I19), the per-inventory settings (M13-M15, M19-M21) and the last drill
result (E13a).

M10 (the conditions-stale marker) and M11 (the high-water mark) get no table of their own: the first is read by the
conditions adapter, the second raises the chain head's last id. A row is what the PostgreSQL branch of the program
writes; a record the database could not take as it is stored is refused, never cut or repaired. The one exception is a
long party id or name, which is shortened as the program's own import shortens it."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Container, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .. import config, event_kinds, inventory_api_clients, iso_time, storage
from ..events import schema
from ..events.sqlite_backend import EventStore
from . import core

VERSION = 1                                     # of the rows these adapters yield
PARTY_MAX = 1000                                # characters audit.event takes in a party id or name
VALUE_MAX = 4000                                # characters audit.event takes in one value
VALUES_MAX = 32                                 # values audit.event takes on one event
ERROR_MAX = 300                                 # characters audit.siem_target takes in last_error
MAX_BIGINT = 2**63 - 1                          # largest value of a bigint column
SMALL_FILE = 4096                               # no counter or marker file is larger
EVENT_START = re.compile(rb"<event(?=[\s/>])")  # where an event element begins in a month file
EVENT_END = b"</event>"                         # where it ends
HEADER = re.compile(rb"(<events\b[^>]*>)?\s*(</events>)?")  # all a month file holds before its first event
SEVERITY = re.compile(r"[a-z]{1,16}")           # audit.event.severity
VALUE_NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")  # audit.values_ok
HEX64 = re.compile(r"[0-9a-f]{64}")             # a hash or an evidence digest
CURRENCY_FILE = re.compile(r"cost-currency-([0-9a-f]{64})\.json")  # M21: the inventory's digest is in the name
OWNER_KINDS = frozenset({"audit.chain_merge", "audit.pruned", "audit.restored"})  # only the database writes these
SIEM_TARGETS = ("syslog", "webhook")            # audit.siem_target.target; the one file cursor goes to both
CHAIN_UNHELD = "names a chained event the month files do not hold"   # the refusal of a chain head past the files
STORE_FILES = frozenset({".lock", "next-id", "high-water", "conditions-stale", "conditions.xml", schema.CHAIN_FILE,
                         schema.PRUNE_FILE, "db-high.xml", "chain-start.xml", "siem-cursor.xml"})  # names in events/ that are accounted for


class _Bad(Exception):
    """A record that cannot be a row; the text is a fixed reason."""


def _storable(value):
    """`value` when the database can take all of it as text or json."""
    if isinstance(value, str):
        if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
            raise _Bad("a text holds a character the database cannot store")
    elif isinstance(value, dict):
        for key, item in value.items():
            _storable(key)
            _storable(item)
    elif isinstance(value, list):
        for item in value:
            _storable(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _Bad("a number is not finite")
    return value


def _whole(value, high: int = MAX_BIGINT) -> int:
    if type(value) is not int or not 0 <= value <= high:
        raise _Bad("a number field is missing or out of range")
    return value


def _digits(text) -> int:
    """A whole number stored as text."""
    try:
        return _whole(int(str(text).strip()))
    except ValueError:
        raise _Bad("a number field is not a number") from None


def _parse_xml(data: bytes) -> ET.Element:
    """One document; a DTD or an entity is refused."""
    import defusedxml.ElementTree as DET     # here so the module imports where the package is not installed
    return DET.fromstring(data)


def _xml(data: bytes, tag: str) -> ET.Element:
    try:
        root = _parse_xml(data)
    except (ET.ParseError, ValueError):
        raise _Bad("not valid XML") from None
    if root.tag != tag:
        raise _Bad("not the expected kind of file")
    return root


# ---------------------------------------------------------------- the event log

def _folder(source: core.Source) -> Path:
    return source.state / "events"


def _fields(el: ET.Element) -> dict:
    """The event of one element, checked against what audit.event and audit.condition take."""
    ev = schema._event(el)
    if ev is None:
        raise _Bad("a number in the event is not a number")
    if not 1 <= ev["id"] <= MAX_BIGINT:
        raise _Bad("the event id is out of range")
    ev["when"] = iso_time.parse_utc(ev["at"])
    if ev["when"] is None:
        raise _Bad("the event has no valid time")
    if not ev["kind"] or not SEVERITY.fullmatch(ev["severity"]):
        raise _Bad("the event kind or severity is not valid")
    for party in (ev["subject"], ev["actor"]):
        if not party["type"]:
            raise _Bad("a party has no type")
    data = ev["data"]
    if len(data) != len(el.findall("v")):
        raise _Bad("a value name appears twice")
    if len(data) > VALUES_MAX or any(not VALUE_NAME.fullmatch(n) or len(v) > VALUE_MAX for n, v in data.items()):
        raise _Bad("the values are more or longer than the database takes")
    if ev["condition"] and ev["condition"]["state"] not in ("raised", "cleared"):
        raise _Bad("the condition state is not valid")
    if ev.get("undo_of") is not None and not 0 <= ev["undo_of"] <= MAX_BIGINT:
        raise _Bad("the undone event id is out of range")
    _storable([ev["kind"], ev["subject"], ev["actor"], data, ev["condition"] or {}])
    return ev


def _check_chain(ev: dict, starts: dict[str, int]) -> None:
    """The rule of the program's own import: a hash is right, and only an old event of a late kind may lack one."""
    if ev["kind"] in OWNER_KINDS:
        raise _Bad("a kind only the database writes")
    if "entry_hash" not in ev:
        start = starts.get(ev["kind"])
        late = ev["kind"] in event_kinds.LATE_SECURITY_KINDS and start is not None and ev["id"] < start
        if event_kinds.is_security(ev["kind"]) and not late:
            raise _Bad("a security event without its chain hash")
        return
    if not HEX64.fullmatch(ev["prev_hash"]) or not HEX64.fullmatch(ev["entry_hash"]):
        raise _Bad("the chain hashes are not valid")
    if schema.chain_hash(ev["prev_hash"], schema.chain_payload(ev)) != ev["entry_hash"]:
        raise _Bad("the event fails its hash-chain check")


def _chain_starts(folder: Path) -> tuple[dict[str, int], list[tuple[str, str]]]:
    """{kind: first chained id} of chain-start.xml, and what of it is refused as (place, reason)."""
    out: dict[str, int] = {}
    refused: list[tuple[str, str]] = []
    try:
        data = core.read_bytes(folder / "chain-start.xml")
        if data is None:
            return out, refused
        for n, el in enumerate(_xml(data, "chain-start"), 1):
            try:
                name = _storable(el.get("name") or "")
                if el.tag != "kind" or not name:
                    raise _Bad("an entry without a kind")
                out[name] = _digits(el.get("from"))
            except _Bad as e:
                refused.append((f"chain-start.xml entry {n}", str(e)))
    except (core.Unreadable, _Bad) as e:
        refused.append(("chain-start.xml", str(e)))
    return out, refused


def _scan(source: core.Source) -> tuple[list[dict], list[tuple[str, str]], int]:
    """The month files: the events that can be rows, ordered by (id, time); what is refused as (place, reason); and
    the highest id seen. A second event with an id is kept in the list, so `core.run` reports it."""
    return _scan_folder(_folder(source))


@dataclass(frozen=True)
class FileTrail:
    """What shows whether the file store's retention left a gap before its events."""
    oldest: int                                 # the id of the oldest kept event
    first: int                                  # the id of the oldest kept chained event
    after: str                                  # the hash that event follows
    at: str                                     # its time, which its hash covers
    high_water: int                             # the high-water mark
    note: tuple[tuple[int, str, int], ...]      # the prune's note: (last chained id removed, its hash, keep_days)
    unchained: tuple[int, ...]                  # the ids of the kept events without a hash
    heads: frozenset[str] = frozenset()         # the database heads the switch off added to the note
    headless: bool = False                      # whether `db-high.xml` here is older than those heads
    chain: tuple[tuple[int, str, str], ...] = ()    # the chained events as (id, hash it follows, own hash)
    old_until: int = 0                          # a break in the files before an event up to this id is named

    def unexplained_start(self) -> bool:
        """For a database that holds no trail: the note has removals below the kept files, and neither one of them nor
        a database head in it is what the first chained event follows. Not so on a Hub with a database from before the
        switch off added the head: its note cannot say, so it counts as a note that does not speak."""
        said = {e[1] for e in self.note if e[0] < self.first}
        return bool(said) and self.after not in said and self.after not in self.heads and not self.headless


def chain_gaps(chain: Iterable[tuple[int, str, str]], heads: Container[str], unchained: Iterable[int] = (),
               before: tuple[int, str] | None = None, old_until: int = 0,
               removals: Iterable[tuple[int, str, int]] = ()) -> tuple[list[dict[str, str]], int]:
    """Which breaks in the file chain over `chain` (ascending, as `FileTrail.chain`) pass: the event follows a
    database head in the note (partition `events-head`), or it is an event up to `old_until` (`old_break_until`) that
    follows a break inside `chain` (partition `events-old`), or, inside `chain`, the event follows the hash of a
    removal in the note (`removals`, as `FileTrail.note`; partition `events-hole`). Returns the values of an
    `audit.pruned` record for each, and the id of the first event after a break that does not pass (0: none). `before`: (id, hash) of the database's
    newest chained event, where `chain` goes on from it; the step from it is no break inside the files."""
    records: list[dict[str, str]] = []
    kept_ids = sorted(unchained)
    prev = before
    in_files = False    # whether `prev` is an event of `chain`, not `before`
    removed_at = {entry_hash: (ident, keep) for ident, entry_hash, keep in removals}
    broken = 0
    for ident, after, entry_hash in chain:
        if prev is not None and after != prev[1]:
            first, last = prev[0] + 1, ident - 1
            kept = [i for i in kept_ids if first <= i <= last]
            removed = last - first + 1 - len(kept)
            old = in_files and ident <= old_until
            entry = removed_at.get(after) if in_files else None
            noted = entry is not None and first <= entry[0] <= last
            if removed <= 0 or (after not in heads and not old and not noted):
                broken = broken or ident
            else:
                partition = "events-head" if after in heads else "events-hole" if noted else "events-old"
                values = {"anchor_hash": after, "before_hash": prev[1], "below_id": str(last), "first_id": str(first),
                          "keep_days": str(max(entry[1], 30) if partition == "events-hole" else 0),
                          "partition": partition, "removed": str(removed)}
                if kept:
                    values["unchained"] = id_ranges(kept)
                records.append(values)
        prev, in_files = (ident, entry_hash), True
    return records, broken


def id_ranges(ids: list[int]) -> str:
    """Ascending ids as "8-10,12"."""
    spans: list[list[int]] = []
    for i in ids:
        if spans and i == spans[-1][1] + 1:
            spans[-1][1] = i
        else:
            spans.append([i, i])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


def mark_covers(high: int, first: int, kept: Iterable[int]) -> bool:
    """Whether the high-water mark `high` reaches the highest id below `first` that is really missing (`kept`: the ids
    below it that are there without a chain hash). With ids below `first` and none missing, nothing was removed that
    could account for what `first` follows."""
    if first <= 1:
        return True
    there, missing = set(kept), first - 1
    while missing in there:
        missing -= 1
    return 0 < missing <= high


def _prune_note(folder: Path) -> tuple[tuple[int, str, int], ...]:
    """The entries of `pruned.xml`; empty without the file. core.Unreadable or _Bad when it cannot be read."""
    data = core.read_bytes(folder / schema.PRUNE_FILE)
    if data is None:
        return ()
    out = []
    for el in _xml(data, "pruned").findall("removal"):
        entry_hash = el.get("hash", "")
        if not HEX64.fullmatch(entry_hash):
            raise _Bad("a hash is not a hash")
        out.append((_digits(el.get("id", "")), entry_hash, _digits(el.get("keep-days", ""))))
    database_heads(folder)     # an entry of either kind that is no entry refuses the note
    return tuple(out)


def database_heads(folder: Path) -> frozenset[str]:
    """The hashes of the database heads in `pruned.xml`; empty without the file. Raises as `_prune_note` does."""
    data = core.read_bytes(folder / schema.PRUNE_FILE)
    if data is None:
        return frozenset()
    out = set()
    for el in _xml(data, "pruned").findall("database"):
        _digits(el.get("id", ""))
        if not HEX64.fullmatch(el.get("hash", "")):
            raise _Bad("a hash is not a hash")
        out.add(el.get("hash", ""))
    return frozenset(out)


def note_heads(folder: Path) -> frozenset[str]:
    """`database_heads`, empty also for a note that cannot be read: such a note explains nothing."""
    try:
        return database_heads(folder)
    except (core.Unreadable, _Bad):
        return frozenset()


def _headless(folder: Path) -> bool:
    """Whether `db-high.xml` is older than the database heads: it was first written without the `heads` mark."""
    try:
        data = core.read_bytes(folder / "db-high.xml", SMALL_FILE)
        return data is not None and not _xml(data, "db-high").get("heads")
    except (core.Unreadable, _Bad):
        return False    # what cannot be read accounts for nothing


def old_break_until(folder: Path) -> int:
    """Up to which event id a break inside the files is older than the database heads, so that a switch off of an
    earlier version may have left it: the smallest id of a head in the note (ids only grow; no clock is asked). With
    no head in the note: every id on a Hub whose `db-high.xml` is older than heads, else none. A note that cannot be
    read gives none."""
    try:
        database_heads(folder)     # refuses a note with an entry that is none
        data = core.read_bytes(folder / schema.PRUNE_FILE)
        ids = [] if data is None else [_digits(el.get("id", "")) for el in _xml(data, "pruned").findall("database")]
    except (core.Unreadable, _Bad):
        return 0
    if ids:
        return min(ids)
    return MAX_BIGINT if _headless(folder) else 0


def file_trail(folder: Path) -> FileTrail | None:
    """The kept files' start beside the high-water mark and the prune's note. None without a chained event, or when
    anything of the month files or the note is refused: what could not be read may be older."""
    events, refused, _top = _scan_folder(folder)
    chained = [ev for ev in events if "entry_hash" in ev]
    if refused or not chained:
        return None
    try:
        high = _digits((core.read_bytes(folder / "high-water", SMALL_FILE) or b"0").decode("ascii", "replace"))
    except (core.Unreadable, _Bad):
        high = 0
    try:
        note, heads = _prune_note(folder), database_heads(folder)
    except (core.Unreadable, _Bad):
        return None     # a note that is there and cannot be read accounts for nothing
    first = chained[0]
    return FileTrail(events[0]["id"], first["id"], first["prev_hash"], first["at"], high, note,
                     tuple(ev["id"] for ev in events if "entry_hash" not in ev), heads, _headless(folder),
                     tuple((ev["id"], ev["prev_hash"], ev["entry_hash"]) for ev in chained), old_break_until(folder))


def _scan_folder(folder: Path) -> tuple[list[dict], list[tuple[str, str]], int]:
    events: list[dict] = []     # the events that can be rows
    refused: list[tuple[str, str]] = []
    top = 0
    try:
        files = [p for p in core.entries(folder) if schema._MONTH.match(p.name)]
    except core.Unreadable as e:
        return events, [("events", str(e))], top
    starts, _ = _chain_starts(folder)
    for path in files:
        try:
            data = core.read_bytes(path)
        except core.Unreadable as e:
            refused.append((path.name, str(e)))
            continue
        if data is None:
            continue
        marks = [m.start() for m in EVENT_START.finditer(data)]
        if not HEADER.fullmatch(data[:marks[0] if marks else len(data)].strip()):
            refused.append((f"{path.name} header", "content that is no event element"))
        for n, (begin, stop) in enumerate(zip(marks, marks[1:] + [len(data)]), 1):
            place = f"{path.name} event {n}"
            chunk = data[begin:stop]
            end = chunk.find(EVENT_END)
            if end < 0:
                refused.append((place, "a torn event element"))
                continue
            end += len(EVENT_END)
            if chunk[end:].strip() not in (b"", b"</events>"):
                refused.append((f"{path.name} after event {n}", "content that is no event element"))
            try:
                el = _parse_xml(chunk[:end])
                if (el.get("id") or "").isdigit():
                    top = max(top, min(int(el.get("id")), MAX_BIGINT))
                    place = f"{path.name} id {int(el.get('id'))}"
                ev = _fields(el)
                _check_chain(ev, starts)
                events.append(ev)
            except (ET.ParseError, ValueError):
                refused.append((place, "a damaged event element"))
            except _Bad as e:
                refused.append((place, str(e)))
    events.sort(key=lambda ev: (ev["id"], ev["at"]))
    return events, refused, top


def _refused(code: str, found: list[tuple[str, str]]) -> Iterator[core.Refused]:
    for place, reason in found:
        yield core.Refused(code, place, reason)


def _party_text(text: str) -> str:
    """A party id or name as audit.event takes it: shortened as `enterprise.store.repos.events` does for the program's
    own import of the file events. The chain hash stays the one of the full text, as there."""
    return text if len(text) <= PARTY_MAX else text[:PARTY_MAX - 3] + "..."


def _event_values(ev: dict) -> dict:
    """The party and value columns audit.event and audit.condition share."""
    return {"subject_type": ev["subject"]["type"], "subject_id": _party_text(ev["subject"]["id"]),
            "subject_name": _party_text(ev["subject"]["name"]), "actor_type": ev["actor"]["type"],
            "actor_id": _party_text(ev["actor"]["id"]), "actor_name": _party_text(ev["actor"]["name"]),
            "value_names": list(ev["data"]),
            "value_values": list(ev["data"].values())}


def _read_events(source: core.Source) -> Iterator[core.Row | core.Refused]:
    events, refused, _top = _scan(source)
    yield from _refused("O01", refused)
    for ev in events:
        chained = "entry_hash" in ev
        cond = ev["condition"]
        yield core.Row("audit.event", (ev["id"],), {
            "id": ev["id"], "stored_at": ev["when"], "at": ev["when"], "kind": ev["kind"], "severity": ev["severity"],
            **_event_values(ev), "actor_user_id": None, "condition_key": cond["key"] if cond else None,
            "condition_state": cond["state"] if cond else None, "undo_of": ev.get("undo_of"), "security": chained,
            "chain_version": 1, "prev_hash": bytes.fromhex(ev["prev_hash"]) if chained else None,
            "hash": bytes.fromhex(ev["entry_hash"]) if chained else None})


# ---------------------------------------------------------------- notes, chain head, conditions

def _read_notes(source: core.Source) -> Iterator[core.Row | core.Refused]:
    folder = _folder(source)
    try:
        names = [p.name for p in core.entries(folder)]
    except core.Unreadable as e:
        yield core.Refused("O04b", "events", str(e))
        return
    for name in names:
        if name not in STORE_FILES and not schema._MONTH.match(name) and not name.endswith(".tmp"):
            yield core.Refused("O04b", name, "a file of the event store that no adapter reads")
    starts, refused = _chain_starts(folder)
    yield from _refused("O04b", refused)
    for kind, first in sorted(starts.items()):
        yield core.Row("audit.chain_start", (kind,), {"kind": kind, "from_id": first})
    try:
        data = core.read_bytes(folder / "siem-cursor.xml")
        if data is None:
            return
        a = _xml(data, "siem-cursor").attrib
        number = {name: _digits(a.get(name, "0")) for name in ("failures", "gaps", "anchored", "anchor-event",
                                                               "stuck", "stuck-n")}
        last = _digits(a.get("last"))
        error = _storable(a.get("error", "").replace("\r", " ").replace("\n", " "))
        if len(error) > ERROR_MAX:
            raise _Bad("the error text is longer than the database takes")
        if max(number["failures"], number["gaps"], number["stuck-n"]) >= 2**31:
            raise _Bad("a number field is missing or out of range")
    except (core.Unreadable, _Bad) as e:
        yield core.Refused("O04b", "siem-cursor.xml", str(e))
        return
    for target in SIEM_TARGETS:
        if source.siem_targets is not None and target not in source.siem_targets:
            continue    # a row for a target that is not configured would later send old events again
        yield core.Row("audit.siem_target", (target,), {
            "target": target, "last_id": last, "failures": number["failures"], "gaps": number["gaps"],
            "anchored_at": None, "anchored_id": number["anchored"] or None,
            "anchor_event_id": number["anchor-event"] or None, "retry_at": None, "stuck_id": number["stuck"] or None,
            "stuck_n": number["stuck-n"], "last_error": error})


def _conditions_file(folder: Path) -> tuple[dict[str, dict], list[tuple[str, str]]]:
    """{key: event} of conditions.xml, and what of it is refused."""
    out: dict[str, dict] = {}
    refused: list[tuple[str, str]] = []
    try:
        data = core.read_bytes(folder / "conditions.xml")
        if data is None:
            return out, refused
        for n, el in enumerate(_xml(data, "conditions"), 1):
            try:
                if el.tag != "event":
                    raise _Bad("content that is no event element")
                ev = _fields(el)
                if not ev["condition"] or ev["condition"]["state"] != "raised":
                    raise _Bad("an event that raises no condition")
                if ev["condition"]["key"] in out:
                    raise _Bad("a second record with this key")
                out[ev["condition"]["key"]] = ev
            except _Bad as e:
                refused.append((f"conditions.xml event {n}", str(e)))
    except (core.Unreadable, _Bad) as e:
        refused.append(("conditions.xml", str(e)))
    return out, refused


def last_event_id(source: core.Source) -> int:
    """The newest event number of the import, where later events continue from; 0 when there is no event log."""
    for item in _read_head(source):
        if isinstance(item, core.Row):
            return item.values["last_id"]
    return 0


def names_database_head(connection, source: core.Source, refused: core.Refused) -> bool:
    """Whether `refused` is only about `chain-head.xml` naming the database's own newest chained event (the switch off
    carried it there, and no file event followed): nothing is missing and the owner is not asked."""
    if (refused.place, refused.reason) != (schema.CHAIN_FILE, CHAIN_UNHELD):
        return False
    try:
        el = _xml(core.read_bytes(_folder(source) / schema.CHAIN_FILE, SMALL_FILE), "chain")
        named = (_digits(el.get("id")), el.get("hash", ""))
    except (core.Unreadable, _Bad, TypeError):
        return False
    row = connection.execute("SELECT chain_id, chain_hash FROM audit.chain_head").fetchone()
    return row is not None and named == (int(row[0]), bytes(row[1]).hex())


def _read_head(source: core.Source) -> Iterator[core.Row | core.Refused]:
    folder = _folder(source)
    events, _refusals, top = _scan(source)          # the month files' refusals are reported by O01
    conditions, _ = _conditions_file(folder)        # and these by O03
    numbers: dict[str, int] = {}
    present = bool(top or events or conditions)
    for name, code in (("next-id", "O02"), ("high-water", "M11")):
        try:
            data = core.read_bytes(folder / name, SMALL_FILE)
            if data is None:
                continue
            present = True
            numbers[name] = _digits(data.decode("ascii", "replace"))
        except (core.Unreadable, _Bad) as e:
            yield core.Refused(code, name, str(e))
    try:
        _prune_note(folder)
    except (core.Unreadable, _Bad) as e:
        yield core.Refused("M11", schema.PRUNE_FILE, str(e))
    high = numbers.get("high-water", 0)
    last = max(numbers.get("next-id", 1) - 1, high, top, *(ev["id"] for ev in conditions.values()), 0)
    chained = [ev for ev in events if "entry_hash" in ev]
    newest = chained[-1] if chained else None
    try:
        data = core.read_bytes(folder / schema.CHAIN_FILE, SMALL_FILE)
        if data is not None:
            named = _digits(_xml(data, "chain").get("id"))
            if named > (newest["id"] if newest else 0):
                yield core.Refused("O02", schema.CHAIN_FILE, CHAIN_UNHELD)
    except (core.Unreadable, _Bad) as e:
        yield core.Refused("O02", schema.CHAIN_FILE, str(e))
    if not present:
        return
    below, anchor = 0, None
    covered = bool(chained) and mark_covers(high, chained[0]["id"],
                                             (ev["id"] for ev in events if ev["id"] < chained[0]["id"]))
    if chained and chained[0]["prev_hash"] != schema.ZERO_HASH and covered:
        below, anchor = chained[0]["id"] - 1, bytes.fromhex(chained[0]["prev_hash"])
        if not below:
            anchor = None
    elif chained and chained[0]["prev_hash"] != schema.ZERO_HASH:     # the program's import only logs a warning
        yield core.Refused("O02", f"events id {chained[0]['id']}",
                           "the chain starts after a hash no high-water mark accounts for: not recorded as a prune")
    yield core.Row("audit.chain_head", (True,), {
        "singleton": True, "last_id": last, "chain_id": newest["id"] if newest else 0,
        "chain_hash": bytes.fromhex(newest["entry_hash"] if newest else schema.ZERO_HASH),
        "pruned_below": below, "pruned_anchor_hash": anchor})


def _read_conditions(source: core.Source) -> Iterator[core.Row | core.Refused]:
    folder = _folder(source)
    conditions, refused = _conditions_file(folder)
    yield from _refused("O03", refused)
    try:
        marker = core.read_bytes(folder / "conditions-stale", SMALL_FILE)
    except core.Unreadable as e:
        yield core.Refused("M10", "conditions-stale", str(e))
        marker = None
    if marker is not None:                  # conditions.xml missed events: replayed as the store itself repairs it
        try:
            first = int(marker.decode("ascii").strip())
        except ValueError:
            first = 0
        seen = set()
        for ev in _scan(source)[0]:
            if ev["id"] >= first and ev["id"] not in seen:
                seen.add(ev["id"])
                if ev["condition"]:
                    EventStore._apply(conditions, ev)
    for key, ev in sorted(conditions.items(), key=lambda item: (item[1]["id"], item[0])):
        yield core.Row("audit.condition", (key,), {
            "key": key, "state": "raised", "event_id": ev["id"], "event_at": ev["when"], "event_kind": ev["kind"],
            "event_severity": ev["severity"], **_event_values(ev)})


# ---------------------------------------------------------------- the client list, storage, the follow queue

def _read_clients(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.etc / inventory_api_clients.FILE_NAME
    try:
        data = core.read_bytes(path, inventory_api_clients.MAX_BYTES)
        if data is None:
            return
        found = inventory_api_clients.parse(data)          # all or nothing, as the program reads it
    except core.Unreadable as e:
        yield core.Refused("I06", path.name, str(e))
        return
    except inventory_api_clients.ClientsError:
        yield core.Refused("I06", path.name, "not a valid client list")
        return
    yield core.Row("ops.api_client_list", (True,), {"singleton": True, "bind": found.bind, "clients": [
        {"address": c.address, "name": c.name, "role": c.role} for c in found.clients]})


def _read_storage(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.state / "storage.xml"
    kept = path.with_name(path.name + ".unreadable")       # the copy the program set aside; the row carries it
    document: dict = {}
    try:
        data = core.read_bytes(path)
        if data is not None:
            text = data.decode("utf-8")
            storage.from_xml(text)
            document["xml"] = _storable(text)
    except core.Unreadable as e:
        yield core.Refused("I08", path.name, str(e), stops=True)
    except (UnicodeDecodeError, storage.StorageError, _Bad):
        yield core.Refused("I08", path.name, "not a readable storage list", stops=True)
    try:
        data = core.read_bytes(kept)
        if data is not None:
            if "xml" not in document:
                raise _Bad("a set-aside copy without a readable list")
            document["unreadable"] = _storable(data.decode("utf-8"))
    except (core.Unreadable, _Bad) as e:
        yield core.Refused("I08", kept.name, str(e))
    except UnicodeDecodeError:
        yield core.Refused("I08", kept.name, "not UTF-8 text")
    if document:
        yield core.Row("ops.storage_layout", (True,), {"singleton": True, "document": document})


def _read_follows(source: core.Source) -> Iterator[core.Row | core.Refused]:
    backups = source.backups or config.paths().backups
    number, batch = 0, None
    for code, name in (("I19", "klipper-follow-queue.work"), ("I18", "klipper-follow-queue")):
        try:
            data = core.read_bytes(backups / name, 64 * 1024)
        except core.Unreadable as e:
            yield core.Refused(code, name, str(e))
            continue
        if data is None:
            continue
        found = []
        for n, line in enumerate(data.split(b"\n"), 1):
            if not line.strip():
                continue
            try:
                change, _, pid = line.rstrip(b"\r").decode("utf-8").partition(" ")
                if change not in ("add", "remove") or not pid or len(pid) > 128:
                    raise _Bad("not a queued change")
                found.append((change, _storable(pid)))
            except UnicodeDecodeError:
                yield core.Refused(code, f"{name} line {n}", "not UTF-8 text")
            except _Bad as e:
                yield core.Refused(code, f"{name} line {n}", str(e))
        if code == "I19" and found:
            batch = len(found)              # the batch is numbered by its last row, as the program claims one
        for change, pid in found:
            number += 1
            yield core.Row("ops.follow_queue", (number,), {
                "id": number, "change": change, "printer_id": pid, "batch_id": batch if code == "I19" else None})


# ---------------------------------------------------------------- settings kept for each inventory

def _by_authority(source: core.Source, code: str, name: str) -> Iterator[tuple[str, object] | core.Refused]:
    """The (inventory, value) pairs of a JSON file keyed by inventory, sorted."""
    try:
        found = core.read_json(source.state / name)
    except core.Unreadable as e:
        yield core.Refused(code, name, str(e))
        return
    if found is None:
        return
    if not isinstance(found, dict):
        yield core.Refused(code, name, "not a map of inventories")
        return
    yield from sorted(found.items())


def _documents(source: core.Source, code: str, name: str, table: str, part: str, kind: type):
    for n, item in enumerate(_by_authority(source, code, name), 1):
        if isinstance(item, core.Refused):
            yield item
            continue
        authority, document = item
        try:
            _storable([authority, document])
            if not isinstance(document, dict) or not isinstance(document.get(part), kind):
                raise _Bad("not a document of this store")
            revision = _whole(document.get("revision"))
        except _Bad as e:
            yield core.Refused(code, f"{name} inventory {n}", str(e))
            continue
        yield core.Row(table, (authority,), {"authority": authority, "revision": revision, "document": document})


def _read_equivalence(source: core.Source) -> Iterator[core.Row | core.Refused]:
    yield from _documents(source, "M13", "inventory-equivalence.json", "ops.equivalence_policy", "groups", dict)


def _read_recalls(source: core.Source) -> Iterator[core.Row | core.Refused]:
    yield from _documents(source, "M14", "inventory-recalls.json", "ops.recall_list", "rules", list)


def _read_shopping(source: core.Source) -> Iterator[core.Row | core.Refused]:
    from .. import shopping_list              # here: it loads the XML reader package
    name = "shopping-list.json"
    for n, item in enumerate(_by_authority(source, "M20", name), 1):
        if isinstance(item, core.Refused):
            yield item
            continue
        authority, entries = item
        if not isinstance(entries, dict):
            yield core.Refused("M20", f"{name} inventory {n}", "not a map of filaments")
            continue
        for m, (filament, data) in enumerate(sorted(entries.items()), 1):
            try:
                _storable([authority, filament, data])
                if not isinstance(data, dict) or data.get("unit") not in ("spools", "g"):
                    raise _Bad("not a shopping policy")
                for field in ("target", "pending", "quantity"):
                    shopping_list._quantity(data.get(field), data["unit"])
                revision = _whole(data.get("revision"))
            except (ValueError, _Bad):
                yield core.Refused("M20", f"{name} inventory {n} entry {m}", "not a shopping policy")
                continue
            yield core.Row("ops.shopping_policy", (authority, filament), {
                "authority": authority, "filament_id": filament, "data": data, "revision": revision})


def _read_currency(source: core.Source) -> Iterator[core.Row | core.Refused]:
    from .. import usage_cost                 # here: it loads the XML reader package
    try:
        files = core.entries(source.state)
    except core.Unreadable as e:
        yield core.Refused("M21", "state", str(e))
        return
    for path in files:
        match = CURRENCY_FILE.fullmatch(path.name)
        if not match:
            continue
        try:
            data = core.read_json(path, SMALL_FILE)
            if data is None:
                continue
            value = data.get("currency") if isinstance(data, dict) else None
            if not isinstance(data, dict) or data.get("version") != 1 or value != "" and not usage_cost.currency(value):
                raise _Bad("not a currency setting of this version")
        except (core.Unreadable, _Bad) as e:
            yield core.Refused("M21", path.name, str(e))
            continue
        yield core.Row("ops.price_currency", (match[1],), {"authority_sha256": match[1], "currency": value})


def _sqlite_rows(path: Path, table: str, query: str) -> list[tuple]:
    """The rows of one table, read without a lock or a journal. An unfinished write beside the database is refused,
    since such a read would not see it."""
    if core.read_bytes(path) is None:
        return []
    if core.journal_beside(path, ("-journal", "-wal")):
        raise core.Unreadable("an unfinished write beside the database")
    try:
        with core.database_file(path) as file, closing(
                sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return []
            return db.execute(query).fetchall()
    except sqlite3.Error:
        raise core.Unreadable("not a readable database") from None


def _read_acknowledged(source: core.Source) -> Iterator[core.Row | core.Refused]:
    name = "inventory-health.sqlite3"
    try:
        rows = _sqlite_rows(source.state / name, "acknowledged",
                            "SELECT authority, evidence FROM acknowledged ORDER BY authority, evidence")
    except core.Unreadable as e:
        yield core.Refused("M15", name, str(e))
        return
    for n, (authority, evidence) in enumerate(rows, 1):
        try:
            if not isinstance(authority, str) or not isinstance(evidence, str) or not HEX64.fullmatch(evidence):
                raise _Bad("not an acknowledged finding")
            _storable(authority)
        except _Bad as e:
            yield core.Refused("M15", f"{name} row {n}", str(e))
            continue
        yield core.Row("ops.health_acknowledged", (authority, evidence),
                       {"authority": authority, "evidence": evidence})


def _read_preferences(source: core.Source) -> Iterator[core.Row | core.Refused]:
    name = "inventory-preferences.sqlite3"
    try:
        rows = _sqlite_rows(source.state / name, "preferences",
                            "SELECT scope, authority, data FROM preferences ORDER BY scope, authority")
    except core.Unreadable as e:
        yield core.Refused("M19", name, str(e))
        return
    for n, (scope, authority, text) in enumerate(rows, 1):
        try:
            if not isinstance(scope, str) or not isinstance(authority, str) or not isinstance(text, str):
                raise _Bad("not a preference record")
            data = json.loads(text)
            _storable([scope, authority, data])
            if (not isinstance(data, dict) or not isinstance(data.get("favorites"), list)
                    or not isinstance(data.get("searches"), dict)):
                raise _Bad("not a preference record")
        except (ValueError, _Bad):
            yield core.Refused("M19", f"{name} row {n}", "not a preference record")
            continue
        yield core.Row("ops.inventory_preference", (scope, authority),
                       {"scope": scope, "authority": authority, "data": data})


# ---------------------------------------------------------------- the last drill result

def _read_drill(source: core.Source) -> Iterator[core.Row | core.Refused]:
    path = source.etc / "enterprise" / "last-drill.xml"
    try:
        data = core.read_bytes(path)
        if data is None:
            return
        el = _xml(data, "enterprise-drill")
        at = iso_time.parse_utc(el.get("at"))
        if el.get("ok") not in ("true", "false") or at is None:
            raise _Bad("the outcome or time is not valid")
        try:
            duration = float(el.get("duration_s", ""))
        except ValueError:
            raise _Bad("a number field is not a number") from None
        failures = _digits(el.get("failures_in_a_row"))
        if not math.isfinite(duration) or failures >= 2**31:
            raise _Bad("a number field is missing or out of range")
        removed = {}
        for item in el.iterfind("removed-by-never-wider/table"):
            name = item.get("name")
            if not name or name in removed:
                raise _Bad("a removed-grant entry is not valid")
            removed[name] = _digits(item.get("count"))
        values = {"singleton": True, "ok": el.get("ok") == "true", "at": at, "duration_s": duration,
                  "failures_in_a_row": failures, "reason": _storable(el.get("reason", "")),
                  "removed_by_never_wider": _storable(removed)}
    except (core.Unreadable, _Bad) as e:
        yield core.Refused("E13a", path.name, str(e))
        return
    yield core.Row("ops.drill_result", (True,), values)


def _adapter(codes: tuple[str, ...], table: str | tuple[str, ...], read, control: tuple[str, ...] = ()) -> core.Adapter:
    return core.Adapter(codes, VERSION, (table,) if isinstance(table, str) else table, read, control)


ADAPTERS: tuple[core.Adapter, ...] = (  # dependency order: events, what is derived from them, then the side stores
    _adapter(("O01",), "audit.event", _read_events),
    _adapter(("O04b",), ("audit.chain_start", "audit.siem_target"), _read_notes),
    _adapter(("O02", "M11"), "audit.chain_head", _read_head, ("audit.chain_head",)),  # its row is seeded
    _adapter(("O03", "M10"), "audit.condition", _read_conditions),
    _adapter(("I06",), "ops.api_client_list", _read_clients),
    _adapter(("I08",), "ops.storage_layout", _read_storage),
    _adapter(("I18", "I19"), "ops.follow_queue", _read_follows),
    _adapter(("M13",), "ops.equivalence_policy", _read_equivalence),
    _adapter(("M14",), "ops.recall_list", _read_recalls),
    _adapter(("M15",), "ops.health_acknowledged", _read_acknowledged),
    _adapter(("M19",), "ops.inventory_preference", _read_preferences),
    _adapter(("M20",), "ops.shopping_policy", _read_shopping),
    _adapter(("M21",), "ops.price_currency", _read_currency),
    _adapter(("E13a",), "ops.drill_result", _read_drill),
)
