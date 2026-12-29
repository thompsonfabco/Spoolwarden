"""The proof `uninstall.sh --purge` asks for on a Hub whose data a purge cannot give back (T07-3, plan DB-01-T07 5.6).

Run by the script alone: with `--preview` before its question, which is information, and once more after the word, with
the Hub's services stopped; that run decides, and the database is removed next. A Hub whose mode record says HOME or LEGACY_SPLIT goes on,
unless the script found an activated conversion in its cluster (`--activated`). Every other one needs `--backup FILE`: an
encrypted backup with the database or the signed report of an export (`reverse_export`), of this installation, outside
everything the purge removes. Where no new proof can be made any more, `--discard-database CLUSTER` gives the database up,
as it does every Spoolwarden cluster the proof does not cover. A copy of the waiting audit records, and of the database's
events when it answers, is put next to the proof. Exit 0: go on."""
from __future__ import annotations

import argparse
import getpass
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
NOT_DONE = "Nothing was stopped or removed."    # begins every refusal before the question
NOT_REMOVED = "Nothing was removed."            # begins every refusal of the deciding check, after the services stopped
USER_TABLES = (                                 # edited by people, often with no event
    "inventory.field", "inventory.filament", "inventory.setting", "inventory.spool", "inventory.vendor")
FIELDS_TABLE = "inventory.field"                # here the Hub's service adds its own rows when it starts
WAY_ON = ("Make a proof that the purge does not remove, then name it. Set a backup password first, if none is set:\n"
          "  sudo spoolwarden backup password\n"
          "  sudo spoolwarden datastore export-legacy /root/spoolwarden-export\n"
          "  sudo spoolwarden uninstall --purge --backup /root/spoolwarden-export/export-report.json\n"
          "or make a backup, then name the file the command says it wrote (PASSWORD-FILE: a text file with only the password):\n"
          "  sudo spoolwarden backup create --out /root\n"
          "  sudo spoolwarden uninstall --purge --backup /root/FILE --backup-password-file /root/PASSWORD-FILE\n"
          "A purge needs one of these two proofs.")      # how to go on where a proof can be made


class Refused(Exception):
    """Why the purge does not start."""


def _plain(text: str) -> Path:     # the table writes a space as \040
    return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text))


def _mounts(table: Path = MOUNTS) -> list[tuple[Path, str, Path]]:
    """(mount point, device, the folder of that file system that is mounted there), in the kernel's order."""
    found = []
    for line in table.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        fields = line.split(" ")
        found.append((_plain(fields[4]), fields[2], _plain(fields[3])))
    return found


def _overlaid(path: Path, table: Path = MOUNTS) -> bool:
    """`path` lies on an overlay file system, whose files are those of other folders."""
    deepest, kind = -1, ""
    for line in table.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        head, _, tail = line.partition(" - ")
        point = _plain(head.split(" ")[4])
        if _under(path, point) and len(point.parts) >= deepest:
            deepest, kind = len(point.parts), tail.split(" ")[0]
    return kind == "overlay"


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


def _proof_file(purged: Purged, path: Path, what: str) -> None:
    """A proof, or a file of one: outside the purge, and on a file system that shows where it really is."""
    _outside(purged, path, what)
    if _overlaid(Path(os.path.realpath(path))):
        raise Refused(f"{what} {path} is on an overlay file system, where it cannot be shown to be outside the purge. "
                      "Copy it to another disk or to /root and name the copy.")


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
            "hash": dump.chain_head.chain_hash.hex(), "stored": dump.last_stored_at or None, "backup": True}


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
        _proof_file(purged, folder / name, "the export's file")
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


def _connect_at(folder: str) -> Any | None:
    """The same database through the socket in `folder`, where the script has started it for itself alone."""
    from . import admin_ops

    try:
        import psycopg

        return psycopg.connect(**{**admin_ops._owner_connect_kwargs(), "host": folder}, autocommit=True)
    except Exception:  # noqa: BLE001 - any reason it cannot be asked
        return None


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
                found[table] = native.digest(native.rows(data, table, names[table]))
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
    if connection.execute("SELECT last_id FROM audit.chain_head").fetchone()[0] < last:
        return False        # ids are never taken back: this database was put back to an earlier state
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
    if proof.get("backup") and proof["last"] and not proof["stored"]:
        why = ("the backup does not say when its last event was stored (an earlier release made it), so it cannot be "
               "seen whether events were written again")
    elif connection is not None and proof["last"] is not None:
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
    ways = ("No new proof can be made while it does not answer; go on with this one by adding" if connection is None
            else "Make a new proof, or go on without what came after it by adding")
    raise Refused(f"{why}. {ways}: --accept-older {stamp}")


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


def _no_new_proof(state_mode: str, clusters: list[str]) -> str:
    """The ways on where no new proof can be made."""
    why = {dm.MIGRATING: "a conversion is under way (`sudo spoolwarden datastore migrate --resume` or `--abandon` ends "
                         "it)",
           dm.ENTERPRISE_PG: "the database does not answer"}.get(
        state_mode, "`sudo spoolwarden datastore verify` shows why")
    text = (f"No new backup or export of the database can be made here: {why}. An earlier one of this installation "
            "still counts: name it after --backup.")
    if clusters:
        text += ("\nWithout one, to give the database up and delete it unchecked:\n  sudo spoolwarden uninstall --purge "
                 + " ".join(f"--discard-database {c}" for c in clusters))
    return text


