"""The database mode: which store is the authority for this installation.

The record (`datastore-mode.xml`) states the mode. Only root works the
mode out and writes the record; every other process reads it, at each store open.
Only the parse of identical bytes can be reused. A record that is missing, unreadable, damaged or of an unknown format reads as
RECOVERY_REQUIRED: writes stop, and no other store is chosen quietly.

What lives here:
  - the modes, the record (fields, checksum, reader, the one atomic root writer with its folder fsync);
  - the root rules that decide the mode when the record is absent or says HOME or LEGACY_SPLIT (`decide_root_mode`)
    and the one shared root function that applies them (`establish`), called by `modules apply` and `check-start`
    (and by `update-migrate run`/`recover` and the restore entry);
  - seals (`<store>.moved-to-postgresql`) and the scan for them;
  - the transition lock (root-only, taken without waiting, handed to named root children through an inherited
    descriptor) and the record lock (innermost, held around every record write);
  - the freeze helpers (units to stop, open-handle scan);
  - `check_start`, the boot-time oneshot's work, which never fails the boot;
  - `DatastoreRefused`, the refusal every guard raises (outside `spoolwarden.enterprise.store` on purpose: the event
    sink silently logs exceptions from that package).

The conversion (`datastore migrate`) is what moves an installation to MIGRATING (`enter_migrating`) and then to
ENTERPRISE_PG (`enterprise/store/activation.py`). The Windows Hub has no record and no writer: its mode is HOME, fixed in code.
"""
from __future__ import annotations

import contextlib
import contextvars
import errno
import functools
import hashlib
import inspect
import logging
import os
import secrets
import stat
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

log = logging.getLogger(__name__)    # this module's log (record writes, check-start errors)

# ---- modes ----
HOME = "HOME"                              # files and SQLite are the authority; Enterprise is not installed
LEGACY_SPLIT = "LEGACY_SPLIT"              # today's Enterprise layout: Enterprise tables in PostgreSQL, the rest in files
MIGRATING = "MIGRATING"                    # a maintenance window is open; only the migration writes
ENTERPRISE_PG = "ENTERPRISE_PG"            # PostgreSQL is the only authority
RECOVERY_REQUIRED = "RECOVERY_REQUIRED"    # the mode cannot be established; nothing writes
MODES = (HOME, LEGACY_SPLIT, MIGRATING, ENTERPRISE_PG, RECOVERY_REQUIRED)    # every mode a record may name
FILE_MODES = (HOME, LEGACY_SPLIT)          # the modes in which today's file and SQLite stores stay the authority
POSTGRES_ONLY = (ENTERPRISE_PG,)           # the modes in which only PostgreSQL may be written
LEFTOVER_MODES = (ENTERPRISE_PG, MIGRATING, RECOVERY_REQUIRED)   # a record in these without Enterprise is a leftover

# ---- refusal reasons ----
RESTORE_INTERRUPTED = "restore_interrupted"    # a database restore holds the record until it is resumed or abandoned (D617)
REASONS = {                                # reason code -> one plain sentence
    "record_missing": "The database mode record is missing.",
    "record_unreadable": "The database mode record cannot be read or is damaged.",
    "identity_mismatch": "The database does not match this Hub's recorded identity or generation.",
    "stale_dataset": "The database is an older copy than the one this installation last used.",
    "sealed_source": "This store's content has moved to PostgreSQL; it is sealed.",
    "cutover_row": "The database holds a cutover row, but this installation's record does not say ENTERPRISE_PG.",
    "migrating": "The database is being moved (maintenance window).",
    "recovery_required": "The database mode needs a check by the owner before anything is written.",
    "cutover_unreadable": "The Hub could not check whether PostgreSQL contains a cutover row.",
    "migration_interrupted": "A conversion to PostgreSQL stopped and has to be resumed or abandoned.",
    RESTORE_INTERRUPTED: "A restore of the database is not finished.",
    "enterprise_starting": "Enterprise is being switched on. The Hub is back when that has finished.",
    "enterprise_unfinished": "Switching Enterprise on did not finish.",
}
ACTIONS = {                                # reason code -> the one action that helps
    "record_missing": "restart the Hub, or run `sudo spoolwarden modules apply`",
    "record_unreadable": "run `sudo spoolwarden datastore verify`; once the cause is fixed, "
                         "`sudo spoolwarden datastore revalidate`",
    "identity_mismatch": "run `sudo spoolwarden datastore verify` and follow what it says",
    "stale_dataset": "run `sudo spoolwarden datastore verify` and follow what it says",
    "sealed_source": "use the verified target: this store has moved to PostgreSQL",
    "cutover_row": "this installation was moved to PostgreSQL and its record was lost: `sudo spoolwarden datastore "
                   "verify` shows the facts; revalidate refuses while the row exists",
    "migrating": "wait for the move to end",
    "recovery_required": "`sudo spoolwarden datastore verify` shows the facts; when they are right, "
                         "`sudo spoolwarden datastore revalidate`",
    "cutover_unreadable": "check the database roles and the cutover table, then run "
                          "`sudo spoolwarden datastore revalidate`",
    "migration_interrupted": "end the migration with `sudo spoolwarden datastore migrate --resume` or `--abandon`; "
                             "`datastore revalidate` refuses this record",
    RESTORE_INTERRUPTED: "The only ways on are `sudo spoolwarden restore --resume` and "
                         "`sudo spoolwarden restore --abandon`",
    "enterprise_starting": "wait a few minutes, then load the page again; if it stays, run "
                           "`sudo spoolwarden modules apply`",
    "enterprise_unfinished": "run `sudo spoolwarden modules apply`",
}
SPLIT_ACTION = ("move all of this Hub's data into PostgreSQL with "    # what a split Hub is offered; no reason word
                "`sudo spoolwarden datastore migrate`")
HOME_PG_ACTION = ("`sudo spoolwarden datastore verify` shows the facts; `sudo spoolwarden modules apply` (or a restart) "
                  "works the mode out again from the settings")   # a PostgreSQL store under a HOME record
BUSY_ACTION = ("another Spoolwarden update, apply or migration holds the transition lock; wait until it ends, "
               "then run this again")   # TransitionBusy's action: restarting the check unit does not help there
WAY_OUT_ACTIONS = {                        # conversion_recovery.way_out -> the advice of a migration_interrupted record
    "resume": "the database is activated: finish with `sudo spoolwarden datastore migrate --resume`; "
              "`datastore revalidate` refuses this record",
    "abandon": "the sources no longer match the conversion's copy: end it with `sudo spoolwarden datastore migrate "
               "--abandon`; `datastore revalidate` refuses this record",
    "database": "make the database answer, then finish the migration with `sudo spoolwarden datastore migrate "
                "--resume`, which says when only `--abandon` is left; `datastore revalidate` refuses this record",
}
RECORD_ACTIONS = {                         # a RECOVERY_REQUIRED record's reason -> the action for the whole installation
    "sealed_source": "`sudo spoolwarden datastore verify` lists the seals; when an older record was put back on a "
                     "Hub that had moved to PostgreSQL, `sudo spoolwarden datastore migrate --resume` mends it; "
                     "`datastore revalidate` refuses while a seal exists",
    "cutover_row": ACTIONS["cutover_row"],
    "cutover_unreadable": ACTIONS["cutover_unreadable"],
    "migration_interrupted": ACTIONS["migration_interrupted"],
    "stale_dataset": "`sudo spoolwarden datastore verify` shows the facts; when this database is the intended one, "
                     "`sudo spoolwarden datastore rebind`",
}

# ---- the record ----
AUTHORITY_DIR = Path("/etc/spoolwarden-authority")    # root-owned 0755, outside every restore root; no override
RECORD_NAME = "datastore-mode.xml"         # the record's file name in AUTHORITY_DIR
_WAY_OUT_NAME = "datastore-way-out"        # beside the record: which command ends an interrupted conversion
TRANSITION_LOCK_NAME = "transition.lock"   # the mode-transition lock's file name (root-only, 0600)
_RESTORE_FILES_NAME = "restore-files"    # restore/files.FOLDER: what a restore staged, beside the record
_RESTORE_JOURNAL_NAME = "restore-journal.xml"   # restore/journal.NAME: beside the record while a database restore is open
_REMOVE_JOURNAL_NAME = "enterprise-remove-journal.xml"   # enterprise_removal: beside the record while one is open
RECORD_LOCK_NAME = "record.lock"           # the innermost record lock's file name (root-only, 0600)
FORMAT_VERSION = 1                         # the record format this code reads and writes
MAX_RECORD_BYTES = 64 * 1024               # a larger file is not a record
DIR_MODE = 0o755                           # every account on the Hub's machine can read the folder
RECORD_MODE = 0o644                        # every account can read the record; only root writes it
LOCK_MODE = 0o600                          # the lock files are root's alone
RECORD_LOCK_WAIT_S = 5.0                   # the record lock is held for one write; a writer waits at most this long
SEAL_SUFFIX = ".moved-to-postgresql"       # a seal is `<store><SEAL_SUFFIX>` beside the store, holding the cutover id
TRANSITION_FD_ENV = "SPOOLWARDEN_TRANSITION_LOCK_FD"    # tells a named root child which inherited descriptor is the lock
SINGLETON_SCHEMA = "sw_meta"               # the cutover row's schema (see datastore_singleton.sql)
SINGLETON_NAME = "datastore_singleton"     # the cutover row's table in that schema
SINGLETON_TABLE = f"{SINGLETON_SCHEMA}.{SINGLETON_NAME}"    # the qualified name root looks up
DB_PROBE_TIMEOUT_S = 5                     # root's read-only database check waits at most this long to connect
PROBE_OPTIONS = ("-c statement_timeout=5000 -c lock_timeout=2000 -c idle_in_transaction_session_timeout=10000 "
                 "-c default_transaction_read_only=on")    # server-side limits: the probe never hangs on a lock
PROBE_KEEPALIVES = {"keepalives": "1", "keepalives_idle": "5", "keepalives_interval": "2",
                    "keepalives_count": "2"}    # a stalled remote session is dropped within about 10 s
RECORD_REASONS = ("", "sealed_source", "cutover_row", "cutover_unreadable",
                  "migration_interrupted", "stale_dataset", RESTORE_INTERRUPTED)    # why root wrote RECOVERY_REQUIRED
SEAL_SCAN_MAX_DEPTH = 6                    # how deep below each store root the seal scan looks


def record_path() -> Path:
    """The record's path. Fixed in code (no environment override); the test harness replaces this function."""
    return AUTHORITY_DIR / RECORD_NAME


def transition_lock_path() -> Path:
    """The transition lock's path, in the record's folder."""
    return record_path().parent / TRANSITION_LOCK_NAME


def record_lock_path() -> Path:
    """The record lock's path, in the record's folder."""
    return record_path().parent / RECORD_LOCK_NAME


def windows() -> bool:
    """The Windows Hub: no record, no root writer, mode HOME fixed in code."""
    return os.name == "nt"


# ---- errors ----

class DatastoreRefused(Exception):
    """A store was not opened (or a mode was not changed) because of the database mode. Derived from Exception
    directly: not a StorageError (a ValueError) and not a RuntimeError, which broad handlers report as "unreachable"
    or "failed part-way". `reason` is one of REASONS; `action` defaults to the reason's ACTIONS text and is
    given when the refusal comes from a record (RECORD_ACTIONS), whose action differs from a store guard's. The text of
    a move that has stopped says so and names the way on; `action` and `refusal_fields` stay what the wire carries,
    and the command line takes datastore_status.refusal_fields."""

    def __init__(self, reason: str, detail: str = "", *, mode: str = RECOVERY_REQUIRED, action: str | None = None):
        self.reason = reason                    # the reason code (REASONS key)
        self.detail = detail                    # what was found, for the log and the Checks row
        self.mode = mode                        # the mode the refusal was decided in
        self.action = action if action is not None else action_text(reason)   # the one action that helps
        text = REASONS.get(reason, reason)
        ending = ""                             # a stopped move's way on, for a caller that prints the exception alone
        if reason == "migrating" and action in (None, ACTIONS["migrating"]):
            from . import datastore_status      # it imports this module
            said = datastore_status.stopped_move(reason)
            if said:
                text, way = said[0].rstrip("."), said[1]
                ending = f". {way[:1].upper()}{way[1:]}."
        super().__init__(f"{text}{' (' + detail + ')' if detail else ''}{ending}")


