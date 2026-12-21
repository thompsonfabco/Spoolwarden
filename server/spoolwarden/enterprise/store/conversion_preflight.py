"""The read-only check before a conversion to PostgreSQL (T06-2, T06 plan 5.1 phase 1).

`gather` reads the Hub and its database, `evaluate` turns what was read into refusals, each with what to do about it.
Neither writes the record, the settings, a source store or the database (verifying a backup unpacks it into a scratch
folder that is removed). `prepare_backup` is the separate step that does write: an encrypted backup with the database
in it, also while Enterprise is saved off."""
from __future__ import annotations

import json
import os
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from ... import datastore_mode as dm
from ... import storage
from ...import_adapters import core, events
from ...inventory import save_records
from . import import_registry

MAX_BACKUP_AGE = 24 * 3600.0        # seconds; the newest verified backup may be this old
STAGING_FACTOR = 4                  # free bytes needed per source byte; not yet measured on the fixtures
SPACE_FLOOR = 512 * 1024 * 1024     # free bytes needed even for an empty source
COLLATIONS = ("C", "C.UTF-8", "C.utf8")     # what the Hub's own cluster is made with: byte order
JOURNAL_TABLES = ("sw_meta.migration_run", "sw_meta.import_pending")    # the conversion's own tables (T06-4)
KEPT_SCHEMAS = ("audit", "production")      # hold the running Enterprise's records; the conversion stages beside them
PRINTER_RENAME = "printer-slot-rename.json"     # an unfinished printer rename, in the state folder (M07)
DISCARD_ACTION = "sudo spoolwarden datastore discard-rename"      # gives up either kind of rename

BACKUP_ACTION = "sudo spoolwarden backup"     # the action a backup refusal names
START_ACTION = "start the database with: sudo spoolwarden enterprise db start"    # when it does not answer


@dataclass(frozen=True)
class Refusal:
    code: str           # stable word for callers and tests
    message: str        # what was found
    action: str         # what the operator does about it


@dataclass(frozen=True)
class Backup:
    """The newest backup that could be verified."""
    at: float           # when it was made, epoch seconds
    database: bool      # it holds the Enterprise database


@dataclass(frozen=True)
class Database:
    """What the database answered."""
    major: int                              # server major version
    owner: str                              # the database's owner role
    expected_owner: str                     # the role database.xml names as owner
    encoding: str                           # server encoding
    collation: str                          # datcollate
    schema: int | None                      # ops.schema_state version
    cutover_row: bool                       # a conversion has been activated on it
    missing_tables: tuple[str, ...] = ()    # of JOURNAL_TABLES
    missing_roles: tuple[str, ...] = ()     # role names database.xml expects
    leftovers: tuple[str, ...] = ()         # import-target tables that hold rows
    records: int = 0                        # rows of the running Enterprise (audit events)


@dataclass(frozen=True)
class Facts:
    mode: str                               # the record's mode
    seals: tuple[str, ...] = ()             # seal files found
    remote: bool = False                    # the database is on another machine
    database: Database | None = None        # None: it did not answer, see `database_note`
    database_note: str = ""                 # why it did not
    user_data: bool = True                  # a source store holds more than an install puts there
    source_bytes: int = 0                   # size of the source stores
    free_bytes: int = 0                     # free on the state folder's disk
    backup: Backup | None = None            # None: no backup could be verified
    unfinished: tuple[Refusal, ...] = ()    # half-done work and refused files that must be settled first


@dataclass(frozen=True)
class Report:
    refusals: tuple[Refusal, ...] = ()      # empty: the conversion may start
    writers: tuple[str, ...] = field(default_factory=dm.freeze_units)   # the units the conversion will stop

    @property
    def ok(self) -> bool:
        return not self.refusals


def _record_refusals(facts: Facts):
    if facts.mode == dm.HOME:
        yield Refusal("home", "This Hub is in Home mode; there is nothing to convert yet.",
                      "turn the Enterprise module on first, then run the conversion")
    elif facts.mode != dm.LEGACY_SPLIT:
        yield Refusal("mode", f"The database record says {facts.mode}; only a split installation can be converted.",
                      "see: sudo spoolwarden datastore verify")
    if facts.seals:
        yield Refusal("seal", "A sealed store was found: " + ", ".join(facts.seals),
                      "an earlier conversion is not finished; see: sudo spoolwarden datastore verify")


