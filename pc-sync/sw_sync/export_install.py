"""Local native-export installation framework, independent of legacy sync snapshots.

Only reviewed client adapters select native directories and validate native syntax.
A server export never selects a destination. The generic CLI only stages downloads;
a native adapter may call install() under the existing PC Sync single-instance lock.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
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


def _verified_lineage(files, target):
    from .slicer_exports import VerifiedFiles
    if not isinstance(files, VerifiedFiles) or not files.lineage:
        return None
    if files.lineage["target"] != target or files.digests != {name: _digest(data) for name, data in files.items()}:
        raise ValueError("export contents no longer match verified lineage")
    return files.lineage


def _completed(files, complete):
    """The files as this PC writes them: with what its own adapter adds to the Hub's, after they were verified."""
    return files if complete is None else {name: complete(data) for name, data in files.items()}


def stage(dirs, target, files, row, complete=None):
    """Stage in a fresh local directory; never overwrite existing exports."""
    if not isinstance(target, str) or not _KEY.fullmatch(target) or row["target"] != target:
        raise ValueError("invalid export target")
    _files(files, row["format"])
    if len(files) != row["files"]:
        raise ValueError("export file count mismatch")
    trace = _verified_lineage(files, target)
    if trace and trace["manifest_sha256"] != row["manifest_sha256"]:
        raise ValueError("stage manifest changed")
    files = _completed(files, complete)
    base = dirs.base / "exports"
    store.win_long_path(base).mkdir(mode=0o700, exist_ok=True)
    if store.win_long_path(base).is_symlink():
        raise ValueError("linked export directory")
    dest = store.plain_path(tempfile.mkdtemp(prefix=target + "-", dir=store.win_long_path(base, tree=True)))
    for name, data in files.items():
        store._write_atomic(dest / name, data)
    store._write_atomic(dest / ".receipt.json", json.dumps({
        "target": target, "format": row["format"], "schema_version": row["schema_version"],
        "state": "staged", "lineage": trace,
        "manifest_sha256": row["manifest_sha256"], "files": {n: _digest(v) for n, v in files.items()},
    }, sort_keys=True).encode())
    return dest


class NativeFolderMissing(ValueError):
    """The slicer has not created its preset folder yet (never started on this PC)."""


class SlicerOpen(ValueError):
    """The slicer is running, so nothing is written; the message names it."""


@dataclass(frozen=True)
class NativeAdapter:
    key: str
    format: str
    schema_version: int
    destination: Callable[[], Path]  # trusted local discovery, never a server value
    running: Callable[[], bool]  # native process detection
    validate: Callable[[str, bytes], None]  # native format and compatibility check
    name: str = "the slicer"  # what a refusal calls it while it is open
    complete: Callable[[bytes], bytes] | None = None  # settings this PC adds to a downloaded preset


def _read_native(path):
    path = store.win_long_path(path)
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
    return data


def _current(path):
    data = _read_native(path)
    return None if data is None else _digest(data)


def _valid_name(name, format):
    if not isinstance(name, str):
        return False
    stem, dot, suffix = name.rpartition(".")
    return bool(dot and suffix == format and zips._safe_name(stem + ".json"))


def _receipt(adapter, state_dir):
    if (type(adapter) is not NativeAdapter or not isinstance(adapter.key, str)
            or not _KEY.fullmatch(adapter.key) or adapter.format not in ("json", "ini")
            or type(adapter.schema_version) is not int or not 1 <= adapter.schema_version <= 1000):
        raise ValueError("invalid native adapter")
    dest = Path(adapter.destination())
    if dest.is_absolute() and not store.win_long_path(dest).exists():
        # RTA-X0237: name the folder so the user knows to start the slicer once.
        raise NativeFolderMissing(
            f"The slicer's preset folder {dest} does not exist yet. "
            "Start the slicer once so it creates the folder, then run this again.")
    if not dest.is_absolute() or store.resolved_plain(dest) != dest or not store.win_long_path(dest).is_dir():
        raise ValueError("native directory is not a trusted existing folder")
    state_dir = Path(state_dir).absolute()
    if store.resolved_plain(state_dir) != state_dir:
        raise ValueError("linked install state")
    ledger = state_dir / (adapter.key + ".json")
    if store.win_long_path(ledger).is_symlink():
        raise ValueError("linked install receipt")
    record = {"version": 1, "destination": str(dest), "schema_version": adapter.schema_version,
              "owned": {}, "pending": None, "previous": {}}
    if store.win_long_path(ledger).exists():
        with store.win_long_path(ledger).open("rb") as f:
            raw = f.read((2 << 20) + 1)
        if len(raw) > 2 << 20:
            raise ValueError("install receipt too large")
        record = json.loads(raw)
        if (not isinstance(record, dict) or record.get("version") != 1
                or record.get("destination") != str(dest) or record.get("schema_version") != adapter.schema_version):
            raise ValueError("install receipt needs reconciliation")
        record.setdefault("previous", {})
        for field in ("owned", "previous"):
            values = record.get(field)
            if (not isinstance(values, dict) or len(values) > MAX_FILES
                    or any(not _valid_name(k, adapter.format) or not isinstance(v, str)
                           or not _DIGEST.fullmatch(v) for k, v in values.items())):
                raise ValueError("invalid install receipt")
        pending = record.get("pending")
        if pending is not None and (
                not isinstance(pending, dict) or not _valid_name(pending.get("name"), adapter.format)
                or not isinstance(pending.get("after"), str) or not _DIGEST.fullmatch(pending["after"])
                or pending.get("before") != record["owned"].get(pending["name"])
                or pending.get("operation", "install") not in ("install", "restore")):
            raise ValueError("invalid pending receipt")
    return dest, state_dir, ledger, record