class RecordWriteError(OSError):
    """The record was not durably written: creating, writing or fsyncing the temporary file, the rename, or the
    folder fsync failed. Nothing reports success after it."""


class TransitionBusy(DatastoreRefused):
    """Another process holds the transition lock; nothing waits for it."""

    def __init__(self, detail: str = ""):
        super().__init__("migrating", detail or "another process holds the transition lock", mode=MIGRATING,
                         action=BUSY_ACTION)


class LeftoverRecord(DatastoreRefused):
    """A record from an earlier installation says ENTERPRISE_PG, MIGRATING or RECOVERY_REQUIRED and Enterprise is not
    installed: install and `modules apply` refuse until root clears it."""

    def __init__(self, mode: str):
        super().__init__("recovery_required",
                         f"a database mode record from an earlier installation exists (mode {mode}); after checking, "
                         "clear it with: sudo spoolwarden datastore clear", mode=mode,
                         action="after checking the earlier installation, run: sudo spoolwarden datastore clear")


# ---- the record ----

@dataclass(frozen=True)
class Record:
    """The stored record fields. The checksum is not a field: it is computed over these when written and checked when
    read."""

    mode: str                                   # one of MODES
    generation: int = 1                         # goes up by one on every transition
    earlier_mode: str = ""                      # while MIGRATING: the mode to go back to
    reason: str = ""                            # RECOVERY_REQUIRED only: why root wrote it (RECORD_REASONS)
    cutover_id: str = ""                        # random, set when ENTERPRISE_PG is first entered
    system_identifier: str = ""                 # the PostgreSQL system identifier it is bound to
    database_name: str = ""                     # the PostgreSQL database name it is bound to
    epoch: int = 0                              # the highest database epoch seen
    changed_at: str = ""                        # UTC time of the last transition, ISO 8601
    release: str = ""                           # the release that made the last transition
    version: int = FORMAT_VERSION               # the record format


_FIELDS = ("version", "mode", "earlier_mode", "reason", "generation", "cutover_id", "system_identifier", "database_name",
           "epoch", "changed_at", "release")    # the fields in checksum and file order
_INT_FIELDS = frozenset({"version", "generation", "epoch"})    # the fields that hold numbers


def _tag(name: str) -> str:
    return name.replace("_", "-")


def checksum(rec: Record) -> str:
    """SHA-256 over the fields, one `name=value` line each, in a fixed order."""
    text = "".join(f"{n}={getattr(rec, n)}\n" for n in _FIELDS)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def render(rec: Record) -> bytes:
    """The record's file content."""
    root = ET.Element("datastore-mode", {"version": str(rec.version)})
    for n in _FIELDS[1:]:
        ET.SubElement(root, _tag(n)).text = str(getattr(rec, n))
    ET.SubElement(root, "checksum", {"algorithm": "sha256"}).text = checksum(rec)
    ET.indent(root)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"


class RecordDamaged(ValueError):
    """The bytes are not a valid record: not XML, a missing or extra field, a bad number, an unknown mode or format
    version, or a checksum that does not match."""


def parse(data: bytes) -> Record:
    """A Record from the file content; RecordDamaged on anything but a valid record of FORMAT_VERSION."""
    if len(data) > MAX_RECORD_BYTES:
        raise RecordDamaged("larger than a record")
    import defusedxml.ElementTree as DET
    from defusedxml import DefusedXmlException
    try:
        root = DET.fromstring(data, forbid_dtd=True)    # no document type, no entities, ever
    except (ET.ParseError, DefusedXmlException) as e:
        raise RecordDamaged(f"not a plain XML document ({type(e).__name__})") from None
    if root.tag != "datastore-mode":
        raise RecordDamaged(f"unexpected root element {root.tag!r}")
    try:
        version = int(root.get("version", ""))
    except ValueError:
        raise RecordDamaged("no format version") from None
    if version != FORMAT_VERSION:
        raise RecordDamaged(f"unknown format version {version}")
    values: dict[str, object] = {"version": version}
    known = {_tag(n): n for n in _FIELDS[1:]}
    seen_checksum = None
    for child in root:
        if child.tag == "checksum":
            if seen_checksum is not None or child.get("algorithm") != "sha256":
                raise RecordDamaged("checksum element")
            seen_checksum = (child.text or "").strip()
            continue
        name = known.get(child.tag)
        if name is None or name in values:
            raise RecordDamaged(f"unexpected element {child.tag!r}")
        text = (child.text or "").strip()
        if name in _INT_FIELDS:
            try:
                values[name] = int(text)
            except ValueError:
                raise RecordDamaged(f"{child.tag} is not a number") from None
        else:
            values[name] = text
    missing = [n for n in _FIELDS if n not in values]
    if missing:
        raise RecordDamaged(f"missing {', '.join(_tag(n) for n in missing)}")
    if seen_checksum is None:
        raise RecordDamaged("no checksum")
    rec = Record(**values)  # type: ignore[arg-type]
    if rec.mode not in MODES:
        raise RecordDamaged(f"unknown mode {rec.mode!r}")
    if rec.generation < 1 or rec.epoch < 0:
        raise RecordDamaged("generation or epoch out of range")
    if rec.mode == MIGRATING and rec.earlier_mode not in (HOME, LEGACY_SPLIT, ENTERPRISE_PG):
        raise RecordDamaged("MIGRATING without the earlier mode")
    if rec.reason not in RECORD_REASONS or (rec.reason and rec.mode != RECOVERY_REQUIRED):
        raise RecordDamaged(f"reason {rec.reason!r} with mode {rec.mode}")
    if not secrets.compare_digest(seen_checksum, checksum(rec)):
        raise RecordDamaged("checksum does not match")
    return rec


# ---- the reader (every process) ----

@dataclass(frozen=True)
class ModeState:
    """What a process works with: the mode, and when it is not healthy the reason and the action."""

    mode: str                                   # one of MODES
    reason: str = ""                            # a REASONS key, "" when healthy
    detail: str = ""                            # what was found
    record: Record | None = None                # the record read, when one was valid
    record_action: str = ""                     # the record's own action (RECORD_ACTIONS), over the reason's

    @property
    def ok(self) -> bool:
        return not self.reason

    @property
    def action(self) -> str:
        return self.record_action or action_text(self.reason)

    def refusal(self) -> DatastoreRefused:
        return DatastoreRefused(self.reason or "recovery_required", self.detail, mode=self.mode,
                                action=self.action or None)


_WINDOWS_STATE = ModeState(HOME, detail="the Windows Hub: HOME is fixed in code")    # what every read gives on Windows
_cache: dict[str, tuple[tuple | None, bytes, ModeState]] = {}    # path -> signature, bytes last parsed, what they said


def _state_of(rec: Record) -> ModeState:
    if rec.mode == MIGRATING:
        return ModeState(MIGRATING, "migrating", f"generation {rec.generation}", rec)
    if rec.mode == RECOVERY_REQUIRED:
        return ModeState(RECOVERY_REQUIRED, rec.reason or "recovery_required",
                         f"the record says RECOVERY_REQUIRED{' (' + rec.reason + ')' if rec.reason else ''}", rec,
                         RECORD_ACTIONS.get(rec.reason, ""))
    return ModeState(rec.mode, record=rec)


def read_mode(path: Path | None = None) -> ModeState:
    """Read with current access rights on every decision. Windows always uses HOME."""
    if windows():
        return _WINDOWS_STATE
    p = Path(path) if path is not None else record_path()
    return _read_record(p, cache=True)


def _read_uncached(p: Path) -> ModeState:
    return _read_record(p, cache=False)


def _read_record(p: Path, *, cache: bool) -> ModeState:
    key = str(p)
    signature = hit = None
    if cache:
        from . import safe_fs
        signature = safe_fs.settled_signature(p)       # taken before the read: a change during it is seen next time
        hit = _cache.get(key)
        if signature is not None and hit is not None and hit[0] == signature:
            return hit[2]
    try:
        data = _record_bytes(p)
        if hit is not None and hit[1] == data:         # the same record object: `readiness` keeps its answer by it
            _cache[key] = (signature, data, hit[2])
            return hit[2]
        state = _state_of(parse(data))
        if _interrupted(state.record):
            state = replace(state, record_action=_way_out_action(p, state.record) or state.record_action)
    except FileNotFoundError:
        _cache.pop(key, None)
        return ModeState(RECOVERY_REQUIRED, "record_missing", key)
    except (OSError, RecordDamaged) as e:
        _cache.pop(key, None)
        return ModeState(RECOVERY_REQUIRED, "record_unreadable", f"{p}: {e}")
    if cache:
        _cache[key] = (signature, data, state)
    return state


def _way_out_action(p: Path, rec: Record) -> str:
    """The advice the boot check noted beside this very record (by generation); "" when there is none."""
    try:
        generation, way = _record_bytes(p.with_name(_WAY_OUT_NAME)).decode("ascii").split()
    except (OSError, ValueError, RecordDamaged):
        return ""
    return WAY_OUT_ACTIONS.get(way, "") if generation == str(rec.generation) else ""


