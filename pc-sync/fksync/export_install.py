"""Local native-export installation framework, independent of legacy sync snapshots.

Only reviewed client adapters select native directories and validate native syntax.
A server export never selects a destination. The generic CLI only stages downloads;
a native adapter may call install() under the existing PC Sync single-instance lock.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from collections.abc import Callable, Mapping

from . import store, zips
from .slicer_exports import MAX_FILES, MAX_FILE, MAX_TOTAL

_KEY = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def negotiate(response):
    """Validate the advertised protocol without interpreting any server path."""
    if not isinstance(response, dict) or not isinstance(response.get("exports"), list):
        raise ValueError("invalid export catalogue")
    stamp = response.get("stamp")
    rows = response["exports"]
    if len(rows) > 100 or (rows and (not isinstance(stamp, str) or not 1 <= len(stamp) <= 128)):
        raise ValueError("invalid export catalogue")
    targets = {}
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("target"), str)
                or not _KEY.fullmatch(row["target"]) or row["target"] in targets
                or row.get("format") not in ("json", "ini") or row.get("version") != 1
                or type(row.get("schema_version")) is not int or not 1 <= row["schema_version"] <= 1000
                or type(row.get("files")) is not int or not 1 <= row["files"] <= MAX_FILES
                or not isinstance(row.get("manifest_sha256"), str)
                or not _DIGEST.fullmatch(row["manifest_sha256"])):
            raise ValueError("invalid export target")
        targets[row["target"]] = row
    return stamp, targets


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _files(files, format):
    if format not in ("json", "ini") or not isinstance(files, Mapping) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError("invalid export files")
    seen, total = set(), 0
    for name, data in files.items():
        if not isinstance(name, str):
            raise ValueError("invalid preset filename")
        stem, dot, suffix = name.rpartition(".")
        if not dot or suffix != format or not zips._safe_name(stem + ".json") or name.casefold() in seen:
            raise ValueError("unsafe or duplicate preset filename")
        if type(data) is not bytes or not 0 < len(data) <= MAX_FILE:
            raise ValueError("invalid preset payload")
        total += len(data)
        if total > MAX_TOTAL:
            raise ValueError("export exceeds size limit")
        seen.add(name.casefold())


def stage(dirs, target, files, row):
    """Stage in a fresh local directory; never overwrite existing exports."""
    if not isinstance(target, str) or not _KEY.fullmatch(target) or row["target"] != target:
        raise ValueError("invalid export target")
    _files(files, row["format"])
    if len(files) != row["files"]:
        raise ValueError("export file count mismatch")
    base = dirs.base / "exports"
    base.mkdir(mode=0o700, exist_ok=True)
    if base.is_symlink():
        raise ValueError("linked export directory")
    dest = Path(tempfile.mkdtemp(prefix=target + "-", dir=base))
    for name, data in files.items():
        store._write_atomic(dest / name, data)
    store._write_atomic(dest / ".receipt.json", json.dumps({
        "target": target, "format": row["format"], "schema_version": row["schema_version"],
        "manifest_sha256": row["manifest_sha256"], "files": {n: _digest(v) for n, v in files.items()},
    }, sort_keys=True).encode())
    return dest


@dataclass(frozen=True)
class NativeAdapter:
    key: str
    format: str
    schema_version: int
    destination: Callable[[], Path]  # trusted local discovery, never a server value
    running: Callable[[], bool]  # native process detection
    validate: Callable[[str, bytes], None]  # native format and compatibility check


def _current(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_FILE:
        raise ValueError("unsafe existing native preset")
    with path.open("rb") as f:
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("native preset exceeds size limit")
    return _digest(data)


def install(adapter, files, state_dir, *, apply=False):
    """Plan or install managed presets. Never delete, overwrite a local edit,
    or adopt an unknown existing file. Keep a receipt before attempting writes.

    The caller holds the PC Sync lock. A failed/ambiguous write is not retried
    automatically: its pending receipt is reported for explicit reconciliation.
    Native directories must be locally trusted and the slicer closed.
    """
    if (type(adapter) is not NativeAdapter or not _KEY.fullmatch(adapter.key)
            or type(adapter.schema_version) is not int or adapter.schema_version < 1):
        raise ValueError("invalid native adapter")
    _files(files, adapter.format)
    dest = Path(adapter.destination())
    if not dest.is_absolute() or dest.resolve() != dest or not dest.is_dir():
        raise ValueError("native directory is not a trusted existing folder")
    state_dir = Path(state_dir)
    ledger = state_dir / (adapter.key + ".json")
    if ledger.is_symlink():
        raise ValueError("linked install receipt")
    record = {"version": 1, "destination": str(dest), "schema_version": adapter.schema_version, "owned": {}, "pending": None}
    if ledger.exists():
        if ledger.stat().st_size > 2 << 20:
            raise ValueError("install receipt too large")
        record = json.loads(ledger.read_bytes())
        if (not isinstance(record, dict) or record.get("version") != 1
                or record.get("destination") != str(dest) or record.get("schema_version") != adapter.schema_version
                or not isinstance(record.get("owned"), dict)
                or record.get("pending") is not None
                or any(not isinstance(k, str) or not isinstance(v, str) or not _DIGEST.fullmatch(v)
                       for k, v in record["owned"].items())):
            raise ValueError("install receipt needs reconciliation")
    owned = record["owned"]
    existing = {}
    for path in dest.iterdir():
        existing.setdefault(path.name.casefold(), []).append(path.name)
    plan = {}
    for name, data in sorted(files.items()):
        adapter.validate(name, data)
        names = existing.get(name.casefold(), [])
        if names and names != [name]:
            plan[name] = "conflict"
            continue
        current = _current(dest / name)
        if current is None:
            plan[name] = "create" if name not in owned else "deleted_locally"
        elif current != owned.get(name):
            plan[name] = "conflict"
        elif current == _digest(data):
            plan[name] = "unchanged"
        else:
            plan[name] = "update"
    if not apply:
        return plan
    if adapter.running():
        raise ValueError("close the slicer before installing")
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state_dir.is_symlink():
        raise ValueError("linked install state")
    for name, action in plan.items():
        if action not in ("create", "update"):
            continue
        path = dest / name
        expected = owned.get(name)
        if adapter.running() or _current(path) != expected:
            raise ValueError("native preset changed during installation")
        record["pending"] = {"name": name, "before": expected, "after": _digest(files[name])}
        store._write_atomic(ledger, json.dumps(record, sort_keys=True).encode())
        if action == "create":
            # Exclusive creation prevents replacing an untracked local preset.
            with path.open("xb") as f:
                f.write(files[name])
                f.flush()
                os.fsync(f.fileno())
        else:
            store._write_atomic(path, files[name])
        owned[name] = _digest(files[name])
        record["pending"] = None
        store._write_atomic(ledger, json.dumps(record, sort_keys=True).encode())
    return plan
