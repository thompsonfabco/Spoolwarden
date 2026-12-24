"""The purge's check of a real backup as root, run by test_w01_purge_guard inside a user and mount namespace: the
command's own encrypted backup with a database dump, decrypted and verified. Nothing is purged here."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import psycopg

from spoolwarden import datastore_mode as dm
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import purge_proof as pp


def main(record: str, conninfo: str, work: str, password: str) -> None:
    assert os.geteuid() == 0
    folder = Path(work)         # the test's folder: the backup, the password file and the Hub's folders
    dm.record_path = lambda: Path(record)
    pp._connect = lambda: psycopg.connect(conninfo, autocommit=True)
    kept, purged = folder / "kept", folder / "purged"
    kept.mkdir()
    purged.mkdir()
    made = Path(shutil.copy(cmd_datastore._export_backup(purged), kept / "hub.zip.enc"))
    right, wrong = folder / "right", folder / "wrong"
    right.write_text(password + "\n", encoding="utf-8")
    wrong.write_text("another made-up password\n", encoding="utf-8")
    (purged / "right").write_text(password + "\n", encoding="utf-8")
    cut = kept / "cut.zip.enc"
    cut.write_bytes(made.read_bytes()[:-20])

    def check(proof: Path, secret: Path) -> int:
        return pp.main(["--record", record, "--trust", str(folder), "--tree", str(purged), "--backup", str(proof),
                        "--backup-password-file", str(secret)])

    os.link(made, kept / "second-name.zip.enc")
    linked = check(made, right)
    (kept / "second-name.zip.enc").unlink()
    codes = {"hard linked": linked, "good": check(made, right),
             "wrong password": check(made, wrong), "cut": check(cut, right),
             "password purged": check(made, purged / "right"),
             "purged": check(next(p for p in purged.rglob("*.zip.enc")), right)}
    copies = len(list(kept.glob("spoolwarden-audit-copy-*")))
    dm.read_mode = lambda path: dm.ModeState(dm.ENTERPRISE_PG, record=SimpleNamespace(cutover_id="another"))
    codes["other installation"] = check(made, right)
    print("RESULT " + json.dumps({"codes": codes, "copies": copies}))


if __name__ == "__main__":
    main(*sys.argv[1:])
