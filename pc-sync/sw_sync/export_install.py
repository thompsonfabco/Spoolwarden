"""Local native-export installation framework, independent of legacy sync snapshots.

Only reviewed client adapters select native directories and validate native syntax.
A server export never selects a destination. The generic CLI only stages downloads;
a native adapter may call install() under the existing PC Sync single-instance lock.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import time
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


class ReceiptUnusable(ValueError):
    """No preset can be installed or restored until what the text says is done; the text is meant for the user."""

    rows: tuple = ()  # local_status: the rows it had read before the receipt stopped it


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


def _command(adapter):
    return f"spoolwarden-sync recover --target {adapter.key} --reconcile"


def _parse(raw, adapter):
    """A receipt's content. ValueError: it is damaged. ReceiptUnusable: a newer PC Sync made it, so it stays."""
    if len(raw) > 2 << 20:
        raise ValueError("install receipt too large")
    record = json.loads(raw)
    if not isinstance(record, dict) or "version" not in record:
        raise ValueError("invalid install receipt")
    schema = record.get("schema_version")
    if record["version"] != 1 or (type(schema) is int and schema > adapter.schema_version):
        raise ReceiptUnusable(f"{adapter.name}'s install receipt was made by a newer PC Sync, update this one.")
    if schema != adapter.schema_version or not isinstance(record.get("destination"), str):
        raise ValueError("invalid install receipt")
    record.setdefault("previous", {})
    for field in ("owned", "previous"):
        values = record.get(field)
        if (not isinstance(values, dict) or len(values) > MAX_FILES
                or any(not _valid_name(k, adapter.format) or not isinstance(v, str)
                       or not _DIGEST.fullmatch(v) for k, v in values.items())):
            raise ValueError("invalid install receipt")
    released = record.get("released", [])
    if not isinstance(released, list) or any(not _valid_name(name, adapter.format) for name in released):
        raise ValueError("invalid install receipt")
    pending = record.get("pending")
    if pending is not None and (
            not isinstance(pending, dict) or not _valid_name(pending.get("name"), adapter.format)
            or not isinstance(pending.get("after"), str) or not _DIGEST.fullmatch(pending["after"])
            or pending.get("before") != record["owned"].get(pending["name"])
            or pending.get("operation", "install") not in ("install", "restore")):
        raise ValueError("invalid pending receipt")
    return record


def _load(adapter, state_dir):
    """Today's preset folder, the receipt and its path, and what is wrong with it: None, "damaged" (no content
    then) or "folder" (it was written for another folder, which is never read or written)."""
    if (type(adapter) is not NativeAdapter or not isinstance(adapter.key, str)
            or not _KEY.fullmatch(adapter.key) or adapter.format not in ("json", "ini")
            or type(adapter.schema_version) is not int or not 1 <= adapter.schema_version <= 1000):
        raise ValueError("invalid native adapter")
    try:
        dest = Path(adapter.destination())
    except KeyError as exc:
        raise ReceiptUnusable(f"{exc.args[0]} is not set, so {adapter.name}'s preset folder is unknown.") from None
    except ValueError as exc:
        raise ReceiptUnusable(str(exc)) from None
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
    fault = None
    if store.win_long_path(ledger).exists():
        with store.win_long_path(ledger).open("rb") as f:
            raw = f.read((2 << 20) + 1)
        try:
            record = _parse(raw, adapter)
        except ReceiptUnusable:
            raise
        except (ValueError, RecursionError):
            record, fault = None, "damaged"
        else:
            if record["destination"] != str(dest):
                fault = "folder"
    return dest, state_dir, ledger, record, fault


def _receipt(adapter, state_dir):
    """The usable receipt; ReceiptUnusable when it is damaged or was written for another folder."""
    dest, state_dir, ledger, record, fault = _load(adapter, state_dir)
    if fault:
        what = "is damaged" if fault == "damaged" else "was written for another preset folder"
        raise ReceiptUnusable(f"{adapter.name}'s install receipt {what}. To go on, run: {_command(adapter)}")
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
    if name in record.get("released", []):
        record["released"] = [other for other in record["released"] if other != name]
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


