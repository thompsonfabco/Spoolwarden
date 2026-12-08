"""The pinned fixture Spoolman: an import source for the e2e scenarios, never part of the product (guard row S9).

It is the same release as the one the old installer fetched (v0.27.0, the same URL and SHA-256), built under its own
names so it can never be mistaken for, or collide with, anything the Hub installs: program /opt/fk-e2e-spoolman, data
/var/lib/fk-e2e-spoolman, unit fk-e2e-spoolman.service, user fk-e2e-spoolman, port 7915 on 127.0.0.1 (or, for a remote-address import, this host's own address) only.
`remove()` takes all of it away again and is safe to run twice; run.sh's EXIT trap does the same on every exit path.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

FIXTURE_VERSION = "v0.27.0"        # the pinned Spoolman release (the same pin as install/spoolman.sh had)
FIXTURE_ZIP_URL = f"https://github.com/Donkie/Spoolman/releases/download/{FIXTURE_VERSION}/spoolman.zip"     # where the pinned release is
FIXTURE_SHA256 = "bcc961af4c20d7ad7f1740f5609cd3efd94c4556baafaeba5036122dd7e46704"       # its SHA-256 (the zip is refused otherwise)
NAME = "fk-e2e-spoolman"          # the unit, user and folder base name
OPT = Path("/opt") / NAME          # the program (venv included), owned by root
DATA = Path("/var/lib") / NAME     # the data folder, owned by the fixture user
UNIT = Path("/etc/systemd/system") / f"{NAME}.service"       # the unit file
PORT = 7915                        # loopback port of the fixture's API (7912 stays the Hub's)
LOOPBACK = "127.0.0.1"             # the default address it listens on
URL = f"http://{LOOPBACK}:{PORT}"  # its loopback address
API = f"{URL}/api/v1"              # its REST root


def url_for(host: str) -> str:
    """The fixture's address when it listens on `host`."""
    return f"http://{host}:{PORT}"


UNIT_TEMPLATE = """[Unit]
Description=Spoolwarden e2e fixture (Spoolman @VERSION@, import source only)
After=network.target

[Service]
Type=simple
User=@NAME@
Group=@NAME@
WorkingDirectory=@OPT@
Environment=PATH=@OPT@/venv/bin:/usr/local/bin:/usr/bin:/bin
Environment=SPOOLMAN_DIR_DATA=@DATA@
Environment=SPOOLMAN_DIR_BACKUPS=@DATA@/backups
Environment=SPOOLMAN_DIR_LOGS=@DATA@
Environment=SPOOLMAN_HOST=@BIND@
Environment=SPOOLMAN_PORT=@PORT@
ExecStart=@OPT@/venv/bin/python -m uvicorn spoolman.main:app --host @BIND@ --port @PORT@
Restart=no
ProtectSystem=strict
ReadWritePaths=@DATA@
ProtectHome=yes
NoNewPrivileges=yes
PrivateTmp=yes
"""     # the fixture's unit with @-markers filled by unit_text(): one address only, no restart, confined to its own data folder


def unit_text(bind: str = LOOPBACK) -> str:
    """The unit file for a fixture listening on `bind` only."""
    return (UNIT_TEMPLATE.replace("@NAME@", NAME).replace("@VERSION@", FIXTURE_VERSION).replace("@OPT@", str(OPT))
            .replace("@DATA@", str(DATA)).replace("@PORT@", str(PORT)).replace("@BIND@", bind))

# What the fixture holds before an import (the same list every time): vendors, filaments, spools, an extra field, the
# currency. Includes what the import report must list: a spool with no initial weight, one used past its initial
# weight, two spools sharing a tag, and an archived spool.
DATASET = {
    "vendors": [{"name": "E2E Vendor A"}, {"name": "E2E Vendor B"}],
    "filaments": [
        {"name": "E2E PLA Red", "vendor": 0, "material": "PLA", "density": 1.24, "diameter": 1.75, "weight": 1000,
         "spool_weight": 200, "color_hex": "cc0000", "price": 20.0, "settings_extruder_temp": 210, "settings_bed_temp": 60},
        {"name": "E2E PETG Blue", "vendor": 1, "material": "PETG", "density": 1.27, "diameter": 1.75, "weight": 1000,
         "spool_weight": 220, "color_hex": "0000cc", "price": 25.0, "settings_extruder_temp": 240, "settings_bed_temp": 80},
    ],
    "spools": [
        {"filament": 0, "initial_weight": 1000, "used_weight": 120.5, "location": "Shelf 1", "extra": {"nfc_id": '"04:aa:bb:cc"'}},
        {"filament": 0, "used_weight": 10, "location": "Shelf 1"},                                                    # no initial weight
        {"filament": 1, "initial_weight": 500, "used_weight": 650, "location": "Shelf 2"},                           # used past initial
        {"filament": 1, "initial_weight": 1000, "used_weight": 0, "extra": {"nfc_id": '"04:aa:bb:cc"'}},             # shares a tag
        {"filament": 1, "initial_weight": 1000, "used_weight": 1000, "archived": True, "comment": "empty"},          # archived
    ],
    "fields": [("spool", "nfc_id", {"name": "NFC id", "field_type": "text"}),
               ("spool", "e2e_note", {"name": "E2E note", "field_type": "text", "default_value": '"x"'})],
    "currency": "USD",       # not the native default (EUR), so a currency that was not imported shows as a difference
}       # the fixed content the fixture is filled with


