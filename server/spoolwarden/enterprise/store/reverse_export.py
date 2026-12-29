"""The reverse export of a converted Hub (T07-3, plan DB-01-T07 5.6): the database as the files HOME reads.

`export` writes a new folder: `etc`, `state`, `web`, `inventory` and `backups` in the form the import adapters read, one
JSON file for every database table under `native`, a verified encrypted backup under `backup` and a signed report last.
The database, the mode, the seals and the archive are only read. Which settings files go out, and the owners and modes
of the folders, are in `reverse_export_settings`.

Nothing is left out silently. Every registry entry has a writer in `WRITERS` (`reverse_export_writers`), or a reason in
`NOT_CARRIED`. What was
written is read again with the import adapters and every row is looked up in the database by the import's own
comparison (`conversion_validate`); a row that is not there, or a count that differs, refuses the export. A column a
legacy file has no place for is named in `LOSSY`; its value is in the table's JSON file."""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import os
import shutil
import stat
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ... import config
from ... import datastore_mode as dm
from ... import pairing
from ...import_adapters import core
from ...import_adapters import state as adapter_state
from ...web import slots
from . import conversion_import as ci
from . import conversion_validate as cv
from . import import_registry
from . import reverse_export_settings as settings_files
from .reverse_export_columns import ALLOWED, WITHHELD
from .reverse_export_native import NATIVE, columns as columns_of_data, native, table_digests
from .reverse_export_writers import (
    HUB_DOCUMENTS, NOT_CARRIED, ORDER_FIRST, ROOTS, SECRET_STORES, WRITERS, Data, ExportRefused, Out, _nothing,
    _scoped_name, iso, js, source_of, xml,
)

REPORT = "export-report.json"                   # written last: a folder without it is unfinished
SIGNATURE = "export-report.sig"                 # the report's Ed25519 signature, written just before it gets its name
MARKER = "UNFINISHED"                           # there from the first write until the report has its name
REPORT_VERSION = 1                              # raised when the report's fields change
BACKUP = "backup"                               # the verified encrypted backup
SIGNING_KEY = "export-signing.key"              # the private key's name, beside the mode record (root only)
TRUST_DIR = Path("/etc/spoolwarden-export-trust")    # the public key: outside every path a purge removes
TRUST_NAME = "export.pub"                       # the public key's file in it
SPARE_BYTES = 256 * 1024 * 1024                 # asked for beyond the estimate of what will be written
FORBIDDEN_TARGETS = ("/etc", "/var/lib", "/var/backups", "/opt", "/usr", "/boot", "/proc", "/sys", "/dev", "/run")   # no export there, below or above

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


# what the command and report say a HOME Hub does not get
ONLY_IN_NATIVE = ("Only in native/, which a HOME Hub does not read: saves made after the move, users and roles, the "
                  "sign-in policy, production records and inventory receipts.")
# what the command and report say leaves in no file at all
IN_NO_FILE = ("In no file outside backup/: password hashes, second-factor seeds, session keys, the sealed "
              "Enterprise settings (set them again in a later move), pairing codes and unfinished uploads. The hashes of codes and tokens are left out of native/ only: the ones a Hub "
              "without PostgreSQL needs are in state/devices.json, state/pc-sync-bindings.json, state/web/reader_tokens, "
              "state/reads.json and web/oauth.json.")
# what the command and report say backup/ is
IN_BACKUP = ("backup/ is an encrypted backup with everything in it, password hashes too. Its password is not in the "
             "folder: keep it, and keep the folder as safe as the Hub.")


def columns_of(connection: Any) -> dict[str, tuple[str, ...]]:
    """Every table of the database and its columns: what `ALLOWED` and `WITHHELD` classify."""
    return columns_of_data(Data(connection))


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


