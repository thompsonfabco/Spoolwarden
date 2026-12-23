"""The proof `uninstall.sh --purge` asks for on a Hub whose data a purge cannot give back (T07-3, plan DB-01-T07 5.6).

Run by the script alone, before it stops or removes anything. A Hub whose mode record says HOME or LEGACY_SPLIT goes on,
unless the script found an activated conversion in its cluster (`--activated`). Every other one needs `--backup FILE`: an
encrypted backup with the database or the signed report of an export (`reverse_export`), of this installation, outside
everything the purge removes. Where no new proof can be made any more, `--discard-database CLUSTER` gives the database up.
A copy of the waiting audit records, and of the database's events when it answers, is put next to the proof. What was
checked goes into `--facts`; `--recheck` looks at it once more after the Hub's services stopped. Exit 0: go on."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ... import backup_io as bio
from ... import datastore_mode as dm
from ...backup import verifier
from . import reverse_export as rx
from . import reverse_export_native as native

MOUNTS = Path("/proc/self/mountinfo")           # the kernel's table of what is mounted where
CHAIN_FILE = "native/audit.chain_head.json"     # the export's file that names the last event of its snapshot
FIELDS_FILE = "native/inventory.field.json"     # the export's field definitions
OWN_EVENT = "backup.finished"                   # written after the snapshot by the backup itself: it holds no data
START_EVENTS = (                                # what the Hub alone writes about itself when its services stop and start
    "hub.started", "check.failed", "check.ok", "condition.cleared", "storage.low", "storage.ok", "device.down",
    "device.up", "cert.expiring")
STAMP = "%Y-%m-%dT%H:%M:%SZ"                    # the form a snapshot's time is shown in and typed back in
NOT_DONE = "Nothing was stopped or removed."    # begins every refusal of the first check
NOT_REMOVED = "Nothing was removed."            # begins every refusal of the second, after the services stopped
USER_TABLES = (                                 # edited by people, often with no event
    "inventory.field", "inventory.filament", "inventory.setting", "inventory.spool", "inventory.vendor")
FIELDS_TABLE = "inventory.field"                # here the Hub's service adds its own rows when it starts
WAY_ON = ("Make a proof that the purge does not remove, then name it. Set a backup password first, if none is set:\n"
          "  sudo spoolwarden backup password\n"
          "  sudo spoolwarden datastore export-legacy /root/spoolwarden-export\n"
          "  sudo ./uninstall.sh --purge --backup /root/spoolwarden-export/export-report.json\n"
          "or make a backup, then name the file the command says it wrote:\n"
          "  sudo spoolwarden backup create --out /root\n"
          "  sudo ./uninstall.sh --purge --backup /root/FILE")       # how to go on where a proof can be made


class Refused(Exception):
    """Why the purge does not start."""


def _mounts(table: Path = MOUNTS) -> list[tuple[Path, str, Path]]:
    """(mount point, device, the folder of that file system that is mounted there), in the kernel's order."""
    def plain(text: str) -> Path:     # the table writes a space as \040
        return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text))

    found = []
    for line in table.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        fields = line.split(" ")
        found.append((plain(fields[4]), fields[2], plain(fields[3])))
    return found


def _under(path: Path, top: Path) -> bool:
    return path == top or top in path.parents


class Purged:
    """Everything the purge removes, also when it is reached by another name: a link, `..` or a bind mount."""

    def __init__(self, trees: Iterable[str], mounts: list[tuple[Path, str, Path]] | None = None):
        self.mounts = _mounts() if mounts is None else mounts
        self.names = {Path(f(t)) for t in trees for f in (os.path.abspath, os.path.realpath)}
        self.places = {self._place(name) for name in self.names}    # (device, folder) of each, and of what is
        self.places |= {(device, root) for point, device, root in self.mounts   # mounted inside one: rm goes in
                        if any(_under(point, name) for name in self.names)}

    def _place(self, path: Path) -> tuple[str, Path]:
        """The device `path` lies on and its path in that file system, whatever name it is reached by."""
        best = None
        for point, device, root in self.mounts:     # the deepest mount point; of two on one point the later is seen
            if _under(path, point) and (best is None or len(point.parts) >= len(best[0].parts)):
                best = (point, device, root)
        if best is None:        # a chroot whose / is no mount point: a bind mount of a purged folder would pass
            raise Refused(f"which file system {path} is on cannot be told (no mount point is above it), so nothing can "
                          "be shown to be outside the purge. Run the purge from the running system, not from a chroot.")
        return (best[1], best[2] / path.relative_to(best[0]))

    def holds(self, path: Path) -> bool:
        real = Path(os.path.realpath(path))
        device, at = self._place(real)
        return (any(_under(real, name) for name in self.names)
                or any(device == there and _under(at, top) for there, top in self.places))