def _save(ledger, record):
    raw = json.dumps(record, sort_keys=True).encode()
    if len(raw) > 2 << 20:
        raise ValueError("install receipt too large")
    store._write_atomic(ledger, raw)


def _backup(state_dir, adapter, data):
    digest = _digest(data)
    folder = state_dir / (adapter.key + "-backups")
    store.win_long_path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)
    if store.resolved_plain(folder) != store.plain_path(folder):
        raise ValueError("linked native backup directory")
    path = folder / digest
    current = _current(path)
    if current is None:
        store._write_atomic(path, data)
    elif current != digest:
        raise ValueError("native backup integrity mismatch")
    return digest


def _complete(record, pending):
    name, before, after = pending["name"], pending.get("before"), pending["after"]
    lineage = record.setdefault("lineage", {})
    previous = record.setdefault("previous_lineage", {})
    old = lineage.pop(name, None)
    previous.pop(name, None)
    if old:
        previous[name] = old
    if pending.get("lineage"):
        lineage[name] = {**pending["lineage"], "state": pending.get("state", "installed")}
    record["owned"][name] = after
    if before is not None:
        record["previous"][name] = before
    record["pending"] = None


def _finish_update(adapter, ledger, record, pending):
    retired = record["previous"].get(pending["name"])
    _complete(record, pending)
    _save(ledger, record)
    if retired is None or retired in record["previous"].values():
        return
    # Only retire the superseded copy after its replacement receipt is durable.
    # Shared backups remain available to every preset referencing the digest.
    folder = ledger.parent / (adapter.key + "-backups")
    path = folder / retired
    try:
        if store.resolved_plain(folder) == store.plain_path(folder) and _current(path) == retired:
            store.win_long_path(path).unlink()
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("Could not retire an old preset backup")


def reconcile(adapter, state_dir, *, apply=False):
    """Resolve a pending receipt only when the live bytes prove the outcome.

    Neither replay a write nor overwrite an ambiguous local file. A third
    digest or an unexpectedly missing file requires human reconciliation.
    """
    dest, _, ledger, record = _receipt(adapter, state_dir)
    pending = record.get("pending")
    if pending is None:
        return "clean"
    actual = _current(dest / pending["name"])
    if actual == pending["after"]:
        outcome = "completed"
    elif actual == pending.get("before"):
        outcome = "not_applied"
    else:
        return "conflict"
    if apply:
        if adapter.running():
            raise SlicerOpen(f"close {adapter.name} before reconciling")
        if outcome == "completed":
            pending["state"] = "recovered"
            _finish_update(adapter, ledger, record, pending)
        else:
            record["pending"] = None
            _save(ledger, record)
    return outcome


