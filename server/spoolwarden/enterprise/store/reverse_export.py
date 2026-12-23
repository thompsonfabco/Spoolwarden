"""The reverse export of a converted Hub (T07-3, plan DB-01-T07 5.6): the database as the files HOME reads.

`export` writes a new folder: `etc`, `state`, `web`, `inventory` and `backups` in the form the import adapters read, one
JSON file for every database table under `native`, a verified encrypted backup under `backup` and a signed report last.
The database, the mode, the seals and the archive are only read.

Nothing is left out silently. Every registry entry has a writer in `WRITERS` (`reverse_export_writers`), or a reason in
`NOT_CARRIED`. What was
written is read again with the import adapters and every row is looked up in the database by the import's own
comparison (`conversion_validate`); a row that is not there, or a count that differs, refuses the export. A column a
legacy file has no place for is named in `LOSSY`; its value is in the table's JSON file."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ... import hostlayout
from ... import datastore_mode as dm
from ...import_adapters import core
from . import conversion_import as ci
from . import conversion_validate as cv
from . import import_registry
from .reverse_export_writers import (
    HUB_DOCUMENTS, NOT_CARRIED, ORDER_FIRST, ROOTS, SECRET_STORES, WRITERS, Data, ExportRefused, Out, _nothing,
    iso, js, source_of, xml,
)

REPORT = "export-report.json"                   # written last: a folder without it is unfinished
SIGNATURE = "export-report.sig"                 # the report's Ed25519 signature, written just before it gets its name
MARKER = "UNFINISHED"                           # there from the first write until the report has its name
REPORT_VERSION = 1                              # raised when the report's fields change
NATIVE_VERSION = 1                              # schema version of the files under native/
NATIVE = "native"                               # one JSON file for each database table
BACKUP = "backup"                               # the verified encrypted backup
SIGNING_KEY = "export-signing.key"              # the private key's name, beside the mode record (root only)
TRUST_DIR = Path("/etc/spoolwarden-export-trust")    # the public key: outside every path a purge removes
TRUST_NAME = "export.pub"                       # the public key's file in it
SPARE_BYTES = 256 * 1024 * 1024                 # asked for beyond the estimate of what will be written
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")    # PostgreSQL's own
SECRET_COLUMNS = ("value_enc", "password_hash", "token_enc", "secret_enc", "private_key_enc")  # never in native/
FORBIDDEN_TARGETS = ("/etc", "/var/lib", "/var/backups", "/opt", "/usr", "/boot", "/proc", "/sys", "/dev", "/run")   # no export there, below or above
USERS = {"state": hostlayout.HUB_USER, "web": hostlayout.WEB_USER, "inventory": hostlayout.INVENTORY_USER,
         "backups": hostlayout.HUB_USER}        # who owns a root's files on a Hub; etc stays root's

LOSSY = {           # table -> columns a legacy file has no place for, so they are not compared
    "inventory.usage_entry": ("print_row", "run", "attempt", "used_before", "event_published", "event_material",
                              "undone_at"),
    "audit.chain_head": ("chain_id", "chain_hash", "pruned_below", "pruned_anchor_hash"),
    "audit.siem_target": ("last_id", "failures", "gaps", "anchored_at", "anchored_id", "anchor_event_id",
                          "retry_at", "stuck_id", "stuck_n", "last_error"),
    "delivery.webhook_rule": ("position",),
    "delivery.pm_webhook_seen": ("seen_at",),
    "ops.follow_queue": ("id", "batch_id"),
    "intake.read_stamp": ("id",),
    "devices.station_request": ("row_id",),
    "profiles.line_invalid": ("seq",),
    "inventory.save_intent": ("dataset_generation",),
}
NO_COUNT = ("audit.siem_target", "audit.chain_head", "ops.inventory_selection", "devices.pairing_invite",
            "devices.pairing_spent_code")       # row counts the files do not decide
DB_EVENT = "chain_version = 1"                  # the events of before the move: their file chain holds them
SINCE_THE_MOVE = ("chain_version", "security", "stored_at", "at", "actor_user_id", "prev_hash", "hash")    # event columns the database sets after the move
AFTER_A_REFUSAL = ("Nothing on this Hub was changed and it stays on PostgreSQL. Remove the export folder; the named "
                   "record is what to report or repair before trying again")     # ends every refusal that names a record


def _step(name: str) -> None:
    """A place a test can stop the export at."""


def _count(data: Data, table: str, adapter: core.Adapter) -> int:
    from psycopg import sql

    query = sql.SQL("SELECT count(*) FROM {}").format(ci._identifier(table))
    if table == "ops.sealed_secret":
        query += sql.SQL(" WHERE store = {}").format(sql.Literal(SECRET_STORES[adapter.codes[0]]))
    elif table == "ops.hub_document":
        query += sql.SQL(" WHERE name = {}").format(sql.Literal(HUB_DOCUMENTS[adapter.codes[0]]))
    elif table == "audit.event":
        query += sql.SQL(" WHERE " + DB_EVENT)
    elif table == "ops.hub_usage_state":
        query += sql.SQL(" WHERE kind IN ('plan', 'last_print')")    # the other kinds have no legacy file
    elif table == "inventory.save_intent":
        query += sql.SQL(" WHERE producer = 'import'")
    elif table == "intake.failed_read":
        query += sql.SQL(" WHERE holder = 'hub'")
    elif table == "intake.failed_read_photo":
        query += sql.SQL(" WHERE holder = 'hub'")
    return data.connection.execute(query).fetchone()[0]


def compare(data: Data, folder: Path, adapters=import_registry.ADAPTERS, out: Out | None = None) -> dict[str, dict]:
    """Read the export with the import adapters and look every row up in the database. {codes: {"rows": {table: n},
    "digest": ...}}; ExportRefused naming the stores and tables that differ."""
    tables, faults, found = cv._Tables(data.connection), [], {}
    shortened = set(out.shortened) if out else set()    # named in the report, so their refusal is expected
    unchained = set(out.unchained) if out else set()    # written without what only the database keeps of them
    seen: set[int] = set()                              # the unchained events the adapter gave back
    source = source_of(folder)
    requests = [r["row_id"] for r in data.rows("devices.station_request", "row_id")]
    for adapter in adapters:
        name, counts = " ".join(adapter.codes), {t: 0 for t in adapter.tables}
        result = core.run(adapter, source)
        for refused in result.refused:
            if refused.code not in NOT_CARRIED and not _expected(refused) and not _is_shortened(refused, shortened):
                faults.append(f"{name}: {refused.place}: {refused.reason}")
        for row in result.rows:
            if row.table == "audit.event" and row.key[0] in unchained:
                seen.add(row.key[0])
                values = {k: v for k, v in row.values.items() if k not in SINCE_THE_MOVE}
                if not tables.has(row.table, values, values):
                    faults.append(f"{name}: event {row.key[0]} is not in the database as exported")
                continue
            counts[row.table] += 1
            if row.table == ci.IDENTITY_TABLE:
                continue
            if core.SECRET_COLUMN in row.values:
                key = row.values["key"]
                if row.values["store"] == "C15":        # filed under the database's row number
                    number, _, field = key.partition(":")
                    key = f"{requests[int(number) - 1]}:{field}"
                if data.secrets(row.values["store"]).get(key) != row.values[core.SECRET_COLUMN]:
                    faults.append(f"{name}: a secret differs or is missing")
                continue
            values = {k: v for k, v in row.values.items() if k not in LOSSY.get(row.table, ())}
            if row.table == "ops.hub_usage_state" and values["kind"] == "plan":
                values = _as_the_import_takes_it(data, values)
            if values and not tables.has(row.table, values, values):
                faults.append(f"{name}: record {row.key!r} of {row.table} is not in the database as exported")
        for table, n in counts.items():
            left = len(shortened) if table == "audit.event" else 0
            if table not in NO_COUNT and (there := _count(data, table, adapter) - left) != n:
                faults.append(f"{name}: {table} holds {there} rows, the export {n}")
        found[name] = {"rows": counts, "digest": result.digest}
    stores = set(SECRET_STORES.values())
    for (store,) in data.connection.execute("SELECT DISTINCT store FROM ops.sealed_secret").fetchall():
        if store not in stores:
            faults.append(f"secrets of store {store} have no legacy form")
    if unchained - seen:
        faults.append(f"events since the move are not read back: {sorted(unchained - seen)[:10]}")
    if faults:
        raise ExportRefused("the export does not match the database: " + "; ".join(sorted(set(faults))[:20])
                            + ". " + AFTER_A_REFUSAL)
    return found


def _as_the_import_takes_it(data: Data, values: dict) -> dict:
    """The kept settlement plan's row with the body the database holds when the import's own reading of that body gives
    `values`: the import makes a due deduction wait for the owner, so the texts differ for a plan still under way."""
    from ...inventory import import_rows

    for row in data.rows("ops.hub_usage_state"):
        if all(row[k] == values[k] for k in ("kind", "printer", "name")):
            taken = json.dumps(import_rows._carried(json.loads(row["body"])), allow_nan=False, separators=(",", ":"))
            if taken == values["body"]:
                return {**values, "body": row["body"]}
    return values


def _is_shortened(refused: core.Refused, shortened: set[int]) -> bool:
    """The hash-chain refusal of an event the report names as shortened by the import."""
    number = refused.place.rpartition(" id ")[2]
    return (refused.code == "O01" and refused.reason == "the event fails its hash-chain check"
            and number.isdigit() and int(number) in shortened)


def _expected(refused: core.Refused) -> bool:
    """What an adapter says of a faithful copy too: a record the database holds as unreadable, and a folder that has
    a share state and no history record (the row counts still find a record that was left out)."""
    from ...import_adapters import intake

    return refused.reason == intake.CORRUPT or (refused.code == "S15" and refused.reason == intake.NO_NOTE) or (refused.code == "I30" and "30 days" in refused.reason) or (
        refused.code == "O02" and "not recorded as a prune" in refused.reason)


def check_registry(adapters=import_registry.ADAPTERS) -> None:
    """ExportRefused when a registry entry has no writer: never a silent gap."""
    missing = [" ".join(a.codes) for a in adapters if a.codes not in WRITERS]
    nothing = [" ".join(codes) for codes, write in WRITERS.items()
               if write is _nothing and codes != ("O09",) and codes[0] not in NOT_CARRIED]
    if missing or nothing:
        raise ExportRefused("no reverse form for: " + ", ".join(missing + nothing))


# ---------------------------------------------------------------- the database's tables as JSON

def _tables(data: Data) -> list[tuple[str, str]]:
    """Every table of the database: (schema, name)."""
    return data.connection.execute(
        "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname <> ALL(%s) ORDER BY 1, 2",
        (list(SYSTEM_SCHEMAS),)).fetchall()


def table_digests(data: Data) -> dict[str, str]:
    """A digest of each table's rows: what `check` compares to tell whether the database was written since."""
    found = {}
    for schema, name in _tables(data):
        rows = sorted(json.dumps({k: ci._encode(_plain(v)) for k, v in row.items()}, sort_keys=True)
                      for row in data.rows(f"{schema}.{name}"))
        found[f"{schema}.{name}"] = hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()
    return found


