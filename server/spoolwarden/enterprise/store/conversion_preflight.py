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
from datetime import datetime
from pathlib import Path

from ... import config, hostlayout, storage
from ... import datastore_mode as dm
from ...import_adapters import core, events, state
from ...inventory import save_records
from . import conversion_files
from . import damaged_records, import_registry
from ...import_adapters import devices
from .damaged_records import DAMAGED, damaged       # noqa: F401 - one rule for the preflight and the discard command

MAX_BACKUP_AGE = 24 * 3600.0        # seconds; the newest verified backup may be this old
CLOCK_SLACK = 300.0                 # seconds a backup may seem to come from the future
NATIVE = "native"                   # the only inventory a conversion imports
INVENTORY_CODE = "I01"              # the inventory file: a record of it that is refused stops the conversion
OWN_REFUSALS = ("I08", "I30")       # stores whose refusals another check names (storage list, saves)
STOPPED_PRINT = "a print that stopped"      # how I27's reason starts for a print without amounts
UNMEASURED = "The database's own disk was not measured: see that it has room for a second copy of the data."  # said in every report
PROVIDERS = ("c", "b")              # collation providers that sort by bytes here (libc, builtin); "i" is ICU
STAGING_FACTOR = 4                  # free bytes needed per source byte; not yet measured on the fixtures
SPACE_FLOOR = 512 * 1024 * 1024     # free bytes needed even for an empty source
COLLATIONS = ("C", "C.UTF-8", "C.utf8")     # what the Hub's own cluster is made with: byte order
JOURNAL_TABLES = ("sw_meta.migration_run", "sw_meta.import_pending")    # the conversion's own tables (T06-4)
KEPT_SCHEMAS = ("audit", "production")      # hold the running Enterprise's records; the conversion stages beside them
PRINTER_RENAME = "printer-slot-rename.json"     # an unfinished printer rename, in the state folder (M07)
DISCARD_ACTION = "sudo spoolwarden datastore discard-rename"      # gives up either kind of rename

BACKUP_ACTION = "sudo spoolwarden backup create"     # the action a backup refusal names
PREPARE_ACTION = ("set a backup password (sudo spoolwarden backup password), start the database, then: "
                  "sudo spoolwarden datastore prepare-backup")     # also works while Enterprise is saved off
DATABASE_ACTIONS = {                # why it did not answer -> what to do
    "settings": f"restore {hostlayout.ETC_DIR}/enterprise/database.xml from a backup, or turn the Enterprise module on again",
    "driver": "run the installer again: the PostgreSQL client is missing",
    "login": "the server answers but refuses the owner: check the login and database in database.xml, the "
             "server's access rules (pg_hba.conf) and that it has a free connection",
    "local": "start the database with: sudo spoolwarden enterprise db start",
    "remote": "start the database server or correct the network to it, then check again",
    "check": "report this: the check's own query failed",
}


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
    inventory: str = NATIVE     # what its inventory is: "native", "missing", ...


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
    records: int = 0                        # rows of the running Enterprise (audit events, accounts)
    web_paired: tuple[str, ...] = ()        # subject ids of its `device.paired` events of the web unit's device name
    provider: str = "c"                     # collation provider
    own_events: tuple[int, ...] = ()        # ids of its events of the kinds in import_registry.OWN_EVENTS


@dataclass(frozen=True)
class Facts:
    mode: str                               # the record's mode
    seals: tuple[str, ...] = ()             # seal files found
    remote: bool = False                    # the database is on another machine
    database: Database | None = None        # None: it did not answer, see `database_note`
    database_note: str = ""                 # why it did not: a key of DATABASE_ACTIONS
    backend: str = NATIVE                   # the inventory the settings name
    inventory_file: bool = True             # its file is there
    user_data: bool = True                  # a source store holds more than an install puts there
    seeded_device: str | None = None        # the web unit's own pairing whose event the census found seeded
    seeded_events: frozenset[int] = frozenset()    # ids of the Hub's own events that the census found seeded
    source_bytes: int = 0                   # size of the source stores
    free_bytes: int = 0                     # free on the state folder's disk
    backup: Backup | None = None            # None: no backup could be verified
    unfinished: tuple[Refusal, ...] = ()    # half-done work and refused files that must be settled first
    listed: tuple[str, ...] = ()            # records that will be left out, for the person to accept