def compare(data: Data, folder: Path, adapters=import_registry.ADAPTERS, out: Out | None = None,
            settings: dict | None = None) -> dict[str, dict]:
    """Read the export with the import adapters and look every row up in the database. {codes: {"rows": {table: n},
    "digest": ...}}; ExportRefused naming the stores and tables that differ. `settings`: what etc/config.xml must say."""
    tables, faults, found = cv._Tables(data.connection), [], {}
    shortened = set(out.shortened) if out else set()    # named in the report, so their refusal is expected
    unchained = set(out.unchained) if out else set()    # written without what only the database keeps of them
    rebuilt = out.rebuilt if out else set()             # plans of finished prints: the database keeps none
    caught_up = out.caught_up if out else set()         # held plans written as the ledger has them
    seen: set[int] = set()                              # the unchained events the adapter gave back
    targets = tuple(r["target"] for r in data.rows("audit.siem_target", "target"))     # one is enough to have a cursor
    source = source_of(folder, targets)
    requests = [r["row_id"] for r in data.rows("devices.station_request", "row_id")]

    unnamed = _unnamed(data, source, faults)     # environment files the import cannot name: compared here
    if out is not None:
        out.unnamed = len(unnamed.keys() | _own_scopes(data))

    def look(name: str, counts: dict, row: core.Row) -> None:
        if row.table == "audit.event" and row.key[0] in unchained:
            seen.add(row.key[0])
            values = {k: v for k, v in row.values.items() if k not in SINCE_THE_MOVE}
            if not tables.has(row.table, values, values):
                faults.append(f"{name}: event {row.key[0]} is not in the database as exported")
            return
        if row.table == "ops.hub_usage_state" and row.key[0] == "plan" and row.key[1:] in rebuilt:
            return
        counts[row.table] += 1
        if row.table == "ops.hub_usage_state" and row.key[0] == "plan" and row.key[1:] in caught_up:
            return
        if row.table == ci.IDENTITY_TABLE:
            return
        if core.SECRET_COLUMN in row.values:
            key = row.values["key"]
            if row.values["store"] == "C15":        # filed under the database's row number
                number, _, field = key.partition(":")
                key = f"{requests[int(number) - 1]}:{field}"
            if data.secrets(row.values["store"]).get(key) != row.values[core.SECRET_COLUMN]:
                faults.append(f"{name}: a secret differs or is missing")
            return
        values = {k: v for k, v in row.values.items() if k not in LOSSY.get(row.table, ())}
        if row.table == "ops.hub_usage_state" and values["kind"] == "plan":
            values = _as_the_import_takes_it(data, values)
        if values and not tables.has(row.table, values, values):
            faults.append(f"{name}: record {row.key!r} of {row.table} is not in the database as exported")

    for adapter in adapters:
        name, counts = " ".join(adapter.codes), {t: 0 for t in adapter.tables}
        if adapter.codes == ("O40",):
            result, counts = _artifacts(data, source, adapter, faults)
        else:
            result = core.run(adapter, source, functools.partial(look, name, counts))
        for refused in result.refused:
            if refused.code not in NOT_CARRIED and not _expected(refused) and not _is_shortened(refused, shortened) \
                    and not ((refused.code, refused.place) in unnamed):
                faults.append(f"{name}: {refused.place}: {refused.reason}")
        for table, n in counts.items():
            left = len(shortened) if table == "audit.event" else 0
            left += sum(n_rows for t, n_rows in unnamed.values() if t == table)
            if adapter.codes != ("O40",) and table not in NO_COUNT \
                    and (there := _count(data, table, adapter) - left) != n:
                faults.append(f"{name}: {table} holds {there} rows, the export {n}")
        found[name] = {"rows": counts, "digest": result.digest}
    _plan_amounts(data, Path(folder), rebuilt, caught_up, faults)
    stores = set(SECRET_STORES.values())
    for (store,) in data.connection.execute("SELECT DISTINCT store FROM ops.sealed_secret").fetchall():
        if store not in stores:
            faults.append(f"secrets of store {store} have no legacy form")
    if unchained - seen:
        faults.append(f"events since the move are not read back: {sorted(unchained - seen)[:10]}")
    if settings is not None and _files_settings(Path(folder) / "etc") != settings:
        faults.append("the settings in etc/config.xml are not the database's")
    if faults:
        raise ExportRefused("the export does not match the database: " + "; ".join(sorted(set(faults))[:20])
                            + ". " + AFTER_A_REFUSAL)
    return found


def _plan_amounts(data: Data, folder: Path, rebuilt: set, caught_up: set, faults: list) -> None:
    """The amounts of the plans that are not compared as rows, against the ledger's own columns: what each deduction
    took off which spool, and in a rebuilt plan also the weight used before it."""
    ledger = {(r["printer_id"], r["id"]): r for r in data.rows("inventory.usage_entry", "printer_id, id")}
    for printer, print_id in sorted(rebuilt | caught_up):
        written = json.loads((folder / "state" / "printers" / printer / "usage" / f"settle-{print_id}.json").read_bytes())
        for row in written["rows"]:
            held = ledger.get((printer, row["id"]))
            if held is None:
                if (printer, print_id) in rebuilt:
                    faults.append(f"the plan of print {print_id} names a deduction the database does not hold")
                continue        # still to be sent: the kept plan alone has it
            same = all(row["entry"].get(name) == held[name] for name in ("grams", "spool_id"))
            if (printer, print_id) in rebuilt:
                same = same and row["used_before"] == held["used_before"]
            if not same:
                faults.append(f"the plan of print {print_id} has another amount than the database for {row['id']}")