def _note_way_out(p: Path, generation: int, probe: Callable[[Path], tuple[str, str]] | None) -> None:
    """Write which command can end the interrupted conversion, before the record that sends the reader to it. Without
    it the record's own advice names both commands. The caller holds the record lock."""
    tmp = p.with_name(f".{_WAY_OUT_NAME}.tmp")      # one writer at a time: the record lock
    try:
        from .enterprise.store import conversion_recovery
        way = conversion_recovery.way_out(probe)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)      # a dead writer left it
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), RECORD_MODE)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), RECORD_MODE)
            handle.write(f"{generation} {way or 'unknown'}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, p.with_name(_WAY_OUT_NAME))
    except Exception as e:  # noqa: BLE001 - only the advice depends on it
        log.warning("the advice for the interrupted conversion was not noted: %s: %s", type(e).__name__, e)
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _record_bytes(p: Path) -> bytes:
    """Retry one atomic replacement. Never accept a partial or changing file."""
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    for _ in range(2):
        fd = os.open(p, flags)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise RecordDamaged("not a regular file")
            data = bytearray()
            while len(data) <= MAX_RECORD_BYTES:
                chunk = os.read(fd, MAX_RECORD_BYTES + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            after = os.fstat(fd)
            current = os.stat(p, follow_symlinks=False)
            if not os.path.samestat(after, current):
                continue
            if len(data) > MAX_RECORD_BYTES:
                raise RecordDamaged("larger than a record")
            if (len(data) != before.st_size or any(
                    (s.st_size, s.st_mtime_ns, s.st_ctime_ns) !=
                    (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    for s in (after, current))):
                raise RecordDamaged("record changed while reading")
            return bytes(data)
        finally:
            os.close(fd)
    raise RecordDamaged("record replaced twice while reading")


def forget_cache() -> None:
    """Discard successful parses in this process."""
    _cache.clear()


def storage_backend_allowed(mode: str, backend_name: str) -> bool:
    """The amended StorageProvider contract (core/hooks.py): a provider's backend must agree with the mode. HOME:
    files only; LEGACY_SPLIT: either, as today; ENTERPRISE_PG: PostgreSQL only; MIGRATING and RECOVERY_REQUIRED:
    nothing."""
    if mode == HOME:
        return backend_name == "sqlite"
    if mode == LEGACY_SPLIT:
        return backend_name in ("sqlite", "postgresql")
    if mode == ENTERPRISE_PG:
        return backend_name == "postgresql"
    return False


# ---- sign-in while the database is unavailable ----

AUTH_MODES = (ENTERPRISE_PG, MIGRATING, RECOVERY_REQUIRED)    # the modes in which sign-in never reads the module flag
SETTINGS_ACTION = "Restore the Hub settings and run sudo spoolwarden modules apply."    # lost or damaged Hub settings


@dataclass
class _SettingsReading:
    """What one request knows about the Hub settings (one_settings_reading)."""
    open: bool = True         # False once the request has ended: a task it started reads for itself
    damaged: bool = False     # a read of this request found the settings damaged
    modules: bool = False     # the damage was a `modules` value of the wrong type
    unsealed: dict[Path, float] = field(default_factory=dict)   # places a read found no seal at, and when (guard_store)


_READING: contextvars.ContextVar[_SettingsReading | None] = contextvars.ContextVar("settings_reading", default=None)   # this request's


@contextlib.contextmanager
def _one_reading() -> Iterator[None]:
    held = _READING.get()
    if held is not None and held.open:
        yield
        return
    reading = _SettingsReading()
    token = _READING.set(reading)
    try:
        yield
    finally:
        reading.open = False
        _READING.reset(token)


def one_settings_reading(handler):
    """Decorator for a request handler or a gate: once one read finds the settings damaged, they stay damaged until it
    returns, so a request ends in the refusal even when the file is repaired meanwhile."""
    if inspect.iscoroutinefunction(handler):
        @functools.wraps(handler)
        async def route(*args, **kwargs):
            with _one_reading():
                return await handler(*args, **kwargs)
    else:
        @functools.wraps(handler)
        def route(*args, **kwargs):
            with _one_reading():
                return handler(*args, **kwargs)
    return route


def _found_damaged() -> bool:
    """An earlier read of this request found the settings damaged."""
    held = _READING.get()
    return held is not None and held.open and held.damaged


def _note_damaged(*, modules: bool = False) -> None:
    held = _READING.get()
    if held is not None and held.open:
        held.damaged = True
        held.modules = held.modules or modules


def modules_damaged(cfg: dict) -> bool:
    """A `modules` value of the wrong type. None is none (modules.enabled)."""
    return not isinstance(cfg.get("modules"), (dict, type(None)))


def _settings_lost() -> bool:
    """The settings say nothing about the modules: both files gone, the `modules` key lost or of the wrong type, or a
    damaged file in LEGACY_SPLIT. A readable file that turns Enterprise off is not lost."""
    from . import config
    if _found_damaged():
        return True
    try:
        raw = config.load_files_raw()      # `modules` is a key the files keep, so an outage loses nothing
        wrong = modules_damaged(raw)
    except Exception:  # noqa: BLE001 - any settings read failure is a loss here
        _note_damaged()
        return True
    if wrong:
        _note_damaged(modules=True)
        return True
    return "modules" not in raw


def enterprise_auth_forced() -> bool:
    """True when Enterprise sign-in applies whatever the module flag and the settings file say, so every
    sign-in gate takes the database policy (503 with the reason when it cannot be read) and never "module off":
    ENTERPRISE_PG, MIGRATING and RECOVERY_REQUIRED; LEGACY_SPLIT when etc/enterprise/database.xml exists and the
    settings are lost. HOME, and LEGACY_SPLIT with readable settings, keep today's module-flag rule (False).
    Read per call (the record reader re-reads on a change), so a gate read at startup must call this per request."""
    if windows():
        return False
    state = read_mode()
    if state.mode in AUTH_MODES:
        return True
    if state.mode != LEGACY_SPLIT:
        return False
    from . import config
    try:
        installed = os.path.lexists(config.paths().etc / "enterprise" / "database.xml")
    except Exception:  # noqa: BLE001 - the paths cannot be read: Enterprise may be installed, so fail closed
        return True
    return installed and _settings_lost()


def settings_refusal(mode: str) -> DatastoreRefused:
    """The refusal for Hub settings that are lost or damaged where the mode forces Enterprise sign-in."""
    return DatastoreRefused("recovery_required", "the Hub settings cannot be read", mode=mode, action=SETTINGS_ACTION)


def refuse_damaged_modules() -> None:
    """For a gate that decides from the database policy alone, after it let the caller pass: refuse in LEGACY_SPLIT while
    the settings parse and `modules` has the wrong type (now or at an earlier read of this request). The module flag
    is what decides there whether sign-in applies; in the other modes the mode decides."""
    from . import config
    state = read_mode()
    if state.mode != LEGACY_SPLIT or not enterprise_auth_forced():
        return
    held = _READING.get()
    if held is None or not held.open or not held.modules:
        try:
            if not modules_damaged(config.load_raw()):
                return
        except (OSError, ValueError, AttributeError):
            return                      # a file that does not parse leaves the decision to the database policy
    raise settings_refusal(state.mode)


def read_settings(load: Callable[[], dict]) -> dict:
    """The settings from `load` for a caller that needs their values. A mode that is not healthy is refused first. Damaged
    settings are refused where the mode forces Enterprise sign-in and raise their own error elsewhere; never defaults."""
    state = read_mode()
    if not state.ok:
        raise state.refusal()
    if _found_damaged() and enterprise_auth_forced():
        raise settings_refusal(state.mode)
    try:
        cfg = load()
    except (OSError, ValueError, AttributeError) as exc:
        from . import moved_store
        if isinstance(exc, moved_store.Unreachable):
            raise                       # an outage, not lost settings: restoring files would not help
        _note_damaged()                 # first, so a repair right now does not change the answer
        if not enterprise_auth_forced():
            raise
        raise settings_refusal(state.mode) from exc
    if modules_damaged(cfg):
        _note_damaged(modules=True)
        if enterprise_auth_forced():
            raise settings_refusal(state.mode)
    return cfg


def db_unavailable_fields() -> dict[str, str]:
    """What a 503 `ent_db_unavailable` answer adds when the Hub settings are lost or damaged too: the reason, the mode and
    the action. {} in an ordinary outage, whose answer stays as it is."""
    if not (enterprise_auth_forced() and _settings_lost()):
        return {}
    state = read_mode()
    fields = refusal_fields(settings_refusal(state.mode) if state.ok else state.refusal())
    return {key: fields[key] for key in ("reason", "mode", "action")}


def db_unavailable_text(banner: str) -> str:
    """`banner` for a page or plain text, with the sentence and the action of db_unavailable_fields when there are any.
    While a switch-on runs, or after one that did not finish, its sentence and action stand in the banner's place."""
    switch = switch_on_refusal()
    if switch is not None:
        if switch.reason == "enterprise_starting":    # one plain sentence: there is nothing to do yet
            return REASONS[switch.reason]
        return f"{REASONS[switch.reason]} {switch.action[:1].upper()}{switch.action[1:]}."
    fields = db_unavailable_fields()
    if not fields:
        return banner
    return f"{banner} {REASONS.get(fields['reason'], fields['reason'])} {fields['action']}"


def postgres_bound() -> bool:
    """ENTERPRISE_PG: the database's units and scheduled work keep running whatever the settings say (D184 Q4 A)."""
    return not windows() and read_mode().mode == ENTERPRISE_PG


def database_authoritative() -> bool:
    """Whether the data paths (backup, restore, update) must treat the database as holding data: the mode is anything
    but HOME or LEGACY_SPLIT, whatever the settings say, or the Enterprise module is on. It grants no write."""
    if not windows() and read_mode().mode not in FILE_MODES:
        return True
    from . import config, modules
    try:
        return "enterprise" in modules.enabled(config.load_bootstrap())
    except (OSError, ValueError):
        return False


def network_break_glass_allowed() -> bool:
    """Emergency access requires a root terminal in every mode, including HOME and LEGACY_SPLIT."""
    return False


def health_fields() -> dict[str, str]:
    """What /api/health, the CLI status and the web unit's /health header carry: the mode, and when not
    healthy the reason, its plain sentence and the one action that helps. MIGRATING reads "maintenance"."""
    state = read_mode()
    out = {"mode": state.mode, "state": "ok" if state.ok else ("maintenance" if state.mode == MIGRATING else "refused")}
    if state.record is not None:
        out["generation"] = str(state.record.generation)
    if not state.ok:
        out.update(reason=state.reason, message=REASONS.get(state.reason, state.reason), action=state.action)
    return out


# ---- the switch-on window ----
# The settings say Enterprise is on before the record follows and the services run again. A mark beside the record says
# that this is the reason the database is not there. It only changes what is said: nothing is allowed by it.
# The page writes it as asked for; the run that does the switching locks it (a reader tells a live run by the lock) and
# removes it at its end, or leaves it as stopped when it failed with Enterprise still saved on.
SWITCH_ON_MARK = "switch-on-running"       # the mark's file name; it holds the boot's id and one of the words below
SWITCH_ON_SECONDS = 300                    # how long the page's mark waits for its job to take it
_ASKED, _RUNNING, _STOPPED = "asked", "running", "stopped"    # the page's, the run's, and a run's that failed
_switch_fd = -1                            # the descriptor by which this process's run holds the mark
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")    # changes with a reset, which ends every run


def _boot_id() -> str:
    try:
        return _BOOT_ID.read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _write_mark(fd: int, word: str) -> None:
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"{_boot_id()} {word}".encode("ascii"), 0)
    os.fchmod(fd, RECORD_MODE)     # every account that reads the record reads it, whatever the umask
    os.fsync(fd)                   # a power cut must not lose that a switch-on was under way


def _open_mark() -> int:
    return os.open(record_path().with_name(SWITCH_ON_MARK), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, RECORD_MODE)


def mark_switch_on() -> None:
    """Root: note that Enterprise is being switched on, on a healthy file-mode record only. Never raises."""
    state = None if windows() or _switch_fd >= 0 else read_mode()
    if state is None or not state.ok or state.mode not in FILE_MODES:
        return
    try:
        fd = _open_mark()
        try:
            _write_mark(fd, _ASKED)
        finally:
            os.close(fd)
    except OSError as e:
        log.warning("the switch-on mark was not written: %s", e)


def clear_switch_on() -> None:
    """Root: nothing is being switched on any more. Never raises."""
    if windows():
        return
    try:
        record_path().with_name(SWITCH_ON_MARK).unlink(missing_ok=True)
    except OSError as e:
        log.warning("the switch-on mark was not removed: %s", e)


def claim_switch_on(starts: bool = False) -> bool:
    """Root: this run holds the mark from here on; `starts`: it switches Enterprise on, so the mark is made if there is
    none. True when this call took it: that caller ends it with end_switch_on. Never raises."""
    global _switch_fd
    if windows() or _switch_fd >= 0:
        return False
    if not starts and not record_path().with_name(SWITCH_ON_MARK).exists():
        return False
    import fcntl
    fd = -1
    try:
        fd = _open_mark()
        for left in range(50, -1, -1):    # a reader holds it for a moment; another run holds it, and keeps it
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not left:
                    raise
                time.sleep(0.02)
        _write_mark(fd, _RUNNING)
    except OSError as e:
        log.warning("the switch-on mark was not written: %s", e)
        if fd >= 0:
            os.close(fd)
        return False
    _switch_fd = fd
    return True


def end_switch_on(ok: bool) -> None:
    """Root: the run that claimed the mark has ended. Gone after success, and when Enterprise is saved off again; else
    it stays as stopped, so every place can name the command that finishes the switch. Never raises."""
    global _switch_fd
    fd, _switch_fd = _switch_fd, -1
    if fd < 0:
        return
    from . import config, modules
    try:
        on = "enterprise" in modules.enabled(config.load_bootstrap())
    except (OSError, ValueError):
        on = True
    try:
        if ok or not on:
            clear_switch_on()
        else:
            _write_mark(fd, _STOPPED)
    except OSError as e:
        log.warning("the switch-on mark was not ended: %s", e)
    finally:
        os.close(fd)


def switch_on_refusal() -> DatastoreRefused | None:
    """What to say instead of a database that is not there: a switch-on runs (enterprise_starting), or one did not
    finish (enterprise_unfinished: a reset, a killed or a failed run). None otherwise, and whenever the record itself
    is at fault: that keeps its own refusal."""
    if windows():
        return None
    try:
        fd = os.open(record_path().with_name(SWITCH_ON_MARK), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    state = read_mode()
    if state.reason or state.mode == MIGRATING:
        os.close(fd)
        return None
    import fcntl
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            held = False
        except BlockingIOError:
            held = True
        boot, _, word = os.read(fd, 200).decode("ascii", "replace").partition(" ")
        age = time.time() - os.fstat(fd).st_mtime
    except OSError:
        return None
    finally:
        os.close(fd)    # also gives the shared lock back
    running = held or (word == _ASKED and boot == _boot_id() and age <= SWITCH_ON_SECONDS)
    return DatastoreRefused("enterprise_starting" if running else "enterprise_unfinished", "the switch-on mark",
                            mode=state.mode)


def settle_switch_on(root: Path = Path("/")) -> bool:
    """Root, when the database has just answered: a switch-on that a reset cut after its work was done (the record has
    followed and every unit has its database drop-in) gives the web user's rights back and, when that user can read
    the database settings, removes its mark. True when it did. Never raises."""
    refused = switch_on_refusal()
    if refused is None or refused.reason != "enterprise_unfinished" or refused.mode not in (LEGACY_SPLIT, ENTERPRISE_PG):
        return False
    if not os.access(record_path().parent, os.W_OK):    # a reader without the right leaves it to root
        return False
    from .apply.systemd_units import (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN, ENTERPRISE_DB_UNITS,
                                      _under)
    try:
        # every unit has its drop-in with the database on this Hub or elsewhere; the remote one comes beside it
        sizes = [_under(root, ENTERPRISE_DB_DROPIN.format(unit=unit)).stat().st_size for unit in ENTERPRISE_DB_UNITS]
        sizes += [f.stat().st_size for f in (_under(root, ENTERPRISE_DB_REMOTE_DROPIN.format(unit=unit))
                                             for unit in ENTERPRISE_DB_UNITS) if f.exists()]
    except OSError:    # one is missing: the cut came while they were written, and apply has work to do
        return False
    if not all(sizes):    # one left empty by the cut
        return False
    if not _web_access_back():    # the cut can also lose the web user's read right
        return False
    clear_switch_on()
    return True


def _web_access_back() -> bool:
    """Give the web user its rights again (web_access.grant), then see that it can read the database settings; True
    also on a Hub without a web user. False when this process may not give them (a unit's read-only mounts) or the
    right is still not there: the mark then stays, for a caller that may. Never raises."""
    from . import config, web_access
    from .apply.executor import _regrant_web_access
    try:
        import pwd
        web = pwd.getpwnam(config.WEB_USER)
    except (ImportError, KeyError):
        return True
    try:
        _regrant_web_access()
        return web_access.reads_database(web.pw_name, web.pw_uid, web.pw_gid)
    except Exception as e:  # noqa: BLE001 - settle_switch_on never raises
        log.warning("the web user's rights were not given back: %s: %s", type(e).__name__, e)
        return False


def switching_on() -> bool:
    """A switch-on runs now."""
    refused = switch_on_refusal()
    return refused is not None and refused.reason == "enterprise_starting"


# ---- the store guard (see datastore-mode.md section 4) ----
GUARD_BACKENDS = ("file", "sqlite", "postgresql")    # what a guarded store is kept in; file and sqlite are one class
GUARD_GENERIC = "(generic)"                # the guard-list code of a shared writer that serves several stores
REFUSAL_CODE = "datastore_refused"         # the error code every interface answers a mode refusal with (503)
# File stores that stay files in ENTERPRISE_PG (datastore-mode.md, "File exceptions in ENTERPRISE_PG"): the web unit's
# event hand-over queue and its rejected items. A transport queue, never an authority; seals still close them.
PG_FILE_EXCEPTIONS = frozenset({"O18", "O19"})
SEAL_REUSE_S = 1.0    # how long a read's look for a seal serves the same request (a long request looks again)


def guard_store(code: str, path: Path | str | None = None, *, backend: str = "file",
                holder: TransitionLock | None = None, read: bool = False) -> ModeState:
    """The one guard call of every guarded writer (and of every read that serves guarded data), made before any side
    effect: the mode state when access is allowed; DatastoreRefused (reason, detail, mode, action) when not. `code`
    is the store's guard-list code; `path` the store's root (file or folder), whose seal is checked; `holder` the
    transition lock the migration holds (only it may act in MIGRATING). The decision is read from the record on
    every call, so a refusal is never answered from a cached allow. `read` says that the caller only reads: within one
    request (one_settings_reading) a place it found without a seal is not looked at again for SEAL_REUSE_S, so a seal
    set meanwhile is seen by the next request. A writer leaves it False and looks every time."""
    if backend not in GUARD_BACKENDS:
        raise ValueError(f"guard_store: unknown backend {backend!r} (one of {', '.join(GUARD_BACKENDS)})")
    if backend != "postgresql" and path is None and code != GUARD_GENERIC:   # a sealable store is never unchecked
        raise ValueError(f"guard_store: {code}: a {backend} store needs its path (its seal is checked)")
    absolute = Path(os.path.abspath(path)) if path is not None else None
    if windows():
        return _WINDOWS_STATE
    state = read_mode()
    where = f"{code}{': ' + str(absolute) if absolute is not None else ''}"
    if state.mode == MIGRATING:
        if holder is not None and holder.fd >= 0:
            return state
        raise DatastoreRefused("migrating", where, mode=MIGRATING)
    if state.mode == RECOVERY_REQUIRED:
        raise DatastoreRefused(state.reason or "recovery_required", f"{where} ({state.detail})" if state.detail
                               else where, mode=RECOVERY_REQUIRED, action=state.action or None)
    files = backend != "postgresql"
    excepted = files and state.mode == ENTERPRISE_PG and code in PG_FILE_EXCEPTIONS
    if not excepted and not storage_backend_allowed(state.mode, "sqlite" if files else "postgresql"):  # "file" = sqlite
        switch = None if files else switch_on_refusal()
        if switch is not None:    # still refused: only the sentence differs from the alarm below
            raise DatastoreRefused(switch.reason, where, mode=state.mode)
        if files:   # ENTERPRISE_PG: every authoritative file store has moved to PostgreSQL
            raise DatastoreRefused("sealed_source", f"{where} (the record says {state.mode})", mode=state.mode)
        raise DatastoreRefused("recovery_required", f"{where} (a PostgreSQL store, but the record says {state.mode})",
                               mode=state.mode, action=HOME_PG_ACTION)
    if files and absolute is not None:
        from . import safe_fs
        # A seal beside either the configured name or its symlink target closes the store.
        held = _READING.get() if read else None
        seen = held.unsealed if held is not None and held.open else None
        for source in dict.fromkeys(p for named in (absolute, safe_fs.seal_target(path)) for p in _with_parents(named)):
            if seen is not None and time.monotonic() - seen.get(source, -SEAL_REUSE_S) < SEAL_REUSE_S:
                continue
            if is_sealed(source):
                raise DatastoreRefused("sealed_source", f"{where} (sealed: {read_seal(source) or 'no cutover id'})",
                                       mode=state.mode)
            if seen is not None:
                seen[source] = time.monotonic()
    return state


def pause_note(exc: Exception) -> tuple[str, str]:
    """(reason, what to do) for a periodic job's log line when the mode or the database stops it."""
    if isinstance(exc, DatastoreRefused):
        return exc.reason, exc.action
    return "database_unavailable", f"the database did not give it ({type(exc).__name__}); it is tried again"


def refusal_fields(e: DatastoreRefused) -> dict[str, str]:
    """What an interface puts in a 503 answer for `e` (API, helper, setup page, native service): the reason's plain
    sentence, never the detail (which names paths: it goes to the log)."""
    return {"code": REFUSAL_CODE, "reason": e.reason, "mode": e.mode, "action": e.action,
            "message": REASONS.get(e.reason, e.reason)}


def refusal_from(exc: BaseException) -> DatastoreRefused | None:
    """`exc` as a DatastoreRefused: itself; an inventory error carrying a native 503 refusal (refusal_fields in its
    body); or an error that wraps either (an AddFailed raised `from` it: its partial spool ids stay on `exc`). None for
    anything else."""
    if isinstance(exc, DatastoreRefused):
        return exc
    cause = exc.__cause__
    if cause is not None and cause is not exc and getattr(exc, "partial", None) is not None:
        return refusal_from(cause)
    body = getattr(exc, "body", None)
    if getattr(exc, "status", None) == 503 and isinstance(body, dict) and body.get("code") == REFUSAL_CODE:
        # Callers handle malformed replies as upstream failures.
        reason = body.get("reason")
        mode = body.get("mode", "")
        detail = "the inventory service refused"
        if not isinstance(reason, str) or reason not in REASONS or (mode != "" and mode not in MODES):
            return None
        # Allow room for longer instructions, but only one printable line per field.
        for field_name in ("action", "hint"):
            if field_name in body:
                value = body[field_name]
                if not isinstance(value, str) or len(value) > 512 or not value.isprintable():
                    return None
        from .secret_text import secrets
        action = body.get("action")
        return DatastoreRefused(reason, detail, mode=mode, action=action if action is None else secrets(action))
    return None


# ---- the folder, the lock files and the writer (root) ----

def _uid() -> int:
    return getattr(os, "geteuid", lambda: -1)()


def ensure_folder(folder: Path | None = None) -> Path:
    """The record's folder, made root-owned 0755 if missing. Refused when it is a link or not a folder, or (as root)
    owned by another user or writable by others."""
    d = Path(folder) if folder is not None else record_path().parent
    d.parent.mkdir(parents=True, exist_ok=True)       # /etc on a Hub; a test root's etc/
    try:
        os.mkdir(d, DIR_MODE)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RecordWriteError(errno.ENOTDIR, f"{d}: a link or not a folder; the record is not written there", str(d))
    if _uid() == 0:
        if st.st_uid != 0:
            raise RecordWriteError(errno.EPERM, f"{d}: owned by uid {st.st_uid}, not root", str(d))
        if stat.S_IMODE(st.st_mode) != DIR_MODE:
            os.chmod(d, DIR_MODE)
    return d


def _open_lock_file(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), LOCK_MODE)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise RecordWriteError(errno.ELOOP, f"{path}: not a plain lock file", str(path))
        if _uid() == 0 and (st.st_uid != 0 or stat.S_IMODE(st.st_mode) & 0o077):
            raise RecordWriteError(errno.EPERM, f"{path}: not root's alone", str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def record_lock(*, wait_s: float = RECORD_LOCK_WAIT_S) -> Iterator[None]:
    """The innermost lock: every record writer takes it, re-reads the record under it, and only then
    writes. Held for one read-and-write, so a writer waits at most `wait_s` for another."""
    import fcntl
    ensure_folder()
    fd = _open_lock_file(record_lock_path())
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RecordWriteError(errno.EAGAIN, f"another record writer holds {record_lock_path()}",
                                           str(record_lock_path())) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)        # closing the descriptor releases the flock


def write_record(rec: Record, path: Path | None = None) -> None:
    """Write `rec` atomically: a temporary file in the same folder, fsync, rename over the
    record, then fsync of the folder. Any failure, the folder fsync included, raises RecordWriteError with its
    reason; success is reported only after the folder fsync. The caller holds the record lock. The temporary
    name carries a random part, so a file a writer left at a power loss never blocks a later one."""
    from . import safe_fs
    p = Path(path) if path is not None else record_path()
    if rec.mode not in MODES:
        raise ValueError(f"unknown mode {rec.mode!r}")
    data = render(rec)
    parse(data)                                 # never write what the reader would refuse
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")    # never a name a dead writer left
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0), RECORD_MODE)
    except OSError as e:
        raise RecordWriteError(e.errno or errno.EIO, f"the record was not written: {tmp}: {e.strerror or e}",
                               str(tmp)) from e
    try:
        try:
            if _uid() == 0:
                os.fchown(fd, 0, 0)
            if hasattr(os, "fchmod"):
                os.fchmod(fd, RECORD_MODE)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, p)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise RecordWriteError(e.errno or errno.EIO, f"the record was not written: {p}: {e.strerror or e}",
                               str(p)) from e
    if p == record_path():
        _follow_mode(rec.mode)
    try:
        safe_fs.fsync_dir(p.parent)
    except OSError as e:
        raise RecordWriteError(e.errno or errno.EIO, f"the record's folder was not synced, so the record may not "
                               f"survive a power loss: {p.parent}: {e.strerror or e}", str(p.parent)) from e
    _cache.pop(str(p), None)
    from . import datastore_status
    datastore_status.follow(p)      # the published status names the record it belongs to