@dataclass(frozen=True)
class Report:
    refusals: tuple[Refusal, ...] = ()      # empty: the conversion may start
    writers: tuple[str, ...] = field(default_factory=dm.freeze_units)   # the units the conversion will stop
    listed: tuple[str, ...] = ()            # records the conversion will leave out
    notes: tuple[str, ...] = (UNMEASURED,)  # what the check did not look at
    backup_at: float | None = None          # when the verified backup was made, for the published status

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
        yield Refusal("database", f"The database cannot be read ({facts.database_note}).",
                      DATABASE_ACTIONS.get(facts.database_note, DATABASE_ACTIONS["check"]))
        return
    if db.cutover_row:
        yield Refusal("cutover_row", "The database already holds a finished conversion.",
                      "see: sudo spoolwarden datastore verify")
    if db.major not in majors:
        yield Refusal("pg_version", f"PostgreSQL {db.major} is not supported.",
                      f"move the database to PostgreSQL {', '.join(map(str, majors))}"
                      + ("" if facts.remote else " with: sudo spoolwarden enterprise db upgrade"))
    if db.owner != db.expected_owner:
        yield Refusal("owner", f"The database belongs to {db.owner}, not {db.expected_owner}.",
                      f"have the database administrator give it to {db.expected_owner}")
    if db.encoding != "UTF8" or db.collation not in COLLATIONS or db.provider not in PROVIDERS:
        yield Refusal("locale", f"The database has encoding {db.encoding}, collation {db.collation} and provider "
                      f"{db.provider}.", "back up, make the database again with encoding UTF8 and the libc collation "
                      "C.UTF-8, then restore into it")
    if db.missing_roles:
        action = ("have the database administrator run the script from: sudo spoolwarden enterprise db dba-script"
                  if facts.remote else "sudo spoolwarden modules apply")
        yield Refusal("roles", "Database roles are missing: " + ", ".join(db.missing_roles), action)
    if db.schema != schema or db.missing_tables:
        found = f"schema {db.schema}, expected {schema}"
        if db.missing_tables:
            found += "; missing " + ", ".join(db.missing_tables)
        yield Refusal("schema", f"The database is not at this version's layout ({found}).",
                      "bring the layout up to date with: sudo spoolwarden enterprise db migrate")
    if db.leftovers:
        shown, more = db.leftovers[:3], len(db.leftovers) - 3
        yield Refusal("leftovers", "Rows from an earlier conversion are still in: " + ", ".join(shown)
                      + (f" and {more} more tables." if more > 0 else "."),
                      "Take them out with `sudo spoolwarden datastore migrate --abandon`, then run "
                      "`sudo spoolwarden datastore migrate` again.")


def _inventory_refusals(facts: Facts):
    if facts.backend != NATIVE:
        yield Refusal("inventory_backend", f"The settings name the inventory {facts.backend!r}; only the built-in one "
                      "is converted.", "move the stock into the built-in inventory first: sudo spoolwarden inventory "
                      "import, then check again")
    elif not facts.inventory_file:
        yield Refusal("inventory_missing", "The built-in inventory's file is not there.",
                      "mount its disk or restore it from a backup: sudo spoolwarden restore ZIP")