def _same_installation(connection: Any | None, state: dm.ModeState) -> None:
    """Refused when the server that answers on the database's port is not this installation's database."""
    if connection is None or state.mode != dm.ENTERPRISE_PG or state.record is None or not state.record.cutover_id:
        return
    try:
        row = connection.execute("SELECT cutover_id FROM sw_meta.datastore_singleton").fetchone()
    except Exception:  # noqa: BLE001 - no such table: another cluster answers
        row = None
    if row is None or str(row[0]) != state.record.cutover_id:
        raise Refused("the database that answers is not this installation's: another cluster may hold its port. Stop "
                      "that one, start this installation's, and run the purge again.")


def _covered(args: argparse.Namespace, connection: Any | None) -> set[str]:
    """The local cluster a proof covers: the one the database runs in. A remote database is in none of them."""
    if args.remote:
        return set()
    if connection is None:          # it does not answer: only a machine's one cluster can be meant
        return set(args.cluster) if len(args.cluster) == 1 else set()
    return {c for c in args.cluster if c.split("/")[0] == str(connection.info.server_version // 10000)}


def _others_given(args: argparse.Namespace, connection: Any | None) -> list[str]:
    """Every cluster the proof does not cover is given up by name, and no covered one is."""
    covered = _covered(args, connection) if args.cluster else set()
    others = [c for c in args.cluster if c not in covered]
    given = set(args.discard_database)
    if given - set(others):
        raise Refused(f"--discard-database {', '.join(sorted(given - set(others)))} is not taken: a new proof can still "
                      "be made of it, or there is no such cluster here.")
    if set(others) - given:
        first = ("the database does not answer, so which cluster the proof is of cannot be told: start it, or give "
                 "up every other cluster by name" if connection is None and not args.remote else
                 f"the proof does not cover PostgreSQL cluster {', '.join(others)}, which the purge removes too")
        raise Refused(f"{first}. To delete it unchecked add: "
                      + " ".join(f"--discard-database {c}" for c in others if c not in given))
    return others


def _given_up(clusters: list[str], preview: bool) -> None:
    named = ", ".join(clusters)
    if preview:
        print(f"This is information, not the check: after your word the database in cluster {named} is removed, and no "
              "backup or export of it is checked.")
    else:
        print(f"Giving up the database in cluster {named}, as asked: no backup or export of it was checked.")


def prove(args: argparse.Namespace) -> None:
    """Return when the purge may go on; Refused otherwise. With `--preview` only what can be told without reading the
    proof is looked at."""
    state = dm.read_mode(Path(args.record))
    mode = state.mode
    if args.read == "" and mode in dm.FILE_MODES:       # the script reads it by stricter rules, and its word counts
        state = dm.ModeState(dm.RECOVERY_REQUIRED, "record_unreadable", args.record)
        mode = state.mode
    if mode in dm.FILE_MODES and not args.activated:
        return
    said = mode if state.record is not None else "unreadable or missing"
    connection = _connect_at(args.pg_folder) if args.pg_folder else _connect()
    try:
        makeable = mode == dm.ENTERPRISE_PG and connection is not None
        if args.backup is None:
            if not args.discard_database:
                way = WAY_ON if makeable else _no_new_proof(mode, args.cluster)
                raise Refused(f"the database mode of this Hub is {said}, so a purge would delete data that only this "
                              f"Hub holds.\n{way}")
            if makeable:
                raise Refused(f"a new proof can still be made, so --discard-database is not taken.\n{WAY_ON}")
            if set(args.discard_database) != set(args.cluster):
                raise Refused("--discard-database names each cluster that is given up, and no other: "
                              f"{', '.join(args.cluster) or 'there is none here'}.")
            _given_up(args.cluster, args.preview)
            return
        path = Path(os.path.abspath(args.backup))
        if not path.is_file():
            raise Refused(f"{path} is not a file.")
        purged = Purged([*args.tree, *args.data, *_data_links(args.data)])
        _proof_file(purged, path, "the proof")
        path = Path(os.path.realpath(path))
        others = _others_given(args, connection)
        if args.preview:
            if path.name != rx.REPORT and (args.backup_password_file is not None or not sys.stdin.isatty()):
                _password(args.backup_password_file, purged)
            print(f"This is information, not the check: {path} is there and outside what the purge removes. After your "
                  "word the Hub's services are stopped, the proof is compared with the database, and the database is "
                  "removed next.")
            if others:
                _given_up(others, True)
            return
        cutover = _cutover(state, connection)
        if path.name == rx.REPORT:
            proof = _report_proof(path, Path(args.trust) / rx.TRUST_NAME, cutover, purged, connection)
            beside = path.parent.parent         # a file added to the export would spoil its report
        else:
            proof = _backup_proof(path, _password(args.backup_password_file, purged), cutover)
            beside = path.parent
        _same_installation(connection, state)
        _fresh(connection, proof, args.accept_older)
        copy = _audit_copy(beside, connection, purged)
    finally:
        if connection is not None:
            connection.close()
    upto = "its last event" if proof["last"] is None else f"event {proof['last']}"
    print(f"Proven: {path} is this installation's and holds everything recorded up to {upto} of {proof['at']}; changes "
          f"that make no event are not seen. A copy of the audit records is in {copy}.")
    if others:
        _given_up(others, False)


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
    parser.add_argument("--remote", action="store_true")    # the Hub's database is on another machine
    parser.add_argument("--read")                           # the mode the script read; "" when it could not
    parser.add_argument("--pg-folder", help="the folder of the socket the script started the local cluster on")
    parser.add_argument("--activated", action="store_true")  # a file mode, but the cluster holds a conversion
    parser.add_argument("--preview", action="store_true")   # before the question: information, nothing decided
    args = parser.parse_args(argv)
    said = NOT_DONE if args.preview else NOT_REMOVED
    try:
        prove(args)
    except Refused as e:
        print(f"{said} {e}", file=sys.stderr)
        return 1
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 - whatever fails, the answer is no
        print(f"{said} The proof could not be checked ({type(e).__name__}: {e}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