def native(data: Data, out: Out) -> dict[str, int]:
    """One versioned JSON file for every table: what no legacy file holds is here. Sealed values and password hashes
    are never written; the file names the columns it leaves out."""
    written = {}
    for schema, name in _tables(data):
        table = f"{schema}.{name}"
        if table == "ops.sealed_secret":
            continue        # secrets leave only in the legacy files
        rows = data.rows(table)
        omitted = sorted({c for row in rows for c in row if c in SECRET_COLUMNS})
        body = {"schema_version": NATIVE_VERSION, "table": table, "omitted_columns": omitted,
                "rows": [{k: ci._encode(_plain(v)) for k, v in row.items() if k not in omitted} for row in rows]}
        out.file(f"{NATIVE}/{table}.json", js(body))
        written[table] = len(rows)
    return written


def _plain(value: Any) -> Any:
    """A column value `ci._encode` and JSON can take."""
    if isinstance(value, memoryview):
        return bytes(value)
    if value is None or isinstance(value, (bool, int, float, str, bytes, datetime, dict, list, tuple)):
        return value
    return str(value)


# ---------------------------------------------------------------- the report and its signature

def public_path() -> Path:
    return TRUST_DIR / TRUST_NAME


def signing_key(private: Path, public: Path):
    """The installation's export key, made on first use: the private half root's alone, the public half outside every
    path a purge removes. The public file is what a check trusts."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        raw = private.read_bytes()
    except FileNotFoundError:
        raw = Ed25519PrivateKey.generate().private_bytes_raw()
        fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            os.fsync(handle.fileno())
    key = Ed25519PrivateKey.from_private_bytes(raw)
    public.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    half = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    temporary = public.with_name(public.name + ".new")
    temporary.write_bytes(half)
    os.chmod(temporary, 0o644)
    os.replace(temporary, public)
    return key


def _sha(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def listing(folder: Path) -> dict[str, dict]:
    """{relative path: size, sha256, mode, uid, gid} of every file of the export but the report's own."""
    found = {}
    for top, folders, files in os.walk(folder):
        folders.sort()
        for name in sorted(files + [f for f in folders if os.path.islink(os.path.join(top, f))]):
            path = Path(top) / name
            relative = path.relative_to(folder).as_posix()
            if relative in (REPORT, SIGNATURE, MARKER, REPORT + ".new"):
                continue
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                found[relative] = {"size": -1, "sha256": "", "mode": 0, "uid": info.st_uid, "gid": info.st_gid}
                continue
            found[relative] = {"size": info.st_size, "sha256": _sha(path), "mode": stat.S_IMODE(info.st_mode),
                               "uid": info.st_uid, "gid": info.st_gid}
    return found


