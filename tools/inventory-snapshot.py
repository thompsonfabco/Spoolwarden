"""Back up or restore a native Spoolwarden inventory database."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile


def open_existing(path, mode):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True)


def verify(db):
    tables = {"vendor": ("id", "payload"), "filament": ("id", "vendor_id", "payload"),
              "spool": ("id", "filament_id", "payload")}
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported native inventory version")
    schema = set(db.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
    if schema != {("table", name) for name in tables}:
        raise ValueError("unexpected native inventory schema")
    for name, columns in tables.items():
        actual = tuple(row[1] for row in db.execute(f"PRAGMA table_info({name})"))
        if actual != columns:
            raise ValueError("unexpected inventory columns")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("inventory database failed integrity checks")


def backup(source, destination):
    # SQLite's backup operation includes committed WAL pages and gives the
    # reader one consistent image even when the service is still running.
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        image = Path(scratch) / "inventory.db"
        with closing(open_existing(source, "ro")) as src, closing(sqlite3.connect(image)) as dst:
            src.backup(dst)
            verify(dst)
        os.chmod(image, 0o600)
        os.link(image, destination)


def restore(source, destination):
    if source.samefile(destination):
        raise ValueError("snapshot and destination must be distinct")
    with closing(open_existing(source, "ro")) as src, closing(open_existing(destination, "rw")) as dst:
        # Hold the verified source snapshot until SQLite commits the restore.
        src.execute("BEGIN")
        verify(src)
        verify(dst)
        src.backup(dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["backup", "restore"])
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        (backup if args.operation == "backup" else restore)(args.source, args.destination)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Inventory {args.operation} failed: {exc}\n")


if __name__ == "__main__":
    main()