def _follow_mode(mode: str) -> None:
    """The inventory account's search in the settings folder follows every change of this installation's mode, so it is
    there before the service first looks for the restore marker (inventory_access, D657). A failure is said and never
    undoes the record: the service stays closed until apply."""
    from . import config, inventory_access
    try:
        inventory_access.follow(config.paths().etc, mode)
    except (OSError, ValueError) as e:
        print(f"warning: the inventory service's access to the settings folder was not set ({e}); "
              "`sudo spoolwarden modules apply` sets it.")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _release() -> str:
    from . import __version__
    return str(__version__)


def transition(current: Record | None, mode: str, **fields) -> Record:
    """The next record: `mode`, the generation one above the current one, the time and release of now; the binding
    fields are carried over unless given."""
    base = current if current is not None else Record(mode=mode, generation=0)
    return replace(base, mode=mode, generation=base.generation + 1, changed_at=_now(), release=_release(),
                   earlier_mode=fields.pop("earlier_mode", ""), reason=fields.pop("reason", ""),
                   version=FORMAT_VERSION, **fields)


# ---- seals ----

def seal_path(store: Path | str) -> Path:
    """The seal beside `store`."""
    s = Path(store)
    return s.with_name(s.name + SEAL_SUFFIX)


def is_sealed(store: Path | str) -> bool:
    """A seal exists beside `store` (anything at that name counts: a seal is never ignored because it is odd). One that
    cannot be looked at counts as there, except for a caller without access: that one cannot reach the store either, and
    is told so by the store's own error."""
    try:
        os.lstat(seal_path(store))
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError as e:
        return e.errno not in (errno.EACCES, errno.EPERM, errno.ENAMETOOLONG)    # the last: never written
    return True