def check(folder: Path, public: Path | None = None, cutover_id: str | None = None,
          connection: Any | None = None) -> dict:
    """The report of a finished export whose every file is as listed; ExportRefused otherwise. `public`: the trusted
    public key (never one from the folder). `cutover_id`: the installation the report must be of. The report comes
    with `age_seconds` and, with a `connection` to the database, `written_since`: the tables that changed."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    folder, public = Path(folder), Path(public or public_path())
    if os.path.lexists(folder / MARKER) or not (folder / REPORT).is_file():
        raise ExportRefused(f"{folder} is not a finished export")
    try:
        raw, signature = (folder / REPORT).read_bytes(), (folder / SIGNATURE).read_bytes()
        Ed25519PublicKey.from_public_bytes(public.read_bytes()).verify(signature, raw)
    except (OSError, ValueError, InvalidSignature):
        raise ExportRefused("the report's signature does not fit this installation's export key") from None
    report = json.loads(raw)
    if report.get("report_version") != REPORT_VERSION:
        raise ExportRefused("the report is of another version")
    if cutover_id is not None and report.get("cutover_id") != cutover_id:
        raise ExportRefused("the report is of another installation")
    now, listed = listing(folder), report["files"]
    wrong = [f"missing: {p}" for p in sorted(set(listed) - set(now))]
    wrong += [f"added: {p}" for p in sorted(set(now) - set(listed))]
    wrong += [f"changed: {p}" for p in sorted(set(now) & set(listed))
              if (now[p]["size"], now[p]["sha256"]) != (listed[p]["size"], listed[p]["sha256"])]
    if wrong:
        raise ExportRefused("the export is not as its report says: " + "; ".join(wrong[:20]))
    written = datetime.strptime(report["written_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    report["age_seconds"] = max(0, int((datetime.now(timezone.utc) - written).total_seconds()))
    if connection is not None:
        then, today = report["table_digests"], table_digests(Data(connection))
        report["written_since"] = sorted(t for t in {*then, *today} if then.get(t) != today.get(t))
    return report


# ---------------------------------------------------------------- the target and the run

def target(folder: Path, forbidden=FORBIDDEN_TARGETS, owner: int = 0) -> Path:
    """The folder to write into: new, or empty and `owner`'s alone, with no folder on the way that another user can
    change, and on none of the program's own folders."""
    folder = Path(os.path.abspath(folder))
    if Path(os.path.realpath(folder)) != folder:
        raise ExportRefused(f"{folder} goes through a link")
    for root in forbidden:
        if folder == Path(root) or Path(root) in folder.parents or folder in Path(root).parents:
            raise ExportRefused(f"{folder} is on the system's or the program's own folders ({root})")
    for parent in folder.parents:
        info = os.lstat(parent) if os.path.lexists(parent) else None
        if info is None:
            continue
        open_to_others = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        if info.st_uid not in (0, owner) or open_to_others:
            raise ExportRefused(f"another user can change {parent}")
    if os.path.lexists(folder):
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode):
            raise ExportRefused(f"{folder} is not a folder")
        if os.path.lexists(folder / MARKER):
            raise ExportRefused(f"{folder} holds an unfinished export: remove it, then run this again")
        if os.listdir(folder):
            raise ExportRefused(f"{folder} is not empty")
        if info.st_uid != owner or info.st_mode & 0o077:
            raise ExportRefused(f"{folder} must be {'root' if owner == 0 else 'this user'}'s alone (mode 0700)")
    elif not folder.parent.is_dir():
        raise ExportRefused(f"{folder.parent} is not there")
    return folder


