"""Usage tracking: when a print ends, deduct the filament it used from the spools in its AMS slots.

Ported from the owner's H2D usage tracker (`h2d-filament-scanner/usage/usage_tracker.py`, proven on hardware).

Lifecycle (`Tracker`, fed by `Manager.add_listener`): while a printer is RUNNING / PAUSE / PREPARE / SLICING the
job is remembered (`subtask_name`, plate, `mapping`); when it turns FINISH or FAILED it is settled
once. A job start drops the previous job's `mapping` / `plate_idx` from the merged report (`status.merge_report`),
so a job settles with its own mapping or none (`no_mapping`, nothing written). A FINISH/FAILED already shown by the first report after a (re)connect is never settled (it ended while
nobody watched, and may have been settled before a restart); a server restarted mid-print picks the job up from
that first RUNNING report and settles it when it ends. Exactly-once rests on that transition (the
watched state goes ACTIVE -> FINISH/FAILED once per job) and on the start before it (`last_print`): a printer can
report its last print once more after a reconnect or a restart of the Hub. `task_id` alone does not decide: LAN, SD-card
and touchscreen prints, and our calibration job, all report "0", and a reprint may reuse an id. A print without a start
that was seen, of the same file as the last settled one, is not settled again when the id is the same (`print_repeated`,
one entry, nothing written); without an id, or where the id does not decide, the owner is asked. Our own calibration job
(`fk-calib-*`) is never settled and logs nothing.

Settling (on a worker thread): the job's 3MF is fetched from the printer's SD card over FTPS by name,
`<subtask_name>_plate_<n>.gcode.3mf` then `<subtask_name>.gcode.3mf`, each in `/` then `/cache`, then a listed
file whose name is exactly one of those two, ignoring case, in an NLST of both (the printer has no MLSD and no
mtimes: never "the newest file", never a similar name).
`Metadata/slice_info.config` lists, per plate, `<filament id=N used_g=...>` with N the project filament number;
the printer's slot for it is `mapping[N - 1]` (a global slot id), which the slot map (`ams.load_map`) turns into a
label (A1, HT-A ...) (`decode`: the calibrated map's own numbers and the numbers prints taught it, then the
numbering scheme calibration proved, a label the printer had at the print's start; an uncalibrated map: the scheme
it has, else the model's first candidate scheme, for the log only), and the spool in that slot is the Spoolman
spool whose `location` is exactly "<printer name> – AMS <label>" (two non-archived spools there:
`ambiguous_spool`, nothing written). Grams = `used_g` × final `mc_percent` / 100 (a FINISH counts as 100 %, so
a late percent delta cannot under-count), rounded to 0.01 g; filaments with 0 g are skipped. The deduction is
`Spoolman.use(spool_id, grams)` (`PUT /spool/{id}/use`). A printer whose map is not `calibrated`, or is
`observe`, is in observe mode: entries are logged with `observe: true`, nothing is written.

Learning and checking (calibrated maps; ported from the scanner): the slots the printer showed when the print
started (`layout.build` of its first active report) are kept with the job. A number nothing decodes is learned
when exactly one loaded slot at the start holds the sliced filament (same `tray_info_idx`, or with no preset in the
slice the same type and colour): saved in the map (`SlotMap.learned`) and used from then on. A decoded slot that
held another filament than the slice says (another preset, or with none another type) is not deducted
(`slot_mismatch`); two prints in a row with such a slot make the map `suspect`: observe mode (from that print on)
until `mapping.LayoutWatch` re-maps the printer when it is idle (`mapping.request_remap`). A print whose decoded
slots all agreed resets the streak. Without a start layout (no AMS in the report) nothing is learned or checked.

Log: `state/printers/<serial>/usage/<yyyy-mm>.xml`, one XML file per month per printer (tag `usage`, through
`statexml`), written under a module lock and a file lock (`usage/.lock`, waited for at most LOCK_WAIT s), so the root CLI and the service do not collide. Each file
holds `entries` (a list of entry records) and `undone` (a list of {entry, at}):
  entry:  {"id", "at", "job", "grams", "spool_id", "slot", "observe"[, "error"]} and the newer fields, in the month of
          its `at`
  undone: {"entry": <entry id>, "at"}, in the month of the entry; a failed credit takes the record back
Each append rewrites the month's file (atomic, mode 600, owned by the state owner). The old `usage.jsonl` of the release
before (one JSON object per line: entries, {"undo": id, "at"} and {"undo_failed": id, "at"}) is taken into the month
files; `usage/.migrated` holds how many bytes (and their sha256) were taken in, and a read takes in what the file holds
beyond that (what the release before wrote after a rollback), merging exact repeats by id per printer. Conflicting
content pauses the import before any month changes. New writes wait in the existing pending log. A file shorter than that, or whose
first bytes differ, is read from its start again. For one release every entry and undo record is also appended to it in
the old form (and counted taken in), so a rollback finds the current history. When usage/.lock stays busy for
LOCK_WAIT s, the record is only appended to `usage/.pending-old` (one line each, nothing rewritten, so the holder cannot
lose it); reads count it as in force, and the next locked write puts it into the month files and appends it to usage.jsonl
before its own line, then drops the file and the note.

A print's deductions are planned in `usage/settle-<print_id>.json` before the first is sent, and that file says after a
stop which were made (`settlement.py`). The month file gets a row when its outcome is final; until then `_read` adds it.

Entry shape returned by `entries` / `undo` (what `GET /api/printers/{id}/usage` and `POST /api/usage/{id}/undo`
serve):
  id        32 hex chars (unique across printers)
  at        ISO-8601 UTC, "2026-11-01T22:59:08Z"
  job       the print's subtask_name
  grams     float grams deducted (or that would be, in observe mode); null when the job could not be read
  spool_id  Spoolman spool id, or null (no spool in that slot / unknown)
  slot      slot label ("A2", "HT-A", "Ext"), or null (no mapping for that filament / job unreadable)
  observe   true: logged only, nothing written to Spoolman
  undone    true once undone
  error     only when set: "file_not_found" | "no_slice_info" | "plate_not_found" | "printer_unreachable" |
            "cert_changed" | "no_mapping" (the job's reports never carried `mapping`) (job-level, one entry,
            nothing written) | "spoolman_unreachable" | "spoolman_failed" | "ambiguous_spool" |
            "unmapped_slot" (calibrated map, but nothing decodes its slot id) | "slot_mismatch" (the decoded
            slot held another filament at the print's start) (that filament's write did not happen) |
            "settlement_interrupted" (the Hub stopped before it knew what the print used: one entry, nothing written) |
            "settlement_failed" (an error in the Hub ended that: one entry, nothing written) |
            "settlement_unsaved" (the Hub cannot save the print: it is in memory, nothing is written until it is saved) |
            "deduction_uncertain" (nobody can say whether the spool was changed: it waits for the owner) |
            "print_repeated" (the printer reported a print again that has its entries already: nothing written for it) |
            "spool_changed" (the owner said it was not taken off, and that spool is gone or replaced: nothing written)
  attempt   only with "deduction_uncertain", when the owner can answer (`settle_entry`): the number the answer names
  why       with `attempt`, when nothing was sent yet: "other_spool" (the Hub could not settle the print at its end,
            and the spool in that slot may not be the one it used) | "print_repeated" (the printer reported the same file
            as before, and nobody can say whether it was printed again). With another error "print_repeated" says that the
            printer reported the print more than once, or may have: the entry counts for no print, and the list says so
An entry was written to Spoolman iff observe is false, spool_id is set, grams > 0 and there is no error; only
those can be undone.

Exceptions (each has `.code` and `.status` for the API to map):
  UsageNotFound  404 not_found        unknown entry id / malformed serial or id
  TooOld         409 too_old          the entry is older than 7 days
  AlreadyUndone  409 already_undone   undone before
  NothingToUndo  409 nothing_to_undo  the entry wrote nothing (observe, no spool, error)
  AlreadySettled 409 already_settled  answered or sent again since the caller saw it
  SpoolChanged   409 spool_changed    that spool id is another spool now, or the spool is gone
A Spoolman failure during undo raises `SpoolmanError` and leaves the entry not undone."""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import datetime as dt
import hashlib
import io
import json
import logging
import math
import os
import re
import threading
import time
import uuid
import zipfile
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from defusedxml import ElementTree as SafeET

from .. import config, datastore_mode, demo, event_sink, newnames
from ..pairing import _write_atomic, give_to_state_owner, make_state_dir, open_lock
from ..profiles import statexml
from ..inventory_client import UNRECONCILED_CREDIT, InventoryError
from . import ams, ftps, hardware, last_print, layout, mapping, registry, settlement, status, tlspin, usage_ledger

try:
    import fcntl
except ImportError:  # Windows dev PCs: no cross-process lock (the service only runs on Linux)
    fcntl = None

log = logging.getLogger(__name__)

FILE = "usage.jsonl"            # the log of the release before: its new lines are taken in, it is only appended to
DIR = "usage"
MIGRATED = ".migrated"           # says how many bytes of usage.jsonl were taken in
TAKEN = re.compile(r"usage\.jsonl taken in: (\d+) ([0-9a-f]{64})\n")
LOCK_WAIT = 5.0                 # seconds to wait for usage/.lock
PEND_WAIT = 5.0                 # seconds to wait for the pending file's own lock
PENDING_LOCK = ".pending.lock"  # guards the pending file's open and write against the drain's rename
READ_BLOCK = 256 * 1024        # stream the entire rollback copy, independent of the pending generation size
PENDING = ".pending-old"        # lines for usage.jsonl not appended yet (the lock was busy), in its form, one per line
DRAINING = ".pending-old.draining"      # the pending lines being appended (kept until all of them are in usage.jsonl)
MONTH_FILE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])\.xml")
TAG = "usage"
UNDO_DAYS = 7
ACTIVE = {'RUNNING', 'PAUSE', 'PREPARE', 'SLICING'}
TERMINAL = {'FINISH', 'FAILED'}
DIRS = ('/', '/cache')
CALIB_PREFIX = 'fk-calib-'      # our calibration job (calib3mf): not a print, its file is deleted afterwards
CALIB_PREFIXES = (CALIB_PREFIX, newnames.CALIB_PREFIX)     # the same job under the new name is skipped too
MAX_SLICE_INFO = 4 * 1024 * 1024
MAX_3MF = 128 * 1024 * 1024        # a sliced job is tens of MB; more is not read into memory (1 GB Pi safe)
MAX_USED_G = 5000.0        # more than this on one plate is a damaged or hostile file, not a print
ENTRY_ID = re.compile(r"[0-9a-f]{32}")
OUTCOMES = ('finished', 'failed', 'cancelled', 'unknown')
UNCERTAIN = 'deduction_uncertain'       # error of an entry whose deduction may or may not have happened
INTERRUPTED = 'settlement_interrupted'  # error of a print the Hub stopped on before it knew what was used
FAILED = 'settlement_failed'            # error of a print whose settling ended in an error of the Hub before that
UNSAVED = 'settlement_unsaved'          # error of a print that is only in memory: its settlement cannot be stored yet
RETRY_S = 60.0                  # seconds until the tracker tries again what it could not finish
FIELDS = ('id', 'at', 'job', 'grams', 'spool_id', 'slot', 'observe',
          'material', 'vendor', 'name', 'color_hex', 'printer_name', 'outcome')