def _data_refusals(facts: Facts, now: float):
    needed = max(SPACE_FLOOR, facts.source_bytes * STAGING_FACTOR)
    if facts.free_bytes < needed:
        yield Refusal("space", f"{facts.free_bytes >> 20} MiB are free; the conversion needs {needed >> 20} MiB.",
                      "free some space, then check again")
    records = facts.database.records if facts.database is not None else 0
    if facts.database is not None and facts.seeded_device and facts.seeded_device in facts.database.web_paired:
        records -= 1    # that one event, which enterprise_db imported from the files (import_registry.SEEDED O01)
    if facts.database is not None:    # the Hub's own start and nightly events, imported the same way
        records -= len(facts.seeded_events.intersection(facts.database.own_events))
    if not facts.user_data and not records:
        return          # nothing that could be lost
    if facts.backup is None:
        yield Refusal("backup", "No verified backup of this Hub was found.", BACKUP_ACTION)
    elif facts.backup.at > now + CLOCK_SLACK:
        yield Refusal("backup_future", "The newest verified backup is dated in the future.",
                      "set the clock right, then: " + BACKUP_ACTION)
    elif facts.backup.inventory != NATIVE:
        yield Refusal("backup_inventory", "The newest verified backup does not hold the inventory.", BACKUP_ACTION)
    elif now - facts.backup.at > MAX_BACKUP_AGE:
        yield Refusal("backup_old", f"The newest verified backup is older than {MAX_BACKUP_AGE / 3600:g} hours.",
                      BACKUP_ACTION)
    elif records and not facts.backup.database:
        yield Refusal("backup_database", "The newest verified backup does not hold the Enterprise database.",
                      PREPARE_ACTION)


def evaluate(facts: Facts, *, now: float, schema: int, majors: tuple[int, ...]) -> Report:
    """Every reason not to start, in the order they are best dealt with."""
    missing = import_registry.PENDING
    pending = () if not missing else (Refusal("stores", "Stores without an import: " + " ".join(missing),
                                              "update the Hub to a release that imports them"),)
    return Report(refusals=(*_record_refusals(facts), *pending, *_inventory_refusals(facts), *facts.unfinished,
                            *_database_refusals(facts, schema, majors), *_data_refusals(facts, now)),
                  listed=facts.listed, backup_at=facts.backup.at if facts.backup else None)


# ---------------------------------------------------------------- reading the Hub

def read_sources(source: core.Source, adapters=import_registry.ADAPTERS, seeded: import_registry.Seeded | None = None):
    """One pass over every store: (whether there is a row an install does not seed, refusals that stop, records that
    will be left out). A row of a control table, or one import_registry.SEEDED names (`seeded` tells them, row by
    row), is not user data. A seeded refusal is still listed, as the conversion leaves it out; its line is put in
    `seeded.lines`."""
    seeded = seeded if seeded is not None else import_registry.Seeded(source)
    with core.anchored(source):     # the live folders: no link is followed (F47)
        user_data, stopping, listed = _census(source, adapters, seeded)
        if not seeded.settle():     # the held event and chain-start rows, now that the web pairing is known
            user_data = True
    return user_data, tuple(stopping), tuple(listed)


def _unnamed(item: core.Refused, source: core.Source) -> tuple[str, str]:
    """(what was found, what to do) for a drying or policy file whose owner nothing on this Hub names."""
    kind, folder = ("drying history", "drying") if item.code == "O12" else ("environment policy", "policies")
    path = source.state / "environment" / folder / item.place
    return (f"The {kind} file {path} cannot be imported: {item.reason}.",
            f"move {path} to a folder outside {source.state} to keep it, then check again")