def needed_bytes(data: Data, source: core.Source) -> int:
    """About what the export takes: the database twice (files and JSON), the backup and the settings."""
    size = data.connection.execute("SELECT pg_database_size(current_database())").fetchone()[0]
    settings = sum(p.stat().st_size for p in Path(source.etc).rglob("*") if p.is_file())
    return 3 * size + 2 * settings + SPARE_BYTES


def _settings(source: core.Source, out: Out) -> None:
    """The settings folder's own files (config.xml, certificates): they stay files on a converted Hub. Sealed
    sources, the Enterprise folder and what a writer makes are left to the writers."""
    top = Path(source.etc)
    taken = {"enterprise", "anthropic_key", "local_intake_token", "github_token", "inventory-api-clients.xml"}
    for folder, folders, files in os.walk(top):
        folders[:] = sorted(f for f in folders if not (Path(folder) == top and f in taken)
                            and not f.endswith(dm.SEAL_SUFFIX))
        for name in sorted(files):
            path = Path(folder) / name
            info = os.lstat(path)
            if (Path(folder) == top and name in taken) or name.endswith(dm.SEAL_SUFFIX) \
                    or not stat.S_ISREG(info.st_mode):
                continue
            out.file(f"etc/{path.relative_to(top).as_posix()}", path.read_bytes(),
                     mode=stat.S_IMODE(info.st_mode) & 0o755, when=info.st_mtime)