_lock = threading.RLock()       # re-entrant: a reader migrates the old log under it
_held: set[str] = set()         # printers whose usage/.lock this process holds (guarded by _lock)
_reported: set[str] = set()     # files a problem was logged for
_undoing: set[str] = set()      # entries an Undo is working on (guarded by _lock)
_pend_lock = threading.Lock()   # with usage/.pending.lock: held only for one appended pending line or one rename, never while waiting for another lock
_lost: set[str] = set()         # rollback copies a record was lost from (it could be neither appended nor kept pending): noted until a restart


class UsageError(Exception):
    code = 'usage_error'
    status = 400


class UsageNotFound(UsageError):
    code, status = 'not_found', 404


class TooOld(UsageError):
    code, status = 'too_old', 409


class AlreadyUndone(UsageError):
    code, status = 'already_undone', 409


class NothingToUndo(UsageError):
    code, status = 'nothing_to_undo', 409


class AlreadySettled(UsageError):
    code, status = 'already_settled', 409  # the page showed a state that is over


class SpoolChanged(UsageError):
    code, status = 'spool_changed', 409


def _registered(spool) -> float | None:
    """A spool's `registered` time from Spoolman, in epoch seconds, or None when it can't be read."""
    from .. import iso_time
    text = spool.get('registered') if isinstance(spool, dict) else None
    when = iso_time.parse_utc(text)
    return None if when is None else when.timestamp()


def _same_spool(sm, rec: dict, at: float, *, pinned=False) -> None:
    """Spoolman's spool ids are reused: delete the newest spool, add one, and it has the old id. An Undo then would take
    grams off a spool that never fed that print. So the spool must have been there when the print ended. When that can't be
    shown, nothing is written: the guard exists to stop a wrong write."""
    entry = rec['id']
    try:
        spool = inventory_provider(sm).get_spool(int(rec['spool_id']))
    except InventoryError as e:
        if e.status == 404:
            raise SpoolChanged(f"usage entry {entry}: its spool is gone from Spoolman; nothing was changed") from None
        raise
    registered = _registered(spool)
    if pinned:
        from ..inventory_identity import authority_id, observation
        evidence = observation(spool)
        if (not evidence.get("inventory_authority") or not evidence.get("spool_registered")
                or evidence["inventory_authority"] != rec.get("inventory_authority")
                or evidence["inventory_authority"] != authority_id(config.load())
                or evidence["spool_registered"] != rec.get("spool_registered")
                or spool.get("id") != rec.get("spool_id")
                or registered is None or int(registered) > int(at)):
            raise SpoolChanged(f"usage entry {entry}: its original inventory and spool could not be verified")
        return
    if registered is None:
        raise SpoolChanged(f"usage entry {entry}: can't tell when its spool was added; nothing was changed")
    if registered > at:
        raise SpoolChanged(f"usage entry {entry}: that spool was added after this print, so the original spool is gone; "
                           "nothing was changed")


def _now() -> float:
    return time.time()


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _epoch(s: Any) -> float | None:
    try:
        return dt.datetime.strptime(str(s), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------- the log

def _dir(serial: str) -> Path:
    if not isinstance(serial, str) or not registry.SERIAL.fullmatch(serial):
        raise UsageNotFound(f"no printer {serial!r}")
    return demo.where(config.paths().state / "printers" / serial, f"printers/{serial}")


def _guard_record(serial: str, rec: dict) -> None:
    """Preflight the usage entry and its rollback copies before taking a lock or changing inventory."""
    if usage_ledger.active():  # ENTERPRISE_PG: the ledger is the native service's; no usage file is opened
        _dir(serial)
        return
    root = _dir(serial)
    folder = root / DIR
    month = _entry_month(rec) or _iso(_now())[:7]
    datastore_mode.guard_store("I22", folder)
    datastore_mode.guard_store("I22", folder / f"{month}.xml")
    datastore_mode.guard_store("I23", root / FILE)
    datastore_mode.guard_store("I24", folder / MIGRATED)
    datastore_mode.guard_store("I25", folder / PENDING)
    datastore_mode.guard_store("I26", folder / DRAINING)


def append(serial: str, entry: dict) -> dict:
    """Add an entry (id and at are filled in) to the printer's log; returns the stored line."""
    rec = {'id': uuid.uuid4().hex, 'at': _iso(_now()), **entry}
    _write_line(serial, rec)            # takes the locks itself, the wait for the file lock is made without the module lock
    return rec


def _month_files(serial: str, since: str | None = None, *, strict=False) -> list[Path]:
    """The printer's month files, oldest first; `since` ("2026-11") leaves out the months before it."""
    folder = _dir(serial) / DIR
    datastore_mode.guard_store("I22", folder)
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    # A moved month may have only its seal left. Do not silently report an incomplete history.
    months = []
    for name in names:
        month = name.removesuffix(datastore_mode.SEAL_SUFFIX)
        if not MONTH_FILE.fullmatch(month) or (since is not None and month[:7] < since):
            continue
        if name != month:
            datastore_mode.guard_store("I22", folder / month)
        else:
            months.append(folder / month)
    return sorted(months)


def _report(path: Path, reason: str) -> None:
    """Note a file that could not be read or moved (statexml.problems(), the Checks row) and log it once."""
    statexml.note_problem(path, reason)
    if str(path) not in _reported:
        _reported.add(str(path))
        log.warning("usage: %s: %s", path, reason)


def _forget(path: Path) -> None:
    statexml.clear_problem(path)
    _reported.discard(str(path))


class LockTimeout(OSError):
    """usage/.lock stayed with another process for LOCK_WAIT seconds."""


class PendTimeout(OSError):
    """The pending file's lock stayed taken for PEND_WAIT seconds."""


@contextmanager
def _flocked(serial: str):
    """usage/.lock (flock) so the root CLI and the service do not move or write at once, then the module lock for the body.
    The wait for the file lock is bounded (LockTimeout) and made without the module lock, so a stopped holder does not
    hold up the other printers' writes (a caller that already holds the module lock keeps it while it waits)."""
    datastore_mode.guard_store("I22", _dir(serial) / DIR)
    with _lock:
        if fcntl is None or serial in _held:        # nothing to take, or this thread has it (the module lock is held)
            datastore_mode.guard_store("I22", _dir(serial) / DIR)
            yield
            return
    folder = _dir(serial) / DIR
    datastore_mode.guard_store("I22", folder)
    make_state_dir(folder)
    datastore_mode.guard_store("I22", folder)
    with open_lock(folder / ".lock") as fh:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"{folder / '.lock'} is held by another process") from None
                time.sleep(0.05)
        try:
            with _lock:
                datastore_mode.guard_store("I22", folder)
                _held.add(serial)
                try:
                    yield
                finally:
                    _held.discard(serial)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load(path: Path, for_write: bool = False, *, strict=False) -> dict:
    """{'entries': [...], 'undone': [...]} of a month file. One that parses as broken is logged once and noted
    (statexml.problems()) and read as empty; before the next write it is kept as `<name>.unreadable` (`.1` ... `.4` when
    older copies exist: none is replaced), never overwritten, and the problem stays noted under that name. A read that
    fails (permission, I/O) is only noted and reads as empty: the file is a good one, it stays, and a write that needs
    it fails instead of overwriting it."""
    datastore_mode.guard_store("I22", path)
    empty = {'entries': [], 'undone': []}
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return empty
    except OSError as e:                # a passing read error: the file may be good, so it is not set aside
        reason = f"cannot read: {e.strerror or e}"
        _report(path, reason)
        if for_write or strict:
            raise OSError(f"cannot read {path.name} ({reason}); not written over it") from e
        return empty
    try:
        data = statexml.loads(raw, TAG)
    except statexml.StateXmlError as e:
        reason = str(e)
    else:
        _forget(path)
        return {k: [x for x in data[k] if isinstance(x, dict)] if isinstance(data.get(k), list) else []
                for k in ('entries', 'undone')}
    _report(path, reason)
    datastore_mode.guard_store("I22", path)
    if strict:
        raise OSError(f"cannot verify {path.name} ({reason})")
    if for_write and path.exists():
        aside = _set_aside(path)
        if aside is None:
            raise OSError(f"cannot keep the damaged {path.name} aside ({reason})")
        _forget(path)
        _report(aside, f"damaged ({reason}); kept aside, its entries are not shown")
    return empty


def _set_aside(path: Path, store: str = "I22") -> Path | None:
    """Move a damaged file to `<name>.unreadable`, or `.unreadable.1` ... `.4` when that name is taken (an older copy is
    never replaced). `store`: the file's kind for the guard. The new name, or None when it could not be moved or five copies are there already."""
    datastore_mode.guard_store(store, path)
    for n in range(5):
        dest = path.with_name(path.name + ".unreadable" + (f".{n}" if n else ""))
        if dest.exists():
            continue
        try:
            datastore_mode.guard_store(store, path)
            os.replace(path, dest)
        except OSError:
            return None
        return dest
    return None


def _save(path: Path, data: dict) -> None:
    datastore_mode.guard_store("I22", path)
    make_state_dir(path.parent)
    raw = statexml.dumps(TAG, data)
    datastore_mode.guard_store("I22", path)
    _write_atomic(path, raw, 0o600, state_owned=True)