def _database_refusals(facts: Facts, schema: int, majors: tuple[int, ...]):
    db = facts.database
    if db is None:
        yield Refusal("database", f"The database cannot be read: {facts.database_note}", START_ACTION)
        return
    if db.cutover_row:
        yield Refusal("cutover_row", "The database already holds a finished conversion.",
                      "see: sudo spoolwarden datastore verify")
    if db.major not in majors:
        yield Refusal("pg_version", f"PostgreSQL {db.major} is not supported.",
                      f"move the database to PostgreSQL {', '.join(map(str, majors))}")
    if db.owner != db.expected_owner:
        yield Refusal("owner", f"The database belongs to {db.owner}, not {db.expected_owner}.",
                      f"have the database administrator give it to {db.expected_owner}")
    if db.encoding != "UTF8" or db.collation not in COLLATIONS:
        yield Refusal("locale", f"The database has encoding {db.encoding} and collation {db.collation}.",
                      "make the database again with encoding UTF8 and collation C.UTF-8")
    if db.missing_roles:
        action = ("have the database administrator run the script from: sudo spoolwarden enterprise db dba-script"
                  if facts.remote else "sudo spoolwarden modules apply")
        yield Refusal("roles", "Database roles are missing: " + ", ".join(db.missing_roles), action)
    if db.schema != schema or db.missing_tables:
        found = f"schema {db.schema}, expected {schema}"
        if db.missing_tables:
            found += "; missing " + ", ".join(db.missing_tables)
        yield Refusal("schema", f"The database is not at this version's layout ({found}).",
                      "update the Hub and let the database upgrade finish: sudo spoolwarden enterprise db upgrade")
    if db.leftovers:
        yield Refusal("leftovers", "Rows from an earlier conversion are still in: " + ", ".join(db.leftovers),
                      "sudo spoolwarden datastore migrate --abandon")


def _data_refusals(facts: Facts, now: float):
    needed = max(SPACE_FLOOR, facts.source_bytes * STAGING_FACTOR)
    if facts.free_bytes < needed:
        yield Refusal("space", f"{facts.free_bytes >> 20} MiB are free; the conversion needs {needed >> 20} MiB.",
                      "free some space, then check again")
    records = facts.database.records if facts.database is not None else 0
    if not facts.user_data and not records:
        return          # nothing that could be lost
    if facts.backup is None:
        yield Refusal("backup", "No verified backup was found.", BACKUP_ACTION)
    elif now - facts.backup.at > MAX_BACKUP_AGE:
        yield Refusal("backup_old", f"The newest verified backup is older than {MAX_BACKUP_AGE / 3600:g} hours.",
                      BACKUP_ACTION)
    elif records and not facts.backup.database:
        yield Refusal("backup_database", "The newest verified backup does not hold the Enterprise database.",
                      BACKUP_ACTION + " (with Enterprise saved off, use the conversion's own backup step)")


def evaluate(facts: Facts, *, now: float, schema: int, majors: tuple[int, ...]) -> Report:
    """Every reason not to start, in the order they are best dealt with."""
    return Report(refusals=(*_record_refusals(facts), *facts.unfinished, *_database_refusals(facts, schema, majors),
                            *_data_refusals(facts, now)))


# ---------------------------------------------------------------- reading the Hub

def has_user_data(source: core.Source, adapters=import_registry.ADAPTERS) -> bool:
    """Whether any adapter finds a row an install does not seed, or a record it cannot read."""
    for adapter in adapters:
        for item in adapter.read(source):
            if isinstance(item, core.Refused) or item.table not in adapter.control:
                return True
    return False


