"""One status of the database mode for all four interfaces (docs/architecture/datastore-mode.md, "Status for the
interfaces").

The conversion publishes its last durable checkpoint in `datastore-status.json` beside the mode record: root writes
it, every account reads it. `view` lays the live record and the Hub's readiness over that checkpoint. No reader opens a
store that has moved, or the root-only run file or journal. A file that is damaged or of another format reads as
unavailable, and "finished" is only ever what the conversion itself wrote."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import datastore_mode as dm

log = logging.getLogger(__name__)            # a status that could not be written or read
FORMAT = 1                                  # the format this code writes, and the only one it reads
FILE_NAME = "datastore-status.json"         # beside the mode record
MAX_BYTES = 4096                            # a larger file is not a status
PHASES = ("", "freeze", "snapshot", "import", "check", "seal", "activate", "archive", "finished",
          "abandoning", "abandoned")        # "" holds only the last backup's time: no run has published yet
COMPONENTS = ("inventory", "listener", "schema", "privileges")    # what stands behind /api/ready
STATES = ("ok", "failed", "unchecked")      # what a component may say
_PASSED = {                                 # readiness reason -> the components its check order proves (ok, failed)
    "schema_mismatch": ((), "schema"),
    "write_unavailable": (("schema",), ""),
    "privilege_missing": (("schema",), "privileges"),
    "listener_pending": (("schema", "privileges"), "listener"),
    "inventory_unavailable": (("schema", "privileges", "listener"), "inventory"),
}
_KEYS = frozenset({"format", "run", "phase", "done", "total", "observed", "mode", "generation", "reason", "action",
                   "backup_at", "components"})    # exactly what the file holds
_RUN = re.compile(r"[0-9a-f-]{0,36}")       # a run id
_CODE = re.compile(r"[a-z_.]{0,64}")        # a reason code or an action id
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")    # when a checkpoint was written


def path(record: Path | None = None) -> Path:
    return Path(record or dm.record_path()).with_name(FILE_NAME)


def action_id(state: dm.ModeState) -> str:
    """The name of the one allowed way on for this state: the key of its text in every interface's catalogue."""
    if not state.reason:
        return ""
    if state.reason == "migration_interrupted":
        for way, text in dm.WAY_OUT_ACTIONS.items():
            if state.record_action == text:
                return f"{state.reason}.{way}"
    if state.reason in ("sealed_source", "stale_dataset") and state.record_action:
        return f"record.{state.reason}"
    return state.reason


def _mode(record: Path | None) -> dm.ModeState:
    return dm.read_mode() if record is None else dm.read_mode(record)


# ---- the file ----

def _count(value: object) -> bool:
    return value is None or (type(value) is int and 0 <= value < 10 ** 12)


def _valid(data: object) -> bool:
    if not isinstance(data, dict) or set(data) != _KEYS or data["format"] != FORMAT or type(data["format"]) is not int:
        return False
    parts = data["components"]
    return (isinstance(data["run"], str) and bool(_RUN.fullmatch(data["run"]))
            and data["phase"] in PHASES and data["mode"] in dm.MODES
            and all(_count(data[key]) for key in ("done", "total", "backup_at"))
            and type(data["generation"]) is int and data["generation"] >= 0
            and all(isinstance(data[key], str) and _CODE.fullmatch(data[key]) for key in ("reason", "action"))
            and isinstance(data["observed"], str) and bool(_TIME.fullmatch(data["observed"]))
            and isinstance(parts, dict) and set(parts) == set(COMPONENTS)
            and all(value in STATES for value in parts.values()))


def load(record: Path | None = None) -> tuple[str, dict | None]:
    """("none", None) without a file, ("unavailable", None) for one that cannot be trusted, else ("ok", its content)."""
    try:
        raw = dm._record_bytes(path(record))
        if len(raw) > MAX_BYTES:
            return "unavailable", None
        data = json.loads(raw.decode("ascii"))
        return ("ok", data) if _valid(data) else ("unavailable", None)
    except FileNotFoundError:
        return "none", None
    except (OSError, ValueError, TypeError, RecursionError):    # ValueError: RecordDamaged, bad JSON or bytes
        return "unavailable", None


def _write(target: Path, data: dict) -> None:
    """Atomically, for every account to read and only its writer to change."""
    from . import safe_fs

    raw = json.dumps(data, sort_keys=True).encode("ascii")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), dm.RECORD_MODE)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, dm.RECORD_MODE)
            view = memoryview(raw)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    safe_fs.fsync_dir(target.parent)


def publish(phase: str, *, run: str = "", done: int | None = None, total: int | None = None,
            backup_at: float | None = None, record: Path | None = None) -> None:
    """The conversion's checkpoint, after each durable step. The counts and the backup's time of the last one are kept
    when this one gives none. A failure is logged and never stops the conversion: readers then see the step before."""
    if dm.windows():
        return
    try:
        state = _mode(record)
        _status, last = load(record)
        if last is not None:
            if backup_at is None:
                backup_at = last["backup_at"]
            if done is None and total is None and (last["run"], last["phase"]) == (run, phase):
                done, total = last["done"], last["total"]
        _write(path(record), {
            "format": FORMAT, "run": run, "phase": phase, "done": done, "total": total, "observed": dm._now(),
            "mode": state.mode, "generation": state.record.generation if state.record else 0, "reason": state.reason,
            "action": action_id(state), "backup_at": None if backup_at is None else int(backup_at),
            "components": dict.fromkeys(COMPONENTS, "unchecked")})
    except Exception as e:  # noqa: BLE001 - a status is never a reason to stop a conversion
        log.warning("the conversion's status was not published: %s: %s", type(e).__name__, e)