def _own_scopes(data: Data) -> set[tuple[str, str]]:
    """{(store, file name)} of the drying and policy files of every scope but the workshop, the only one a Hub without
    multi-user login reads."""
    return {("O12" if folder == "drying" else "O13", Path(_scoped_name(folder, row["scope"], row["authority"])).name)
            for folder, table in (("drying", "monitoring.drying_session"), ("policies", "monitoring.environment_policy"))
            for row in data.rows(table, "scope, authority") if row["scope"] != "workshop"}


def _unnamed(data: Data, source: core.Source, faults: list) -> dict[tuple[str, str], tuple[str, int]]:
    """The drying and policy files of a scope the import cannot name from the files (a signed-in user with no sensor of
    their own, or an earlier inventory): the Hub reads them, the import does not. {(store, file name): (table, rows)}, each
    file's content looked up in the database here."""
    owners, found = adapter_state._owners(source), {}
    for folder, table in (("drying", "monitoring.drying_session"), ("policies", "monitoring.environment_policy")):
        files: dict = {}
        for row in data.rows(table, "scope, authority"):
            name = Path(_scoped_name(folder, row["scope"], row["authority"])).name
            if name.removesuffix(".json") not in owners:
                files.setdefault(name, []).append(row)
        for name, rows in files.items():
            written = json.loads((source.state / "environment" / folder / name).read_bytes())
            same = (set(written) == {r["id"] for r in rows} if folder == "drying"
                    else written == rows[0]["document"])
            if not same:
                faults.append(f"{table}: {name} is not what the database holds")
            found[("O12" if folder == "drying" else "O13", name)] = (table, len(rows))
    return found