def _with_parents(store: Path) -> list[Path]:
    """`store` and each folder above it that lies below the state folder it is in: a folder store is sealed as one, and
    its seal closes what is inside. Nothing at or above the state folder is looked at."""
    return list(_below(store, _closing_roots()))


@functools.lru_cache(maxsize=1024)
def _below(store: Path, roots: tuple[Path, ...]) -> tuple[Path, ...]:
    """_with_parents for one set of roots: names only, nothing on disk is looked at."""
    for root in roots:
        if root in store.parents:
            return (store, *(p for p in store.parents if root in p.parents))
    return (store,)


_closing: dict[tuple, tuple[Path, ...]] = {}    # what `seal_roots` is made from -> the absolute roots of _with_parents


def _closing_roots() -> tuple[Path, ...]:
    """The seal roots and the backups folder, absolute. Worked out once for each set of folders: every guard of a
    file store asks."""
    from . import config, hostlayout
    from .backup.policy import native_db
    p = config.paths()
    key = (seal_roots, p.etc, p.state, p.web, p.backups, native_db(), hostlayout.STATION_STATE)
    roots = _closing.get(key)
    if roots is None:
        given = (*seal_roots(), p.backups)
        roots = tuple(Path(os.path.abspath(root)) for root in given)
        if all(os.path.isabs(root) for root in given):      # a relative one moves with the working folder
            if len(_closing) >= 16:
                _closing.clear()
            _closing[key] = roots
    return roots


def read_seal(store: Path | str) -> str:
    """The cutover id a seal holds ("" when it is empty or unreadable; the seal still counts)."""
    path = seal_path(store)
    limit = 1024  # room for a 200-character UTF-8 id and whitespace
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            return ""
        # Reject Windows reparse points too. Recheck the opened file before reading any bytes.
        if getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return ""
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if os.name != "nt":
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if (not os.path.samestat(before, opened) or not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1 or opened.st_size > limit):
                return ""
            data = os.read(fd, limit + 1)
        finally:
            os.close(fd)
        if len(data) != opened.st_size:
            return ""
        return data.decode("utf-8", errors="replace").strip()[:200]
    except OSError:
        return ""


def seal_roots() -> tuple[Path, ...]:
    """The folders below which stores live: the settings, the Hub's state, the web unit's state, the inventory
    services' folder and the station's state."""
    from . import config, hostlayout
    from .backup.policy import native_db
    p = config.paths()
    roots = [p.etc, p.state, p.web, native_db().parent, Path(hostlayout.STATION_STATE)]
    out: list[Path] = []
    for r in roots:
        if r not in out:
            out.append(r)
    return tuple(out)


def find_seals(roots: Iterable[Path] | None = None, *, max_depth: int = SEAL_SCAN_MAX_DEPTH) -> list[Path]:
    """Every seal below `roots` (links are not followed). A folder that cannot be listed is raised as OSError
    (except a missing one): root must not read "no seal" from a folder it could not look into."""
    found: list[Path] = []
    for root in roots if roots is not None else seal_roots():
        root = Path(root)
        if not root.exists():
            continue
        base_depth = len(root.parts)

        def onerror(e: OSError) -> None:
            if not isinstance(e, FileNotFoundError):
                raise e

        for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=False):
            found.extend(Path(dirpath) / f for f in filenames if f.endswith(SEAL_SUFFIX))
            found.extend(Path(dirpath) / d for d in dirnames if d.endswith(SEAL_SUFFIX))    # a folder seal counts too
            if len(Path(dirpath).parts) - base_depth >= max_depth:
                dirnames[:] = []                # after the folder seals at this depth were taken
    return sorted(found)


# ---- the root rules ----

DB_ROW = "row"                             # the database answered and holds the cutover row
DB_NO_ROW = "no_row"                       # the database answered; no cutover row, or no cutover table
DB_NO_ANSWER = "no_answer"                 # the database did not answer
DB_UNREADABLE = "cutover_unreadable"       # the database answered and has the cutover table, but reading it failed


@dataclass(frozen=True)
class Facts:
    """What root found, in the order the rules use it."""

    seals: tuple[Path, ...] = ()               # seals found beside stores
    unreadable: str = ""                       # the settings or the Enterprise folder could not be read (the error)
    enterprise_installed: bool = False         # etc/enterprise/database.xml exists
    database: str = ""                         # DB_ROW, DB_NO_ROW, DB_NO_ANSWER or DB_UNREADABLE; "" when not asked
    notes: tuple[str, ...] = field(default=())  # what the probe saw, for the report


def decide_root(f: Facts) -> tuple[str | None, str]:
    """(mode, reason) root writes, first rule that applies; mode None: nothing is written (root reports the error).
    The reason is set only with RECOVERY_REQUIRED (RECORD_REASONS)."""
    if f.seals:
        return RECOVERY_REQUIRED, "sealed_source"
    if f.unreadable:
        return None, ""
    if not f.enterprise_installed:
        return HOME, ""
    if f.database == DB_ROW:
        return RECOVERY_REQUIRED, "cutover_row"
    if f.database == DB_UNREADABLE:             # a cutover table root cannot read
        return RECOVERY_REQUIRED, "cutover_unreadable"
    return LEGACY_SPLIT, ""                     # no cutover row, no cutover table, or no answer and no seal


def decide_root_mode(f: Facts) -> str | None:
    """The mode of decide_root."""
    return decide_root(f)[0]


def _readable(path: Path) -> str:
    """"" when `path` is missing or readable; else the error (any error other than "no such file")."""
    try:
        if path.is_dir():
            os.listdir(path)
        else:
            with open(path, "rb") as fh:
                fh.read(1)
    except FileNotFoundError:
        return ""
    except OSError as e:
        return f"{path}: {e.strerror or e}"
    return ""


def probe_database(database_xml: Path) -> tuple[str, str]:
    """Root's read-only database check: does the database answer, and does it hold the cutover row
    (sw_meta.datastore_singleton)? It connects as root's read role (sw_helper_r), in a read-only session, without
    `require_config` (so no spool event is written). Returns (DB_ROW | DB_NO_ROW | DB_NO_ANSWER | DB_UNREADABLE, note).

    Bounded: connect_timeout, TCP keepalives, and server-side statement, lock and idle timeouts, so a migration
    holding a lock or a stalled remote session cannot hang the boot check. Mapping: no settings, a
    failed connection, psycopg.OperationalError (timeouts, a lock wait cancelled, a dropped connection) and
    TimeoutError are "does not answer"; any other psycopg.Error after connecting (permission denied for the schema
    or the table) is DB_UNREADABLE. Anything else is a program error and is raised, never read as an answer."""
    from .enterprise.store import datastore_probe   # psycopg lives only under enterprise/store/
    return datastore_probe.probe_cutover(database_xml)


def gather_facts(*, probe: Callable[[Path], tuple[str, str]] | None = None,
                 roots: Iterable[Path] | None = None) -> Facts:
    """The facts of the root rules, read now."""
    from . import config
    etc = config.paths().etc
    try:
        seals = tuple(find_seals(roots))
    except OSError as e:
        return Facts(unreadable=f"seal scan: {e}")
    unreadable = next((err for err in (_readable(etc / "config.xml"), _readable(etc / "enterprise")) if err), "")
    if seals or unreadable:
        return Facts(seals=seals, unreadable=unreadable)
    database_xml = etc / "enterprise" / "database.xml"
    installed = os.path.lexists(database_xml)
    if not installed:
        return Facts()
    answer, note = (probe or probe_database)(database_xml)
    return Facts(enterprise_installed=True, database=answer, notes=(note,))


# ---- the shared root function ----

@dataclass(frozen=True)
class Outcome:
    """What `establish` did."""

    state: ModeState                            # the mode as it stands afterwards
    written: bool = False                       # a new record was written
    message: str = ""                           # one line for the caller's log


def _current(path: Path) -> ModeState:
    forget_cache()
    return read_mode(path)


def _needs_facts(cur: ModeState, recompute: bool) -> bool:
    if cur.reason == "record_unreadable":
        return False
    if cur.record is None:
        return True
    return recompute and cur.record.mode in FILE_MODES


def _why(facts: Facts) -> str:
    if facts.seals:
        return "seals found: " + ", ".join(map(str, facts.seals[:3]))
    return "; ".join(facts.notes)


def _is_leftover(rec: Record, installed: bool) -> bool:
    """A record this installation cannot have written: ENTERPRISE_PG, MIGRATING or RECOVERY_REQUIRED with Enterprise
    not installed. A RECOVERY_REQUIRED record root wrote for a seal on this machine is not one (the seal is here), nor
    is one an unfinished restore holds."""
    if installed or rec.mode not in LEFTOVER_MODES:
        return False
    return not (rec.mode == RECOVERY_REQUIRED and rec.reason in ("sealed_source", RESTORE_INTERRUPTED))