def follow(record: Path) -> None:
    """After a record write: the checkpoint takes the record's new mode and generation, so a reader can tell it from
    one that an earlier record left behind. Nothing to do without a file."""
    try:
        _status, last = load(record)
        if last is None:
            return
        state = dm.read_mode(record)
        if state.record is None:
            return
        _write(path(record), {**last, "mode": state.mode, "generation": state.record.generation,
                              "reason": state.reason, "action": action_id(state)})
    except Exception as e:  # noqa: BLE001 - nor to fail a record write
        log.warning("the conversion's status did not follow the record: %s: %s", type(e).__name__, e)


def forget(record: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path(record))


# ---- the projection ----

def components(mode: str, ready: dict | None) -> dict[str, str]:
    """The parts behind /api/ready from its answer. Only ENTERPRISE_PG has them; a part the check did not reach is
    "unchecked"."""
    out = dict.fromkeys(COMPONENTS, "unchecked")
    if mode != dm.ENTERPRISE_PG or ready is None:
        return out
    if ready.get("ready"):
        return dict.fromkeys(COMPONENTS, "ok")
    passed, failed = _PASSED.get(ready.get("reason", ""), ((), ""))
    out.update(dict.fromkeys(passed, "ok"))
    if failed:
        out[failed] = "failed"
    return out


def ask_hub() -> dict | None:
    """What this host's Hub answers on /api/ready, for a reader that is not the Hub: {"ready"[, "reason"]}, or None
    when it does not say. The Hub does the checking: the reader opens no database."""
    from . import config, readiness
    from .apply import executor

    try:
        port = config.load_files_raw().get("port") or config.DEFAULTS["port"]
        why = executor.https_local_refusal(f"https://127.0.0.1:{int(port)}/api/ready")
    except (OSError, ValueError, TypeError):
        return None
    if not why:
        return {"ready": True}
    reason = why.rsplit(" ", 1)[-1]
    return {"ready": False, "reason": reason} if reason in readiness.READY_REASONS else None


def withheld() -> dict:
    """What a caller without the right to see the Checks gets."""
    return {"format": FORMAT, "mode": dm.read_mode().mode, "available": False}


def view(*, ready: Callable[[], dict | None] | None = None, last_backup: Callable[[], str | None] | None = None,
         record: Path | None = None) -> dict:
    """The status every interface shows. `ready` answers as /api/ready does and is asked only in ENTERPRISE_PG;
    `last_backup` gives the time of the newest backup where the caller may read it, else the conversion's is used."""
    from . import readiness

    state = _mode(record)
    mode, reason = state.mode, state.reason
    generation = state.record.generation if state.record else 0
    status, last = load(record)
    answer = None       # what /api/ready says, when it was asked
    if ready is not None and state.ok and mode == dm.ENTERPRISE_PG:
        answer = ready()
    action, ident = state.action, action_id(state)
    if answer is not None and not answer.get("ready") and answer.get("reason") in readiness.READY_ACTIONS:
        reason = ident = answer["reason"]
        action = readiness.READY_ACTIONS[reason]
    progress, run = "none", {}
    if status == "unavailable" or (last is not None and last["generation"] != generation):
        progress = "unavailable"
    elif last is not None and last["phase"] and not (mode in dm.FILE_MODES and last["phase"] == "finished"):
        progress = "available"
        run = {key: last[key] for key in ("run", "phase", "done", "total", "observed")}
    backup_at = last["backup_at"] if last is not None else None
    if last_backup is not None and state.ok:
        try:
            live = last_backup()        # ISO 8601 with its offset
            backup_at = int(datetime.fromisoformat(live).timestamp()) if live else backup_at
        except Exception as e:  # noqa: BLE001 - an event store away: the conversion's time still stands
            log.warning("the last backup's time could not be read: %s", type(e).__name__)
    return {"format": FORMAT, "available": True, "mode": mode, "generation": generation, "reason": reason,
            "message": dm.REASONS.get(reason) or readiness.READY_REASONS.get(reason, ""), "action": action,
            "action_id": ident, "progress": progress, **run,
            "backup_age_s": None if backup_at is None else max(0, int(time.time()) - backup_at),
            "components": components(mode, answer)}


def detail_lines(data: dict) -> list[str]:
    """What `datastore show` and `status` add to the mode and the reason."""
    out = []
    if data["progress"] == "unavailable":
        out.append("conversion: status unavailable")
    elif data["progress"] == "available":
        count = f", {data['done']} of {data['total']}" if data["total"] else ""
        out.append(f"conversion: {data['phase']}{count}, seen {data['observed']}")
    if data["backup_age_s"] is not None:
        out.append(f"last backup: {data['backup_age_s'] // 3600} hours ago")
    from . import readiness
    if data["reason"] in readiness.READY_REASONS:       # the record is healthy, the Hub is not
        out += [f"not ready: {data['reason']}: {data['message']}", f"fix: {data['action']}"]
    if set(data["components"].values()) != {"unchecked"}:
        out.append("readiness: " + ", ".join(f"{name} {state}" for name, state in data["components"].items()))
    return out