# The fields a native Hub holds without being told (server/spoolwarden/inventory_meta.py KIT_FIELDS, kept equal by a test).
HUB_BUILTIN_FIELDS = frozenset({("spool", "nfc_id"), ("spool", "prev_location"), ("spool", "prev_since"), ("spool", "box_humidity"),
                                ("spool", "humidity_checked"), ("filament", "nozzle_range"), ("filament", "bed_range"),
                                ("filament", "line")})


def _sh(cmd: list[str], timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)


def _call(method: str, path: str, body=None, base: str = API) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def leftovers() -> list[str]:
    """What of the fixture is still on the host (empty after remove())."""
    import pwd
    found = [str(p) for p in (OPT, Path(f"{OPT}.new"), DATA, UNIT) if p.exists()]
    try:
        pwd.getpwnam(NAME)
        found.append(f"user {NAME}")
    except KeyError:
        pass
    return found


def remove() -> list[str]:
    """Stop and delete the fixture's unit, program, data and user. Idempotent; returns what could not be removed."""
    _sh(["systemctl", "stop", f"{NAME}.service"])
    _sh(["systemctl", "disable", f"{NAME}.service"])
    UNIT.unlink(missing_ok=True)
    for p in (OPT, Path(f"{OPT}.new"), DATA):
        shutil.rmtree(p, ignore_errors=True)
    _sh(["userdel", NAME])
    _sh(["groupdel", NAME])
    _sh(["systemctl", "daemon-reload"])
    _sh(["systemctl", "reset-failed", f"{NAME}.service"])
    return leftovers()


def install(work: Path, bind: str = LOOPBACK) -> None:
    """Download the pinned release into `work`, check its SHA-256, build it under /opt/fk-e2e-spoolman and start it."""
    if leftovers():
        raise RuntimeError(f"the fixture is already (partly) there: {leftovers()}")
    zip_path = work / "fixture-spoolman.zip"
    with urllib.request.urlopen(FIXTURE_ZIP_URL, timeout=120) as r, open(zip_path, "wb") as f:
        shutil.copyfileobj(r, f)
    got = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    if got != FIXTURE_SHA256:
        zip_path.unlink()
        raise RuntimeError(f"the fixture's zip has SHA-256 {got}, not the pinned {FIXTURE_SHA256}")
    new = Path(f"{OPT}.new")
    steps = [
        ["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", NAME],
        ["unzip", "-q", str(zip_path), "-d", str(new)],
        ["python3", "-m", "venv", str(new / "venv")],
        [str(new / "venv/bin/python"), "-m", "pip", "install", "-q", "--no-cache-dir", "--upgrade", "pip"],
        [str(new / "venv/bin/python"), "-m", "pip", "install", "-q", "--no-cache-dir", "-r", str(new / "requirements.txt")],
    ]
    try:
        for cmd in steps:
            if cmd[0] == "unzip":
                new.mkdir(parents=True)
            r = _sh(cmd, timeout=1800)
            if r.returncode:
                raise RuntimeError(f"{' '.join(cmd[:3])} failed: {r.stderr[-400:]}")
        new.rename(OPT)
        # the venv was built under .new: point its scripts (alembic, run at startup) at the final path
        _sh(["bash", "-c", f'grep -rlIZ -- "{new}" "{OPT}/venv/bin" | xargs -0 -r sed -i "s|{new}|{OPT}|g"'])
        DATA.mkdir(mode=0o750)
        shutil.chown(DATA, NAME, NAME)
        UNIT.write_text(unit_text(bind), encoding="utf-8")
        _sh(["systemctl", "daemon-reload"])
        r = _sh(["systemctl", "start", f"{NAME}.service"])
        if r.returncode:
            raise RuntimeError(f"the fixture does not start: {r.stderr[-400:]}")
    except Exception:
        remove()
        raise