def _data_links(folders: Iterable[str]) -> list[str]:
    """Where the links in a cluster's data folder lead (pg_wal, tablespaces): dropping the cluster removes that too."""
    found = []
    for folder in folders:
        for top, inner, _files in os.walk(folder):
            found += [os.path.realpath(os.path.join(top, n)) for n in inner if os.path.islink(os.path.join(top, n))]
    return found


def _outside(purged: Purged, path: Path, what: str) -> None:
    if purged.holds(path):
        raise Refused(f"{what} {path} is in a folder the purge removes. Copy it to another disk or to /root and name "
                      "the copy.")
    if os.lstat(path).st_nlink > 1 and not os.path.isdir(path):
        print(f"Note: {path} has other names (hard links). Removing those does not remove this one.")


def _password(named: str | None, purged: Purged) -> str:
    if named is None:
        if not sys.stdin.isatty():
            raise Refused("the backup's password cannot be asked for here. Name a file that holds it with "
                          "--backup-password-file.")
        return getpass.getpass("Backup password: ")
    path = Path(os.path.abspath(named))
    if not path.is_file():
        raise Refused(f"the password file {path} is not there.")
    _outside(purged, path, "the password file")
    return path.read_text(encoding="utf-8").rstrip("\r\n")


def _backup_proof(path: Path, password: str, cutover: str) -> dict[str, Any]:
    """The snapshot's time, last event and chain hash of an encrypted backup of this installation that reads whole."""
    from .restore.models import parse_dump_manifest

    with bio.scratch_dir(Path("/var/tmp"), "spoolwarden-proof-") as scratch:
        plain, copy = scratch / "plain.zip", scratch / "proof.enc"
        shutil.copyfile(path, copy)         # the readers refuse a file with a second name; the copy has one
        if not bio.is_encrypted(copy):
            raise Refused(f"{path} is not an encrypted backup or an export report ({rx.REPORT}).")
        try:
            bio.decrypt_file(copy, plain, password)
            manifest = verifier.verify(plain, with_host_files=True)
        except Exception as e:  # noqa: BLE001 - a wrong password, a cut file or a changed one
            raise Refused(f"{path} cannot be read whole with this password: {e}") from None
    if manifest.enterprise_db is None:
        raise Refused(f"{path} does not hold the database.")
    dump = parse_dump_manifest(bio.parse_xml(manifest.enterprise_db_xml))
    if dump.mode != dm.ENTERPRISE_PG:
        raise Refused(f"{path} was made before the move to PostgreSQL.")
    if dump.cutover_id != cutover:
        raise Refused(f"{path} was made by another installation.")
    try:
        made = datetime.strptime(manifest.created, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        raise Refused(f"{path} does not say when it was made.") from None
    return {"at": made.astimezone(timezone.utc).strftime(STAMP), "last": dump.chain_head.last_id,
            "hash": dump.chain_head.chain_hash.hex(), "stored": None}


def _report_proof(path: Path, public: Path, cutover: str, purged: Purged,
                  connection: Any | None) -> dict[str, Any]:
    """The same of an export's report: signed by this installation, and every listed file there as listed."""
    folder = path.parent
    try:
        report = rx.check(folder, public, cutover)
        then = report.get("table_digests") or {}
    except rx.ExportRefused as e:
        raise Refused(f"{path} is no proof: {e}.") from None
    for name in (rx.SIGNATURE, *report["files"]):
        _outside(purged, folder / name, "the export's file")
    found = {"at": report["written_at"], "last": None, "hash": None, "stored": None}
    if CHAIN_FILE in report["files"]:
        rows = json.loads((folder / CHAIN_FILE).read_bytes())["rows"]
        row = rows[0] if rows else {}
        found.update(last=row.get("last_id", 0), hash=str(row.get("chain_hash") or "").removeprefix("\\x") or None,
                     stored=row.get("last_stored_at"))
    today = _tables(connection)
    changed = {t for t, d in today.items() if t in then and then[t] != d}
    if FIELDS_TABLE in changed and FIELDS_FILE in report["files"] and not _fields_changed(folder, connection):
        changed.discard(FIELDS_TABLE)
    found["changed"] = sorted(changed)
    return found


def _connect() -> Any | None:
    """The database as its owner, or None when it does not answer."""
    from . import admin_ops

    try:
        connection = admin_ops.open_owner_connection(allow_restore_pending=True)
        connection.autocommit = True
    except Exception:  # noqa: BLE001 - stopped, gone or not set up: what needs it says so
        return None
    return connection


def _cutover(state: dm.ModeState, connection: Any | None) -> str:
    """This installation's cutover id: the record's, else the database's."""
    if state.record is not None and state.record.cutover_id:
        return state.record.cutover_id
    if connection is not None:
        try:
            row = connection.execute("SELECT cutover_id FROM sw_meta.datastore_singleton").fetchone()
        except Exception:  # noqa: BLE001 - no such table: never converted
            row = None
        if row:
            return str(row[0])
    raise Refused("neither the mode record nor the database says which conversion this installation is of, so no file "
                  "can be shown to be its own. See `sudo spoolwarden datastore verify`; finish or give up a conversion "
                  "that is under way with `sudo spoolwarden datastore migrate --resume` (or --abandon); or start the "
                  "database again.")


def _tables(connection: Any | None) -> dict[str, str]:
    """A digest of each table people edit, as the database has it now; {} when it cannot be asked."""
    if connection is None:
        return {}
    try:
        data = rx.Data(connection)
        names = native.columns(data)
        found = {}
        for table in USER_TABLES:
            if table in names:
                text = "\n".join(native.rows(data, table, names[table]))
                found[table] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001 - never converted, or gone: the event count says what it can
        return {}
    return found


def _fields_changed(folder: Path, connection: Any) -> bool:
    """A field of the export that is gone or different, or a new one that is not one the Hub adds itself."""
    from ...inventory_meta import KIT_FIELDS

    data = rx.Data(connection)
    exported = json.loads((folder / FIELDS_FILE).read_bytes())["rows"]
    now = {(r["entity"], r["key"]): r for r in map(json.loads, native.rows(data, FIELDS_TABLE,
                                                                          native.columns(data)[FIELDS_TABLE]))}
    for row in exported:
        today = now.pop((row["entity"], row["key"]), None)
        if today is None or any(today.get(k) != v for k, v in row.items()):
            return True
    return bool(set(now) - {(entity, key) for entity, key, _kind in KIT_FIELDS})


def _chain_at(connection: Any, last: int) -> str:
    """The chain hash the database has as of event `last` (only security events carry one)."""
    row = connection.execute("SELECT encode(hash, 'hex') FROM audit.event WHERE security AND id <= %s "
                             "ORDER BY id DESC LIMIT 1", (last,)).fetchone()
    if row is None:
        row = connection.execute("SELECT encode(coalesce(pruned_anchor_hash, decode(repeat('00', 32), 'hex')), 'hex') "
                                 "FROM audit.chain_head").fetchone()
    return str(row[0])


def _newer(connection: Any, last: int) -> int:
    """How many events that hold data came after `last`."""
    return connection.execute(
        "SELECT count(*) FROM audit.event WHERE id > %s AND kind <> %s AND NOT (actor_type = 'hub' AND kind = ANY(%s))",
        (last, OWN_EVENT, list(START_EVENTS))).fetchone()[0]


def _same_history(connection: Any, proof: dict[str, Any]) -> bool:
    """False when the database's events up to the proof's last one are not the ones the proof was made of."""
    last = proof["last"]
    if not last:
        return True
    if proof["hash"] and _chain_at(connection, last) != proof["hash"]:
        return False
    if proof["stored"]:
        row = connection.execute("SELECT stored_at = %s::timestamptz FROM audit.event WHERE id = %s",
                                 (proof["stored"], last)).fetchone()
        if row is not None and not row[0]:
            return False
    return True


def _fresh(connection: Any | None, proof: dict[str, Any], accept: str | None) -> None:
    """Say the snapshot's age; refuse when the database holds later events, or cannot show that it holds none."""
    stamp = proof["at"]
    made = datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc)
    hours = max(0, int((datetime.now(timezone.utc) - made).total_seconds())) // 3600
    print(f"The snapshot was made {stamp}, {hours // 24} days and {hours % 24} hours ago.")
    why = "the database cannot be asked whether it holds newer events"
    if connection is not None and proof["last"] is not None:
        try:
            newer = _newer(connection, proof["last"])
            if not _same_history(connection, proof):
                why = f"the database's events up to event {proof['last']} are not the ones the snapshot has"
            elif newer:
                why = f"the database holds {newer} events newer than the snapshot"
            elif proof.get("changed"):
                why = f"the database was changed since the snapshot ({', '.join(proof['changed'])})"
            else:
                return
        except Exception:  # noqa: BLE001 - the database went away or holds no events table
            pass
    if accept == stamp:
        print(f"Going on although {why}, as asked.")
        return
    raise Refused(f"{why}. Make a new proof, or go on without what came after it by adding: --accept-older {stamp}")


