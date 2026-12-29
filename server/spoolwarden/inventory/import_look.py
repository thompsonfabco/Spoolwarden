"""T06-5b: an independent look at the imported data, before the point of no return.

The validation (conversion_validate) compares source and target through the import adapters, so a record an adapter
misreads passes it. This look asks the same questions twice through the program's own readers, the functions the Hub
and the inventory service answer with: once of the file stores, as LEGACY_SPLIT reads them, and once of the imported
database, as ENTERPRISE_PG will read it. It never uses the adapters (inventory/import_rows.py, import_adapters/).

It runs under the freeze, holding the transition lock, and reads only: the readers see a private copy of the
snapshot (some of them take a lock file or move a JSON form to XML on the way), the snapshot is checked unchanged
afterwards, and the database session is read only. A difference names the question, the record, the field and both
values (a secret: only "differs"). A reader that fails, or a database that does not answer, is a failure (LookFailed),
never "empty" or "equal".

The readers choose their store by the mode record and find their files by the settings folders. For the length of the
look, in this single root process, the mode they read and the folders they are given are those of the side asked
(`_program`); everything is put back when it ends."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import look_left_out as left_out, look_replay
from .look_copy import copy_tree as _copy, fingerprint as _fingerprint

FILES = "files"             # the side of the file stores (the snapshot)
DATABASE = "database"       # the side of the imported database
SECRET = "differs"          # all a report shows of a secret that is not the same
NONE = "(none)"             # a record or field one side does not have
REPORT = "look.json"        # the look's differences, in the run's folder
SHOWN = 20                  # differences listed in the refusal itself; the report has all
VALUE_MAX = 200             # characters of one value in a report
FLOAT_TOLERANCE = 1e-6      # two floats closer than this are equal (a time kept as microseconds)
_ENV = {"etc": "SPOOLWARDEN_ETC", "state": "SPOOLWARDEN_STATE", "web": "SPOOLWARDEN_WEB_STATE",
        "backups": "SPOOLWARDEN_BACKUPS"}   # source folder -> the variable config.paths() finds it by
_SWAP = threading.Lock()    # one look at a time changes what the readers see


class LookFailed(Exception):
    """A question could not be answered: a reader failed, or the database did not answer."""

    def __init__(self, question: str, reason: str):
        super().__init__(f"{question}: {reason}")
        self.question = question    # the question that could not be answered
        self.reason = reason        # what went wrong, without stored values


@dataclass(frozen=True)
class Difference:
    question: str       # what was asked, e.g. "spools"
    record: str         # which record, e.g. "spool 5"
    field: str          # which field of it ("" for the whole record)
    source: str         # the file stores' answer (SECRET for a secret)
    target: str         # the database's answer (SECRET for a secret)


@dataclass
class Report:
    asked: list[str]                                            # the questions asked, in order
    differences: list[Difference] = field(default_factory=list)  # every difference found
    left_out: list[Difference] = field(default_factory=list)     # missing records an accepted refusal names

    @property
    def ok(self) -> bool:
        return not self.differences


@dataclass
class Side:
    """What one side's questions are asked of."""
    kind: str                           # FILES or DATABASE
    source: Any = None                  # FILES: the readers' copy of the snapshot
    connection: Any = None              # DATABASE: the owner's connection
    tx: Any = None                      # DATABASE: the open read-only Tx of the question being asked
    run_id: str | None = None           # DATABASE: the run whose waiting rows count as imported
    notes: dict = field(default_factory=dict)   # what the file side found that the database side needs (event ids)


@dataclass(frozen=True)
class Question:
    name: str                                   # shown in a difference
    ask: Callable[[Side], dict]                 # record -> its answer, on either side
    secrets: frozenset[str] = frozenset()       # field names whose values are never shown
    all_secret: bool = False                    # every value is a secret


# ---------------------------------------------------------------- what the readers see

