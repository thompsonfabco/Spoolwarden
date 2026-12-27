"""Import an offline inventory snapshot or verify its staged SQLite database."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from spoolwarden.inventory_database import import_inventory, verify_import


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="JSON object with vendors, filaments and spools arrays")
    parser.add_argument("destination", type=Path, help="new database or an empty database from an earlier attempt")
    parser.add_argument("--verify", action="store_true", help="compare an existing database with the source snapshot")
    args = parser.parse_args()
    try:
        with args.snapshot.open(encoding="utf-8") as stream:
            snapshot = json.load(stream)
        groups = ("vendors", "filaments", "spools")
        if not isinstance(snapshot, dict) or set(snapshot) != set(groups) or any(
                not isinstance(snapshot[key], list) for key in groups):
            raise ValueError("expected vendors, filaments and spools arrays")
        if args.verify:
            uri = args.destination.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                verify_import(db, **snapshot)
        else:
            with closing(sqlite3.connect(args.destination)) as db:
                db.execute("PRAGMA synchronous=EXTRA")  # an answered write survives a power cut
                import_inventory(db, **snapshot)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Inventory {'verification' if args.verify else 'import'} failed: {exc}\n")
    print(", ".join(f"{len(snapshot[key])} {key}" for key in groups))


if __name__ == "__main__":
    main()