def _read_old(serial: str) -> bytes | None:
    """The bytes of the old usage.jsonl, or None when there is none (or it cannot be read: noted)."""
    path = _dir(serial) / FILE
    datastore_mode.guard_store("I23", path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        _report(path, f"cannot read: {e.strerror or e}; its entries are not shown")
        return None


class _ImportConflict(UsageError):
    """An ambiguous old log must not advance this printer's import."""


# (entries, undo operations in log order) read from the old log and still to be put into month files
_Import = tuple[list[dict], list[tuple[str, str, Any]]]


def _plan_import(serial: str, raw: bytes) -> _Import:
    """Validate the whole suffix before changing any month. Keep undo operations in log order."""
    incoming = {}
    ops = []

    def check(rec):
        eid = rec.get("id")
        if isinstance(eid, str) and eid in incoming:
            # Compare every JSON field, including types (True and 1 compare equal in Python).
            if json.dumps(incoming[eid], sort_keys=True) != json.dumps(rec, sort_keys=True):
                raise _ImportConflict("conflicting usage records for the same ID; import paused")

    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:              # a torn last line after a crash, or a byte that is not UTF-8
            continue
        if not isinstance(rec, dict):
            continue
        if 'undo' in rec:
            ops.append(('undo', str(rec['undo']), rec.get('at')))
        elif 'undo_failed' in rec:
            ops.append(('undo_failed', str(rec['undo_failed']), rec.get('at')))
        elif isinstance(rec.get('id'), str):
            check(rec)
            incoming.setdefault(rec['id'], rec)
    if not incoming:
        return [], ops
    stored = set()
    for path in _month_files(serial, strict=True):
        for rec in _load(path, strict=True)["entries"]:
            check(rec)
            if isinstance(rec.get("id"), str) and rec["id"] in incoming:
                stored.add(rec["id"])
    for name in (PENDING, DRAINING):
        try:
            waiting = _pending_in(_dir(serial) / DIR / name)
        except FileNotFoundError:
            continue
        for rec in waiting:
            check(rec)
    return [rec for eid, rec in incoming.items() if eid not in stored], ops


def _month_of(at: Any) -> str | None:
    return at[:7] if isinstance(at, str) and re.fullmatch(r"\d{4}-\d{2}", at[:7]) else None


def _taken(serial: str) -> tuple[int, str | None] | None:
    """(bytes of usage.jsonl taken in, their sha256) from the marker; None without a marker. A marker of the earlier
    form (no numbers) counts as nothing taken in."""
    try:
        datastore_mode.guard_store("I24", _dir(serial) / DIR / MIGRATED)
        text = (_dir(serial) / DIR / MIGRATED).read_text('ascii', errors='replace')
    except OSError:
        return None
    m = TAKEN.fullmatch(text)
    return (int(m[1]), m[2]) if m else (0, None)


def _snapshot(path: Path, consume=None):
    """Read exactly the observed extent. Short reads may continue, a premature EOF is never a match."""
    datastore_mode.guard_store("I23", path)
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        start = os.fstat(stream.fileno())
        stream.seek(0)
        left = start.st_size
        while left:
            part = stream.read(min(left, READ_BLOCK))
            if not part:
                raise OSError("incomplete rollback comparison")
            left -= len(part)
            digest.update(part)
            if consume is not None:
                consume(part)
        end = path.stat()
        if (not os.path.samestat(start, end) or start.st_size != end.st_size
                or start.st_mtime_ns != end.st_mtime_ns):
            raise OSError("rollback copy changed during comparison")
    return start, digest


def _verify(path, identity, marker):
    current, digest = _snapshot(path)
    if not os.path.samestat(identity, current) or (current.st_size, digest.hexdigest()) != marker:
        raise OSError("rollback copy no longer matches the verified content")


def _publish(serial, identity, marker):
    """The usage lock spans comparison, synchronization, publication and any subsequent retirement."""
    path = _dir(serial) / FILE
    target = path.parent / DIR / MIGRATED
    datastore_mode.guard_store("I23", path)
    datastore_mode.guard_store("I24", target)
    with open(path, "r+b") as stream:
        if not os.path.samestat(os.fstat(stream.fileno()), identity):
            raise OSError("rollback copy replaced before synchronization")
        os.fsync(stream.fileno())
        _verify(path, identity, marker)
        if _taken(serial) != marker:
            datastore_mode.guard_store("I24", target)
            make_state_dir(target.parent)
            datastore_mode.guard_store("I24", target)
            _write_atomic(target,
                          f"usage.jsonl taken in: {marker[0]} {marker[1]}\n".encode("ascii"),
                          0o600, state_owned=True)


def _write_marker(serial: str, raw: bytes) -> None:
    """Publish only a synchronized copy of the bytes used for import."""
    datastore_mode.guard_store("I24", _dir(serial) / DIR / MIGRATED)
    datastore_mode.guard_store("I23", _dir(serial) / FILE)
    _publish(serial, (_dir(serial) / FILE).stat(), (len(raw), hashlib.sha256(raw).hexdigest()))


def _start(raw: bytes, taken: tuple[int, str | None] | None) -> int:
    """Where in `raw` the lines not yet taken in begin. A file shorter than what was taken in, or whose first bytes are
    not the ones taken in, was truncated or rewritten: it is read from its start again (entries are merged by id, so
    none is counted twice; an undo is only added and an undo_failed only takes back what the file says)."""
    if taken is None or taken[1] is None:
        return 0
    off, digest = taken
    if off > len(raw) or hashlib.sha256(raw[:off]).hexdigest() != digest:
        return 0
    return off


def _migrate(serial: str) -> _Import | None:
    """Take what the old usage.jsonl holds beyond what was taken in into the month files (the file stays as it was): the
    first time its whole content, later what the release before wrote after a rollback. None when there was nothing to
    do or it was moved; return verified entries and ordered undo operations on conversion failure."""
    d = _dir(serial)
    datastore_mode.guard_store("I23", d / FILE)
    try:
        datastore_mode.guard_store("I24", d / DIR / MIGRATED)
        size = (d / FILE).stat().st_size
    except FileNotFoundError:
        return None
    except OSError as exc:
        _report(d / FILE, f"cannot stat rollback copy: {exc}")
        raise _ImportConflict(str(exc)) from exc
    taken = _taken(serial)
    if taken is not None and taken[0] == size and taken[1] is not None:
        try:
            if _snapshot(d / FILE)[1].hexdigest() == taken[1]:
                return None
        except OSError as exc:
            _report(d / FILE, f"cannot verify rollback copy: {exc}")
            raise _ImportConflict(str(exc)) from exc
    try:
        try:
            with _flocked(serial):
                return _move(serial)
        except OSError as e:
            _report(d / FILE, f"could not be converted ({e}); reading it until it can")
            raw = _read_old(serial)
            return None if raw is None else _plan_import(serial, raw[_start(raw, taken):])
    except (_ImportConflict, OSError) as exc:
        _report(d / FILE, str(exc))
        raise _ImportConflict(str(exc)) from exc


def _move(serial: str) -> _Import | None:
    d = _dir(serial)
    raw = _read_old(serial)
    if raw is None:
        raise _ImportConflict("rollback copy unavailable during import")
    taken = _taken(serial)
    start = _start(raw, taken)
    if taken is not None and taken[1] is not None and start == len(raw):
        return None
    entries, ops = _plan_import(serial, raw[start:])
    for name in (DRAINING, PENDING):
        queue = d / DIR / name
        datastore_mode.guard_store("I26" if name == DRAINING else "I25", queue)
        if queue.exists():
            records = _generation(queue)
            count, _, digest = _overlap(serial, records)
            if digest.hexdigest() != hashlib.sha256(raw).hexdigest():
                raise _ImportConflict("rollback copy changed during import")
            if count:
                # This suffix belongs to an unfinished drain. Its XML and final sync are the
                # drainer's responsibility. Reads already include the complete pending records.
                boundary = len(raw) - sum(len(_line(rec)) for rec in records[:count])
                if start < boundary or (start and raw[start - 1:start] != b"\n"):
                    raise _ImportConflict("unverified rollback prefix before pending usage")
                return None
            break
    fresh: dict[str, list[dict]] = {}
    for e in entries:
        fresh.setdefault(_entry_month(e) or _iso(_now())[:7], []).append(e)
    try:
        for m, add in sorted(fresh.items()):          # idempotent: a stop half way is finished by the next run
            path = d / DIR / f"{m}.xml"
            data = _load(path, True)
            data['entries'].extend(add)
            _save(path, data)
        for kind, eid, at in ops:
            _mark(serial, eid, at, kind == 'undo')
        _write_marker(serial, raw)
    except (OSError, statexml.StateXmlError, TypeError, ValueError) as e:
        _report(d / FILE, f"could not be converted ({e}); reading it until it can")
        return entries, ops
    _forget(d / FILE)
    return None


def _copied(serial: str, eid: str) -> bool:
    """The entry is already in usage.jsonl or waits for it (a stop came after that write)."""
    d = _dir(serial)
    for path in (d / FILE, d / DIR / DRAINING, d / DIR / PENDING):
        try:
            lines = path.read_bytes().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            if eid.encode('ascii') not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:              # a torn last line
                continue
            if isinstance(rec, dict) and rec.get('id') == eid:
                return True
    return False


def _write_line(serial: str, rec: dict, *, once: bool = False) -> None:
    """Store an entry, or an {"undo": id, "at"} / {"undo_failed": id, "at"} record, in its month's file, and (for one
    release) as a line of the old usage.jsonl, so a rollback finds the history current. `once`: an entry that a stop may
    have left in either of them already; it is not added there again."""
    if usage_ledger.active():  # ENTERPRISE_PG: the row goes to the native service once, under its key
        if 'undo' not in rec and 'undo_failed' not in rec:     # an undo is the reversal's own transaction
            usage_ledger.record(serial, rec)
        return
    _guard_record(serial, rec)
    try:
        with _flocked(serial):
            _guard_record(serial, rec)
            # Check the import before a drain can rename or retire pending evidence.
            drained = _migrate(serial) is None and _drain(serial)
            _store(serial, rec, dedupe=once)
            if once and _copied(serial, rec['id']):
                return
            if not (drained and _old_form(serial, rec)):
                try:
                    _pend(serial, rec)          # a line must not pass the ones before it
                except OSError as e:            # the XML has it: only the rollback copy is lost, and that stays noted
                    _lost.add(str(_copy_key(serial)))
                    _report(_copy_key(serial), f"cannot be kept current for a rollback: {e}")
    except (LockTimeout, _ImportConflict) as e:  # keep new records behind the unresolved input
        _note_pending(serial, str(e))
        if not (once and _copied(serial, rec['id'])):
            _pend(serial, rec)


def _note_pending(serial: str, why: str) -> None:
    """The weaker note (kept pending, will be appended): a record lost from the rollback copy has the stronger one, which stays."""
    if str(_copy_key(serial)) not in _lost:
        _report(_copy_key(serial), f"not kept current for a rollback yet: {why}")


def _copy_key(serial: str) -> Path:
    """What a failed rollback copy is noted under (the move of usage.jsonl has its own note, under usage.jsonl)."""
    return _dir(serial) / (FILE + " (rollback copy)")


def _line(rec: dict) -> bytes:
    return (json.dumps(rec, separators=(',', ':')) + "\n").encode('utf-8')


@contextmanager
def _pend_guard(serial: str):
    """A short lock of its own (not usage/.lock, which can be held for long) around the pending file's open, write and
    close, and the drain's rename of it: a line cannot land in the file a drain has just renamed, read and removed."""
    folder = _dir(serial) / DIR
    datastore_mode.guard_store("I25", folder / PENDING)
    make_state_dir(folder)
    deadline = time.monotonic() + PEND_WAIT
    if not _pend_lock.acquire(timeout=PEND_WAIT):
        raise PendTimeout(f"{folder / PENDING_LOCK} stayed taken for {PEND_WAIT:g} s")
    try:
        datastore_mode.guard_store("I25", folder / PENDING)
        if fcntl is None:
            yield
            return
        with open_lock(folder / PENDING_LOCK) as fh:
            while True:                                     # held for a rename or one line only: the wait is bounded
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise PendTimeout(f"{folder / PENDING_LOCK} stayed taken for {PEND_WAIT:g} s") from None
                    time.sleep(0.01)
            try:
                datastore_mode.guard_store("I25", folder / PENDING)
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        _pend_lock.release()


def _append_line(fd: int, line: bytes) -> int:
    """Append under the caller's file lock. Return the size before this record for marker accounting."""
    before = os.fstat(fd).st_size
    written = 0
    try:
        while written < len(line):
            count = os.write(fd, line[written:])
            if count <= 0:
                raise OSError("no progress appending usage record")
            written += count
    except OSError:
        # A partial line would swallow the next record. Never trim an unexpected concurrent append.
        if written and os.fstat(fd).st_size == before + written:
            os.ftruncate(fd, before)
            os.fsync(fd)
        raise
    os.fsync(fd)
    return before


def _pend(serial: str, rec: dict) -> None:
    """Keep `rec` for usage.jsonl until a locked write can append it: one appended, fsynced line (it survives a restart,
    and nothing is read and rewritten, so a process that holds the lock cannot lose it). The month file is not touched
    here (that is a read and a rewrite). Raises OSError, so the caller's write fails as a failed XML write does."""
    d = _dir(serial) / DIR
    datastore_mode.guard_store("I25", d / PENDING)
    make_state_dir(d)
    f = d / PENDING
    with _pend_guard(serial):
        datastore_mode.guard_store("I25", f)
        new = not f.exists()
        datastore_mode.guard_store("I25", f)
        fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            if new:
                give_to_state_owner(f)
            datastore_mode.guard_store("I25", f)
            _append_line(fd, _line(rec))
        finally:
            os.close(fd)


def _pending(serial: str) -> list[dict]:
    """The records waiting for usage.jsonl, oldest first: the ones being appended, then the ones added since. (The first
    file is read first: a drain renames it into the second, so a record is seen in one of them at least.)"""
    got = []
    for name in (PENDING, DRAINING):
        try:
            got.append(_pending_in(_dir(serial) / DIR / name))
        except OSError:
            got.append([])
    return got[1] + got[0]


def _drain(serial: str) -> bool:
    """Under the lock: put the pending records into the month files (those not there yet) and append them to usage.jsonl
    in order, then drop the pending file and the note. False (file and note stay) when a line could not be appended."""
    d = _dir(serial) / DIR
    for _ in range(2):                      # a leftover of an earlier stop first, then what came in since
        draining = d / DRAINING
        datastore_mode.guard_store("I25", d / PENDING)
        datastore_mode.guard_store("I26", d / DRAINING)
        if not draining.exists():
            if not (d / PENDING).exists():
                break
            try:
                with _pend_guard(serial):
                    datastore_mode.guard_store("I25", d / PENDING)
                    datastore_mode.guard_store("I26", d / DRAINING)
                    os.replace(d / PENDING, draining)   # a line added from now on goes to a new file
            except FileNotFoundError:
                break
            except PendTimeout as e:            # the lines stay where they are, noted; the next write drains them
                _note_pending(serial, str(e))
                return False
        try:
            _drain_generation(serial, draining)
        except (OSError, _ImportConflict, ValueError) as exc:
            _note_pending(serial, str(exc))
            return False
        datastore_mode.guard_store("I26", draining)
        draining.unlink()
    _clear_note(serial)
    return True


def _generation(path):
    """Use complete lines only. A partially written queue is evidence, not an empty generation."""
    datastore_mode.guard_store("I26" if path.name == DRAINING else "I25", path)
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        raise OSError("incomplete pending usage record")
    records = []
    for line in raw.splitlines(keepends=True):
        try:
            rec = json.loads(line)
        except ValueError as exc:
            raise OSError("invalid pending usage record") from exc
        if (not isinstance(rec, dict) or not any(isinstance(rec.get(k), str)
                                                for k in ("id", "undo", "undo_failed"))
                or _line(rec) != line):
            raise OSError("unverified pending usage record")
        records.append(rec)
    return records


def _overlap(serial, records):
    """Longest whole-line suffix equal to a queue prefix. Keep only one digest per candidate line."""
    path = _dir(serial) / FILE
    pending_ids = {rec["id"] for rec in records if "id" in rec}
    matched_ids = 0
    tail = deque(maxlen=len(records))
    fragment = bytearray()

    def compare(chunk):
        nonlocal matched_ids
        for piece in chunk.splitlines(keepends=True):
            fragment.extend(piece)
            if not fragment.endswith(b"\n"):
                continue
            try:
                entry = json.loads(fragment)
            except ValueError as exc:
                raise OSError("malformed rollback record") from exc
            if not isinstance(entry, dict):
                raise OSError("invalid rollback record")
            if isinstance(entry.get("id"), str) and entry["id"] in pending_ids:
                matched_ids += 1
            tail.append(hashlib.sha256(fragment).digest())
            fragment.clear()

    try:
        identity, digest = _snapshot(path, compare)
    except FileNotFoundError:
        if _taken(serial) is not None or path.exists():
            raise OSError("missing rollback copy")
        return 0, None, hashlib.sha256()
    if fragment:
        raise OSError("unterminated rollback record")
    expected = [hashlib.sha256(_line(r)).digest() for r in records]
    end = list(tail)
    count = next((n for n in range(len(end), 0, -1)
                  if end[-n] == expected[0] and end[-n:] == expected[:n]), 0)
    if matched_ids != sum("id" in r for r in records[:count]):
        raise OSError("conflicting or noncontiguous rollback records")
    return count, identity, digest


def _drain_generation(serial, path):
    records = _generation(path)
    copied, identity, digest = _overlap(serial, records)
    log_path = _dir(serial) / FILE
    size = identity.st_size if identity else 0
    prior = size - sum(len(_line(rec)) for rec in records[:copied])
    taken = _taken(serial)
    if prior and (not taken or taken[0] < prior):
        raise OSError("earlier usage records still need import")
    if taken and taken[0]:
        if taken[0] > size:
            raise OSError("rollback copy was truncated")
        datastore_mode.guard_store("I23", log_path)
        with open(log_path, "rb") as stream:
            left = taken[0]
            prefix = hashlib.sha256()
            while left:
                block = stream.read(min(left, READ_BLOCK))
                if not block:
                    raise OSError("incomplete rollback prefix")
                prefix.update(block)
                left -= len(block)
            if not block.endswith(b"\n") or prefix.hexdigest() != taken[1]:
                raise OSError("changed rollback prefix")
    raw = b"".join(map(_line, records))
    missing, _ = _plan_import(serial, raw)  # reject conflicts before the first write
    # A crash after marker replacement can leave the entire generation waiting only for unlink.
    if missing or copied != len(records) or taken != (size, digest.hexdigest()):
        for rec in records:
            _store(serial, rec, dedupe=True)
    for rec in records[copied:]:
        if identity is not None:
            _verify(log_path, identity, (size, digest.hexdigest()))
        elif log_path.exists():
            raise OSError("rollback copy appeared during drain")
        if not _old_form(serial, rec):
            raise OSError("rollback append incomplete")
        if identity is None:
            identity = log_path.stat()
        line = _line(rec)
        digest.update(line)
        size += len(line)
    marker = size, digest.hexdigest()
    _publish(serial, identity, marker)
    _verify(log_path, identity, marker)
    datastore_mode.guard_store("I26", path)
    if _taken(serial) != marker or path.read_bytes() != raw:
        raise OSError("usage marker or draining generation changed before retirement")


def _clear_note(serial: str) -> None:
    """Drop the rollback-copy note when nothing is waiting for usage.jsonl and no record was lost from it."""
    if str(_copy_key(serial)) not in _lost and not _pending(serial):
        _forget(_copy_key(serial))


def _sync_note(serial: str) -> None:
    """The note follows the pending file, which outlives a restart (the note itself is only in memory)."""
    key = _copy_key(serial)
    waiting = _pending(serial)
    if not waiting:
        if str(key) not in _lost:
            _forget(key)
    elif not any(p.startswith(f"{key} (") for p in statexml.problems()):
        _report(key, f"not kept current for a rollback yet: {len(waiting)} record(s) wait to be appended to usage.jsonl")


def _pending_in(f: Path) -> list[dict]:
    out = []
    datastore_mode.guard_store("I26" if f.name == DRAINING else "I25", f)
    for line in f.read_bytes().splitlines():
        try:
            rec = json.loads(line)
        except ValueError:                  # a torn last line
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _old_form(serial: str, rec: dict) -> bool:
    """Append `rec` to usage.jsonl as the release before wrote it (one JSON line, fsynced, mode 600), then mark it taken
    in (the marker is written after the line, so a lost marker only makes the next read see the line again). False when
    it could not be appended (noted). A good append clears the note only when no pending line is left (`_drain` clears
    it when the last one is in)."""
    f = _dir(serial) / FILE
    datastore_mode.guard_store("I23", f)
    try:
        line = _line(rec)
        taken = _taken(serial)
        datastore_mode.guard_store("I23", f)
        datastore_mode.guard_store("I26", _dir(serial) / DIR / DRAINING)
        draining = (_dir(serial) / DIR / DRAINING).exists()
        new = not f.exists()
        if new and taken and taken[0]:
            raise OSError("missing rollback copy")
        if not draining and not new:
            previous, digest = _snapshot(f)
            if taken and taken != (previous.st_size, digest.hexdigest()):
                raise OSError("rollback prefix needs import before append")
        else:
            previous, digest = None, hashlib.sha256()
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, 'O_BINARY', 0)
        datastore_mode.guard_store("I23", f)
        fd = os.open(f, flags | (os.O_CREAT | os.O_EXCL if new else 0), 0o600)
        try:
            if new:
                give_to_state_owner(f)
            datastore_mode.guard_store("I23", f)
            identity = os.fstat(fd)
            if previous and not os.path.samestat(previous, identity):
                raise OSError("rollback copy replaced before append")
            before = _append_line(fd, line)
        finally:
            os.close(fd)
        if not draining and (before == 0 or taken is not None):
            digest.update(line)
            _publish(serial, identity, (before + len(line), digest.hexdigest()))
            _clear_note(serial)
    except (OSError, TypeError, ValueError) as e:       # the XML is the record: the old copy is for a rollback only
        _report(_copy_key(serial), f"cannot be kept current for a rollback: {e}")
        return False
    return True