def _artifacts(data: Data, source: core.Source, adapter: core.Adapter, faults: list) -> tuple:
    """The print files compared by their bytes, not by the pieces they are kept in: (the adapter's result, the rows of
    each table). The adapter checks a file against the digest in its name and the writer checked the database's pieces."""
    blob, chunk = adapter.tables
    held = {r["digest"]: r["byte_length"] for r in data.rows(blob)}
    read: dict = {}

    def take(row: core.Row) -> None:
        if row.table == blob:
            read[row.values["digest"]] = row.values["byte_length"]

    result = core.run(adapter, source, take)
    if read != held:
        faults.append(f"{' '.join(adapter.codes)}: the exported print files are not the database's "
                      f"({len(read)} files, {len(held)} in the database)")
    chunks = data.connection.execute("SELECT count(*) FROM production.artifact_chunk").fetchone()[0]
    return result, {blob: len(read), chunk: chunks}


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
        made = private.with_name(private.name + ".new")     # a write that fails leaves no half key under the name
        made.unlink(missing_ok=True)
        fd = os.open(made, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(made, private)
        finally:
            made.unlink(missing_ok=True)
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
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:     # whoever runs the export writes into it
            raise ExportRefused(f"{folder} must be {'root' if owner == 0 else 'this user'}'s alone (mode 0700)")
    elif not folder.parent.is_dir():
        raise ExportRefused(f"{folder.parent} is not there")
    return folder


def needed_bytes(data: Data, source: core.Source) -> int:
    """About what the export takes: print files four times (once as files, twice as hex in native/, once in the
    backup), the rest of the database three times (files, JSON, backup) and the settings twice."""
    size, pieces, prints = data.connection.execute(
        "SELECT pg_database_size(current_database()), pg_total_relation_size('production.artifact_chunk'), "
        "(SELECT coalesce(sum(byte_length), 0) FROM production.artifact_blob)").fetchone()
    settings = sum(p.stat().st_size for p in Path(source.etc).rglob("*") if p.is_file())
    return 3 * max(size - pieces, 0) + 4 * int(prints) + 2 * settings + SPARE_BYTES


def _files_settings(etc: Path) -> dict:
    """What a folder's settings files hold, as `config.load_raw` reads them."""
    stored = config._read_xml(etc / "config.xml")
    if stored is not None:
        return config._newer_json(stored, etc / "config.json")
    path = etc / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def hub_settings(data: Data, etc: Path) -> dict | None:
    """The settings the converted Hub runs with: its files' own keys and every other key from the database. None when the
    database holds no settings, so the files are all there is."""
    rows = data.rows("ops.hub_document", where=f"name = '{config.SETTINGS_DOCUMENT}'")
    if not rows:
        return None
    if rows[0]["unreadable"] or rows[0]["doc"] is None:
        raise ExportRefused("the database holds settings it cannot read. " + AFTER_A_REFUSAL)
    boot, moved = config.split_bootstrap(_files_settings(etc))[0], config.split_bootstrap(rows[0]["doc"])[1]
    for key, value in boot.items():
        both = isinstance(value, dict) and isinstance(moved.get(key), dict)
        moved[key] = {**moved[key], **value} if both else value
    return moved


def _settings(source: core.Source, out: Out, settings: dict | None) -> None:
    """The settings folder's listed files as they are (`reverse_export_settings`), and config.xml written from
    `settings` with no marker of a split: HOME reads every key from it. What a writer makes is left to the writers."""
    from ...profiles import statexml

    top = Path(source.etc)
    written = {"anthropic_key", "local_intake_token", "github_token", "inventory-api-clients.xml",
               "enterprise/last-drill.xml"}     # the writers make these from the database
    if settings is not None:
        written |= {"config.xml", "config.json"}
    for folder, folders, files in os.walk(top):
        folders.sort()
        for name in sorted(files):
            path = Path(folder) / name
            relative, info = path.relative_to(top).as_posix(), os.lstat(path)
            goes, why = settings_files.classify(relative)
            if not goes:
                out.left_out[relative] = why or "the program does not know this file"
                if goes is None:
                    out.unknown.append(relative)
            elif relative not in written and stat.S_ISREG(info.st_mode):
                out.file(f"etc/{relative}", path.read_bytes(), mode=stat.S_IMODE(info.st_mode) & 0o755,
                         when=info.st_mtime)
    if settings is not None:
        body = json.dumps(settings, indent=2).encode("utf-8")
        out.file("etc/config.json", body, mode=0o640)
        out.file("etc/config.xml", statexml.dumps("config", {**settings, "json_sha256": hashlib.sha256(body).hexdigest()}),
                 mode=0o640)


def _identity_note(data: Data, settings: dict) -> list[str]:
    """Said when the inventory's address changed after the move: no identity of it is in the database to write."""
    from ... import inventory_identity

    cfg = config._merge(copy.deepcopy(config.DEFAULTS), settings)
    key = inventory_identity.selection_key(*inventory_identity.selected(cfg), False)
    if key in data.selection_epochs or not data.connection.execute(
            "SELECT 1 FROM inventory.usage_entry WHERE inventory_authority IS NOT NULL LIMIT 1").fetchone():
        return []
    return ["The database keeps no identity for the inventory's present address: the new Hub makes its own and "
            "refuses to undo deductions made before."]


# the Hub's own pairings: (root, token file, the device name it signs in as). The database holds only the tokens' hashes
OWN_TOKENS = (("web", "kit_token", slots.DEVICE_NAME), ("state", "intake_kit_token", slots.INTAKE_DEVICE),
              ("state", "cli_kit_token", slots.CLI_DEVICE))


def _own_tokens(live: core.Source, out: Out) -> None:
    """The token files of the Hub's own pairings, so the copied device list stays usable and the new Hub does not pair a
    second time. A file goes only when its token is that very device's (an unpaired one stays behind), and no link is
    followed: the web folder is the web user's."""
    listed = out.top / "state" / "devices.json"
    if not listed.is_file():
        return
    paired = {(d.get("name"), d.get("hash")) for d in json.loads(listed.read_bytes())}
    for root, name, device in OWN_TOKENS:
        try:
            fd = os.open(Path(getattr(live, root)) / name,
                         os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            continue        # never made, removed at an unpair, or a link
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                continue
            data = handle.read(1024)
        if (device, pairing._hash(data.decode("utf-8", "replace").strip())) in paired:
            out.file(f"{root}/{name}", data)


def write_files(data: Data, out: Out, live: core.Source, adapters=import_registry.ADAPTERS) -> dict:
    """The legacy files, checked against the database, and the JSON tables. Returns the report's `stores` and
    `tables`."""
    check_registry(adapters)
    for root in ROOTS:
        out.folder(root)
    held = hub_settings(data, Path(live.etc))
    settings, off = settings_files.home(_files_settings(Path(live.etc)) if held is None else held)
    if held is None and not off:
        settings = None         # the files are all there is, and they go out as they are
    _settings(live, out, settings)
    for adapter in sorted(adapters, key=lambda a: a.codes not in ORDER_FIRST):
        _step("write " + adapter.codes[0])
        try:
            WRITERS[adapter.codes](data, out)
        except ExportRefused:
            raise
        except Exception as e:  # noqa: BLE001 - whatever a record does to its writer, the refusal names the store
            raise ExportRefused(f"a record of store {' '.join(adapter.codes)} ({', '.join(adapter.tables)}) cannot "
                                f"be written as a file ({type(e).__name__}). " + AFTER_A_REFUSAL) from e
    _own_tokens(live, out)
    _step("check")
    stores = compare(data, out.top, adapters, out, settings)
    _step("native")
    events = {"old_chain_unproven": out.shortened, "unchained": len(out.unchained), "only_in_native": out.only_native,
              "unnamed_scope_files": out.unnamed}
    notes = [*_notes(events), *_identity_note(data, _files_settings(Path(live.etc)) if settings is None else settings)]
    if off:
        notes.append(f"Switched off in the exported settings, for a Hub without PostgreSQL: {', '.join(off)}.")
    if out.unknown:
        notes.append("Not copied, because the program does not know these settings files: "
                     + ", ".join(out.unknown[:20]) + ".")
    notes += _unfinished_saves(data)
    return {"stores": stores, "tables": native(data, out), "events": events,
            "modules_off": off, "settings_left_out": out.left_out,
            "notes": [*notes, ONLY_IN_NATIVE, IN_NO_FILE, IN_BACKUP],
            "table_digests": table_digests(data)}


def _unfinished_saves(data: Data) -> list[str]:
    """A note for each Add that is not finished: no file takes its record along, so no Hub finishes it."""
    from ...inventory import save_records as records
    from ...inventory.repository import SAVE_MARK

    open_saves = []             # the records of the Adds that are not closed
    for row in data.rows("intake.save_record", "key", "record IS NOT NULL"):
        try:
            rec = records._parse(bytes(row["record"]), row["key"])
        except ValueError:      # damaged, or of a newer release: Checks names it
            continue
        if rec["phase"] != records.CLOSED:
            open_saves.append(rec)
    if not open_saves:
        return []
    made: dict[str, int] = {}   # the spools in the inventory, by the mark of their save
    for row in data.rows("inventory.spool"):    # the record itself lags behind a Hub that stopped
        payload = row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])
        mark = payload.get(SAVE_MARK)
        if isinstance(mark, dict):
            made[mark.get("save")] = made.get(mark.get("save"), 0) + 1
    return [f"The Add of {rec['at']} is not finished: {made.get(rec['save'], 0)} of {rec['total']} spools are in the "
            "inventory. Check the list before you add the rest." for rec in open_saves]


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
    if events["unnamed_scope_files"]:
        notes.append(f"{events['unnamed_scope_files']} drying or environment policy files belong to a signed-in user "
                     "or an earlier inventory. A Hub without multi-user login does not show these records, and "
                     "a later move to PostgreSQL on a Hub without those users stops at them.")
    return notes