def _audit_copy(folder: Path, connection: Any | None, purged: Purged) -> Path:
    """The audit records next to the proof: those still waiting for the database, which no backup holds, and the
    database's events."""
    from . import audit_spool

    target = folder / f"spoolwarden-audit-copy-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}"
    if purged.holds(target):
        raise Refused(f"the audit copy cannot go to {folder}: the purge removes it. Move the proof elsewhere.")

    def put(name: str, data: Iterable[bytes]) -> None:
        with bio.create_excl(target / name) as handle:
            for piece in data:
                handle.write(piece)
            bio.sync_handle(handle)

    try:
        target.mkdir(mode=0o700)
        for source in ("root", "service"):
            files = bio.read_dir_files(audit_spool.spool_dir(source))
            if files:
                (target / source).mkdir(mode=0o700)
            for name, data in files.items():
                put(f"{source}/{name}", [data])
        if connection is not None:
            with connection.transaction(), connection.cursor() as cursor:
                put("audit-events.jsonl",
                    (text.encode("utf-8") + b"\n" for (text,) in
                     cursor.stream("SELECT row_to_json(e)::text FROM audit.event e ORDER BY id")))
    except Exception as e:  # noqa: BLE001 - a read-only or full disk: without the copy there is no purge
        raise Refused(f"the audit copy could not be written to {folder} ({type(e).__name__}: {e}).") from None
    return target