def _mark(serial: str, eid: str, at: Any, undone: bool) -> None:
    """Add (undone) or take back an entry's undo record, in the month file of the entry (else of the undo time)."""
    d = _dir(serial)
    holder = None
    for path in reversed(_month_files(serial)):
        data = _load(path)
        if any(e.get('id') == eid for e in data['entries']) or any(u.get('entry') == eid for u in data['undone']):
            holder = path
            break
    if undone:
        path = holder or d / DIR / f"{_month_of(at) or _iso(_now())[:7]}.xml"
        data = _load(path, True)
        if not any(u.get('entry') == eid for u in data['undone']):
            data['undone'].append({'entry': eid, 'at': at})
            _save(path, data)
    elif holder is not None:                # takes the entry's undo back
        data = _load(holder, True)
        data['undone'] = [u for u in data['undone'] if u.get('entry') != eid]
        _save(holder, data)


def _store(serial: str, rec: dict, dedupe: bool = False) -> None:
    """Write `rec` to the month files; `dedupe`: an entry already there (a pending record stored before) is not added twice."""
    d = _dir(serial)
    _guard_record(serial, rec)
    make_state_dir(d / DIR)
    if 'undo' in rec or 'undo_failed' in rec:
        _mark(serial, str(rec['undo'] if 'undo' in rec else rec['undo_failed']), rec.get('at'), 'undo' in rec)
        return
    path = d / DIR / f"{_entry_month(rec) or _iso(_now())[:7]}.xml"
    data = _load(path, True)
    if dedupe and any(e.get('id') == rec.get('id') for e in data['entries']):
        return
    data['entries'].append(rec)
    _save(path, data)


def _read(serial: str, since: str | None = None) -> tuple[list[dict], dict[str, str]]:
    """(entry records oldest first, {undone entry id: undo time}) of the printer's month files from `since` ("2026-11")
    on (all of them when None)."""
    if usage_ledger.active():
        return _ledger_read(serial, since)
    _sync_note(serial)
    unsettled = settlement.waiting(serial)  # before the files: a row that becomes final meanwhile is in one of them at least
    try:
        old = _migrate(serial)
    except _ImportConflict:
        old = None  # Keep showing the committed months and queued records, never a disputed suffix.
    out, undone = [], {}
    seen = set()

    def include(rec):
        eid = rec.get("id")
        if isinstance(eid, str) and eid not in seen:
            seen.add(eid)
            out.append(rec)

    for path in _month_files(serial, since):
        data = _load(path)
        for rec in data['entries']:
            include(rec)
        for u in data['undone']:
            undone.setdefault(str(u.get('entry')), u.get('at'))
    if old is not None:
        for rec in old[0]:
            include(rec)
        out.sort(key=lambda rec: _entry_month(rec) or "")
        for kind, eid, at in old[1]:
            if kind == "undo":
                undone.setdefault(eid, at)
            else:
                undone.pop(eid, None)
    for rec in _pending(serial):            # records the old log has not got yet (the lock was busy): already in force
        if 'undo' in rec:
            undone.setdefault(str(rec['undo']), rec.get('at'))
        elif 'undo_failed' in rec:
            undone.pop(str(rec['undo_failed']), None)
        else:
            include(rec)
    settled = {rec.get('print_id') for rec in out}
    for rec in unsettled:                   # deductions without a final outcome yet
        if rec['id'] != rec.get('print_id') or rec['id'] not in settled:    # a print's one entry until its amounts are known
            include(rec)
    return out, undone