def establish(*, recompute: bool = False, path: Path | None = None,
              probe: Callable[[Path], tuple[str, str]] | None = None,
              roots: Iterable[Path] | None = None, refuse_leftover: bool = True) -> Outcome:
    """The one shared root function. It reads the facts (the seal scan and the database probe, which can
    take seconds) without holding the record lock, then takes the lock, re-reads the record, and acts only if the
    record is still the one the facts were read for (else it reads again, once):

    - absent: writes the mode the root rules give (or nothing, when the facts cannot be read);
    - HOME or LEGACY_SPLIT, with `recompute`: writes the rules' mode when it differs (never anything when the facts
      cannot be read);
    - MIGRATING, ENTERPRISE_PG, RECOVERY_REQUIRED: never changes it; with `refuse_leftover` and a record this
      installation cannot have written (_is_leftover), raises LeftoverRecord (the install/`modules apply` lifecycle
      refusal; `modules apply` asks for it in its first Action only, before anything has run);
    - damaged or unreadable: never overwrites it (`datastore revalidate` is the owner's way out).

    `path` is for the executor's `root=` (tests) only; it defaults to record_path(). Raises RecordWriteError when a
    write fails. On Windows it does nothing."""
    if windows():
        return Outcome(_WINDOWS_STATE, message="Windows: HOME is fixed in code")
    p = Path(path) if path is not None else record_path()
    ensure_folder(p.parent)
    for _attempt in range(2):
        before = _current(p)
        facts = gather_facts(probe=probe, roots=roots) if _needs_facts(before, recompute) else None
        with _record_lock_at(p):
            cur = _current(p)
            if (cur.record, cur.reason) != (before.record, before.reason):
                continue                        # changed while the facts were read: read them again
            return _establish_locked(p, cur, facts, refuse_leftover)
    return Outcome(_current(p), message="the record changed while the facts were read; it was left as it is")


def _restore_holds(p: Path, facts: Facts, mode: str, reason: str, recorded: bool) -> tuple[str, str]:
    """(mode, reason) to write instead, when a database restore left something behind."""
    from . import config
    if _restore_journal_there(p):
        return RECOVERY_REQUIRED, RESTORE_INTERRUPTED
    if not facts.enterprise_installed:
        return mode, reason
    try:
        from .enterprise.store.restore import situation
    except ImportError:
        return mode, reason
    trace = situation.database_trace()
    # without a record, a server that cannot be asked holds: its marks may say that a restore is unfinished. Not with
    # Enterprise off, where its cluster is stopped; the next switch on asks the marks (D929)
    unasked = (trace == situation.UNKNOWN and not recorded and mode in FILE_MODES
               and not config.files_say_enterprise_off())
    if trace == "restore" or unasked:
        return RECOVERY_REQUIRED, RESTORE_INTERRUPTED
    if trace == "kept" and mode in FILE_MODES:
        return RECOVERY_REQUIRED, "cutover_row"
    return mode, reason


def _held_unasked(rec: Record | None) -> bool:
    """A hold a start wrote where there was no record: the first generation, bound to nothing. A restore's own steps
    carry the earlier mode or a binding. Such a hold may only be for a server that could not be asked."""
    return (rec is not None and (rec.mode, rec.reason, rec.generation) == (RECOVERY_REQUIRED, RESTORE_INTERRUPTED, 1)
            and not (rec.earlier_mode or rec.cutover_id or rec.system_identifier or rec.database_name or rec.epoch))


def unasked_hold(rec: Record | None) -> bool:
    """A `_held_unasked` record with no restore's journal: all that an account that cannot ask the databases can tell."""
    return _held_unasked(rec) and not _restore_journal_there(record_path())


def _unasked_end(p: Path, rec: Record | None, probe: Callable[[Path], tuple[str, str]] | None,
                 roots: Iterable[Path] | None) -> tuple[str, str, Facts] | None:
    """(mode, reason, facts) that end a `_held_unasked` hold: the server answers and nothing shows a restore (no
    journal, no mark, no kept copy), or it cannot be asked and Enterprise is off (D929). None while the record
    stays."""
    if not _held_unasked(rec) or _restore_journal_there(p) or not _enterprise_installed():
        return None
    try:
        from .enterprise.store.restore import situation
    except ImportError:
        return None
    from . import config
    trace = situation.database_trace()
    off = trace == situation.UNKNOWN and config.files_say_enterprise_off()
    if trace and not off:    # a mark, a kept copy, or still no answer
        return None
    facts = gather_facts(probe=probe, roots=roots)
    mode, reason = decide_root(facts)
    if mode is None or facts.database == DB_NO_ANSWER and not off:
        return None
    return mode, reason, facts


def _release_unasked(p: Path, probe: Callable[[Path], tuple[str, str]] | None, roots: Iterable[Path] | None) -> str:
    """For check-start and revalidate: write what `_unasked_end` gives. Returns what was done, "" when the record
    stays."""
    before = _current(p)
    end = _unasked_end(p, before.record, probe, roots)
    if end is None:
        return ""
    mode, reason, _facts = end
    with _record_lock_at(p):
        if _current(p).record != before.record or _restore_journal_there(p):
            return ""
        write_record(transition(before.record, mode, reason=reason), p)
    why = ("Enterprise is off and its database was not asked" if _facts.database == DB_NO_ANSWER else
           "the database answers and shows no restore")
    log.info("database mode hold ended: %s; %s %s", why, mode, reason)
    return f"{why}: that hold is ended; "


def _cannot_ask(p: Path) -> bool:
    """A missing driver is not an unfinished restore (D1106): with Enterprise on and no journal, nothing is written
    until the database can be asked."""
    from . import config
    from .enterprise.store import datastore_probe
    return datastore_probe.driver_missing() and not config.files_say_enterprise_off() and not _restore_journal_there(p)


def _establish_locked(p: Path, cur: ModeState, facts: Facts | None, refuse_leftover: bool) -> Outcome:
    from . import config
    if cur.reason == "record_unreadable":
        return Outcome(cur, message=f"the record is damaged or unreadable and was left as it is: {cur.detail}")
    rec = cur.record
    if rec is not None and rec.mode in LEFTOVER_MODES:
        installed = os.path.lexists(config.paths().etc / "enterprise" / "database.xml")
        if refuse_leftover and _is_leftover(rec, installed):
            raise LeftoverRecord(rec.mode)
        return Outcome(cur, message=f"mode {rec.mode} is kept")
    if facts is None:
        return Outcome(cur, message=f"mode {rec.mode if rec else cur.mode} is kept")
    mode, reason = decide_root(facts)
    if mode is None:
        return Outcome(cur, message=f"the mode was not worked out, nothing was written: {facts.unreadable}")
    if rec is not None and rec.mode == mode:
        return Outcome(cur, message=f"mode {mode} is unchanged")
    if rec is None and mode in FILE_MODES and facts.enterprise_installed and _cannot_ask(p):
        return Outcome(cur, message="the database cannot be asked (the PostgreSQL client is missing): nothing was written")
    mode, reason = _restore_holds(p, facts, mode, reason, rec is not None)    # a boot never writes a file mode over a restore (D667)
    new = transition(rec, mode, reason=reason)
    write_record(new, p)
    state = _current(p)
    why = _why(facts)
    log.info("database mode record written: %s (generation %d)%s", mode, new.generation, f"; {why}" if why else "")
    return Outcome(state, written=True, message=f"mode {mode} written (generation {new.generation})"
                                                 + (f"; reason {reason}" if reason else ""))


_asking = False    # set while the held words are worked out, so that a refusal on the way asks nothing again


def action_text(reason: str) -> str:
    """The one action for `reason`; for a held restore only the word that goes on (D667)."""
    global _asking
    if reason != RESTORE_INTERRUPTED or _asking:
        return ACTIONS.get(reason, "")
    _asking = True
    try:
        held = restore_held_text()
    finally:
        _asking = False
    return held.removeprefix(REASONS[reason]).strip() or ACTIONS[reason]


def restore_held_text() -> str:
    """What an update or a removal refuses with while a database restore is unfinished; "" otherwise. It asks the
    record, the restore's files and, where the record does not say, the databases: a question that fails refuses."""
    if windows():
        return ""
    state = read_mode()
    p = record_path()
    traces = state.reason == RESTORE_INTERRUPTED or _restore_journal_there(p)
    unsure = state.record is None and state.reason == "record_unreadable" or state.mode == RECOVERY_REQUIRED
    if not traces and not (unsure and _enterprise_installed()):
        return ""
    try:
        from .enterprise.auth import helper_client
        from .enterprise.store.restore import ask, situation
    except ImportError:     # without the Enterprise packages nothing can be asked
        return f"{REASONS[RESTORE_INTERRUPTED]} {ACTIONS[RESTORE_INTERRUPTED]}" if traces else ""
    if not traces and not helper_client.root_process():    # only root can ask the databases
        return ""
    if not ask.can_ask_here():      # the page's helper: its unit cannot ask the databases
        return ask.held_text(traces)
    if _unasked_end(p, state.record, None, None):    # no restore is there to resume or abandon
        return f"{REASONS[RESTORE_INTERRUPTED]} {ACTIONS['recovery_required']}"
    decision = situation.decide_now()
    if decision.none:
        return ""
    return f"{REASONS[RESTORE_INTERRUPTED]} {situation.advice_of(decision)}"


def _enterprise_installed() -> bool:
    from . import config
    return os.path.lexists(config.paths().etc / "enterprise" / "database.xml")


def _restore_journal_there(p: Path) -> bool:
    """Whether a database restore's journal, sound or damaged, is beside the record at `p`."""
    return any(os.path.lexists(p.parent / name) for name in (_RESTORE_JOURNAL_NAME, _RESTORE_FILES_NAME))


def revalidate_blocker(facts: Facts, mode: str | None) -> str:
    """Why `revalidate` must not write `mode` from `facts` ("" when it may). Only a file mode is written, and with
    Enterprise installed only when the database answered that it holds no cutover row: "does not answer" lets the boot
    go on as LEGACY_SPLIT, but it is never enough to leave RECOVERY_REQUIRED."""
    if mode is None:
        return f"the facts cannot be read: {facts.unreadable}"
    if mode not in FILE_MODES:
        return f"the root rules still give {mode}: {_why(facts)}"
    if facts.enterprise_installed and facts.database != DB_NO_ROW:
        return f"the database must answer to re-validate ({_why(facts) or facts.database})"
    return ""


def revalidate(*, path: Path | None = None, probe: Callable[[Path], tuple[str, str]] | None = None,
               roots: Iterable[Path] | None = None) -> Outcome:
    """`spoolwarden datastore revalidate`: the explicit root command that leaves RECOVERY_REQUIRED.
    It reads the facts again for a RECOVERY_REQUIRED record (a valid one, or a damaged or unreadable file) and,
    under the record lock, writes the mode the root rules now give: HOME or LEGACY_SPLIT only, never MIGRATING or
    ENTERPRISE_PG. The one other thing it writes is what ends a `_held_unasked` hold (_release_unasked). It refuses (DatastoreRefused) while the rules still give RECOVERY_REQUIRED (a seal, a cutover row,
    an unreadable cutover table), when the facts cannot be read, and for any other mode."""
    if windows():
        return Outcome(_WINDOWS_STATE, message="Windows: HOME is fixed in code")
    p = Path(path) if path is not None else record_path()
    before = _current(p)
    if before.reason == "record_missing":
        raise DatastoreRefused("record_missing", "there is no record to re-validate", mode=before.mode)
    if before.mode != RECOVERY_REQUIRED:
        raise DatastoreRefused("recovery_required", f"the record says {before.mode}; only RECOVERY_REQUIRED is "
                               "re-validated", mode=before.mode)
    ended = _release_unasked(p, probe, roots)
    if ended:
        now = _current(p)
        return Outcome(now, written=True, message=f"{ended}mode {now.mode} written (generation {now.record.generation})"
                                                   + (f"; reason {now.reason}" if now.reason else ""))
    if _restore_journal_there(p) or before.reason == RESTORE_INTERRUPTED:
        raise DatastoreRefused(RESTORE_INTERRUPTED, "a database restore is unfinished", mode=before.mode)
    if before.record is not None and before.record.reason == "migration_interrupted":
        raise DatastoreRefused("migration_interrupted", "a migration stopped past the point of no return; this record "
                               "is left for the migration's recovery", mode=before.mode, action=before.action)
    if before.record is not None and before.record.reason == "stale_dataset":
        raise DatastoreRefused("stale_dataset", "only a confirmed re-bind leaves this record", mode=before.mode,
                               action=RECORD_ACTIONS["stale_dataset"])
    facts = gather_facts(probe=probe, roots=roots)
    mode, reason = decide_root(facts)
    blocker = revalidate_blocker(facts, mode)
    if blocker:
        raise DatastoreRefused(reason or "recovery_required", blocker, mode=before.mode,
                               action=RECORD_ACTIONS.get(reason) or action_text(reason or "recovery_required"))
    ensure_folder(p.parent)
    with _record_lock_at(p):
        cur = _current(p)
        if (cur.record, cur.reason) != (before.record, before.reason):
            raise DatastoreRefused("recovery_required", "the record changed meanwhile; nothing was written; run "
                                   "revalidate again", mode=cur.mode)
        new = transition(cur.record, mode)
        write_record(new, p)
    log.info("database mode re-validated: %s (generation %d); %s", mode, new.generation, _why(facts))
    return Outcome(_current(p), written=True, message=f"mode {mode} written (generation {new.generation})")