def local_status(adapter, dirs):
    """Read this PC's receipts offline and verify the bytes still at the reported locations."""
    rows = []
    stages = dirs.base / "exports"
    if store.win_long_path(stages).is_dir() and store.resolved_plain(stages) == stages.absolute():
        for found in sorted(store.win_long_path(stages, tree=True).glob(adapter.key + "-*")):
            folder = stages / found.name
            receipt = folder / ".receipt.json"
            if not store.win_long_path(receipt).is_file() or store.resolved_plain(receipt) != receipt.absolute():
                continue
            with store.win_long_path(receipt).open("rb") as fh:
                raw = fh.read((2 << 20) + 1)
            if len(raw) > 2 << 20:
                raise ValueError("stage receipt too large")
            doc = json.loads(raw)
            if doc.get("target") != adapter.key:
                continue
            for name, digest in doc["files"].items():
                if not _valid_name(name, adapter.format):
                    raise ValueError("invalid staged preset name")
                state = "staged" if _current(folder / name) == digest else "stage_changed"
                rows.append((name, state, (doc.get("lineage") or {}).get("build_id")))
    state_dir = dirs.base / "native-installs"
    if store.win_long_path(state_dir / (adapter.key + ".json")).exists():
        dest, _, _, record = _receipt(adapter, state_dir)
        for name, digest in record["owned"].items():
            trace = record.get("lineage", {}).get(name) or {}
            current = _current(dest / name)
            state = trace.get("state", "installed") if current == digest else ("deleted_locally" if current is None else "local_edit")
            rows.append((name, state, trace.get("build_id")))
        pending = record.get("pending")
        if pending:
            rows.append((pending["name"], "pending", (pending.get("lineage") or {}).get("build_id")))
    return rows


def restore_previous(adapter, state_dir, name, *, apply=False):
    """Restore a previously managed version only if the current file is unedited."""
    dest, state_dir, ledger, record = _receipt(adapter, state_dir)
    if record.get("pending") is not None or not _valid_name(name, adapter.format):
        raise ValueError("install receipt needs reconciliation")
    before = record["owned"].get(name)
    previous = record["previous"].get(name)
    if before is None or previous is None:
        raise ValueError("no previous managed preset")
    if _current(dest / name) != before:
        return "conflict"
    backup = state_dir / (adapter.key + "-backups") / previous
    if store.resolved_plain(backup.parent) != store.plain_path(backup.parent):
        raise ValueError("linked native backup directory")
    data = _read_native(backup)
    if data is None or _digest(data) != previous:
        raise ValueError("native backup integrity mismatch")
    adapter.validate(name, data)
    if not apply:
        return "restore"
    if adapter.running():
        raise SlicerOpen(f"close {adapter.name} before restoring")
    current = _read_native(dest / name)
    if current is None or _digest(current) != before:
        return "conflict"
    _backup(state_dir, adapter, current)
    pending = {"name": name, "before": before, "after": previous, "operation": "restore",
               "lineage": record.get("previous_lineage", {}).get(name), "state": "recovered"}
    record["pending"] = pending
    _save(ledger, record)
    store._write_atomic(dest / name, data)
    _finish_update(adapter, ledger, record, pending)
    return "restored"


def install(adapter, files, state_dir, *, apply=False):
    """Plan or install managed presets. Never delete, overwrite a local edit,
    or adopt an unknown existing file. Keep a receipt before attempting writes.

    The caller holds the PC Sync lock. A failed/ambiguous write is not retried
    automatically: its pending receipt is reported for explicit reconciliation.
    Native directories must be locally trusted and the slicer closed.
    """
    trace = _verified_lineage(files, adapter.key)
    dest, state_dir, ledger, record = _receipt(adapter, state_dir)
    _files(files, adapter.format)
    files = _completed(files, adapter.complete)
    if record.get("pending") is not None:
        raise ValueError("install receipt needs reconciliation")
    owned = record["owned"]
    existing = {}
    for path in store.win_long_path(dest, tree=True).iterdir():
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
        raise SlicerOpen(f"close {adapter.name} before installing")
    store.win_long_path(state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    if store.win_long_path(state_dir).is_symlink():
        raise ValueError("linked install state")
    for name, action in plan.items():
        if action not in ("create", "update"):
            continue
        path = dest / name
        expected = owned.get(name)
        if adapter.running():
            raise SlicerOpen(f"close {adapter.name} before installing")
        if _current(path) != expected:
            raise ValueError("native preset changed during installation")
        if action == "update":
            data = _read_native(path)
            if data is None or _digest(data) != expected:
                raise ValueError("native preset changed during backup")
            _backup(state_dir, adapter, data)
        if name not in owned and len(owned) >= MAX_FILES:
            raise ValueError("managed preset limit reached")
        pending = {"name": name, "before": expected, "after": _digest(files[name]), "operation": "install",
                   "lineage": trace}
        record["pending"] = pending
        _save(ledger, record)
        if action == "create":
            # Exclusive creation prevents replacing an untracked local preset.
            with store.win_long_path(path).open("xb") as f:
                f.write(files[name])
                f.flush()
                os.fsync(f.fileno())
        else:
            store._write_atomic(path, files[name])
        _finish_update(adapter, ledger, record, pending)
    return plan