def _ledger_read(serial: str, since: str | None) -> tuple[list[dict], dict[str, str]]:
    """`_read` in ENTERPRISE_PG: the printer's Bambu rows from the native service's ledger, with the rows of the prints
    this process is settling."""
    _dir(serial)
    unsettled = settlement.waiting(serial)
    out, undone, seen = [], {}, set()
    for row in usage_ledger.rows(serial, since):
        if row.get("source_kind") != usage_ledger.BAMBU or row["id"] in seen:
            continue
        seen.add(row["id"])
        out.append(usage_ledger.file_record(row))
        if row.get("undone_at"):
            undone[row["id"]] = row["undone_at"]
    settled = {rec.get('print_id') for rec in out}
    for rec in unsettled:
        if rec['id'] not in seen and (rec['id'] != rec.get('print_id') or rec['id'] not in settled):
            seen.add(rec['id'])
            out.append(rec)
    return out, undone


# what an entry has besides for the readers that ask for evidence
EVIDENCE = ('inventory_authority', 'spool_registered', 'print_id', 'price_amount', 'price_weight_g', 'price_currency', 'price_source')


def _view(rec: dict, undone: dict, evidence=False) -> dict:
    base = ('id', 'at', 'job', 'grams', 'spool_id', 'slot', 'observe')
    e = {k: rec.get(k) for k in base}
    e['observe'] = bool(e['observe'])
    e['undone'] = rec['id'] in undone
    for k in ('material', 'vendor', 'name', 'color_hex', 'printer_name'):
        if rec.get(k):
            e[k] = rec[k]
    for k in EVIDENCE:
        if evidence and k in rec:
            e[k] = rec[k]
    if rec.get('outcome') in OUTCOMES:
        e['outcome'] = rec['outcome']
    if rec.get('error'):
        e['error'] = rec['error']
        if 'attempt' in rec:
            e['attempt'] = rec['attempt']
        if rec.get('why'):
            e['why'] = rec['why']
    return e


def _counted_elsewhere(recs: list[dict]) -> set[str]:
    """The `print_id` of each report in `recs` that another report of the same print counts for. Of the reports that an
    entry names as `earlier`, and its own, the last one whose grams are known counts, or else the last one."""
    has_grams: dict[str, bool] = {}
    chains = {}
    for rec in recs:
        pid = rec.get('print_id')
        if isinstance(pid, str):
            has_grams[pid] = has_grams.get(pid, False) or rec.get('grams') is not None
            if rec.get('earlier') and last_print.is_ids(rec['earlier']):
                chains[pid] = [*rec['earlier'], pid]
    out: set[str] = set()
    for chain in chains.values():
        out |= set(chain) - {next((pid for pid in reversed(chain) if has_grams.get(pid)), chain[-1])}
    return out


def _entry_month(e: dict) -> str | None:
    at = e.get('at')
    if isinstance(at, str) and len(at) >= 7 and at[4] == '-':
        return at[:7]
    ended = e.get('ended')
    if isinstance(ended, (int, float)):
        return dt.datetime.fromtimestamp(ended, dt.timezone.utc).strftime('%Y-%m')
    return None


def counted(items: list[dict]) -> list[dict]:
    """`items` without what may be a print's second report: the entries that say so, and those that wait for the owner's
    word on it. The print's other entries, also those that say why nothing was written, count when one spool was charged
    for it, for then it was a print of its own."""
    def doubt(e):
        return e.get('error') == settlement.REPEATED or (e.get('why') == settlement.REPEATED and e.get('error') == UNCERTAIN)
    unsure = repeats(items)
    return [e for e in items if not doubt(e) and e.get('print_id') not in unsure]


def repeats(items: list[dict], *, undone_charged=False) -> set:
    """The `print_id` of each print in `items` that may be another one reported again: an entry says so, and no spool was
    charged for it (then it was a print of its own). `undone_charged`: a charge that the owner undid counts too."""
    unsure = {e.get('print_id') for e in items if settlement.REPEATED in (e.get('error'), e.get('why'))} - {None}
    real = {e.get('print_id') for e in items if e.get('spool_id') is not None
            and not (e.get('error') or e.get('observe') or (e.get('undone') and not undone_charged))}
    return unsure - real


def by_print(items: list[dict]) -> list[tuple[str, list[dict]]]:
    """The prints of `items` as (month, entries): entries with one `print_id` are one print, an entry without one is a
    print of its own. Undone entries are left out, and those that are not `counted`; a print belongs to the month of its
    earliest entry that is left."""
    prints: dict = {}
    for n, e in enumerate(counted(items)):
        if not e.get('undone') and _entry_month(e):
            prints.setdefault(e.get('print_id') or n, []).append(e)
    return [(min(_entry_month(e) for e in rows), rows) for rows in prints.values()]


def by_month(items: list[dict]) -> list[dict]:
    """Aggregate usage entries (with `evidence`, which holds the print id) into monthly summaries, newest month first.
    Undone entries are excluded, and those that are not `counted`; grams count in each entry's own month, a print once
    (`by_print`)."""
    buckets: dict[str, dict] = {}
    mats: dict[str, dict[str, float]] = {}

    def bucket(m: str) -> dict:
        return buckets.setdefault(m, {'month': m, 'grams': 0.0, 'prints': 0, 'unfinished_prints': 0})

    for m, rows in by_print(items):
        b = bucket(m)
        b['prints'] += 1
        if any(e.get('outcome') in ('failed', 'cancelled', 'unknown') for e in rows):
            b['unfinished_prints'] += 1
    for e in counted(items):
        if e.get('undone'):
            continue
        m = _entry_month(e)
        if not m:
            continue
        b = bucket(m)
        g = e.get('grams')
        if isinstance(g, (int, float)) and not isinstance(g, bool) and g > 0:
            b['grams'] += float(g)
            mat = e.get('material')
            if isinstance(mat, str) and mat.strip():
                mm = mats.setdefault(m, {})
                mm[mat] = mm.get(mat, 0.0) + float(g)
    out = []
    for m in sorted(buckets, reverse=True):
        row = buckets[m]
        row['grams'] = round(row['grams'], 2)
        mm = mats.get(m)
        if mm:
            row['top_material'] = max(mm.items(), key=lambda kv: (kv[1], kv[0]))[0]
        out.append(row)
    return out


def entries(serial: str, days: float = UNDO_DAYS, *, by: str | None = None, evidence=False) -> list[dict] | dict:
    """The printer's entries of the last `days` days, newest first (or `{months: [...]}` when `by='month'`).
    Older ones that still wait for the owner's answer or to be saved are among them: they must not slip out of sight.
    UsageNotFound for a malformed serial; a printer without a log has none."""
    since = _now() - max(0.0, float(days)) * 86400
    recs, undone = _read(serial, _iso(since)[:7] if since > 0 else None)
    out = [_view(r, undone, True) for r in recs
           if (_epoch(r.get('at')) or 0) >= since or r.get('error') in (UNCERTAIN, UNSAVED)]
    elsewhere = _counted_elsewhere(recs)
    ids = {r['id'] for r in recs if r.get('print_id') in elsewhere}
    for e in out:
        if e['id'] in ids:                  # such an entry has an error: nothing was written for it
            e['why'] = settlement.REPEATED
    for e in counted(out):                  # its print was charged after all: it counts, so the list does not say otherwise
        if e.get('why') == settlement.REPEATED and e.get('error') != UNCERTAIN:
            del e['why']
    if not (evidence or by == 'month'):
        out = [{k: v for k, v in e.items() if k not in EVIDENCE} for e in out]
    out.reverse()
    if by == 'month':
        return {'months': by_month(out)}
    if by is not None:
        raise UsageError(f"unsupported grouping {by!r}")
    return out


def _written(rec: dict) -> bool:
    g = rec.get('grams')
    return (not rec.get('observe') and rec.get('spool_id') is not None and not rec.get('error')
            and isinstance(g, (int, float)) and g > 0)


def known_entry(entry_id: str) -> bool:
    """Some printer's log has this entry."""
    if usage_ledger.active():
        return bool(usage_ledger.find(entry_id))
    root = demo.where(config.paths().state / "printers", "printers")
    return any(r['id'] == entry_id for d in (sorted(root.iterdir()) if root.is_dir() else [])
               if d.is_dir() and registry.SERIAL.fullmatch(d.name) for r in _read(d.name)[0])


def settle_entry(entry_id: str, taken_off: bool, attempt: int, sm) -> dict:
    """The owner's word on a "deduction_uncertain" entry: its grams are off the spool already, or they are not and are
    taken off now, once. Returns the entry, which is uncertain again when that send got no answer either."""
    if not isinstance(entry_id, str) or not ENTRY_ID.fullmatch(entry_id):
        raise UsageNotFound(f"no usage entry {entry_id!r}")
    _guard_generic()  # Taking the lock can create inventory.lock.
    try:
        return _view(settlement.resolve(entry_id, taken_off, attempt, sm), {})
    finally:                            # also after a failure: the answer may be stored, and other entries waited for it
        if _tracker is not None:
            _tracker.look_again()


def undo(entry_id: str, sm, *, require_origin=False) -> dict:
    from .. import inventory

    _guard_generic()  # Taking the lock can create inventory.lock.
    # Share the selection/rotation lock through the final credit and local confirmation.
    with inventory._LOCK:
        if usage_ledger.active():
            return _ledger_undo(entry_id)
        return _undo(entry_id, sm, require_origin)


def _guard_generic() -> None:
    """The mode allows the shared writers: in ENTERPRISE_PG as a database writer (the ledger has no file)."""
    if usage_ledger.active():
        datastore_mode.guard_store(datastore_mode.GUARD_GENERIC, backend="postgresql")
    else:
        datastore_mode.guard_store(datastore_mode.GUARD_GENERIC)


def _ledger_undo(entry_id: str) -> dict:
    """`_undo` in ENTERPRISE_PG: the native service gives back the grams the row recorded, marks the row and writes the
    audit row in one transaction, under `undo:<printer>:<entry id>`; a repeat gets the first answer. The same checks
    first, on the ledger's row."""
    if not isinstance(entry_id, str) or not ENTRY_ID.fullmatch(entry_id):
        raise UsageNotFound(f"no usage entry {entry_id!r}")
    found = [row for row in usage_ledger.find(entry_id) if row.get("source_kind") == usage_ledger.BAMBU]
    if len(found) != 1:
        raise UsageNotFound(f"no usage entry {entry_id}")
    row = found[0]
    rec = usage_ledger.file_record(row)
    if row.get("undone_at"):
        raise AlreadyUndone(f"usage entry {entry_id} was undone already")
    at = _epoch(rec.get('at'))
    if at is None or _now() - at > UNDO_DAYS * 86400:
        raise TooOld(f"usage entry {entry_id} is older than {UNDO_DAYS} days")
    if row.get("state") != "confirmed" or not _written(rec):
        raise NothingToUndo(f"usage entry {entry_id} wrote nothing to the inventory")
    if row.get("credit_state") == "pending":      # a credit from before the conversion, result unknown
        raise SpoolChanged(UNRECONCILED_CREDIT)
    try:
        usage_ledger.give_back(row["printer_id"], rec)
    except InventoryError as exc:
        code = (exc.body or {}).get("code")
        if code == AlreadyUndone.code:
            raise AlreadyUndone(f"usage entry {entry_id} was undone already") from exc
        if code == SpoolChanged.code:
            raise SpoolChanged(str(exc)) from exc
        raise
    log.info("usage: printer %s: undid %s g on spool %s (%s)", row["printer_id"], rec['grams'], rec['spool_id'], rec.get('job'))
    return _view(rec, {entry_id: _iso(_now())})


