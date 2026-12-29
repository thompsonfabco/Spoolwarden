"""Back up or restore a native Spoolwarden inventory database."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from spoolwarden.inventory_database import verify_snapshot as verify


def open_existing(path, mode):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True)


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
        # The target is checked under its write lock, so its format cannot change before the copy is committed. SQLite's
        # backup operation cannot run inside a transaction of the target, so the rows are copied.
        dst.execute("PRAGMA synchronous=EXTRA")  # an answered restore survives a power cut
        dst.execute("BEGIN IMMEDIATE")
        verify(dst)
        for table in ("spool", "filament", "vendor"):
            dst.execute(f"DELETE FROM {table}")
        for table in ("vendor", "filament", "spool", "sqlite_sequence"):
            if table == "sqlite_sequence":      # the highest ids ever given out; the inserts above wrote their own rows
                dst.execute("DELETE FROM sqlite_sequence")
            rows = src.execute(f"SELECT * FROM {table}")
            dst.executemany(f"INSERT INTO {table} VALUES ({','.join('?' for _ in rows.description)})", rows)
        dst.commit()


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
