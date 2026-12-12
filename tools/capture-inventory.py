"""Capture vendors, filaments and all spools (and, on request, field definitions and settings) from a quiesced Spoolman API."""
import argparse
import http.client
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen


def records(origin, kind):
    offset = previous_id = 0
    total = None
    while total is None or offset < total:
        query = {"sort": "id:asc", "limit": 100, "offset": offset}
        if kind == "spool":
            query["allow_archived"] = "true"
        with urlopen(f"{origin}/api/v1/{kind}?{urlencode(query)}", timeout=30) as response:
            count = int(response.headers.get("x-total-count", "-1"))
            page = json.load(response)
        if count < 0 or (total is not None and count != total):
            raise ValueError(f"{kind} total missing or changed during capture")
        total = count
        if (not isinstance(page, list) or len(page) > min(100, total - offset)
                or (not page and offset < total)):
            raise ValueError(f"incomplete or invalid {kind} page")
        for row in page:
            key = row.get("id") if isinstance(row, dict) else None
            if type(key) is not int or key <= previous_id:
                raise ValueError(f"invalid {kind} ID order")
            previous_id = key
            yield row
        offset += len(page)


def definitions(origin):
    """The field definitions of vendors, filaments and spools, in that order."""
    out = []
    for entity in ("vendor", "filament", "spool"):
        with urlopen(f"{origin}/api/v1/field/{entity}", timeout=30) as response:
            defs = json.load(response)
        if not isinstance(defs, list):
            raise ValueError(f"invalid {entity} field definitions")
        out.extend({**d, "entity_type": entity} for d in defs)
    return out


def settings(origin):
    """The settings the owner set (key -> JSON text); never the defaults Spoolman lists as not set."""
    with urlopen(f"{origin}/api/v1/setting/", timeout=30) as response:
        listing = json.load(response)
    if not isinstance(listing, dict):
        raise ValueError("invalid settings listing")
    return {k: v["value"] for k, v in sorted(listing.items())
            if isinstance(v, dict) and v.get("is_set") and isinstance(v.get("value"), str)
            and not k.startswith("extra_fields_")}


def capture(origin, destination, *, with_fields=False, with_settings=False):
    origin = origin.rstrip("/")
    url = urlsplit(origin)
    if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment or url.username is not None:
        raise ValueError("expected an HTTP or HTTPS Spoolman base URL")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / "snapshot.json"
        with staged.open("x", encoding="utf-8") as out:
            os.chmod(staged, 0o600)
            out.write("{")
            for index, kind in enumerate(("vendor", "filament", "spool")):
                if index:
                    out.write(",")
                out.write(f'"{kind}s":[')
                for i, row in enumerate(records(origin, kind)):
                    if i:
                        out.write(",")
                    json.dump(row, out, allow_nan=False, separators=(",", ":"))
                out.write("]")
            for key, wanted, read in (("fields", with_fields, definitions), ("settings", with_settings, settings)):
                if wanted:
                    out.write(f',"{key}":')
                    json.dump(read(origin), out, allow_nan=False, separators=(",", ":"))
            out.write("}\n")
        os.link(staged, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="Spoolman base URL with all inventory writers paused")
    parser.add_argument("destination", type=Path, help="new JSON snapshot file")
    parser.add_argument("--fields", action="store_true", help="also capture the field definitions")
    parser.add_argument("--settings", action="store_true", help="also capture the settings that are set")
    args = parser.parse_args()
    try:
        capture(args.origin, args.destination, with_fields=args.fields, with_settings=args.settings)
    except (ValueError, OSError, http.client.HTTPException) as exc:
        parser.exit(1, f"Inventory capture failed: {exc}\n")