def _claim(folder: Path, existed: bool, forbidden, owner: int) -> None:
    """Make the folder, or take the empty one that was there at the first look, and look again after opening it: one that
    another account made in between, owns or can swap is refused."""
    if not existed:
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            raise ExportRefused(f"{folder} was made by another while the export started") from None
    opened = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        held, named = os.fstat(opened), os.lstat(target(folder, forbidden, owner))
        if held.st_uid != os.geteuid() or held.st_mode & 0o077 or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
            raise ExportRefused(f"{folder} is not this export's alone")
    finally:
        os.close(opened)


def export(folder: Path, connection: Any, live: core.Source, *, backup: Callable[[Path], Path], private: Path,
           public: Path, forbidden=FORBIDDEN_TARGETS, owner: int = 0, say: Callable[[str], None] = print) -> dict:
    """Write the export into `folder`. The caller holds the transition lock and has stopped the writers. `backup(dir)`
    writes a verified encrypted backup into `dir` and returns it. Nothing outside `folder` changes but the signing
    key, made on first use. Returns the report."""
    folder = target(folder, forbidden, owner)
    existed = os.path.lexists(folder)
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
    _claim(folder, existed, forbidden, owner)
    out = Out(folder)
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
    settings_files.give(folder)
    report = {"report_version": REPORT_VERSION, "registry_version": import_registry.REGISTRY_VERSION,
              "cutover_id": str(identity[0]), "snapshot": snapshot[0], "written_at": iso(snapshot[1]),
              "folder": str(folder), "backup": archive.relative_to(folder).as_posix(), **written,
              "not_carried": {**NOT_CARRIED, "only in native/": ONLY_IN_NATIVE, "in no file": IN_NO_FILE,
                              "ops.hub_usage_state": "rows of the kinds klipper and address are only in native/",
                              "backup/": IN_BACKUP},
              "columns_only_in_native": {t: list(c) for t, c in LOSSY.items()},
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