def _sha(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _save(target: str | None, facts: dict[str, Any]) -> None:
    """What was checked, one `key=value` a line, for the script's note and for the second check."""
    if target is not None:
        Path(target).write_text("".join(f"{k}={'' if v is None else v}\n" for k, v in facts.items()),
                                encoding="utf-8", errors="surrogateescape")


def _seen(connection: Any | None) -> dict[str, Any]:
    """The database as the first check saw it: what the second compares."""
    empty = {"db_last": None, "db_hash": None, "db_tables": None}
    if connection is None:
        return empty
    try:
        last = connection.execute("SELECT last_id FROM audit.chain_head").fetchone()[0]
        return {"db_last": last, "db_hash": _chain_at(connection, last),
                "db_tables": ",".join(f"{t}:{d}" for t, d in _tables(connection).items())}
    except Exception:  # noqa: BLE001 - no events table
        return empty


def recheck(args: argparse.Namespace) -> None:
    """After the Hub's services stopped: the proof is still the one checked, and nothing was stored since."""
    text = Path(args.facts).read_text(encoding="utf-8", errors="surrogateescape")
    facts = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if facts["proof"] == "discard":
        return
    path = Path(facts["proof"])
    if not path.is_file() or _sha(path) != facts["proof_sha256"]:
        raise Refused(f"the proof {path} was changed or removed while the question waited.")
    if path.name == rx.REPORT:
        try:
            rx.check(path.parent, Path(args.trust) / rx.TRUST_NAME, facts["cutover"])
        except rx.ExportRefused as e:
            raise Refused(f"{path} is no proof any more: {e}.") from None
    if not facts["db_last"]:
        return                          # it did not answer then either, and that was accepted
    connection = _connect()
    if connection is None:
        raise Refused("the database does not answer any more, so it cannot be seen whether something was stored while "
                      "the question waited. Run the purge again.")
    try:
        last = int(facts["db_last"])
        tables = ",".join(f"{t}:{d}" for t, d in _tables(connection).items())
        if _newer(connection, last) or _chain_at(connection, last) != facts["db_hash"] or tables != facts["db_tables"]:
            raise Refused("something was stored in the database while the question waited. Make a new proof.")
    finally:
        connection.close()


def _no_new_proof(state_mode: str, clusters: list[str]) -> str:
    """The ways on where no new proof can be made."""
    why = {dm.MIGRATING: "a conversion is under way (`sudo spoolwarden datastore migrate --resume` or `--abandon` ends "
                         "it)",
           dm.ENTERPRISE_PG: "the database does not answer"}.get(
        state_mode, "`sudo spoolwarden datastore verify` shows why")
    text = (f"No new backup or export of the database can be made here: {why}. An earlier one of this installation "
            "still counts: name it after --backup.")
    if clusters:
        text += ("\nWithout one, to give the database up and delete it unchecked:\n  sudo ./uninstall.sh --purge "
                 + " ".join(f"--discard-database {c}" for c in clusters))
    return text


def prove(args: argparse.Namespace) -> None:
    """Return when the purge may start; Refused otherwise."""
    state = dm.read_mode(Path(args.record))
    mode = state.mode
    if args.read == "" and mode in dm.FILE_MODES:       # the script reads it by stricter rules, and its word counts
        state = dm.ModeState(dm.RECOVERY_REQUIRED, "record_unreadable", args.record)
        mode = state.mode
    if mode in dm.FILE_MODES and not args.activated:
        return
    said = mode if state.record is not None else "unreadable or missing"
    connection = _connect()
    try:
        makeable = mode == dm.ENTERPRISE_PG and connection is not None
        if args.discard_database:
            if makeable:
                raise Refused(f"a new proof can still be made, so --discard-database is not taken.\n{WAY_ON}")
            if set(args.discard_database) != set(args.cluster):
                raise Refused("--discard-database names each cluster that is given up, and no other: "
                              f"{', '.join(args.cluster) or 'there is none here'}.")
            print(f"Giving up the database in cluster {', '.join(args.cluster)}, as asked: no backup or export of it "
                  "was checked.")
            _save(args.facts, {"cutover": "", "proof": "discard", "proof_sha256": "", "last": "", "at": ""})
            return
        if args.backup is None:
            way = WAY_ON if makeable else _no_new_proof(mode, args.cluster)
            raise Refused(f"the database mode of this Hub is {said}, so a purge would delete data that only this Hub "
                          f"holds.\n{way}")
        path = Path(os.path.abspath(args.backup))
        if not path.is_file():
            raise Refused(f"{path} is not a file.")
        purged = Purged([*args.tree, *args.data, *_data_links(args.data)])
        _outside(purged, path, "the proof")
        path = Path(os.path.realpath(path))
        cutover = _cutover(state, connection)
        if path.name == rx.REPORT:
            proof = _report_proof(path, Path(args.trust) / rx.TRUST_NAME, cutover, purged, connection)
            beside = path.parent.parent         # a file added to the export would spoil its report
        else:
            proof = _backup_proof(path, _password(args.backup_password_file, purged), cutover)
            beside = path.parent
        _fresh(connection, proof, args.accept_older)
        copy = _audit_copy(beside, connection, purged)
        _save(args.facts, {"cutover": cutover, "proof": path, "proof_sha256": _sha(path), "last": proof["last"],
                           "at": proof["at"], **_seen(connection)})
    finally:
        if connection is not None:
            connection.close()
    upto = "its last event" if proof["last"] is None else f"event {proof['last']}"
    print(f"Proven: {path} is this installation's and holds everything recorded up to {upto} of {proof['at']}; changes "
          f"that make no event are not seen. A copy of the audit records is in {copy}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="uninstall.sh --purge", add_help=False, allow_abbrev=False)
    parser.add_argument("--record", required=True)          # the mode record the script would remove
    parser.add_argument("--trust", required=True)           # the folder of the export's public key
    parser.add_argument("--tree", action="append", default=[])      # a path the purge removes (repeated)
    parser.add_argument("--data", action="append", default=[])      # a cluster's data folder (repeated)
    parser.add_argument("--backup")
    parser.add_argument("--backup-password-file")
    parser.add_argument("--accept-older")
    parser.add_argument("--discard-database", action="append", default=[])  # a cluster given up unchecked (repeated)
    parser.add_argument("--cluster", action="append", default=[])   # a local cluster, as MAJOR/NAME (repeated)
    parser.add_argument("--read")                           # the mode the script read; "" when it could not
    parser.add_argument("--activated", action="store_true")  # a file mode, but the cluster holds a conversion
    parser.add_argument("--facts")                          # where what was checked is written, or read from
    parser.add_argument("--recheck", action="store_true")   # the second look, after the services stopped
    args = parser.parse_args(argv)
    said = NOT_REMOVED if args.recheck else NOT_DONE
    try:
        (recheck if args.recheck else prove)(args)
    except Refused as e:
        print(f"{said} {e}", file=sys.stderr)
        return 1
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 - whatever fails, the answer is no
        print(f"{said} The proof could not be checked ({type(e).__name__}: {e}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