def _owners() -> dict[str, tuple[int, int]]:
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return {}
    import pwd

    found = {}
    for root, user in USERS.items():
        try:
            entry = pwd.getpwnam(user)
        except KeyError:
            continue
        found[root] = (entry.pw_uid, entry.pw_gid)
    return found


def write_files(data: Data, out: Out, live: core.Source, adapters=import_registry.ADAPTERS) -> dict:
    """The legacy files, checked against the database, and the JSON tables. Returns the report's `stores` and
    `tables`."""
    check_registry(adapters)
    for root in ROOTS:
        out.folder(root)
    _settings(live, out)
    for adapter in sorted(adapters, key=lambda a: a.codes not in ORDER_FIRST):
        _step("write " + adapter.codes[0])
        try:
            WRITERS[adapter.codes](data, out)
        except ExportRefused:
            raise
        except Exception as e:  # noqa: BLE001 - whatever a record does to its writer, the refusal names the store
            raise ExportRefused(f"a record of store {' '.join(adapter.codes)} ({', '.join(adapter.tables)}) cannot "
                                f"be written as a file ({type(e).__name__}). " + AFTER_A_REFUSAL) from e
    _step("check")
    stores = compare(data, out.top, adapters, out)
    _step("native")
    events = {"old_chain_unproven": out.shortened, "unchained": len(out.unchained), "only_in_native": out.only_native}
    return {"stores": stores, "tables": native(data, out), "events": events, "notes": _notes(events),
            "table_digests": table_digests(data)}