def _set_aside(ledger):
    """Rename the receipt so that the next install starts an empty one; no earlier file is replaced."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    aside, number = ledger.with_name(f"{ledger.name}.old-{stamp}"), 1
    while os.path.lexists(store.win_long_path(aside)):
        number += 1
        aside = ledger.with_name(f"{ledger.name}.old-{stamp}-{number}")
    os.replace(store.win_long_path(ledger), store.win_long_path(aside))
    if os.name != "nt":  # Windows cannot open a folder to sync it
        with contextlib.suppress(OSError):
            fd = os.open(ledger.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return aside


def reconcile(adapter, state_dir, *, apply=False, say=lambda text: None):
    """Name what stops the installs and, with `apply`, end that state. Returns one word; `say` gets one sentence.

    Never replay a write and never write, delete or take over a preset. A pending entry is closed as done or not
    done only when the live bytes prove it; otherwise the file stays as it is and is no longer waited for.
    """
    dest, _, ledger, record, fault = _load(adapter, state_dir)

    def change():
        if adapter.running():
            raise SlicerOpen(f"close {adapter.name} before reconciling")

    again = "run this again with --apply"
    if fault == "folder":
        old = record["destination"]
        kept = False
        for name, digest in record["owned"].items():
            with contextlib.suppress(ValueError):
                kept = kept or _current(dest / name) == digest
        if kept:
            if apply:
                change()
                record["destination"] = str(dest)
                _save(ledger, record)
                say(f"The receipt now belongs to {dest} instead of {old}; run --reconcile once more.")
            else:
                say(f"The presets are now in {dest} instead of {old}; {again} to move the receipt there.")
            return "folder_moved"
        reason = f"No installed preset stands unchanged in {dest}, and the receipt is for {old}"
    elif fault == "damaged":
        reason = f"The install receipt {ledger} is damaged"
    if fault:
        if apply:
            change()
            say(f"{reason}; it was set aside as {_set_aside(ledger).name}. A preset already in {adapter.name} now "
                "counts as yours: an install reports it as a conflict and updates it no more until you delete it.")
        else:
            say(f"{reason}; {again} to set it aside and start an empty one.")
        return "damaged" if fault == "damaged" else "new_folder"

    pending = record.get("pending")
    if pending is None:
        say("No installation is open.")
        return "clean"
    path = dest / pending["name"]
    try:
        actual = _current(path)
    except ValueError:
        actual = ""  # a link, a second name or too large: neither a digest nor a missing file
    if actual == pending["after"]:
        outcome = "completed"
    elif actual == pending.get("before"):
        outcome = "not_applied"
    else:
        outcome = "conflict"
    if apply:
        change()
        if outcome == "completed":
            pending["state"] = "recovered"
            _finish_update(adapter, ledger, record, pending)
        else:
            if outcome == "conflict" and actual is not None:
                # a write was cut off: the file stays the user's while it is there; once deleted it is written again
                record["released"] = sorted({*record.get("released", []), pending["name"]})
            record["pending"] = None
            _save(ledger, record)
    if outcome == "completed":
        say(f"{path} was written and is now recorded." if apply
            else f"{path} was written; {again} to record it.")
    elif outcome == "not_applied":
        say(f"{path} was not written and the entry is closed." if apply
            else f"{path} was not written; {again} to close the entry.")
    elif actual is None:
        say(f"{path} was deleted and stays deleted." if apply
            else f"{path} was deleted meanwhile; {again} to keep it deleted and let the other presets install.")
    elif apply:
        say(f"{path} was left as it is; if it is incomplete, delete it and install again.")
    else:
        say(f"{path} is neither the old nor the new version; {again} to leave it as it is and let the other "
            "presets install.")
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
        try:
            dest, _, _, record = _receipt(adapter, state_dir)
        except ReceiptUnusable as exc:
            exc.rows = tuple(rows)
            raise
        for name, digest in record["owned"].items():
            trace = record.get("lineage", {}).get(name) or {}
            try:
                current = _current(dest / name)
            except ValueError:
                current = ""  # a link, a second name or too large
            state = trace.get("state", "installed") if current == digest else ("deleted_locally" if current is None else "local_edit")
            rows.append((name, state, trace.get("build_id")))
        pending = record.get("pending")
        if pending:
            rows.append((pending["name"], "pending", (pending.get("lineage") or {}).get("build_id")))
    return rows


def _refuse_pending(adapter, record):
    pending = record.get("pending")
    if pending is not None:
        raise ReceiptUnusable(f"The installation of {pending['name']} was interrupted. To go on, run: "
                              f"{_command(adapter)}")


def restore_previous(adapter, state_dir, name, *, apply=False):
    """Restore a previously managed version only if the current file is unedited."""
    dest, state_dir, ledger, record = _receipt(adapter, state_dir)
    _refuse_pending(adapter, record)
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
    _refuse_pending(adapter, record)
    files = _completed(files, adapter.complete)
    owned = record["owned"]
    for name in record.get("released", []):    # a cut-off write whose file is gone now: written as a new preset
        if not os.path.lexists(store.win_long_path(dest / name)):
            owned.pop(name, None)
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
        try:
            current = _current(dest / name)
        except ValueError:  # a link, a second name or too large: the user's, left alone
            plan[name] = "conflict"
            continue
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
        created = False  # this call opened the new file, so it may remove it
        try:
            if action == "create":
                # Exclusive creation prevents replacing an untracked local preset.
                with store.win_long_path(path).open("xb") as f:
                    created = True
                    f.write(files[name])
                    f.flush()
                    os.fsync(f.fileno())
            else:
                store._write_atomic(path, files[name])
        except OSError:
            # Close the entry when the preset is again what it was before; else it stays for --reconcile.
            with contextlib.suppress(OSError, ValueError):
                if created:
                    store.win_long_path(path).unlink()
                if _current(path) == expected:
                    record["pending"] = None
                    _save(ledger, record)
            raise
        _finish_update(adapter, ledger, record, pending)
    return plan