def unfinished_saves(state: Path):
    """A refusal for each spool save (I30) that is not closed, and for each record nobody can read."""
    folder = state / save_records.FOLDER
    for name in sorted(os.listdir(folder)) if folder.is_dir() else ():
        record, aside = save_records.FILE.fullmatch(name), save_records.ASIDE_FILE.fullmatch(name)
        if not record and not aside:
            continue
        rec = None
        if record:
            try:
                rec = save_records._parse((folder / name).read_bytes(), record[1])    # reads only, sets nothing aside
            except save_records.NewerRecord:
                yield Refusal("save_newer", f"The save record {folder / name} is from a newer release.",
                              "update the Hub to the release that wrote it")
                continue
            except (OSError, ValueError):
                pass
        if rec is None:
            yield Refusal("save_damaged", f"The save record {folder / name} is damaged.",
                          "check that the spools added last are in the list once and have their tags, then remove the file")
        elif rec["phase"] != save_records.CLOSED:
            yield Refusal("save_unfinished",
                          f"The save {rec['key'][:save_records.SHOWN]} of {rec['at']} is not finished: "
                          f"{len(rec['rows'])} of {rec['total']} spools are in the inventory.",
                          "leave the Hub running so that it finishes the save, or choose Give up for it in Checks on "
                          "the Hub page (offered after a few tries); the spools there stay as they are")


def unfinished_renames(source: core.Source):
    """A refusal for a location or printer rename that stopped half-way."""
    try:
        data = core.read_bytes(source.state / "storage.xml")
        plan = None if data is None else storage.from_xml(data.decode("utf-8")).rename_plan
    except (core.Unreadable, UnicodeDecodeError, storage.StorageError):
        plan = None         # the list itself is refused, see refused_storage
    if plan is not None:
        names = ", ".join(f"{old!r} to {new!r}" for old, new, _ in plan["renames"])
        yield Refusal("location_rename", f"The location rename {names} is not finished.",
                      f"save the storage list again with the Hub running to finish it, or give it up: {DISCARD_ACTION}")
    path = source.state / PRINTER_RENAME
    if not os.path.lexists(path):
        return
    try:
        intent = json.loads(core.read_bytes(path))
        what = f"of printer {intent['serial']} from {intent['old']!r} to {intent['new']!r}"
        action = (f"finish it with: sudo spoolwarden printer rename {intent['serial']} \"{intent['new']}\", or give it up: "
                  f"{DISCARD_ACTION}")
    except (core.Unreadable, TypeError, KeyError, ValueError):
        what, action = f"in {path}", f"restore the file from a backup, or give the rename up: {DISCARD_ACTION}"
    yield Refusal("printer_rename", f"The printer rename {what} is not finished.", action)


def refused_storage(source: core.Source):
    """A refusal when the storage list cannot be imported: the database program would start a list of its own."""
    for item in events._read_storage(source):
        if isinstance(item, core.Refused):
            yield Refusal("storage", f"{item.place} cannot be imported: {item.reason}.",
                          f"restore {source.state / item.place} from a backup, or move it away to build the list again "
                          "from the old settings")


def unfinished_work(source: core.Source) -> tuple[Refusal, ...]:
    try:
        return (*refused_storage(source), *unfinished_renames(source), *unfinished_saves(Path(source.state)))
    except OSError as e:
        return (Refusal("unreadable", f"The Hub's state folder cannot be read ({type(e).__name__}).",
                        "correct the folder's rights, then check again"),)


def source_size(source: core.Source) -> int:
    """Bytes of the regular files under the source folders, each file once, without the backups."""
    skip = os.path.abspath(source.backups) if source.backups is not None else None
    seen: dict[tuple[int, int], int] = {}       # (device, inode) -> size
    for root in (source.etc, source.state, source.web, source.inventory):
        for folder, names, files in os.walk(root):
            names[:] = [n for n in names if os.path.abspath(os.path.join(folder, n)) != skip]
            for name in files:
                try:
                    info = os.lstat(os.path.join(folder, name))
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    seen[(info.st_dev, info.st_ino)] = info.st_size
    return sum(seen.values())