def _notes(events: dict) -> list[str]:
    """What the person must know about the events, in plain words."""
    notes = []
    if events["old_chain_unproven"]:
        ids = ", ".join(str(i) for i in events["old_chain_unproven"][:20])
        notes.append(f"Events {ids}: the move to PostgreSQL shortened their text. They are written as they are, so "
                     "the old hash chain cannot be proven past them, and a later move refuses them. The rows are in "
                     "native/audit.event.json.")
    if events["unchained"]:
        notes.append(f"{events['unchained']} events since the move are in the event files without a chain hash.")
    if events["only_in_native"]:
        notes.append(f"{events['only_in_native']} events since the move (security records among them) are only in "
                     "native/audit.event.json: the local event files cannot show them.")
    return notes


def export(folder: Path, connection: Any, live: core.Source, *, backup: Callable[[Path], Path], private: Path,
           public: Path, forbidden=FORBIDDEN_TARGETS, owner: int = 0, say: Callable[[str], None] = print) -> dict:
    """Write the export into `folder`. The caller holds the transition lock and has stopped the writers. `backup(dir)`
    writes a verified encrypted backup into `dir` and returns it. Nothing outside `folder` changes but the signing
    key, made on first use. Returns the report."""
    folder = target(folder, forbidden, owner)
    data = Data(connection)
    identity = connection.execute("SELECT cutover_id FROM sw_meta.datastore_singleton").fetchone()
    if identity is None:
        raise ExportRefused("the database holds no conversion record")
    check_registry()
    free = shutil.disk_usage(folder if folder.exists() else folder.parent).free
    need = needed_bytes(data, live)
    if free < need:
        raise ExportRefused(f"not enough free space: about {need // 2**20} MB are needed, {free // 2**20} MB are free")
    connection.rollback()
    folder.mkdir(mode=0o700, exist_ok=True)
    out = Out(folder, _owners())
    out.file(MARKER, b"This export is not finished. Remove the folder and run the command again.\n")
    say("Writing a verified encrypted backup first.")
    out.folder(BACKUP)
    _step("backup")
    archive = backup(folder / BACKUP)
    say("Writing the files.")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snapshot = connection.execute("SELECT pg_current_snapshot()::text, now()").fetchone()
        written = write_files(data, out, live)
    report = {"report_version": REPORT_VERSION, "registry_version": import_registry.REGISTRY_VERSION,
              "cutover_id": str(identity[0]), "snapshot": snapshot[0], "written_at": iso(snapshot[1]),
              "folder": str(folder), "backup": archive.relative_to(folder).as_posix(), **written,
              "not_carried": {**NOT_CARRIED, "ops.hub_usage_state": "rows of the kinds klipper and address", **{t: "columns " + ", ".join(c) for t, c in LOSSY.items()}},
              "files": listing(folder)}
    raw = js(report)
    _step("sign")
    out.file(SIGNATURE, signing_key(private, public).sign(raw))
    out.file(REPORT + ".new", raw)
    _step("publish")
    os.replace(folder / (REPORT + ".new"), folder / REPORT)
    (folder / MARKER).unlink()
    fd = os.open(folder, os.O_RDONLY) if os.name == "posix" else None
    if fd is not None:
        os.fsync(fd)
        os.close(fd)
    return report