def _pinned_credit(serial, rec, at, sm):
    from .. import operational_state

    entry = rec["id"]
    intent = _dir(serial) / DIR / ("credit-" + entry + ".json")
    _guard_record(serial, rec)
    evidence = {k: rec.get(k) for k in ("inventory_authority", "spool_registered", "spool_id", "grams")}
    datastore_mode.guard_store("I27", intent)
    prior = operational_state.read(intent, None)
    if prior and (prior.get("identity") != evidence or prior.get("state") == "pending"):
        raise SpoolChanged(UNRECONCILED_CREDIT)
    if not prior or prior.get("state") != "confirmed":
        _same_spool(sm, rec, at, pinned=True)
        _guard_record(serial, rec)
        datastore_mode.guard_store("I27", intent)
        operational_state.write(intent, {"identity": evidence, "state": "pending"})
        try:
            datastore_mode.guard_store("I27", intent)
            inventory_provider(sm).record_usage(rec["spool_id"], -float(rec["grams"]))
        except InventoryError as exc:
            if exc.status in (400, 401, 403, 404, 405, 409, 422):
                datastore_mode.guard_store("I27", intent)
                operational_state.write(intent, {"identity": evidence, "state": "refused"})
            raise
        datastore_mode.guard_store("I27", intent)
        operational_state.write(intent, {"identity": evidence, "state": "confirmed"})
    _write_line(serial, {"undo": entry, "at": _iso(_now())})


def _undo(entry_id: str, sm, require_origin: bool) -> dict:
    """Give an entry's grams back to its spool (`use_weight` negative) once, within 7 days; returns the entry.
    The undo line is written before the spool is credited, so a failed write credits nothing and a second Undo
    cannot credit twice; a failed credit takes the line back. Spoolman is called outside the module lock, and
    `_undoing` keeps a second Undo of the same entry out meanwhile."""
    if not isinstance(entry_id, str) or not ENTRY_ID.fullmatch(entry_id):
        raise UsageNotFound(f"no usage entry {entry_id!r}")
    root = demo.where(config.paths().state / "printers", "printers")
    with _lock:
        datastore_mode.guard_store(datastore_mode.GUARD_GENERIC)
        found = None
        for d in sorted(root.iterdir()) if root.is_dir() else []:
            if not d.is_dir() or not registry.SERIAL.fullmatch(d.name):
                continue
            recs, undone = _read(d.name)
            rec = next((r for r in recs if r['id'] == entry_id), None)
            if rec is None:
                continue
            if entry_id in undone or entry_id in _undoing:
                raise AlreadyUndone(f"usage entry {entry_id} was undone already")
            at = _epoch(rec.get('at'))
            if at is None or _now() - at > UNDO_DAYS * 86400:
                raise TooOld(f"usage entry {entry_id} is older than {UNDO_DAYS} days")
            if not _written(rec):
                raise NothingToUndo(f"usage entry {entry_id} wrote nothing to the inventory")
            found = d.name, rec, at, undone
            _undoing.add(entry_id)
            break
    if found is None:
        raise UsageNotFound(f"no usage entry {entry_id}")
    serial, rec, at, undone = found
    try:
        if require_origin or rec.get("inventory_authority") or isinstance(getattr(sm, "inventory_backend_key", None), str):
            _pinned_credit(serial, rec, at, sm)
        else:
            _same_spool(sm, rec, at)
            _write_line(serial, {'undo': entry_id, 'at': _iso(_now())})
            try:
                inventory_provider(sm).record_usage(int(rec['spool_id']), -float(rec['grams']))
            except BaseException:
                try:
                    _write_line(serial, {'undo_failed': entry_id, 'at': _iso(_now())})
                except OSError as e:
                    log.error("usage: printer %s: undo of %s failed and could not be taken back: %s", serial, entry_id, e)
                raise
    finally:
        with _lock:
            _undoing.discard(entry_id)
    log.info("usage: printer %s: undid %s g on spool %s (%s)", serial, rec['grams'], rec['spool_id'], rec.get('job'))
    undone[entry_id] = _iso(_now())
    p = registry.load().get(serial)
    pname = rec.get('printer_name') or (registry.display_name(p) if p else serial)
    event_sink.emit("usage.undone", {"type": "printer", "id": serial, "name": pname},
                    {"printer": serial, "job": rec.get('job'), "spool": rec.get('spool_id'),
                     "grams": rec.get('grams'), "entry": entry_id,
                     **({"ended": rec["ended"]} if rec.get("ended") is not None else {}),
                     **{k: rec[k] for k in ("inventory_authority", "spool_registered") if rec.get(k)}})
    return _view(rec, undone)


# ---------------------------------------------------------------- the job's 3MF

def _plate_of(report: dict) -> str | None:
    p = status._int(report.get('plate_idx'))
    if p is not None and p > 0:
        return str(p)
    m = re.search(r'plate[_-]?(\d+)', str(report.get('gcode_file') or ''), re.I)
    return m.group(1) if m else None


def candidate_paths(subtask: str, plate: str | None) -> list[str]:
    stems = ([f"{subtask}_plate_{plate}"] if plate else []) + [subtask]
    return [f"{d.rstrip('/')}/{stem}.gcode.3mf" for stem in stems for d in DIRS]


def nlst_match(names: list[str], subtask: str, plate: str | None) -> str | None:
    """The listed 3MF named exactly `<subtask>_plate_<n>.gcode.3mf` or `<subtask>.gcode.3mf` ignoring case (that
    order), `/` before `/cache`. Only case differences are forgiven: a similar name is another job."""
    wanted = ([f"{subtask}_plate_{plate}.gcode.3mf".casefold()] if plate else []) +         [f"{subtask}.gcode.3mf".casefold()]
    for w in wanted:
        hits = sorted((n for n in names if n.rsplit('/', 1)[-1].casefold() == w),
                      key=lambda n: n.startswith('/cache'))
        if hits:
            return hits[0]
    return None


def fetch_3mf(printer: registry.Printer, subtask: str, plate: str | None) -> tuple[bytes | None, str | None]:
    """(bytes, path) of the job's 3MF on the printer, or (None, None). Raises tlspin.CertChanged, and
    ftps.FtpsError when the printer cannot be reached."""
    with ftps.Client(printer) as c:
        for p in candidate_paths(subtask, plate):
            try:
                data = c.download(p, MAX_3MF)
            except ftps.FtpsError:
                continue
            if data:
                return data, p
        names = []
        for d in DIRS:
            try:
                listed = c.nlst(d)
            except ftps.FtpsError as e:
                log.info("usage: printer %s: cannot list %s: %s", printer.serial, d, e)
                continue
            for n in listed:
                names.append(n if n.startswith('/') else f"{d.rstrip('/')}/{n}")
        p = nlst_match(names, subtask, plate)
        if p:
            try:
                data = c.download(p, MAX_3MF)
            except ftps.FtpsError as e:
                log.info("usage: printer %s: cannot download %s: %s", printer.serial, p, e)
                return None, None
            if data:
                return data, p
    return None, None