def _census(source: core.Source, adapters, seeded: import_registry.Seeded):
    """The pass of `read_sources` over the adapters."""
    user_data, stopping, listed = False, [], []
    for adapter in adapters:
        try:
            tables: set[str] = set()                # of the rows read that an install does not seed
            for item in core.run(adapter, source, lambda row: seeded.row(row) or tables.add(row.table)).refused:
                if seeded.refusal(item):
                    line = f"{item.code} {item.place}: {item.reason}"
                    seeded.lines.add(line)
                    listed.append(line)
                    continue
                user_data = True
                if item.code in OWN_REFUSALS and (item.stops or item.code != "I30"):    # a left-out save is asked about
                    continue
                stopped_print = item.code == "I27" and item.reason.startswith(STOPPED_PRINT)
                if damaged(item):           # D514; what to do: D519
                    stopping.append(Refusal("record", *damaged_records.refusal(item, source)))
                elif item.reason == devices.LINE_ID:
                    stopping.append(Refusal("record", *damaged_records.line_id_refusal(item, source)))
                elif item.reason == state.UNNAMED:
                    stopping.append(Refusal("record", *_unnamed(item, source)))
                elif item.stops or stopped_print or item.code == INVENTORY_CODE:
                    restore = ", or restore it from a backup, then check again"
                    action = ("delete that record in the Hub and enter it again" + restore if item.code == INVENTORY_CODE
                              else "then check again" if stopped_print       # the reason already says to finish it
                              else "correct it" + restore)
                    stopping.append(Refusal("record", f"{item.place} cannot be imported: {item.reason}.", action))
                else:
                    listed.append(f"{item.code} {item.place}: {item.reason}")
            user_data = user_data or bool(tables - set(adapter.control))
        except core.Linked as e:
            user_data = True
            stopping.append(_linked(e))
        except core.CopyFailed as e:
            user_data = True
            stopping.append(Refusal("unreadable", f"{e}.", e.advice))
        except Exception as e:  # noqa: BLE001 - a store that cannot be read is not an empty one
            user_data = True
            stopping.append(Refusal("record", f"The store {' '.join(adapter.codes)} cannot be read ({type(e).__name__}).",
                                    "correct the folder's rights or restore it from a backup"))
    return user_data, stopping, listed


def _linked(found: core.Linked) -> Refusal:
    """The refusal for a link, or a second name, that a read of a live folder met."""
    return Refusal("link", f"{found.path} cannot be read: {found}.",
                   "remove the link or extra name itself (never what it points to), then check again")


def unfinished_saves(state: Path):
    """A refusal for each spool save (I30) that is not closed, and for each record nobody can read."""
    folder = state / save_records.FOLDER
    if core.is_link(folder):
        yield _linked(core.Linked(core.LINK_FOLDER, str(folder)))
        return
    for name in [path.name for path in core.entries(folder)] if core.is_dir(folder) else ():
        record, aside = save_records.FILE.fullmatch(name), save_records.ASIDE_FILE.fullmatch(name)
        if not record and not aside:
            continue
        rec = None
        if record:
            try:
                data = core.read_bytes(folder / name)
                if data is not None:
                    rec = save_records._parse(data, record[1])    # reads only, sets nothing aside
            except core.Linked as e:
                yield _linked(e)
                continue
            except save_records.NewerRecord:
                yield Refusal("save_newer", f"The save record {folder / name} is from a newer release.",
                              "update the Hub to the release that wrote it")
                continue
            except (core.Unreadable, OSError, ValueError):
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
    from ...bridge import registry

    path = source.state / PRINTER_RENAME
    if not core.exists(path):
        return
    try:
        intent = json.loads(core.read_bytes(path))
        if not registry._sound_plan(intent):
            raise ValueError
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
                          f"restore {source.state / item.place} from a backup. Moving storage.xml away instead builds "
                          "the list from the old settings, and later location changes are lost; a damaged set-aside "
                          "copy (.unreadable) can be moved away")


def second_names(source: core.Source) -> tuple[Refusal, ...]:
    """Source files root will not act on (D520), found before anything stops: a file with another name, one refusal for
    all its names, and a file of a user who is none of the Hub's."""
    names: dict[tuple[int, int], list[str]] = {}    # (device, file number) -> the names with more than one
    foreign, allowed = [], None
    with core.anchored(source):
        for root in (source.etc, source.state, source.web, source.inventory, source.backups and source.backups /
                     "klipper-follow-queue", source.backups and source.backups / "klipper-follow-queue.work"):
            if root is None:
                continue
            for path, info in core.tree(root):      # a file the Hub removes meanwhile is left out
                if not stat.S_ISREG(info.st_mode):
                    continue
                if info.st_nlink > 1:
                    names.setdefault((info.st_dev, info.st_ino), []).append(str(path))
                if os.name != "nt":
                    allowed = allowed if allowed is not None else conversion_files.owners(source)
                    if info.st_uid not in allowed:
                        foreign.append(Refusal("owner", f"{path} belongs to another user (uid {info.st_uid}).",
                                               "give it to the service that uses it, then check again"))
    return (*(_two_names(sorted(found)) for found in sorted(names.values(), key=min)), *foreign)


