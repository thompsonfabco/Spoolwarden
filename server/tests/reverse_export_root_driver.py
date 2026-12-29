"""One export as root, run by test_w01_t07_3 inside a user and mount namespace, with the command's own backup: a real
encrypted backup with a database dump, decrypted and verified."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import psycopg

from spoolwarden import datastore_mode as dm
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import reverse_export as rx
from spoolwarden.import_adapters import core


def main(record: str, conninfo: str, work: str) -> None:
    assert os.geteuid() == 0
    folder = Path(work)         # the test's folder: the export, its key and the Hub's folders
    dm.record_path = lambda: Path(record)
    live = core.Source(Path(os.environ["SPOOLWARDEN_ETC"]), folder / "state", folder / "web", folder / "inventory",
                       folder / "backups")
    above = os.stat("/").st_uid     # the host's root, which a user namespace shows as another account
    with psycopg.connect(conninfo, autocommit=True) as connection:
        report = rx.export(folder / "out", connection, live, backup=cmd_datastore._export_backup,
                           private=folder / "export.key", public=folder / "trust" / "export.pub", owner=above,
                           say=lambda text: None)
        checked = rx.check(folder / "out", folder / "trust" / "export.pub", report["cutover_id"], connection)
    archive = folder / "out" / report["backup"]
    print("RESULT " + json.dumps({
        "backup": report["backup"], "start": archive.read_bytes()[:64].hex(), "written": checked["written_since"],
        "modes": sorted({stat.S_IMODE(p.stat().st_mode) for p in (archive, folder / "export.key")}),
        "owner": archive.stat().st_uid}))


if __name__ == "__main__":
    main(*sys.argv[1:])