@contextlib.contextmanager
def _record_lock_at(p: Path) -> Iterator[None]:
    """record_lock for a record at `p` (the lock sits beside the record it guards)."""
    if p == record_path():
        with record_lock():
            yield
        return
    import fcntl
    fd = _open_lock_file(p.parent / RECORD_LOCK_NAME)
    try:
        deadline = time.monotonic() + RECORD_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RecordWriteError(errno.EAGAIN, "another record writer holds the record lock",
                                           str(p.parent / RECORD_LOCK_NAME)) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def is_leftover_record(rec: Record | None) -> bool:
    """`rec` is a record left by an earlier installation (what `datastore clear` removes): _is_leftover with this
    installation's database.xml."""
    from . import config
    if rec is None:
        return False
    return _is_leftover(rec, os.path.lexists(config.paths().etc / "enterprise" / "database.xml"))


def clear_leftover(*, path: Path | None = None) -> Record | None:
    """Remove a leftover record (_is_leftover: LEFTOVER_MODES with Enterprise not installed, never a sealed_source
    record) after the owner confirmed: the
    root command of the lifecycle refusal. Returns the record removed; refuses anything else."""
    from . import config
    p = Path(path) if path is not None else record_path()
    with _record_lock_at(p):
        cur = _current(p)
        rec = cur.record
        if rec is None or rec.mode not in LEFTOVER_MODES:
            raise DatastoreRefused("recovery_required", "only a leftover ENTERPRISE_PG, MIGRATING or "
                                   "RECOVERY_REQUIRED record is cleared here", mode=cur.mode)
        installed = os.path.lexists(config.paths().etc / "enterprise" / "database.xml")
        if installed:
            raise DatastoreRefused("recovery_required", "Enterprise is installed: this record is not a leftover",
                                   mode=rec.mode)
        if not _is_leftover(rec, installed):
            if rec.reason == RESTORE_INTERRUPTED:
                raise DatastoreRefused(rec.reason, mode=rec.mode)
            raise DatastoreRefused("sealed_source", "this record was written for a seal on this machine, not left by "
                                   "an earlier installation; `sudo spoolwarden datastore verify` lists the seals",
                                   mode=rec.mode)
        os.unlink(p)
        from . import datastore_status, safe_fs
        datastore_status.forget(p)      # the earlier installation's conversion is no status of this one
        safe_fs.fsync_dir(p.parent)
        _cache.pop(str(p), None)
        if p == record_path():
            _follow_mode(HOME)          # no record: the database holds nothing here
        return rec


# ---- the transition lock ----

@dataclass
class TransitionLock:
    """The held transition lock. `inherited`: received from the root parent that took it."""

    fd: int                                     # the open, locked descriptor
    inherited: bool = False                     # True when a named root parent handed it down

    def child_args(self) -> tuple[dict[str, str], tuple[int, ...]]:
        """(env, pass_fds) for a NAMED root child that should act under this lock: subprocess.run(..., env=env,
        pass_fds=fds). Every other child gets neither: the descriptor is not inheritable, and subprocess closes it."""
        return {**os.environ, TRANSITION_FD_ENV: str(self.fd)}, (self.fd,)

    def shell_close(self) -> str:
        """The redirection that closes the descriptor for a shell child that must not hold it (`{fd}>&-`)."""
        return f"{self.fd}>&-"

    def release(self) -> None:
        if self.fd >= 0:
            if not (self.inherited and _KEEP_HANDED):
                os.close(self.fd)
            self.fd = -1


_KEEP_HANDED = False    # True inside keeping_handed_lock: letting a handed-down lock go leaves its descriptor open


@contextlib.contextmanager
def keeping_handed_lock() -> Iterator[None]:
    """For a step of a run that another step follows (`modules apply` migrates, then applies): a lock the parent handed
    down can be taken again afterwards. A lock this process took itself is released as always."""
    global _KEEP_HANDED
    before, _KEEP_HANDED = _KEEP_HANDED, True
    try:
        yield
    finally:
        _KEEP_HANDED = before


def _inherited_lock() -> TransitionLock | None:
    """The descriptor a root parent handed down, when it is the transition lock file and now holds the lock."""
    raw = os.environ.get(TRANSITION_FD_ENV, "")
    if not raw:
        return None
    import fcntl
    try:
        fd = int(raw)
        got = os.fstat(fd)
        want = os.stat(transition_lock_path(), follow_symlinks=False)
    except (ValueError, OSError):
        return None
    if (got.st_dev, got.st_ino) != (want.st_dev, want.st_ino) or not stat.S_ISREG(got.st_mode):
        return None
    if _uid() == 0 and got.st_uid != 0:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)     # succeeds on the parent's open file; fails if another holds it
    except OSError:
        return None
    os.set_inheritable(fd, False)
    return TransitionLock(fd, inherited=True)


def take_transition_lock() -> TransitionLock:
    """The transition lock, taken without waiting. A named root child uses the descriptor its parent
    handed down (TRANSITION_FD_ENV) after checking that it is the lock file and holds the lock; anyone else opens
    the file and takes it. TransitionBusy when another process holds it."""
    if windows():
        raise DatastoreRefused("recovery_required", "the Windows Hub has no mode transitions", mode=HOME)
    inherited = _inherited_lock()
    if inherited is not None:
        return inherited
    import fcntl
    ensure_folder()
    fd = _open_lock_file(transition_lock_path())
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise TransitionBusy() from None
    except BaseException:
        os.close(fd)
        raise
    return TransitionLock(fd)


@contextlib.contextmanager
def transition_lock() -> Iterator[TransitionLock]:
    """take_transition_lock as a context; released on exit (an inherited one is closed in this process only)."""
    lock = take_transition_lock()
    try:
        yield lock
    finally:
        lock.release()


def apply_transition_lock(path: Path | None = None) -> TransitionLock:
    """The transition lock for `modules apply` and the updater: the one a named root parent handed down, or
    taken without waiting; refused (DatastoreRefused, reason migrating) while the record says MIGRATING. `path` is
    the executor's `root=` record (tests): the lock beside it, never inherited. The caller releases it."""
    p = Path(path) if path is not None else record_path()
    ensure_folder(p.parent)
    lock = take_transition_lock() if p == record_path() else _take_lock_at(p)
    cur = _current(p)
    if cur.mode == MIGRATING and not is_leftover_record(cur.record):   # a leftover gets the record step's refusal
        lock.release()
        raise DatastoreRefused("migrating", "a database migration has the installation; nothing was changed",
                               mode=MIGRATING)
    return lock


# ---- the freeze ----

def freeze_units() -> tuple[str, ...]:
    """The units the freeze stops, its own list (not the updater's, which leaves out both inventory units): the
    writer services, every timer and path unit the apply step installs, and the setup socket."""
    from . import hostlayout as h
    return (h.HUB_UNIT, h.WEB_UNIT, h.INVENTORY_UNIT, h.MOONRAKER_INVENTORY_UNIT, h.STATION_UNIT,
            h.BACKUP_TIMER, h.DB_MAINT_TIMER, h.EGRESS_TIMER, h.LDAP_SYNC_TIMER, h.LIBRARY_TIMER, h.UPDATE_TIMER,
            h.ARCHIVE_EXPIRE_TIMER,
            h.BUILD_PATH, h.STATION_PAIR_PATH, h.STATION_OTA_PATH, h.SETUP_SOCKET_UNIT)


def stop_units(units: Iterable[str], run: Callable[[list[str]], None],
               is_active: Callable[[str], bool]) -> list[str]:
    """Stop each unit (step 3) and return those still active afterwards (empty: all are inactive)."""
    names = list(units)
    for u in names:
        run(["systemctl", "stop", u])
    return [u for u in names if is_active(u)]