def wait_ready(timeout: float = 120, base: str = API) -> bool:
    """True once the fixture answers /info at `base`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if _call("GET", "/info", base=base)[0] == 200:
                return True
        except OSError:
            pass
        time.sleep(2)
    return False


def fill(dataset: dict = DATASET, base: str = API) -> dict[str, list[int]]:
    """Fill the running fixture (its REST root `base`) with `dataset`; the ids it gave (vendors, filaments, spools)."""
    ids: dict[str, list[int]] = {"vendors": [], "filaments": [], "spools": []}
    for v in dataset["vendors"]:
        code, got = _call("POST", "/vendor", v, base=base)
        if code != 200:
            raise RuntimeError(f"POST /vendor {v}: {code} {got}")
        ids["vendors"].append(got["id"])
    for ent, key, body in dataset["fields"]:
        code, got = _call("POST", f"/field/{ent}/{key}", body, base=base)
        if code != 200:
            raise RuntimeError(f"POST /field/{ent}/{key}: {code} {got}")
    for f in dataset["filaments"]:
        body = {k: v for k, v in f.items() if k != "vendor"}
        body["vendor_id"] = ids["vendors"][f["vendor"]]
        code, got = _call("POST", "/filament", body, base=base)
        if code != 200:
            raise RuntimeError(f"POST /filament {f['name']}: {code} {got}")
        ids["filaments"].append(got["id"])
    for s in dataset["spools"]:
        body = {k: v for k, v in s.items() if k != "filament"}
        body["filament_id"] = ids["filaments"][s["filament"]]
        code, got = _call("POST", "/spool", body, base=base)
        if code != 200:
            raise RuntimeError(f"POST /spool: {code} {got}")
        ids["spools"].append(got["id"])
        if s.get("initial_weight") is None:
            # v0.27.0 fills a missing initial weight from the filament on create; the anomaly needs it empty
            code, got = _call("PATCH", f"/spool/{ids['spools'][-1]}", {"initial_weight": None}, base=base)
            if code != 200 or got.get("initial_weight") is not None:
                raise RuntimeError(f"PATCH /spool/{ids['spools'][-1]} initial_weight null: {code} {got}")
    # the setting's body is one JSON string holding the JSON text of the value
    code, got = _call("POST", "/setting/currency", json.dumps(dataset["currency"]), base=base)
    if code != 200:
        raise RuntimeError(f"POST /setting/currency: {code} {got}")
    return ids


def caller(base: str = API):
    """`_call` bound to the REST root `base`, in the shape snapshot() takes."""
    return lambda method, path, body=None: _call(method, path, body, base)


def snapshot(call=_call) -> dict:
    """The comparable content of an inventory behind `call` (the fixture, or the Hub's through fx.inventory): records by
    id with the fields an import must keep, the field definitions and the currency. Computed values are left out."""
    def listing(path: str) -> list[dict]:
        code, rows = call("GET", path)
        if code != 200 or not isinstance(rows, list):
            raise RuntimeError(f"GET {path}: {code} {str(rows)[:200]}")
        return rows

    def keep(row: dict, keys: tuple[str, ...]) -> dict:
        return {k: row.get(k) for k in keys}

    vendors = {v["id"]: keep(v, ("id", "name", "comment", "extra")) for v in listing("/vendor")}
    filaments = {}
    for f in listing("/filament"):
        filaments[f["id"]] = {**keep(f, ("id", "name", "material", "density", "diameter", "weight", "spool_weight", "color_hex",
                                         "price", "settings_extruder_temp", "settings_bed_temp", "comment", "extra")),
                              "vendor_id": (f.get("vendor") or {}).get("id")}
    spools = {}
    for s in listing("/spool?allow_archived=true"):
        spools[s["id"]] = {**keep(s, ("id", "initial_weight", "used_weight", "archived", "location", "comment", "extra",
                                      "lot_nr", "price")),
                           "filament_id": (s.get("filament") or {}).get("id")}
    fields = {}
    for ent in ("spool", "filament", "vendor"):
        code, rows = call("GET", f"/field/{ent}")
        fields[ent] = sorted(({k: r.get(k) for k in ("key", "name", "field_type", "unit", "default_value", "choices")}
                              for r in rows), key=lambda r: r["key"]) if code == 200 and isinstance(rows, list) else []
    code, cur = call("GET", "/setting/currency")
    return {"vendors": vendors, "filaments": filaments, "spools": spools, "fields": fields,
            "currency": json.loads(cur["value"]) if code == 200 and isinstance(cur, dict) and cur.get("value") else None}


def _fields_differ(expected: dict, actual: dict) -> bool:
    """True when `actual` lacks one of the `expected` fields, holds it with another name, type, default or choices, or holds
    an extra field that is not one of the Hub's built-in ones (a native Hub always adds those)."""
    for ent in sorted(set(expected) | set(actual)):
        want, got = expected.get(ent, []), actual.get(ent, [])
        own = {r["key"] for r in want}
        if any(r["key"] not in own and (ent, r["key"]) not in HUB_BUILTIN_FIELDS for r in got):
            return True
        if [r for r in got if r["key"] in own] != want:
            return True
    return False


def differences(a: dict, b: dict) -> list[tuple[str, object, str]]:
    """What differs between two snapshots, as (kind, id, field), sorted: a record missing on one side shows as field '*'."""
    out: list[tuple[str, object, str]] = []
    for kind in ("vendors", "filaments", "spools"):
        for rid in sorted(set(a[kind]) | set(b[kind])):
            x, y = a[kind].get(rid), b[kind].get(rid)
            if x is None or y is None:
                out.append((kind, rid, "*"))
                continue
            out.extend((kind, rid, k) for k in sorted(x) if x[k] != y.get(k))
    if _fields_differ(a["fields"], b["fields"]):
        out.append(("fields", "", "*"))
    if a["currency"] != b["currency"]:
        out.append(("currency", "", "*"))
    return out