def parse_filaments(data: bytes) -> dict[str | None, list[dict]]:
    """{plate index: [{id, used_g, type, color, idx}]} from the 3MF's Metadata/slice_info.config; {} when there is
    none or it cannot be read."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        name = next((n for n in z.namelist() if n.lower().endswith('slice_info.config')), None)
        if name is None or z.getinfo(name).file_size > MAX_SLICE_INFO:
            return {}
        root = SafeET.fromstring(z.read(name))
    except Exception:  # noqa: BLE001 - a damaged zip raises zlib.error, EOFError, RuntimeError ...; none may escape
        return {}
    plates = root.findall('plate') or [root]
    out: dict[str | None, list[dict]] = {}
    for pl in plates:
        index = next((m.get('value') for m in pl.findall('metadata') if m.get('key') == 'index'), None)
        fils = []
        for f in pl.findall('filament'):
            fid = status._int(f.get('id'))
            try:
                g = float(f.get('used_g') or 0)
            except ValueError:
                g = 0.0
            if not math.isfinite(g) or g > MAX_USED_G:
                g = 0.0                 # "nan", "inf" or absurd: counted as nothing used
            if fid is None:
                continue
            fils.append({'id': fid, 'used_g': g, 'type': f.get('type'), 'color': f.get('color'),
                         'idx': f.get('tray_info_idx')})
        out[index] = fils
    return out


# ---------------------------------------------------------------- settling

def _guess_label(g: int, model=None) -> str | None:
    """Uncalibrated (observe mode, for the log only): the inverse of `ams.default_global`: the number decoded
    with the model's first numbering scheme, labelled as `layout` labels that slot. An external id the model
    does not have (e.g. 255 on a single-holder printer) is None."""
    hw = hardware.load()
    mi = hw.model(model)
    try:
        dec = hw.scheme(mi.numbering[0]).decode(g)
    except KeyError:
        dec = None
    if dec is None:
        return None
    a, t = dec
    if a in layout.EXT_DEFAULT and not any(x.id == a for x in mi.externals):
        return None
    return layout.label_for(a, t, mi, hw)


def start_slots(serial: str, report: dict) -> dict[str, dict]:
    """label -> {ams_id, tray_id, type, idx, color, present} of every slot in the report (the print's start); {}
    when the report shows no AMS (nothing to learn from or check against)."""
    try:
        if not isinstance(status._d(status._d(report).get('ams')).get('ams'), list):
            return {}
        out = {}
        for u in layout.build(report, ams.printer_model(serial)).units:
            for sl in u.slots:
                t = sl.raw if isinstance(sl.raw, dict) else {}
                typ = status._s(t.get('tray_type'))
                out[sl.label] = {'ams_id': u.ams_id, 'tray_id': sl.tray_id, 'type': typ,
                                 'idx': status._s(t.get('tray_info_idx')),
                                 'color': status._s(t.get('tray_color')).upper()[:6],
                                 'present': bool(typ) if sl.present is None else bool(sl.present and typ)}
        return out
    except Exception:  # noqa: BLE001 - an odd report: no start layout, never a lost job
        log.exception("usage: printer %s: cannot read the slots at the print's start", serial)
        return {}


def _same_type(a, b) -> bool:
    return bool(a) and str(a).strip().upper() == str(b or '').strip().upper()


def _holds(slot: dict | None, f: dict) -> bool:
    """The slot (at the print's start) held the sliced filament, the scanner's rule: same preset, or (no preset
    sliced, or another one) the same type. The presence bit is not asked: a slot reporting a type counts."""
    if not slot:
        return False
    return bool(f.get('idx')) and slot.get('idx') == f.get('idx') or _same_type(slot.get('type'), f.get('type'))


def _matches_unseen(slot: dict, f: dict) -> bool:
    """The learn rule's match: the same preset, or with no preset in the slice the same type and colour."""
    if not slot.get('present'):
        return False
    if f.get('idx'):
        return slot.get('idx') == f['idx']
    return _same_type(slot.get('type'), f.get('type')) and \
        slot.get('color') == str(f.get('color') or '').lstrip('#')[:6].upper()


def decode(g: int, smap: ams.SlotMap, model=None, start: dict | None = None,
           hw: hardware.Hardware | None = None) -> tuple[str | None, str]:
    """A printer slot number -> (label or None, how). Calibrated: the map's numbers ("map"), then numbers prints
    taught it ("learned"), then the scheme calibration proved ("scheme": only a label the printer had at the
    print's start, or with no start layout one the map lists, and never one the map gives another number).
    Uncalibrated: the map's scheme if it has one, else the model's first candidate ("model": for the log only)."""
    hw = hw or hardware.load()
    mi = hw.model(model)
    if g is None or g < 0:
        return None, 'unused'
    if smap.calibrated:
        for label, sl in smap.slots.items():
            if isinstance(sl, dict) and status._int(sl.get('global_id')) == g:
                return label, 'map'
        if str(g) in smap.learned:
            return smap.learned[str(g)], 'learned'
    if smap.scheme:
        if g in layout.EXT_DEFAULT or any(x.id == g for x in mi.externals):
            dec = (g, 0)
        else:
            try:
                dec = hw.scheme(smap.scheme).decode(g)
            except KeyError:
                dec = None
        label = None
        if dec is not None and start:       # the label the printer gave that slot at the print's start
            label = next((lab for lab, sl in start.items() if (sl.get('ams_id'), sl.get('tray_id')) == dec), None)
        elif dec is not None:               # no start layout: only a label the map lists for that slot
            lab = layout.label_for(*dec, mi, hw)
            sl = smap.slots.get(lab) if lab else None
            if isinstance(sl, dict) and (status._int(sl.get('ams_id')), status._int(sl.get('tray_id'))) == dec:
                label = lab
        if label is not None:
            mine = smap.slots.get(label)
            other = isinstance(mine, dict) and status._int(mine.get('global_id')) not in (None, g)
            if not (smap.calibrated and other):
                return label, 'scheme'
    if smap.calibrated:
        return None, 'unknown'
    if start:                               # the model's first candidate, labelled as the printer showed it
        try:
            dec = (g, 0) if g in layout.EXT_DEFAULT else hw.scheme(mi.numbering[0]).decode(g)
        except (KeyError, IndexError):
            dec = None
        hit = next((lab for lab, sl in start.items() if (sl.get('ams_id'), sl.get('tray_id')) == dec), None)
        if hit is not None:
            return hit, 'model'
    return _guess_label(g, mi), 'model'


def _save_map(serial: str, smap: ams.SlotMap, stamp) -> None:
    """Save what a print taught the map, unless the map changed since it was read (a mapping job saved a new
    one: that one wins)."""
    try:
        if not ams.save_map_if(serial, smap, stamp):
            log.info("usage: printer %s: the slot map changed meanwhile; this print's learning is dropped", serial)
    except OSError:
        log.exception("usage: printer %s: cannot save the slot map", serial)


class _Watch:
    def __init__(self, serial: str):
        self.prev: str | None = None
        self.job: dict | None = None
        self.last = last_print.LastPrint(serial)


_tracker: Tracker | None = None        # the running tracker of this process: it tries again what an answer left


class Tracker:
    """Watches every printer of `manager` and settles each print it saw end (see the module docstring)."""

    def __init__(self, manager, sm):
        self._sm = sm
        self._lock = threading.Lock()
        self._watch: dict[str, _Watch] = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='usage')
        self._futures: list[Future] = []
        self._retry: threading.Timer | None = None      # the next look at what could not be finished
        self._stopped = False
        global _tracker
        _tracker = self
        manager.add_listener(self._on_report)

    def stop(self) -> None:
        global _tracker
        if _tracker is self:
            _tracker = None
        with self._lock:
            self._stopped = True
            if self._retry is not None:
                self._retry.cancel()
        self._pool.shutdown(wait=False)

    def recover(self) -> None:
        """Take up the settlements an earlier stop left; called at the Hub's start, before the printers connect."""
        with self._lock:
            self._retry = None
            self._submit(self._recover)

    def _submit(self, work, *args) -> bool:
        """Queue `work` (under the lock); False when the tracker was stopped meanwhile."""
        self._futures = [f for f in self._futures if not f.done()]
        try:
            self._futures.append(self._pool.submit(work, *args))
        except RuntimeError:
            return False
        return True

    def _recover(self) -> None:
        try:
            again = settlement.recover(self._sm)
        except Exception:
            log.exception("usage: the settlements left by a stop could not be taken up")
            again = True
        if again:
            self._later()

    def _later(self) -> None:
        with self._lock:
            if self._stopped or self._retry is not None:
                return
            self._retry = threading.Timer(RETRY_S, self.recover)
            self._retry.daemon = True
            self._retry.start()

    def flush(self, timeout: float) -> None:
        """Wait up to `timeout` s for the settles queued so far (tests, shutdown)."""
        with self._lock:
            fs = list(self._futures)
        wait(fs, timeout)

    def _on_report(self, serial: str, report: dict, first: bool) -> None:
        if self._stopped:
            return
        gs = report.get('gcode_state')
        if not isinstance(gs, str):
            return
        with self._lock:
            if demo.is_on():            # the demo records its prints itself (checked under the lock: reports keep their order)
                return
            w = self._watch.get(serial)
            if w is None:
                w = self._watch[serial] = _Watch(serial)
            w.last.refresh()
            prev, w.prev = w.prev, gs
            if gs in ACTIVE:
                sub = str(report.get('subtask_name') or '')
                slots = w.job.get('slots') if w.job is not None and w.job['subtask'] == sub else None
                if slots is None:
                    slots = start_slots(serial, report)
                w.job = {'subtask': sub, 'plate': _plate_of(report), 'mapping': report.get('mapping'),
                         'slots': slots}
                w.job['print'] = last_print.identity(report, w.job)
                w.last.running(w.job['print'], first, prev, gs)
                return
            if gs == last_print.IDLE:
                w.last.idle()
            job, w.job = w.job, None
            if first or gs not in TERMINAL or prev not in ACTIVE or job is None:
                return
            if job['subtask'].startswith(CALIB_PREFIXES):
                return
            pct = 100.0 if gs == 'FINISH' else float(status._int(report.get('mc_percent'), 0) or 0)
            if gs == 'FINISH':
                outcome = 'finished'
            else:
                fr = str(report.get('fail_reason') or '').strip().lower()
                if status._print_error(report) or fr not in ('', '0'):
                    outcome = 'failed'
                else:
                    outcome = 'unknown'
            again, earlier = w.last.ended(job['print'])
            settled_job = {**job, 'outcome': outcome, 'again': again, 'earlier': earlier}
            log.info("usage: printer %s: %s %s at %s %%%s", serial, job['subtask'], gs, pct,
                     f" (reported before: {again})" if again else '')
            try:                        # on disk before it waits in the queue: a stop now must not lose the print
                settled_job['settlement'] = settlement.begin(serial, settled_job, pct)
            except Exception:
                log.exception("usage: printer %s: %s cannot be kept for settling", serial, job['subtask'])
            # after the plan: a stop between the two loses no print
            w.last.settled(job['print'], (settled_job.get('settlement') or {}).get('print_id', ''), earlier)
            if not self._submit(self._settle, serial, settled_job, pct) and settled_job.get('settlement'):
                settlement.finished(settled_job['settlement'])

    def _settle(self, serial: str, job: dict, pct: float) -> None:
        try:
            settle(serial, job, pct, self._sm)
        except datastore_mode.DatastoreRefused as exc:
            log.warning("usage: printer %s: settlement refused (%s). %s", serial, exc.reason, exc.action)
        except Exception:
            log.exception("usage: printer %s: settling %s failed", serial, job.get('subtask'))
        finally:
            if job.get('settlement'):
                settlement.finished(job['settlement'])
        self.look_again()

    def look_again(self) -> None:
        """Start the timer when something is left that the Hub can finish by itself."""
        try:
            again = settlement.unfinished()
        except Exception as exc:  # noqa: BLE001 - the database mode refuses the files, or they cannot be read
            log.warning("usage: cannot see what is left to settle: %s", exc)
            again = True
        if again:
            self._later()


def _plan_settlement(
    serial: str,
    name: str,
    fils: list[dict],
    mapping_: list,
    pct: float,
    smap,
    model: str | None,
    start: dict,
    hw,
) -> tuple[list[tuple], bool]:
    frac = max(0.0, min(100.0, pct)) / 100.0
    plan, mismatches, checked, changed = [], 0, 0, False
    for f in fils:
        grams = round(f['used_g'] * frac, 2)
        if grams <= 0:
            continue
        g = status._int(mapping_[f['id'] - 1]) if 1 <= f['id'] <= len(mapping_) else None
        label, how = decode(g, smap, model, start, hw) if g is not None else (None, 'no mapping entry')
        if label is None and smap.calibrated and g is not None and g >= 0 and start:
            cands = [lab for lab, sl in start.items() if _matches_unseen(sl, f)]
            if len(cands) == 1:
                label, how = cands[0], 'learned from this print'
                smap.learned[str(g)] = label
                changed = True
                log.info("usage: printer %s: learned slot number %s = %s from %r", serial, g, label, name)
        ok = True
        if smap.calibrated and label and start:
            ok = _holds(start.get(label), f)
            checked += 1
            if not ok:
                mismatches += 1
        plan.append((f, grams, g, label, how, ok))
    if smap.calibrated and checked:
        before = (smap.mismatch_streak, smap.suspect)
        if mismatches:
            smap.mismatch_streak += 1
            if smap.mismatch_streak >= 2 and not smap.suspect:
                smap.suspect, smap.observe = True, True
                log.warning("usage: printer %s: two prints in a row disagreed with the slot map: logging only "
                            "until it is re-mapped", serial)
        else:
            smap.mismatch_streak = 0
        changed = changed or (smap.mismatch_streak, smap.suspect) != before
    return plan, changed


def _apply_settlement_plan(
    serial: str, p, name: str, outcome: str, plan: list[tuple],
    smap, spools: dict[str, list[dict]], spool_error: str | None,
    sm, observe: bool, kept: dict | None = None, job: dict | None = None, again: bool = False,
) -> tuple[list[dict], bool]:
    """Turn the plan into rows with their final entry ids, store them, then deduct. `kept`: the print as it was stored
    when it ended. `job`: with what `_remember_spools` noted when the print had to wait, or (`repeat`) when nothing was
    written for its first report. `again`:
    it may be the last print reported again, so the owner is asked. The caller holds `inventory._LOCK`."""
    if kept is None:
        kept = settlement.begin(serial, {'subtask': name, 'outcome': outcome}, 100.0)
        try:
            return _apply_settlement_plan(serial, p, name, outcome, plan, smap, spools, spool_error, sm, observe, kept, job, again)
        finally:
            settlement.finished(kept)
    from .. import usage_cost
    from ..inventory_identity import observation
    pname = registry.display_name(p)
    for f, grams, g, label, how, ok in plan:
        here, why, gone = [], None, False
        if label:
            old = next((a for a, cur in layout.aliases(p.model).items() if cur == label), None)
            places = [status.location(pname, x) for x in (label, old) if x]
            here = [x for place in places for x in spools.get(place, [])]
            if job is not None and 'loaded' in job and not spool_error:
                now = here
                here, why, gone = _spool_of_end(now, [place[len(pname):] for place in places], job['loaded'], spools)
                if job.get('repeat') and len(here) != 1 and len(now) == 1:      # none or another one at the first report
                    here, why, gone = now, settlement.OTHER_SPOOL, False
        spool = here[0] if len(here) == 1 else None
        fil = (spool.get('filament') or {}) if spool else {}
        raw_color = fil.get('color_hex') or f.get('color') or ''
        color_hex = str(raw_color).strip().lstrip('#')[:6].upper() or None
        entry = {
            'job': name, 'grams': grams, 'spool_id': spool.get('id') if spool else None, 'slot': label,
            'observe': observe, 'material': fil.get('material') or f.get('type') or None,
            'vendor': (fil.get('vendor') or {}).get('name') or None, 'name': fil.get('name') or None,
            'color_hex': color_hex, 'printer_name': pname, 'outcome': outcome,
        }
        if smap.calibrated and g is not None and g >= 0 and label is None:
            entry['error'] = 'unmapped_slot'
        elif not ok:
            entry['error'] = 'slot_mismatch'
        elif spool_error and label:
            entry['error'] = spool_error
        elif len(here) > 1:
            log.warning("usage: printer %s: spools %s all claim slot %s; nothing deducted", serial,
                        [x.get('id') for x in here], label)
            entry['error'] = 'ambiguous_spool'
        elif gone:
            entry['error'] = SpoolChanged.code
        if entry.get('error'):
            entry.update(settlement.doubt(again))
        log.info("usage: printer %s: %s %s g filament %s (mapping %s, %s) -> %s spool %s%s", serial,
                 'would deduct' if observe else 'to deduct', grams, f['id'], g, how, label, entry['spool_id'],
                 f" [{entry['error']}]" if entry.get('error') else '')
        price = usage_cost.snapshot(spool) if not entry.get('error') else {}
        settlement.make_row(kept, {**entry, **observation(spool), **price},
                            send=bool(spool) and not observe and not entry.get('error'),
                            used_before=(spool or {}).get('used_weight'), material=fil.get('material'),
                            why=settlement.REPEATED if again else why)
    return settlement.run_plan(serial, kept, sm)


def _remember_spools(serial: str, job: dict, sm) -> None:
    """Before a print whose amounts are not known has to wait: note in `job['loaded']` which spools are in the printer's
    slots now. Only the first wait notes them."""
    if 'loaded' in job:
        return
    job['loaded'] = spools_in(serial, sm)


def spools_in(serial: str, sm) -> dict | None:
    """The spools in the printer's slots now, by location without the printer's name; None when that cannot be read."""
    from .. import inventory
    from ..inventory_identity import observation

    if demo.is_on():                        # the demo's spools are not this printer's
        return None
    try:
        p = registry.load().get(serial)
        if p is None:
            return None
        pname = registry.display_name(p)
        with inventory._LOCK:
            slots = registry.usage_slot_locations(p, inventory_provider(sm).list_spools() or [], sm)
        return {place[len(pname):]: [{**observation(x), 'id': x.get('id'), 'used_weight': x.get('used_weight')}
                                     for x in here]
                for place, here in slots.items() if place.startswith(pname)}
    except Exception as exc:  # noqa: BLE001 - then the owner is asked
        log.warning("usage: printer %s: cannot note the spools in its slots: %s", serial, exc)
        return None


def spools_of_end(job: dict | None) -> list[dict]:
    """What `_remember_spools` noted, for the settlement to keep their weights current."""
    return [x for here in ((job or {}).get('loaded') or {}).values() for x in here]


def _spool_of_end(here: list[dict], places: list[str], loaded: dict | None, spools: dict) -> tuple[list[dict], str | None, bool]:
    """(the spools the waiting print used in this slot, why the owner is asked, whether that spool is gone). `here`: those
    in the slot now. The Hub decides alone only when the same spool, with the weight it had, is still there."""
    from ..inventory_identity import observation

    if loaded is None:
        return here, settlement.OTHER_SPOOL, False
    then = [x for place in places for x in loaded.get(place, [])]
    if len(then) != 1:                      # no spool, or two: as it would have been at the end
        return then, None, False
    was = {k: v for k, v in then[0].items() if k != 'used_weight'}
    now = next((x for group in spools.values() for x in group if {**observation(x), 'id': x.get('id')} == was), None)
    if now is None:
        return [], None, True
    same = (len(here) == 1 and here[0] is now and 'spool_registered' in was
            and settlement.same_weight(now.get('used_weight'), then[0]['used_weight']))
    return [now], None if same else settlement.OTHER_SPOOL, False


def settle(serial: str, job: dict, pct: float, sm) -> list[dict]:
    """Settle one ended job (`{subtask, plate, mapping}`) at `pct` %: deduct and log; returns the new entries.
    `job['settlement']` is the print as `settlement.begin` made it at its end; without one it is made here."""
    kept = job.get('settlement') or settlement.begin(serial, job, pct)
    try:
        settlement.recover(sm)          # what an earlier print left comes first: it may be on the same spools
    except Exception as exc:  # noqa: BLE001 - this print is settled or kept all the same
        log.warning("usage: printer %s: cannot take up what is left to settle: %s", serial, exc)
    return settle_kept(serial, job, sm, kept)


def settle_kept(serial: str, job: dict, sm, kept: dict) -> list[dict]:
    """Settle the print `kept`. When the Hub cannot store that, the print stays in memory; another error before its
    amounts are known ends it, with nothing deducted."""
    settlement.working(kept)
    try:
        _guard_record(serial, {})
        try:
            out = _settle_kept(serial, job, kept['pct'], sm, kept)
            if out and all(_wrote_nothing(e.get('error')) for e in out):
                _remember_first(serial, job, kept, sm)
            return out
        except settlement.CANNOT_STORE:
            raise
        except Exception:
            if 'planned' in kept:
                raise                   # its plan says what is left
            if demo.is_on():
                _remember_spools(serial, job, sm)
                settlement.keep(serial, kept, "the demo is on", job)
                return []
            log.exception("usage: printer %s: settling %s failed", serial, kept['job'])
            kept.pop('rows', None)
            _remember_first(serial, job, kept, sm)
            return settlement.give_up(serial, kept)
    except settlement.CANNOT_STORE as exc:
        if 'planned' not in kept:
            kept.pop('rows', None)      # the next try works them out again
            _remember_spools(serial, job, sm)
            settlement.keep(serial, kept, exc, job)
        raise
    finally:
        settlement.finished(kept)


def _remember_first(serial: str, job: dict, kept: dict, sm) -> None:
    """Nothing was written for this print. If the printer reports it again, only the same spools are charged unasked."""
    if not job.get('again'):
        last_print.remember(serial, kept['print_id'], job['loaded'] if 'loaded' in job else spools_in(serial, sm))


def _wrote_nothing(error: str | None) -> bool:
    """An entry with this error says for sure that its print took nothing off. One without an error is complete, also
    without a spool or in observe mode: the print is in the list."""
    return error not in (None, UNCERTAIN, UNSAVED, settlement.REPEATED, SpoolChanged.code)


def _again(serial: str, job: dict) -> str | None:
    """What `last_print` said about the print, held against the entries of every earlier report that may be of it. When
    each of them says that nothing was written, this report is settled. When one has no entry (the Hub lost it from memory,
    or a file is damaged) nobody can say, so not even the same id decides; nor when the spool was replaced before the
    owner's answer. `job`: the ended job or its plan."""
    if not job.get('again'):
        return None
    earlier = job.get('earlier') or ['']
    found = {(e.get('print_id'), e.get('error')) for e in _read(serial)[0] if e.get('print_id') in earlier}
    if any(error == SpoolChanged.code for _, error in found):
        return last_print.UNSURE
    if not all(_wrote_nothing(error) for _, error in found):
        return job['again']
    return last_print.UNSURE if set(earlier) - {print_id for print_id, _ in found} else None


def _settle_kept(serial: str, job: dict, pct: float, sm, kept: dict) -> list[dict]:
    from .. import inventory

    name = job.get('subtask') or ''
    p = registry.load().get(serial)
    pname = registry.display_name(p) if p is not None else serial
    outcome = job.get('outcome') if job.get('outcome') in OUTCOMES else 'unknown'

    again = _again(serial, job)
    kept['stands_for'] = settlement.stands_for(kept, again)
    if job.get('again') and not again:      # nothing was written for any report before this one
        job = {**job, 'repeat': True, 'loaded': last_print.spools(serial, job['earlier'][0])}

    def fail(error: str) -> list[dict]:
        log.warning("usage: printer %s: job %r not settled: %s", serial, name, error)
        settlement.make_row(kept, {'job': name, 'grams': None, 'spool_id': None, 'slot': None, 'observe': False,
                                   'material': None, 'vendor': None, 'name': None, 'color_hex': None,
                                   'printer_name': pname, 'outcome': outcome, 'error': error, **settlement.doubt(again and error != settlement.REPEATED)})
        return settlement.run_plan(serial, kept, sm)[0]
    if again == last_print.SAME:
        return fail(settlement.REPEATED)
    if p is None or not name:
        return fail('file_not_found')
    if not isinstance(job.get('mapping'), list) or not job['mapping']:
        return fail('no_mapping')
    _guard_record(serial, {})
    try:
        data, path = fetch_3mf(p, name, job.get('plate'))
    except tlspin.CertChanged:
        return fail('cert_changed')
    except (ftps.FtpsError, OSError):
        return fail('printer_unreachable')
    if data is None:
        return fail('file_not_found')
    plates = parse_filaments(data)
    if not plates:
        return fail('no_slice_info')
    plate = job.get('plate')
    fils = plates.get(plate) if plate in plates else (next(iter(plates.values())) if len(plates) == 1 else None)
    if fils is None:
        return fail('plate_not_found')

    _guard_record(serial, {})
    smap = ams.load_map(serial)
    stamp = smap.updated
    hw = hardware.load()
    start = job.get('slots') if isinstance(job.get('slots'), dict) else {}
    mapping_ = job.get('mapping') if isinstance(job.get('mapping'), list) else []
    plan, changed = _plan_settlement(serial, name, fils, mapping_, pct, smap, p.model or None, start, hw)
    if changed:
        _save_map(serial, smap, stamp)
        if smap.suspect:
            mapping.request_remap(serial)
    observe = not smap.calibrated or smap.observe
    with inventory._LOCK:
        p = registry.load().get(serial)
        if p is None:
            return fail('file_not_found')
        spools = {}
        spool_error = None
        try:
            rows = inventory_provider(sm).list_spools() or []
            spools = registry.usage_slot_locations(p, rows, sm)
        except (InventoryError, registry.RenameBlocked) as e:
            refused = datastore_mode.refusal_from(e)
            if refused:
                log.warning("usage: printer %s: listing spools refused (%s). %s", serial, refused.reason, refused.action)
                spool_error = refused.reason
            else:
                log.warning("usage: printer %s: cannot list spools: %s", serial, e)
                spool_error = 'spoolman_unreachable'
            job.setdefault('loaded', None)      # `_remember_first` must not ask for the same list once more
        out, deducted = _apply_settlement_plan(
            serial, p, name, outcome, plan, smap, spools, spool_error, sm, observe, kept, job, bool(again),
        )
    log.info("usage: printer %s: job %r settled from %s (%d entries%s)", serial, name, path, len(out),
             ', observe mode' if observe else '')
    if deducted:
        event_sink.weight_changed(sm)
    return out