def open_handles_inside(folders: Iterable[Path], proc_root: Path = Path("/proc")) -> list[tuple[int, str]]:
    """Step 5: (pid, path) of every open descriptor of another process that points inside one of `folders` (by
    folder, so a temporary file before a rename is caught). Processes that vanish while scanned are skipped."""
    tops = [os.path.realpath(f) for f in folders]
    hits: list[tuple[int, str]] = []
    me = os.getpid()
    try:
        pids = [int(n) for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return hits
    for pid in pids:
        if pid == me:
            continue
        fd_dir = Path(proc_root) / str(pid) / "fd"
        try:
            names = os.listdir(fd_dir)
        except OSError:
            continue
        for n in names:
            try:
                target = os.readlink(fd_dir / n)
            except OSError:
                continue
            if any(target == t or target.startswith(t.rstrip("/") + "/") for t in tops):
                hits.append((pid, target))
    return hits


def enter_migrating(lock: TransitionLock, *, path: Path | None = None, resume_of: str = "") -> Record:
    """Freeze step 2, for the migration tool only: under the held transition lock, write MIGRATING with the
    current mode as the earlier mode. Only the conversion's freeze calls it. `resume_of` is the earlier mode a resumed
    run had: it alone leaves the RECOVERY_REQUIRED that an interrupted conversion was given."""
    if lock.fd < 0:
        raise TransitionBusy("the transition lock is not held")
    p = Path(path) if path is not None else record_path()
    with _record_lock_at(p):
        cur = _current(p)
        rec = cur.record
        if resume_of == LEGACY_SPLIT and _interrupted(rec):
            earlier = resume_of
        elif rec is None or rec.mode not in (HOME, LEGACY_SPLIT, ENTERPRISE_PG):
            raise cur.refusal() if not cur.ok else DatastoreRefused("migrating", "already migrating", mode=cur.mode)
        else:
            earlier = rec.mode
        new = transition(rec, MIGRATING, earlier_mode=earlier)
        write_record(new, p)
        return new


def _interrupted(rec: Record | None) -> bool:
    """A RECOVERY_REQUIRED record that an interrupted conversion was given."""
    return rec is not None and rec.mode == RECOVERY_REQUIRED and rec.reason == "migration_interrupted"


def leave_migrating(lock: TransitionLock, *, path: Path | None = None, abandoned: str = "") -> Record:
    """Undo a freeze that changed no data: back to the earlier mode, under the held transition lock. A record that
    never reached MIGRATING is left as it is. `abandoned` is the earlier mode of a run being abandoned: with it an
    interrupted conversion's RECOVERY_REQUIRED is left too."""
    if lock.fd < 0:
        raise TransitionBusy("the transition lock is not held")
    p = Path(path) if path is not None else record_path()
    with _record_lock_at(p):
        rec = _current(p).record
        if rec is None:
            raise DatastoreRefused("migrating", "no migration to leave", mode=_current(p).mode)
        if abandoned == LEGACY_SPLIT and _interrupted(rec):
            new = transition(rec, abandoned)
        elif rec.mode != MIGRATING:
            return rec
        else:
            new = transition(rec, rec.earlier_mode, earlier_mode="")
        write_record(new, p)
        return new


# ---- check-start ----

def past_point_of_no_return(rec: Record, probe: Callable[[Path], tuple[str, str]] | None = None) -> bool | None:
    """Whether the boot check must not give an interrupted conversion's earlier mode back: the database holds the
    cutover row (the point of no return, TF-24), cannot be asked, or a source changed after its snapshot. Without a
    conversion's run file nothing was converted."""
    from .enterprise.store import conversion_recovery
    return conversion_recovery.stays_frozen(probe)


def check_start(*, path: Path | None = None, probe: Callable[[Path], tuple[str, str]] | None = None,
                roots: Iterable[Path] | None = None) -> tuple[int, str]:
    """The boot oneshot's work (`spoolwarden datastore check-start`). Returns (exit status, one line); the status is
    always 0, the boot is never failed: on any error of its own the record is left as it is and the error logged.

    - an unfinished Enterprise removal comes first, before any record is written: finished, undone, set aside or
      reported (enterprise_removal.resolve), under the transition lock. It never keeps the MIGRATING recovery back.
    - MIGRATING: take the transition lock without waiting; when it is free (the migration tool is gone), go back to
      the earlier mode, or to RECOVERY_REQUIRED when data was touched past the point of no return. When it is held,
      leave the record.
    - otherwise: the shared root function with the recompute (absent -> the root rules; HOME/LEGACY_SPLIT -> the
      rules' mode)."""
    try:
        if windows():
            return 0, "Windows: HOME is fixed in code"
        from . import demo
        if demo.is_on():
            return 0, "the demo is on: the installation's mode is not checked or written during the demo"
        p = Path(path) if path is not None else record_path()
        removal = ""    # what was done about an unfinished Enterprise removal
        journal = p.parent / _REMOVE_JOURNAL_NAME
        if os.path.lexists(journal):
            from . import enterprise_removal
            try:
                lock = take_transition_lock() if path is None else _take_lock_at(p)
            except TransitionBusy:
                return 0, "an Enterprise removal holds the transition lock; the record is left as it is"
            try:
                may_write, note = enterprise_removal.resolve(p, journal)
            finally:
                lock.release()
            if not may_write:
                log.warning("datastore check-start: %s", note)
                if _current(p).mode != MIGRATING:
                    return 0, note
            removal = f"{note}; "
        cur = _current(p)
        if cur.mode == RECOVERY_REQUIRED and cur.reason == "migration_interrupted" and cur.record is not None:
            with _record_lock_at(p):        # the noted advice is worked out again: a source may have been put back
                again = _current(p)
                if again.record == cur.record:
                    _note_way_out(p, again.record.generation, probe)
        if cur.mode == MIGRATING and cur.record is not None:
            try:
                lock = take_transition_lock() if path is None else _take_lock_at(p)
            except TransitionBusy:
                return 0, f"{removal}MIGRATING: the migration holds the transition lock; the record is left as it is"
            try:
                with _record_lock_at(p):
                    again = _current(p)
                    rec = again.record
                    if rec is None or rec.mode != MIGRATING:
                        return 0, f"{removal}the record changed meanwhile ({again.mode}); left as it is"
                    frozen = past_point_of_no_return(rec) if probe is None else past_point_of_no_return(rec, probe)
                    if frozen is None:
                        return 0, f"{removal}MIGRATING: no run file and the database does not answer; the record is left as it is"
                    back = RECOVERY_REQUIRED if frozen else rec.earlier_mode
                    why = "migration_interrupted" if back == RECOVERY_REQUIRED else ""    # revalidate refuses it
                    new = transition(rec, back, reason=why)
                    if why:
                        _note_way_out(p, new.generation, probe)
                    write_record(new, p)
                    return 0, f"{removal}MIGRATING with no migration running: mode {back} restored"
            finally:
                lock.release()
        removal += _release_unasked(p, probe, roots)
        out = establish(recompute=True, path=path, probe=probe, roots=roots, refuse_leftover=False)
        left = switch_on_refusal() if path is None else None    # a switch-on that a reset cut
        if left is not None and left.reason == "enterprise_unfinished":
            from . import config
            answer, _ = (probe or probe_database)(config.paths().etc / "enterprise" / "database.xml")
            answered = answer == DB_ROW or (answer == DB_NO_ROW and out.state.mode == LEGACY_SPLIT)
            if answered and settle_switch_on():
                removal += "Enterprise had been switched on: the mark of the switch is removed; "
        if out.state.reason == RESTORE_INTERRUPTED or _restore_journal_there(p):
            return 0, f"{removal}{out.message}; {restore_held_text()}" + _restore_leftovers()
        return 0, removal + out.message + _restore_leftovers()
    except Exception as e:  # noqa: BLE001 - the boot is never failed by this check
        log.error("datastore check-start: %s: %s", type(e).__name__, e)
        return 0, f"check-start did not finish ({type(e).__name__}: {e}); the record was left as it is"


def _restore_leftovers() -> str:
    """What check-start adds about the work folders killed database restores left; never a failure."""
    try:
        from .enterprise.store.restore import leftovers
        leftovers.drop_uploads()     # at a start: the copy a killed restore's upload left
        found = leftovers.notice()
    except Exception as e:  # noqa: BLE001 - a Hub without the Enterprise packages, or a folder that cannot be read
        log.debug("datastore check-start: restore leftovers not looked for: %s", e)
        return ""
    return f"; {found}" if found else ""


def _take_lock_at(p: Path) -> TransitionLock:
    """take_transition_lock for a record at `p` (the executor's root= in tests)."""
    import fcntl
    fd = _open_lock_file(p.parent / TRANSITION_LOCK_NAME)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise TransitionBusy() from None
    return TransitionLock(fd)


# ---- verify (the root CLI) ----

def _fact_lines(facts: Facts) -> list[str]:
    lines = ["seals: " + (", ".join(map(str, facts.seals)) if facts.seals else "none")]
    if facts.unreadable:
        lines.append(f"facts not readable: {facts.unreadable}")
        return lines
    if facts.seals:
        return lines
    lines.append(f"Enterprise installed (database.xml): {'yes' if facts.enterprise_installed else 'no'}")
    if facts.enterprise_installed:
        lines.append(f"database: {facts.database}" + (f" ({'; '.join(facts.notes)})" if facts.notes else ""))
    return lines


def verify(*, path: Path | None = None, probe: Callable[[Path], tuple[str, str]] | None = None,
           roots: Iterable[Path] | None = None) -> tuple[bool, list[str]]:
    """Read-only check for `spoolwarden datastore verify`: the record, and for every record that is not MIGRATING or
    ENTERPRISE_PG (absent, damaged, HOME, LEGACY_SPLIT, RECOVERY_REQUIRED) the facts root reads now and the mode its
    rules give, with the one command that helps. Writes nothing. Returns (consistent, lines)."""
    if windows():
        return True, ["mode: HOME (the Windows Hub: fixed in code)"]
    p = Path(path) if path is not None else record_path()
    cur = _current(p)
    lines = [f"record: {p}", f"mode: {cur.mode}"]
    ok = cur.ok
    if cur.record is not None:
        r = cur.record
        lines.append(f"generation: {r.generation}")
        if r.earlier_mode:
            lines.append(f"earlier mode: {r.earlier_mode}")
        if r.changed_at:
            lines.append(f"last transition: {r.changed_at}{' (release ' + r.release + ')' if r.release else ''}")
    if cur.reason:
        from . import datastore_status      # it imports this module
        sentence, way = datastore_status.stopped_move(cur.reason) or (REASONS.get(cur.reason, ""), cur.action)
        lines += [f"reason: {cur.reason}: {sentence}", f"detail: {cur.detail}"]
    if cur.mode in (MIGRATING, ENTERPRISE_PG):
        if cur.reason:
            lines.append(f"fix: {way}")
        held = restore_held_text() if p == record_path() else ""    # the record stays while a restore is unfinished
        if held:
            lines.append(f"restore: {held}")
            ok = False
        elif cur.mode == ENTERPRISE_PG and not cur.reason and p == record_path():
            said = _binding_lines(cur)
            lines += said
            ok = ok and not any(line.startswith("fix:") for line in said)
        return ok, lines
    facts = gather_facts(probe=probe, roots=roots)
    want, why = decide_root(facts)
    lines += _fact_lines(facts)
    if want is None:
        lines.append("fix: make the settings readable by root, then run this again")
        return False, lines
    lines.append(f"the root rules give {want}" + (f" ({why})" if why else ""))
    if cur.mode == RECOVERY_REQUIRED and cur.reason != "record_missing":
        blocker = revalidate_blocker(facts, want)
        if p == record_path() and _unasked_end(p, cur.record, probe, roots):
            lines.append("fix: sudo spoolwarden datastore revalidate")
        elif _restore_journal_there(p) or cur.reason == RESTORE_INTERRUPTED:
            lines.append(f"fix: {action_text(RESTORE_INTERRUPTED)}")
        elif cur.reason in ("migration_interrupted", "stale_dataset"):
            lines.append(f"fix: {cur.action}")
        elif not blocker:
            lines.append("fix: sudo spoolwarden datastore revalidate")
        elif want in FILE_MODES:
            lines.append(f"revalidate refuses: {blocker}; fix: make the database answer, then run this again")
        else:
            lines.append(f"fix: {RECORD_ACTIONS.get(why) or ACTIONS.get(why, ACTIONS['recovery_required'])}")
        return False, lines
    if want != cur.mode:
        lines.append("fix: sudo spoolwarden modules apply (or restart spoolwarden-datastore-check)")
        ok = False
    return ok, lines


_BINDING_SAID = {       # why the database is not the record's -> (what `datastore verify` found, the way on)
    "identity_mismatch": ("it is not the one this Hub is bound to",
                          "check which database database.xml names, name this Hub's database there, then run this again"),
    "stale_dataset": ("it is older than the one this Hub last used",
                      "name the newer database in database.xml again; or, when this older one is the intended one, "
                      "sudo spoolwarden datastore rebind"),
    "cutover_unreadable": ("the record of the move cannot be read from it", ACTIONS["cutover_unreadable"]),
    "database_unreachable": ("it does not answer", "make the database answer, then run this again"),
    "login_refused": ("it refuses the Hub's login",
                      "check it with sudo spoolwarden enterprise db status, then run this again"),
}


def _binding_lines(state: ModeState) -> list[str]:
    """`verify` on PostgreSQL asks the database itself: the record alone cannot show a wrong or older one."""
    from . import config
    database_xml = config.paths().etc / "enterprise" / "database.xml"
    if not os.path.lexists(database_xml):
        return []
    from .enterprise.store import datastore_probe   # psycopg lives only under enterprise/store/
    reason = datastore_probe.bound_reason(database_xml, state)
    if not reason:
        return ["database: it answers and is the one this Hub is bound to"]
    found, way = _BINDING_SAID.get(reason, (reason, "sudo spoolwarden datastore show"))
    from . import database_ask                  # it imports this module
    if reason == "database_unreachable" and database_ask.hubs_own_database():
        way = "start the database with sudo spoolwarden enterprise db start, then run this again"
    return [f"database: {found}", f"fix: {way}"]


def show_lines(state: ModeState) -> list[str]:
    """`spoolwarden datastore show`: the mode, and when not healthy the reason and the action."""
    lines = [f"mode: {state.mode}"]
    if state.record is not None:
        lines.append(f"generation: {state.record.generation}")
    if state.reason:
        lines += [f"reason: {state.reason}: {REASONS.get(state.reason, '')}", f"fix: {state.action}"]
    elif state.mode == LEGACY_SPLIT:
        lines.append(f"to do: {SPLIT_ACTION}")
    return lines


if __name__ == "__main__":  # pragma: no cover - `python -m spoolwarden.datastore_mode` prints the mode
    print("\n".join(show_lines(read_mode())))
    sys.exit(0)