def _two_names(names: list[str]) -> Refusal:
    if len(names) == 1:
        return Refusal("second_name", f"{names[0]} has a second name (a hard link) outside the source folders.",
                       f"find it (sudo find / -xdev -samefile {names[0]}) and remove that one, not this file")
    upload = [name for name in names if "quarantine" in Path(name).parts]
    which = f"remove {upload[0]}, the finished upload's leftover" if upload else "remove one of them, never all"
    return Refusal("second_name", f"{' and '.join(names)} are one file under two names (a hard link).",
                   f"{which}, then check again")


def unfinished_work(source: core.Source) -> tuple[Refusal, ...]:
    try:
        with core.anchored(source):
            return (*second_names(source), *refused_storage(source), *unfinished_renames(source),
                    *unfinished_saves(Path(source.state)))
    except core.Linked as e:
        return (_linked(e),)
    except (OSError, core.Unreadable) as e:
        return (Refusal("unreadable", f"The Hub's state folder cannot be read ({type(e).__name__}).",
                        "correct the folder's rights, then check again"),)


def source_size(source: core.Source) -> int:
    """Bytes of the regular files under the source folders, each file once, without the backups. OSError when a folder
    cannot be listed, core.Linked when a link stands in place of one."""
    skip = os.path.abspath(source.backups) if source.backups is not None else None
    seen: dict[tuple[int, int], int] = {}       # (device, inode) -> size
    with core.anchored(source):
        for root in (source.etc, source.state, source.web, source.inventory):
            for _path, info in core.tree(root, skip):
                if stat.S_ISREG(info.st_mode):
                    seen[(info.st_dev, info.st_ino)] = info.st_size
    return sum(seen.values())


def newest_backup() -> Backup | None:
    """The newest verified backup of this Hub, by the time its manifest states."""
    from ...backup import archive, assurance
    from ...backup.policy import BackupError, host

    best, rank = None, ()
    for entry in archive.listing():         # newest file first
        if best is not None and rank[1] and time.time() - entry.at > MAX_BACKUP_AGE:
            break                           # a fresh one is found and this file and all after it are old
        try:
            result = assurance.inspect_retained(entry.name)
            made = datetime.strptime(result.get("created") or "", "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except (BackupError, ValueError):
            continue
        if result.get("integrity") != "verified" or result.get("host") != host():
            continue
        found = Backup(made, bool(result.get("enterprise")), result.get("inventory") or "")
        age = time.time() - found.at
        # not from the future, then fresh, then holding the inventory and the database, then the newest
        of = (age >= -CLOCK_SLACK, age <= MAX_BACKUP_AGE, found.inventory == NATIVE, found.database, found.at)
        if best is None or of > rank:
            best, rank = found, of
        if all(of[:4]):
            break
    return best


def read_database(connection, roles: dict[str, str]) -> Database:
    """The database's side of the check, over a read-only owner connection."""
    from psycopg import sql

    from . import conninfo

    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('server_version_num')::int / 10000, pg_get_userbyid(datdba),"
                    " pg_encoding_to_char(encoding), datcollate, datlocprovider FROM pg_database WHERE datname = current_database()")
        major, owner, encoding, collation, provider = cur.fetchone()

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
        records, web_paired, own_events = 0, (), ()
        for table in ("audit.event", "identity.app_user"):
            if exists(table):
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(*table.split("."))))
                records += cur.fetchone()[0]
        if exists("audit.event"):
            from ...web import slots
            cur.execute("SELECT subject_id FROM audit.event WHERE kind = %s AND subject_type = 'device' "
                        "AND subject_name = %s", (import_registry.WEB_EVENT, slots.DEVICE_NAME))
            web_paired = tuple(row[0] for row in cur.fetchall())
            cur.execute("SELECT id FROM audit.event WHERE kind = ANY(%s)", (list(import_registry.OWN_EVENTS),))
            own_events = tuple(row[0] for row in cur.fetchall())
        return Database(
            major=major, owner=owner, expected_owner=names["owner"], encoding=encoding, collation=collation,
            schema=schema, cutover_row=filled(f"{dm.SINGLETON_SCHEMA}.{dm.SINGLETON_NAME}"),
            missing_tables=tuple(t for t in JOURNAL_TABLES if not exists(t)),
            missing_roles=tuple(sorted(set(names.values()) - present)),
            leftovers=tuple(t for t in (*targets, "sw_meta.import_pending") if filled(t)),
            records=records, web_paired=web_paired, provider=provider,
            own_events=own_events)


