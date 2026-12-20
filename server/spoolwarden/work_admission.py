"""Cross-process admission for maintenance and live print/inventory writers."""
from __future__ import annotations

import hashlib
import logging
import os
import time
import threading
from contextlib import contextmanager

from . import config, datastore_mode, demo, elapsed, operational_state, pairing

FRESH_SECONDS = 120  # Maximum age of an actual provider state observation for maintenance admission.
WATCHER_GRACE = 3.0  # Seconds a running watcher gets to answer a maintenance request before the printers are asked directly.
CLOCK_STEP = 1.0  # Seconds a receipt's wall time may lie after its age before the Hub's clock counts as set back.
DIRECT_TIMEOUT = 4.0  # Seconds one direct Moonraker job-state query may take.

_SOURCE = {}  # Actual printer job-state field receipts for this running Hub.
_SOURCE_LOCK = threading.Lock()  # Protect source receipt samples across printer listener threads.


class WorkBusy(RuntimeError):
    """An active writer, unavailable live source or incompatible target prevents maintenance."""


def printer_lock():
    return demo.where(config.paths().state / "printer-work.lock", "printer-work.lock")


def inventory_lock(db):
    return db.with_name(db.name + ".admission-lock")


def acquire(path, exclusive):
    pairing.make_state_dir(path.parent)
    if path.name.endswith(".admission-lock") and os.name != "nt":
        # Both native API variants run as the database owner, separately from the Hub service account.
        from . import safe_fs
        if safe_fs.supported() and getattr(os, "geteuid", lambda: -1)() == 0:
            dfd = safe_fs.open_dir_of(path.parent)
            try:
                fd = safe_fs.open_file(dfd, path.name, os.O_RDWR | os.O_CREAT, 0o600, where=path)
                owner = os.fstat(dfd)
                os.fchown(fd, owner.st_uid, owner.st_gid)
            finally:
                os.close(dfd)
        else:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fh = os.fdopen(fd, "r+b")
    else:
        fh = pairing.open_lock(path)
    try:
        if os.name == "nt":
            import ctypes
            import msvcrt
            from ctypes import wintypes
            # OVERLAPPED is zero-initialized; synchronous file handle, nonblocking 1-byte region at offset zero.
            overlap = ctypes.create_string_buffer(32)
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(fh.fileno()))
            flags = 1 | (2 if exclusive else 0)
            if not ctypes.windll.kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlap)):
                raise WorkBusy("Work admission is occupied")
        else:
            import fcntl
            try:
                fcntl.flock(fh, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WorkBusy("Work admission is occupied") from None
        return fh
    except BaseException:
        fh.close()
        raise


@contextmanager
def lease(path, exclusive=False):
    handle = acquire(path, exclusive)
    try:
        yield
    finally:
        handle.close()


def _barrier(pid):
    name = "command-" + hashlib.sha256(pid.encode()).hexdigest() + ".json"
    return demo.where(config.paths().state / "work-admission" / name, "work-admission/" + name)


def _guard_barrier(path):
    datastore_mode.guard_store("O28", path.parent)
    datastore_mode.guard_store("O28", path)
    return path


@contextmanager
def command(pid):
    path = _barrier(pid)
    _guard_barrier(path)
    with lease(printer_lock()):
        _guard_barrier(path)
        operational_state.write(path, time.time())
        try:
            yield
        finally:
            # The command may already have reached the printer. Keep its result even if the barrier is now sealed.
            try:
                _guard_barrier(path)
                operational_state.write(path, time.time())
            except datastore_mode.DatastoreRefused as exc:
                logging.getLogger(__name__).warning("Printer command barrier refresh refused: %s", exc.reason)


def observe(pid, family, raw):
    now, mark = time.time(), elapsed.seconds()
    states = {"standby": "IDLE", "complete": "FINISH", "cancelled": "FAILED", "error": "FAILED",
              "printing": "RUNNING", "paused": "PAUSE"} if family == "klipper" else {
                  state: state for state in ("IDLE", "FINISH", "FAILED", "RUNNING", "PAUSE")}
    with _SOURCE_LOCK:
        if len(_SOURCE) >= 256 and pid not in _SOURCE:
            oldest = min(_SOURCE, key=lambda key: _SOURCE[key]["mark"])
            del _SOURCE[oldest]
        _SOURCE[pid] = {"family": family, "observed": now, "mark": mark,
                        "state": states.get(raw) if isinstance(raw, str) else None}


def source(pid):
    """The last receipt of a printer's job state, {} without one. `observed` is wall time, for other processes. A Hub clock
    set back since moves it along, so the state never looks younger than it is; one set forward leaves it, so a state from
    before a command never looks newer than the command."""
    with _SOURCE_LOCK:
        row = dict(_SOURCE.get(pid, {}))
    if row:
        due = time.time() - (elapsed.seconds() - row.pop("mark"))
        if row["observed"] - due > CLOCK_STEP:
            row["observed"] = due
    return row


def request_path():
    return config.paths().state / "printer-maintenance-request.json"


def _guard_status(path):
    datastore_mode.guard_store("O29", path)
    return path


def request_time():
    try:
        when = operational_state.read(_guard_status(request_path()), 0)
        return when if type(when) in (int, float) and 0 <= time.time()-when <= 20 else 0
    except (ValueError, OSError):
        return 0


def refresh(printers):
    if not any(p.configured for p in printers.values()):
        return
    if any(p.configured and p.family not in ("bambu", "klipper") for p in printers.values()):
        raise WorkBusy("The configured printer provider has no verified live job-state source")
    started = time.time()
    _guard_status(_live_path())
    operational_state.write(_guard_status(request_path()), started)
    begun = time.monotonic()
    until = begun + 18
    asked = False
    while time.monotonic() < until:
        state = operational_state.read(_guard_status(_live_path()), {})
        rows = state.get("printers", {})
        if state.get("sampled", 0) >= started and all(rows.get(pid, {}).get("observed", 0) >= started
                                                      for pid, p in printers.items() if p.configured):
            return
        if not asked and time.monotonic() - begun >= WATCHER_GRACE:
            # No watcher answered (it is stopped during an update): ask each Klipper printer itself.
            asked = True
            _ask_klipper(printers, started)
            continue
        time.sleep(.25)
    raise WorkBusy("A printer did not confirm its current job state during update preflight")


def _ask_klipper(printers, started):
    """Read print_stats.state straight from each configured Klipper printer that no watcher has confirmed,
    and publish the receipts the way the watcher would. A printer that does not answer is left unconfirmed
    as a state-less receipt, which `check_idle` refuses."""
    from .bridge.klipper.moonraker import Moonraker, MoonrakerError
    rows = dict(operational_state.read(_guard_status(_live_path()), {}).get("printers", {}))
    for pid, p in printers.items():
        if not p.configured or p.family != "klipper" or rows.get(pid, {}).get("observed", 0) >= started:
            continue
        online = True
        try:
            report = Moonraker(p.host, p.port, api_key=p.api_key, timeout=DIRECT_TIMEOUT).query({"print_stats": ["state"]})
            observe(pid, "klipper", (report.get("print_stats") or {}).get("state"))
        except (MoonrakerError, OSError, ValueError, TypeError, AttributeError):
            online = False
            observe(pid, "klipper", None)
        rows[pid] = {**source(pid), "online": online}
    publish(rows, time.time())


def _live_path():
    return config.paths().state / "printer-maintenance-status.json"


def publish(rows, wall):
    if not demo.is_on():
        operational_state.write(_guard_status(_live_path()), {"sampled": wall, "printers": rows})


def check_idle(printers, *, now=None):
    expected = {pid: p.family for pid, p in printers.items() if p.configured}
    if not expected:
        return
    now = time.time() if now is None else now
    state = operational_state.read(_guard_status(_live_path()), {})
    if not 0 <= now-state.get("sampled", 0) <= 15:
        raise WorkBusy("Fresh printer connection status is unavailable")
    rows = state.get("printers", {})
    for pid, family in expected.items():
        row = rows.get(pid, {})
        if (row.get("family") != family or row.get("online") is not True
                or row.get("state") not in ("IDLE", "FINISH", "FAILED")
                or not 0 <= now-row.get("observed", 0) <= FRESH_SECONDS
                or row.get("observed", 0) <= operational_state.read(_guard_barrier(_barrier(pid)), 0)):
            raise WorkBusy("A configured printer is active or has unknown job status")
