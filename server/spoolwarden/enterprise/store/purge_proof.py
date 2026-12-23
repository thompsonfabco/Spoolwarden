"""The proof `uninstall.sh --purge` asks for on a Hub whose data a purge cannot give back (T07-3, plan DB-01-T07 5.6).

Run by the script alone, before it stops or removes anything. A Hub whose mode record says HOME or LEGACY_SPLIT goes on.
Every other one, and one whose record cannot be read, needs `--backup FILE`: an encrypted backup with the database or the
signed report of an export (`reverse_export`), of this installation, outside everything the purge removes. A copy of the
waiting audit records, and of the database's events when it answers, is put next to it. Exit 0: the purge may go on."""
from __future__ import annotations

import argparse
import getpass
import os
import re
import json
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ... import backup_io as bio
from ... import datastore_mode as dm
from ...backup import verifier
from . import reverse_export as rx

MOUNTS = Path("/proc/self/mountinfo")           # the kernel's table of what is mounted where
CHAIN_FILE = "native/audit.chain_head.json"     # the export's file that names the last event of its snapshot
OWN_EVENT = "backup.finished"                   # written after the snapshot by the backup itself: it holds no data
START_EVENTS = (                                # what the Hub alone writes about itself when its services stop and start
    "hub.started", "check.failed", "check.ok", "condition.cleared", "storage.low", "storage.ok", "device.down",
    "device.up", "cert.expiring")
STAMP = "%Y-%m-%dT%H:%M:%SZ"                    # the form a snapshot's time is shown in and typed back in
NOT_DONE = "Nothing was stopped or removed."    # begins every refusal
WAY_ON = ("Make a proof that the purge does not remove, then name it:\n"          # how to go on, said when refused
          "  sudo spoolwarden datastore export-legacy /root/spoolwarden-export\n"
          "  sudo ./uninstall.sh --purge --backup /root/spoolwarden-export/export-report.json\n"
          "or make a backup with `sudo spoolwarden backup`, copy it to another disk or to /root, and name that file "
          "after --backup.")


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
        return ("", path) if best is None else (best[1], best[2] / path.relative_to(best[0]))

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


def _backup_proof(path: Path, password: str, cutover: str) -> tuple[str, int | None]:
    """(the snapshot's time, its last event) of an encrypted backup of this installation that reads whole."""
    from .restore.models import parse_dump_manifest

    if not bio.is_encrypted(path):
        raise Refused(f"{path} is not an encrypted backup or an export report ({rx.REPORT}).")
    with bio.scratch_dir(Path("/var/tmp"), "spoolwarden-proof-") as scratch:
        plain = scratch / "plain.zip"
        try:
            bio.decrypt_file(path, plain, password)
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
    return made.astimezone(timezone.utc).strftime(STAMP), dump.chain_head.last_id


def _report_proof(path: Path, public: Path, cutover: str, purged: Purged) -> tuple[str, int | None]:
    """The same of an export's report: signed by this installation, and every listed file there as listed."""
    folder = path.parent
    try:
        report = rx.check(folder, public, cutover)
    except rx.ExportRefused as e:
        raise Refused(f"{path} is no proof: {e}.") from None
    for name in (rx.SIGNATURE, *report["files"]):
        _outside(purged, folder / name, "the export's file")
    last = None
    if CHAIN_FILE in report["files"]:
        rows = json.loads((folder / CHAIN_FILE).read_bytes())["rows"]
        last = rows[0]["last_id"] if rows else 0
    return report["written_at"], last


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


def _fresh(connection: Any | None, stamp: str, last: int | None, accept: str | None) -> None:
    """Say the snapshot's age; refuse when the database holds later events, or cannot show that it holds none."""
    made = datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc)
    hours = max(0, int((datetime.now(timezone.utc) - made).total_seconds())) // 3600
    print(f"The snapshot was made {stamp}, {hours // 24} days and {hours % 24} hours ago.")
    newer = None
    if connection is not None and last is not None:
        try:
            newer = connection.execute(
                "SELECT count(*) FROM audit.event WHERE id > %s AND kind <> %s "
                "AND NOT (actor_type = 'hub' AND kind = ANY(%s))",
                (last, OWN_EVENT, list(START_EVENTS))).fetchone()[0]
        except Exception:  # noqa: BLE001 - the database went away or holds no events table
            newer = None
    if newer == 0:
        return
    why = ("the database cannot be asked whether it holds newer events" if newer is None
           else f"the database holds {newer} events newer than the snapshot")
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


def prove(args: argparse.Namespace) -> None:
    """Return when the purge may start; Refused otherwise."""
    state = dm.read_mode(Path(args.record))
    if state.mode in dm.FILE_MODES:
        return
    mode = state.mode if state.record is not None else "unreadable or missing"
    if args.backup is None:
        raise Refused(f"the database mode of this Hub is {mode}, so a purge would delete data that only this Hub "
                      f"holds.\n{WAY_ON}")
    path = Path(os.path.abspath(args.backup))
    if not path.is_file():
        raise Refused(f"{path} is not a file.")
    purged = Purged([*args.tree, *args.data, *_data_links(args.data)])
    _outside(purged, path, "the proof")
    path = Path(os.path.realpath(path))
    connection = _connect()
    try:
        cutover = _cutover(state, connection)
        if path.name == rx.REPORT:
            stamp, last = _report_proof(path, Path(args.trust) / rx.TRUST_NAME, cutover, purged)
            beside = path.parent.parent         # a file added to the export would spoil its report
        else:
            stamp, last = _backup_proof(path, _password(args.backup_password_file, purged), cutover)
            beside = path.parent
        _fresh(connection, stamp, last, args.accept_older)
        copy = _audit_copy(beside, connection, purged)
    finally:
        if connection is not None:
            connection.close()
    print(f"Proven: {path} is this installation's. A copy of the audit records is in {copy}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="uninstall.sh --purge", add_help=False, allow_abbrev=False)
    parser.add_argument("--record", required=True)          # the mode record the script would remove
    parser.add_argument("--trust", required=True)           # the folder of the export's public key
    parser.add_argument("--tree", action="append", default=[])      # a path the purge removes (repeated)
    parser.add_argument("--data", action="append", default=[])      # a cluster's data folder (repeated)
    parser.add_argument("--backup")
    parser.add_argument("--backup-password-file")
    parser.add_argument("--accept-older")
    args = parser.parse_args(argv)
    try:
        prove(args)
    except Refused as e:
        print(f"{NOT_DONE} {e}", file=sys.stderr)
        return 1
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 - whatever fails, the answer is no
        print(f"{NOT_DONE} The proof could not be checked ({type(e).__name__}: {e}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