def _database_facts() -> tuple[bool, Database | None, str]:
    """(remote, what it answered, why it did not)."""
    from . import conninfo

    try:
        import psycopg
    except ImportError:
        return False, None, "driver"
    try:
        cfg = conninfo.load_config()
        params = conninfo.build_conninfo_params(cfg, "owner")
    except Exception:  # noqa: BLE001 - no settings to connect with
        return False, None, "settings"
    remote = cfg.mode == "remote"
    try:
        connection = psycopg.connect(**params)     # params carry the connect timeout
    except psycopg.OperationalError:
        # a server that takes connections refused this one: its words depend on its language
        ping = psycopg.pq.PGconn.ping(psycopg.conninfo.make_conninfo(**params).encode())
        if ping == psycopg.pq.Ping.OK:
            return remote, None, "login"
        return remote, None, "remote" if remote else "local"       # silent, or still starting
    except psycopg.Error:
        return remote, None, "check"
    try:
        with connection:
            connection.read_only = True
            return remote, read_database(connection, dict(cfg.roles)), ""
    except psycopg.Error:
        return remote, None, "check"


def gather(source: core.Source | None = None) -> Facts:
    """Read everything the check needs. What cannot be read counts against the conversion."""
    source = source or core.Source.installed()
    try:
        seals = tuple(str(p) for p in dm.find_seals())
    except OSError as e:
        seals = (f"(the seal search failed: {type(e).__name__})",)
    seeded = import_registry.Seeded(source)
    user_data, stopping, listed = read_sources(source, seeded=seeded)
    unfinished = (*unfinished_work(source), *stopping)
    try:
        size = source_size(source)
    except core.Linked as e:
        size = 0
        unfinished += (_linked(e),)
    except (OSError, core.Unreadable) as e:
        size = 0
        unfinished += (Refusal("unreadable", f"A source folder cannot be listed ({type(e).__name__}).",
                               "correct the folder's rights, then check again"),)
    try:
        with core.anchored(source):
            inventory_db = source.inventory / "inventory.db"
            inventory_file = core.is_file(inventory_db) or core.is_link(inventory_db)     # I01 names a link
    except core.Linked as e:
        inventory_file = True
        unfinished += (_linked(e),)
    remote, database, note = _database_facts()
    state = Path(source.state)
    return Facts(
        mode=dm.read_mode().mode, seals=seals, remote=remote, database=database, database_note=note,
        backend=config.load().get("inventory_backend") or "spoolman",    # unset is the old outside inventory
        inventory_file=inventory_file,
        user_data=user_data, seeded_device=seeded.device, seeded_events=seeded.events, source_bytes=size,
        free_bytes=shutil.disk_usage(state if state.exists() else state.parent).free,
        backup=newest_backup(), unfinished=unfinished, listed=listed)


def check(source: core.Source | None = None) -> Report:
    """The read-only check of this Hub."""
    from . import cluster, migrate

    return evaluate(gather(source), now=time.time(), schema=migrate.schema_requirement()[0],
                    majors=cluster.SUPPORTED_MAJORS)


def prepare_backup() -> Path:
    """An encrypted backup with the Enterprise database in it, whether or not Enterprise is saved on. The settings are
    not changed. Run it before the check, with the database started."""
    from ...backup import archive

    return archive.create(database=True, actor="cli")
