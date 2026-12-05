"""Import an offline inventory snapshot into a native SQLite database."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from filament_kit.inventory_database import import_inventory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="JSON object with vendors, filaments and spools arrays")
    parser.add_argument("destination", type=Path, help="new database or an empty database from an earlier attempt")
    args = parser.parse_args()
    try:
        with args.snapshot.open(encoding="utf-8") as stream:
            snapshot = json.load(stream)
        groups = ("vendors", "filaments", "spools")
        if not isinstance(snapshot, dict) or set(snapshot) != set(groups) or any(
                not isinstance(snapshot[key], list) for key in groups):
            raise ValueError("expected vendors, filaments and spools arrays")
        with closing(sqlite3.connect(args.destination)) as db:
            import_inventory(db, **snapshot)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Inventory import failed: {exc}\n")
    print(", ".join(f"{len(snapshot[key])} {key}" for key in groups))


if __name__ == "__main__":
    main()
