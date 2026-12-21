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
import hashlib
import json
import math
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
_ROOTS = ("etc", "state", "web", "inventory", "backups")   # the folders of a snapshot (its Source), copied for the readers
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


def _copy(source: Any, tree: Path) -> Any:
    """A private copy of the snapshot's folders under `tree`: every file is copied, never linked (as root the readers
    refuse a file with a second name, safe_fs st_nlink > 1), with its mode, times and, as root, its owner."""
    root_owned = hasattr(os, "geteuid") and os.geteuid() == 0
    tree.mkdir(mode=0o700)
    copied = {}
    for root in _ROOTS:
        top = getattr(source, root)
        if top is None:
            copied[root] = None
            continue
        copied[root] = tree / root
        if not top.is_dir():
            continue
        for folder, folders, files in os.walk(top):
            here = Path(folder)
            target = tree / root / here.relative_to(top)
            target.mkdir(exist_ok=True)
            info = here.stat()
            os.chmod(target, info.st_mode & 0o7777)
            if root_owned:
                os.chown(target, info.st_uid, info.st_gid)
            for name in files + [d for d in folders if (here / d).is_symlink()]:
                path, made = here / name, target / name
                if path.is_symlink():
                    os.symlink(os.readlink(path), made)
                elif path.is_file():
                    shutil.copy2(path, made, follow_symlinks=False)
                    if root_owned:
                        held = path.stat()
                        os.chown(made, held.st_uid, held.st_gid)
    return dataclasses.replace(source, **copied)


def _fingerprint(source: Any) -> str:
    """Name, kind, size, write time, file number and content digest of everything under the snapshot's folders."""
    out = hashlib.sha256()
    for root in _ROOTS:
        top = getattr(source, root)
        if top is None:
            continue
        for folder, folders, files in os.walk(top):
            folders.sort()
            for name in sorted(files + folders):
                path = os.path.join(folder, name)
                try:
                    info = os.lstat(path)
                    seen = f"{info.st_mode} {info.st_size} {info.st_mtime_ns} {info.st_ino}"
                    if os.path.isfile(path) and not os.path.islink(path):
                        with open(path, "rb") as handle:
                            seen += " " + hashlib.file_digest(handle, "sha256").hexdigest()
                except OSError:
                    seen = "gone"
                out.update(f"{path}\0{seen}\n".encode("utf-8", "surrogateescape"))
    return out.hexdigest()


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
    if found.invalid:
        out["rows that do not load"] = _plain(found.invalid)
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
    return {f"printer {serial}": _plain(p) for serial, p in found.items()}


def _slot_maps(side: Side) -> dict:
    """The slot map of every printer either side knows (the printers question is asked first)."""
    from ..bridge import ams
    return {f"slot map {serial}": _plain(ams.load_map(serial)) for serial in sorted(side.notes.get("printers", ()))}


_LISTS = ("devices.json", "station-requests.json")   # the pairing state lists compared (codes: see NOT_ASKED)
_LIST_KEYS = {"devices.json": "id"}                 # the field naming a list's record


def _pairings(side: Side) -> dict:
    from .. import pairing

    out = {}
    for name in _LISTS:
        key = _LIST_KEYS.get(name)
        for n, item in enumerate(pairing._read(name)):
            label = item.get(key) if key and isinstance(item, dict) else None
            out[f"{name.removesuffix('.json')} {label if label is not None else n}"] = item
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
                0, (), d=folder, audit=audit_read.token("store-bookkeeping"))
        ids = sorted({e["id"] for e in found})
        side.notes["event ids"] = ids
        return {"events": {"count": len(ids), "last id": ids[-1] if ids else 0}}
    from ..enterprise.store.repos import events as events_repo

    ids = side.notes.get("event ids")
    if ids is None:
        raise LookFailed("events", "the file side was not asked")
    head = events_repo.chain_head(side.tx)
    below = head.pruned_below or 0
    held: set[int] = set()
    if ids:
        side.tx.cur.execute("SELECT id FROM audit.event WHERE id BETWEEN %s AND %s", (ids[0], ids[-1]))
        held = {row[0] for row in side.tx.cur.fetchall()}
    side.tx.cur.execute("SELECT payload FROM sw_meta.import_pending WHERE run_id = %s AND target_table = 'audit.event'",
                        (side.run_id,))
    for (payload,) in side.tx.cur.fetchall():
        staged = json.loads(payload).get("id")
        if type(staged) is not int:
            raise LookFailed("events", "a waiting event has no id")
        held.add(staged)
    kept = [i for i in ids if i in held or i < below]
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
    Question("devices and pairings", _pairings, frozenset({"secret", "token"})),
    Question("secrets", _secrets, all_secret=True),
    Question("events", _events),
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


def look(connection: Any, source: Any, *, run_id: str | None = None,
         questions: tuple[Question, ...] = QUESTIONS, work: Path | None = None) -> Report:
    """Ask every question of the file stores in `source` (the snapshot) and of the database on `connection` (the
    owner's, in autocommit), and compare. LookFailed when a question cannot be answered on either side. `work` is where
    the readers' copy is made (removed again); by default beside the snapshot."""
    from .. import datastore_mode as dm

    folder = source.state.parent
    tree = work or folder.with_name(folder.name + "-look")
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
    report = Report([q.name for q in questions])
    for q in questions:
        report.differences += compare(q, *answers[q.name])
    return report


def describe(report: Report) -> str:
    """The report as JSON: questions, differences, and what is not compared. No secret value is in it."""
    return json.dumps({"asked": report.asked, "differences": [vars(d) for d in report.differences],
                       "not_asked": list(NOT_ASKED)}, indent=2, ensure_ascii=False)


def check_frozen(owner: Any, run: Any) -> None:
    """The look for a frozen conversion run (conversion_recovery). A difference or a failure raises FreezeRefused and
    the run stays frozen; the differences are saved beside the snapshot."""
    from ..enterprise.store import conversion_freeze as freezer

    try:
        report = look(owner, run.source, run_id=run.run_id)
    except LookFailed as exc:
        raise freezer.FreezeRefused("look_failed", f"the imported data could not be compared with the files ({exc}); "
                                    "nothing is final: fix the cause, then `--resume`, or `--abandon`") from exc
    if report.ok:
        return
    path = run.source.state.parent / REPORT
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        handle.write(describe(report))
    listed = "".join(f"\n  {d.question}: {d.record} {d.field}: files {d.source}, database {d.target}"
                     for d in report.differences[:SHOWN])
    more = len(report.differences) - SHOWN
    raise freezer.FreezeRefused("look", f"the database does not answer as the files do, report {path}:{listed}"
                                + (f"\n  and {more} more" if more > 0 else "")
                                + "\nNothing is final: `sudo spoolwarden datastore migrate --abandon`.")