def newest_backup() -> Backup | None:
    from ...backup import archive, assurance
    from ...backup.policy import BackupError

    for entry in archive.listing():         # newest first
        try:
            result = assurance.inspect_retained(entry.name)
        except BackupError:
            continue
        if result.get("integrity") == "verified":
            return Backup(entry.at, bool(result.get("enterprise")))
    return None


def read_database(connection, roles: dict[str, str]) -> Database:
    """The database's side of the check, over a read-only owner connection."""
    from psycopg import sql

    from . import conninfo

    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('server_version_num')::int / 10000, pg_get_userbyid(datdba),"
                    " pg_encoding_to_char(encoding), datcollate FROM pg_database WHERE datname = current_database()")
        major, owner, encoding, collation = cur.fetchone()

        def exists(table: str) -> bool:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
            return cur.fetchone()[0]

        def filled(table: str) -> bool:
            if not exists(table):
                return False
            cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(*table.split("."))))
            return cur.fetchone()[0]

        names = {key: roles.get(key) or conninfo.DEFAULT_ROLES[key] for key in conninfo.ALL_ROLE_KEYS}
        cur.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(names.values()),))
        present = {row[0] for row in cur.fetchall()}
        schema = None
        if exists("ops.schema_state"):
            cur.execute("SELECT version FROM ops.schema_state WHERE singleton")
            row = cur.fetchone()
            schema = None if row is None else int(row[0])
        targets = [t for t in import_registry.import_tables()
                   if t not in import_registry.SHARED_TABLES and t.split(".")[0] not in KEPT_SCHEMAS]
        records = 0
        if exists("audit.event"):
            cur.execute("SELECT count(*) FROM audit.event")
            records = cur.fetchone()[0]
        return Database(
            major=major, owner=owner, expected_owner=names["owner"], encoding=encoding, collation=collation,
            schema=schema, cutover_row=filled(f"{dm.SINGLETON_SCHEMA}.{dm.SINGLETON_NAME}"),
            missing_tables=tuple(t for t in JOURNAL_TABLES if not exists(t)),
            missing_roles=tuple(sorted(set(names.values()) - present)),
            leftovers=tuple(t for t in (*targets, "sw_meta.import_pending") if filled(t)),
            records=records)


def _database_facts() -> tuple[bool, Database | None, str]:
    """(remote, what it answered, why it did not)."""
    from . import conninfo

    remote = False
    try:
        import psycopg

        cfg = conninfo.load_config()
        remote = cfg.mode == "remote"
        params = conninfo.build_conninfo_params(cfg, "owner")
        with psycopg.connect(**params, connect_timeout=5) as connection:
            connection.read_only = True
            return remote, read_database(connection, dict(cfg.roles)), ""
    except Exception as e:  # noqa: BLE001 - whatever stops the read is the refusal; the type names it, not the values
        return remote, None, type(e).__name__


def gather(source: core.Source | None = None) -> Facts:
    """Read everything the check needs. What cannot be read counts against the conversion."""
    source = source or core.Source.installed()
    try:
        seals = tuple(str(p) for p in dm.find_seals())
    except OSError as e:
        seals = (f"(the seal search failed: {type(e).__name__})",)
    try:
        user_data = has_user_data(source)
    except Exception:  # noqa: BLE001 - a store that cannot be read is not an empty one
        user_data = True
    remote, database, note = _database_facts()
    state = Path(source.state)
    return Facts(
        mode=dm.read_mode().mode, seals=seals, remote=remote, database=database, database_note=note,
        user_data=user_data, source_bytes=source_size(source),
        free_bytes=shutil.disk_usage(state if state.exists() else state.parent).free,
        backup=newest_backup(), unfinished=unfinished_work(source))


def check(source: core.Source | None = None) -> Report:
    """The read-only check of this Hub."""
    from . import cluster, migrate

    return evaluate(gather(source), now=time.time(), schema=migrate.schema_requirement()[0],
                    majors=cluster.SUPPORTED_MAJORS)


def prepare_backup() -> Path:
    """An encrypted backup with the Enterprise database in it, whether or not Enterprise is saved on. The settings are
    not changed. Run it before the check, with the database started."""
    from ...backup import archive

    return archive.create(database=True, actor="conversion")