@contextlib.contextmanager
def _program(mode: str, side: Side) -> Iterator[None]:
    """The readers read as in `mode`: from the copy's folders (FILES) or through the side's transaction (DATABASE)."""
    from .. import datastore_mode as dm, moved_store

    state = dm.ModeState(mode)

    @contextlib.contextmanager
    def read(process: str | None = None):
        if side.tx is None:
            raise LookFailed("store", "a file-side reader asked for the database")
        yield side.tx

    @contextlib.contextmanager
    def write(process: str | None = None):
        raise LookFailed("store", "a reader asked to write")
        yield   # never reached: it makes this a generator, as contextmanager needs

    with _SWAP:
        saved = (dm.read_mode, moved_store.read, moved_store.write)
        env = {name: os.environ.get(name) for name in _ENV.values()}
        dm.read_mode = lambda path=None: state
        moved_store.read, moved_store.write = read, write
        try:
            if side.source is not None:
                for root, name in _ENV.items():
                    folder = getattr(side.source, root)
                    if folder is not None:
                        os.environ[name] = str(folder)
            yield
        finally:
            dm.read_mode, moved_store.read, moved_store.write = saved
            for name, value in env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


# ---------------------------------------------------------------- the questions

def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _plain(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _inventory_repo(side: Side):
    """(the inventory records' repository, its meta repository) of the side; None for a side without the store."""
    from ..enterprise.store.inventory_repo.metadata import PostgresMetaRepository
    from ..enterprise.store.inventory_repo.records import PostgresRepository

    if side.kind == DATABASE:
        return contextlib.nullcontext((PostgresRepository(side.connection), PostgresMetaRepository(side.connection)))
    return _file_inventory(side.source.inventory)


@contextlib.contextmanager
def _file_inventory(folder: Path):
    from .sqlite_repository import SqliteStoreProvider

    records, meta = folder / "inventory.db", folder / "inventory-meta.db"
    if not records.exists():
        yield None, None
        return
    provider = SqliteStoreProvider(records, meta)
    with provider.open_read_only() as repo, contextlib.ExitStack() as stack:
        yield repo, stack.enter_context(provider.open_meta(write=False)) if meta.exists() else None


def _inventory(side: Side) -> dict:
    """Every vendor, filament and spool (archived ones too) as the inventory service serves them: weights, location and
    the location history kept in a spool's extra fields included."""
    from ..inventory_database import NativeInventory

    with _inventory_repo(side) as (repo, _meta):
        if repo is None:
            return {}
        inventory = NativeInventory(repo)
        out = {f"vendor {d['id']}": d for d in inventory.list_vendors()}
        out.update({f"filament {d['id']}": d for d in inventory.list_filaments()})
        out.update({f"spool {d['id']}": d for d in inventory.list_spools(archived=True)})
        return out


def _inventory_settings(side: Side) -> dict:
    """The extra fields of each record kind and the settings, as `GET /field` and `GET /setting` answer."""
    from .. import inventory_meta

    with _inventory_repo(side) as (_repo, meta):
        if meta is None:
            return {}
        out = {f"field {entity} {row['key']}": row
               for entity in inventory_meta.ENTITIES for row in inventory_meta.list_fields(meta, entity)}
        out.update({f"setting {key}": inventory_meta.get_setting(meta, key) for key in inventory_meta.SETTING_TYPES})
        return out


def _lines(side: Side) -> dict:
    from ..profiles import lines
    found = lines.load()
    out = {f"line {key}": _plain(line) for key, line in found.items()}
    out.update((label, _plain(row)) for label, row in left_out.unloaded(found.invalid))
    if side.kind == FILES:
        left_out.note_lines(side.notes, found.rows)     # each row by its position, and by its id when it stands once
    return out


def _recalls(side: Side) -> dict:
    from . import recalls
    return {f"recalls of {authority}": doc for authority, doc in recalls._data().items()}


def _shopping(side: Side) -> dict:
    from .. import shopping_list
    return {f"shopping {authority} {filament}": data
            for authority, policies in shopping_list._read().items() for filament, data in policies.items()}


def _storage(side: Side) -> dict:
    from .. import storage
    found = storage.load()
    return {} if found is None else {"storage locations": _plain(found)}


def _preferences(side: Side) -> dict:
    """The program's reader of the preferences writes (it creates the table and saves a changed view), so the file is
    read here as that reader reads it, without writing; the database side through the program's record layer."""
    from .. import moved_store

    if side.kind == DATABASE:
        records = moved_store.forms().Records("ops.inventory_preference", ("scope", "authority"), json_columns=("data",))
        return {f"preferences {r['scope']} {r['authority']}": r["data"] for r in records.rows(side.tx)}
    path = side.source.state / "inventory-preferences.sqlite3"
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preferences'").fetchone() is None:
            return {}
        return {f"preferences {scope} {authority}": json.loads(data)
                for scope, authority, data in db.execute("SELECT scope, authority, data FROM preferences")}


def _printers(side: Side) -> dict:
    from ..bridge import registry
    found = registry.peek()
    side.notes.setdefault("printers", set()).update(found)
    if side.kind == FILES:
        for number, serial in enumerate(found, 1):
            left_out.note(side.notes, f"printer {serial}", "S04", serial, left_out.position(number))
    return {f"printer {serial}": _plain(p) for serial, p in found.items()}


def _slot_maps(side: Side) -> dict:
    """The slot map of every printer either side knows (the printers question is asked first)."""
    from ..bridge import ams
    return {f"slot map {serial}": _plain(ams.load_map(serial)) for serial in sorted(side.notes.get("printers", ()))}


_LISTS = (("devices.json", "device", "C13"), ("station-requests.json", "station request", "C15"))  # the pairing
#   state lists compared (file, the word naming one record, store code); the codes are not (see NOT_ASKED)


_PAIRING_SECRETS = frozenset({"secret", "token", "hash", "token_hash", "digest", "code", "request_id"})  # fields of
#   the pairing lists never shown: secrets, and the digests of tokens and codes (short codes are easy to guess back)


def _pairings(side: Side) -> dict:
    """Devices by their id; station requests by their id and state (a request and its revocation share the id). A
    record without an id is named by its position."""
    from .. import pairing

    out = {}
    for name, kind, code in _LISTS:
        items = pairing._read(name)
        single = left_out.once(i.get("id") for i in items if isinstance(i, dict))  # review 8: only these name one
        for number, item in enumerate(items, 1):
            rid = item.get("id") if isinstance(item, dict) else None
            if isinstance(rid, str) and rid:
                label = f"{kind} {rid}" + (f" {item.get('state')}" if code == "C15" else "")
            else:
                label, rid = f"{kind} number {number}", None
            if label in out:                        # the same id and state twice: the later ones by position
                label = f"{kind} number {number}"
            out[label] = item
            if side.kind == FILES:
                left_out.note(side.notes, label, code, rid if code != "C13" or rid in single else None,
                              left_out.position(number))
    return out


def _secrets(side: Side) -> dict:
    """The Hub's single secrets, each opened by its own reader: every one must open and be the same."""
    from .. import library, local_reader
    from ..cli import context

    return {"anthropic key": context.read_key(), "local reader token": local_reader._token(),
            "library token": library._token()}


def _events(side: Side) -> dict:
    """How many file events there are and the newest id, and as many of them as the database will hold after the
    activation: in the event table, waiting for it, or below the retention anchor (pruned, not imported)."""
    if side.kind == FILES:
        from .. import audit_read
        from ..events.sqlite_backend import EventStore

        store = EventStore(side.source.state / "events")
        with store._reader() as folder:
            found = [] if folder is None else store._events_after(
                0, (), d=folder, audit=audit_read.token("cli"))    # the root command line reads; only ids leave
        ids = sorted({e["id"] for e in found})
        side.notes["event ids"] = ids
        return {"events": {"count": len(ids), "last id": ids[-1] if ids else 0}}
    from ..enterprise.store import trail_word
    from ..enterprise.store.conversion_import import REMOVAL
    from ..enterprise.store.repos import events as events_repo

    ids = side.notes.get("event ids")
    if ids is None:
        raise LookFailed("events", "the file side was not asked")
    head = events_repo.chain_head(side.tx)
    below = head.pruned_below or 0
    held: set[int] = set()
    if ids:
        held = events_repo.ids_between(side.tx, ids[0], ids[-1])
    for payload in events_repo.waiting_payloads(side.tx, side.run_id):
        staged = json.loads(payload).get("id")
        if type(staged) is not int:
            raise LookFailed("events", "a waiting event has no id")
        held.add(staged)
    passed = trail_word.passed_over(side.connection)    # not taken at a switch on, and named so in the trail
    run = side.connection.execute("SELECT domains->%s FROM sw_meta.migration_run WHERE run_id = %s",
                                  (REMOVAL, side.run_id)).fetchone()
    passed |= trail_word.passed_at_activation(run[0] if run else None)    # or named in it by the activation
    kept = [i for i in ids if i in held or i <= below or i in passed]
    return {"events": {"count": len(kept), "last id": kept[-1] if kept else 0}}


QUESTIONS: tuple[Question, ...] = (     # in this order: printers before slot maps
    Question("inventory", _inventory),
    Question("inventory settings", _inventory_settings),
    Question("lines", _lines),
    Question("recalls", _recalls),
    Question("shopping list", _shopping),
    Question("storage locations", _storage),
    Question("preferences", _preferences),
    Question("printers", _printers, frozenset({"access_code", "api_key"})),
    Question("slot maps", _slot_maps),
    Question("devices and pairings", _pairings, _PAIRING_SECRETS),
    Question("secrets", _secrets, all_secret=True),
    Question("events", _events),
    Question("api replay", look_replay.replay),    # the inventory service's API reads, in process (look_replay)
)

NOT_ASKED = (   # what the look does not compare (the validation still compares their rows through the adapters)
    "usage ledger entries (I22-I28): the file reader settles and moves files as it reads",
    "observations (tare and ratings, I03), import reports (I15, I16), save intents (I30)",
    "monitoring, maintenance and assurance state (O06-O29)",
    "profiles documents, builds, live files and the library (C02-C11, M18)",
    "Hub documents (first run, languages, voice: M12, M16, M22), equivalence and price settings (M13, M15, M21)",
    "web push, webhooks, sharing and Print Management stores (O16-O22, O40-O42), connector clients (C29)",
    "intake stores (S10-S15), Klipper detection and maps (M26, M27), manual map offers (M04, M05, M07, M08)",
    "device hub, reader configs, endpoint pins, layouts (C12, C17-C21, C36), the follow queue (I18, I19)",
    "event contents beyond count and newest id: the validation compares every row and both chains",
    "pending and spent pairing codes (C14, pending.xml, spent.xml): the import never carries them over by design "
    "(a code lasts minutes; it is keyed with the master key): the owner issues a new one",
    "Hub settings (config.xml): the activation stores them, after the look",
    "the Hub's own /api routes: they answer the inventory through the inventory service, whose API reads are replayed; "
    "the info answer's db_type differs by design",
)


# ---------------------------------------------------------------- asking and comparing

def _ask(question: Question, side: Side, mode: str) -> dict:
    try:
        if side.kind == FILES:
            with _program(mode, side):
                return _plain(question.ask(side))
        with side.connection.transaction(), side.connection.cursor() as cursor:
            from ..enterprise.store.tx import Tx

            side.tx = Tx(cursor, read_only=True, context_kind="helper")
            try:
                with _program(mode, side):
                    return _plain(question.ask(side))
            finally:
                side.tx = None
    except LookFailed as exc:
        raise LookFailed(question.name, exc.reason) from exc
    except Exception as exc:  # noqa: BLE001 - whatever stops a reader, the question has no answer
        raise LookFailed(question.name, f"{type(exc).__name__}: {str(exc)[:VALUE_MAX]}") from exc


def _flat(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in sorted(value, key=str):
            out.update(_flat(value[key], f"{prefix}.{key}" if prefix else str(key)))
        return out or {prefix: {}}
    if isinstance(value, list):
        out = {}
        for n, item in enumerate(value):
            out.update(_flat(item, f"{prefix}[{n}]"))
        return out or {prefix: []}
    return {prefix: value}


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b        # True is not 1
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=0.0, abs_tol=FLOAT_TOLERANCE)
    return a == b


def _shown(value: Any) -> str:
    if value is _MISSING:
        return NONE
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= VALUE_MAX else text[:VALUE_MAX - 1] + "\u2026"


_MISSING = object()     # a record or field one side does not have


def compare(question: Question, source: dict, target: dict) -> list[Difference]:
    """The differences between the two answers to one question."""
    out = []
    for record in sorted(set(source) | set(target)):
        if record not in source or record not in target:
            shown = [NONE if record not in side else (SECRET if question.all_secret else "present")
                     for side in (source, target)]
            out.append(Difference(question.name, record, "", *shown))
            continue
        a, b = _flat(source[record]), _flat(target[record])
        for name in sorted(set(a) | set(b)):
            left, right = a.get(name, _MISSING), b.get(name, _MISSING)
            if left is not _MISSING and right is not _MISSING and _same(left, right):
                continue
            leaf = name.rsplit(".", 1)[-1].split("[", 1)[0]
            if question.all_secret or leaf in question.secrets:
                out.append(Difference(question.name, record, name, SECRET, SECRET))
            else:
                out.append(Difference(question.name, record, name, _shown(left), _shown(right)))
    return out


def leftover(folder: Path) -> Path:
    """Where the look copies the snapshot in `folder` (the run's folder): a killed look leaves it, with the snapshot's
    secrets; the next look and `--abandon` remove it."""
    return folder.with_name(folder.name + "-look")


def look(connection: Any, source: Any, *, run_id: str | None = None,
         questions: tuple[Question, ...] = QUESTIONS, work: Path | None = None, left_out_by: Iterable = ()) -> Report:
    """Ask every question of the file stores in `source` (the snapshot) and of the database on `connection` (the
    owner's, in autocommit), and compare. LookFailed when a question cannot be answered on either side. `work` is where
    the readers' copy is made (removed again); by default beside the snapshot. `left_out_by`: the refusals the owner
    accepted (code, place); a record missing in the database that one of them names exactly is shown as left out."""
    from .. import datastore_mode as dm

    tree = work or leftover(source.state.parent)
    shutil.rmtree(tree, ignore_errors=True)         # a copy an interrupted look left
    answers: dict[str, tuple[dict, dict]] = {}
    try:
        before = _fingerprint(source)
        files = Side(FILES, source=_copy(source, tree))
        found = {q.name: _ask(q, files, dm.LEGACY_SPLIT) for q in questions}
        if _fingerprint(source) != before:
            raise LookFailed("snapshot", "the snapshot changed while it was read")
        database = Side(DATABASE, connection=connection, run_id=run_id, notes=files.notes)
        try:
            connection.execute("SET default_transaction_read_only = on")
        except Exception as exc:  # noqa: BLE001 - the database does not answer
            raise LookFailed("database", f"{type(exc).__name__}: {str(exc)[:VALUE_MAX]}") from exc
        try:
            for q in questions:
                answers[q.name] = (found[q.name], _ask(q, database, dm.ENTERPRISE_PG))
        finally:
            with contextlib.suppress(Exception):
                connection.execute("RESET default_transaction_read_only")
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    return judge(questions, answers, files.notes, left_out_by)


def judge(questions: tuple[Question, ...], answers: dict[str, tuple[dict, dict]], notes: dict,
          left_out_by: Iterable = ()) -> Report:
    """The report of the answers (question -> (files, database)). A record missing in the database is left out, not a
    difference, only when an accepted refusal names it exactly (`notes`: what the file side recorded)."""
    keys = left_out.accepted(left_out_by)
    report = Report([q.name for q in questions])
    for q in questions:
        for difference in compare(q, *answers[q.name]):
            agreed = (not difference.field and difference.target == NONE and difference.source != NONE
                      and left_out.named(notes, difference.record, keys))
            (report.left_out if agreed else report.differences).append(difference)
    return report


def describe(report: Report) -> str:
    """The report as JSON: questions, differences, and what is not compared. No secret value is in it."""
    return json.dumps({"asked": report.asked, "differences": [vars(d) for d in report.differences],
                       "left_out": [vars(d) for d in report.left_out], "not_asked": list(NOT_ASKED)},
                      indent=2, ensure_ascii=False)


def check_frozen(owner: Any, run: Any, left_out_by: Iterable = ()) -> Report:
    """The look for a frozen conversion run (conversion_recovery). `left_out_by`: the refusals of the run the owner
    accepted. A difference or a failure raises FreezeRefused and the run stays frozen. The report is saved beside the
    snapshot when it has a difference or a record left out."""
    from ..enterprise.store import conversion_freeze as freezer

    try:
        report = look(owner, run.source, run_id=run.run_id, left_out_by=tuple(left_out_by))
    except LookFailed as exc:
        raise freezer.FreezeRefused("look_failed", f"the imported data could not be compared with the files ({exc}); "
                                    "nothing is final: fix the cause, then `--resume`, or `--abandon`") from exc
    if report.ok and not report.left_out:
        return report
    path = run.source.state.parent / REPORT
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        handle.write(describe(report))
    if report.ok:
        return report
    listed = "".join(f"\n  {d.question}: {d.record} {d.field}: files {d.source}, database {d.target}"
                     for d in report.differences[:SHOWN])
    more = len(report.differences) - SHOWN
    agreed = f"\n{len(report.left_out)} records left out as the owner accepted." if report.left_out else ""
    raise freezer.FreezeRefused("look", f"the database does not answer as the files do, report {path}:{listed}"
                                + (f"\n  and {more} more" if more > 0 else "") + agreed
                                + "\nNothing is final: `sudo spoolwarden datastore migrate --abandon`.")
