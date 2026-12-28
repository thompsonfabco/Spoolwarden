"""Cross-process admission for maintenance and live print/inventory writers."""
from __future__ import annotations

import hashlib
import logging
import os
import time
import threading
from contextlib import contextmanager

from . import config, datastore_mode, demo, elapsed, moved_store, operational_state, pairing
from .enterprise.store.errors import StoreError
from .enterprise.store.repos import forms

FRESH_SECONDS = 120  # Maximum age of an actual provider state observation for maintenance admission.
WATCHER_GRACE = 3.0  # Seconds a running watcher gets to answer a maintenance request before the printers are asked directly.
CLOCK_STEP = 1.0  # Seconds a receipt's wall time may lie after its age before the Hub's clock counts as set back.
DIRECT_TIMEOUT = 4.0  # Seconds one direct Moonraker job-state query may take.

_SOURCE = {}  # Actual printer job-state field receipts for this running Hub.
_SOURCE_LOCK = threading.Lock()  # Protect source receipt samples across printer listener threads.
_BARRIERS = forms.Records("ops.command_barrier", ("printer_ref",))  # last command of each printer
_REQUEST = forms.Records("ops.printer_maintenance_request", ("singleton",))  # one row: when states were asked for
_PUBLICATION = forms.Records("ops.printer_maintenance_publication", ("singleton",))  # one row: when states were sampled
_STATUS = forms.Records("ops.printer_maintenance_status", ("printer_id",))  # one row for each sampled printer


class WorkBusy(RuntimeError):
    """An active writer, unavailable live source or incompatible target prevents maintenance."""


class PrinterBusy(WorkBusy):
    """A named printer stands in the way; its words say which and what to do, so a caller shows them as they are."""


def _blocked(what: str, printers, ids) -> PrinterBusy:
    """`what`, the printers in the way by name, and the way on; a Klipper one is named although its feature is off."""
    from . import modules

    names = ", ".join(sorted(getattr(printers[pid], "name", "") or str(pid) for pid in ids))
    text = (f"{what}: {names}. Switch it on and let its print end, or it answers too slowly; then try again. A printer no longer used: "
            "sudo spoolwarden printer forget NAME")
    if any(printers[pid].family == "klipper" for pid in ids) and "klipper" not in modules.enabled(config.load()):
        text += " (the Klipper feature is off: switch it on first, or the printer is not listed)"
    return PrinterBusy(text)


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
    if not moved_store.in_database("O28"):
        datastore_mode.guard_store("O28", path.parent)
        datastore_mode.guard_store("O28", path)
    return path


def _ref(pid):
    return hashlib.sha256(pid.encode()).hexdigest()


def _barrier_mark(path):
    """The barrier's time on the clock that no setting moves, beside it: an older Hub reads the barrier as a number."""
    return path.with_name(path.name.removesuffix(".json") + ".mark.json")


def _mark_barrier(pid, path):
    wall = time.time()
    if moved_store.in_database("O28"):
        with moved_store.write() as tx:
            _BARRIERS.put(tx, {"printer_ref": _ref(pid), "wall": wall, "mark": elapsed.seconds()})
        return
    operational_state.write(path, wall)
    mark = _barrier_mark(path)
    _guard_barrier(mark)
    operational_state.write(mark, {"wall": wall, "mark": elapsed.seconds()})


@contextmanager
def command(pid):
    path = _barrier(pid)
    _guard_barrier(path)
    with lease(printer_lock()):
        _guard_barrier(path)
        _mark_barrier(pid, path)
        try:
            yield
        finally:
            # The command may already have reached the printer. Keep its result even if the barrier is now sealed.
            try:
                _guard_barrier(path)
                _mark_barrier(pid, path)
            except datastore_mode.DatastoreRefused as exc:
                logging.getLogger(__name__).warning("Printer command barrier refresh refused: %s", exc.reason)
            except StoreError as exc:       # a database that stopped answering must not replace the command's result
                logging.getLogger(__name__).warning("Printer command barrier was not refreshed: %s", exc)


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


def source(pid, *, marked=False):
    """The last receipt of a printer's job state, {} without one. `observed` is wall time, for other processes. A Hub clock
    set back since moves it along, so the state never looks younger than it is; one set forward leaves it, so a state from
    before a command never looks newer than the command. `marked` adds `mark`, the receipt on the clock that no setting
    moves, which `check_idle` compares with a command's."""
    with _SOURCE_LOCK:
        row = dict(_SOURCE.get(pid, {}))
    if row:
        mark = row.pop("mark")
        due = time.time() - (elapsed.seconds() - mark)
        if row["observed"] - due > CLOCK_STEP:
            row["observed"] = due
        if marked:
            row["mark"] = mark
    return row


def request_path():
    return config.paths().state / "printer-maintenance-request.json"


def _guard_status(path):
    if not moved_store.in_database("O29"):
        datastore_mode.guard_store("O29", path)
    return path


def _read_request():
    if not moved_store.in_database("O29"):
        return operational_state.read(_guard_status(request_path()), 0)
    with moved_store.read() as tx:
        row = _REQUEST.get(tx, True)
    return 0 if row is None else row["requested_at"]


def _write_request(when):
    if not moved_store.in_database("O29"):
        operational_state.write(_guard_status(request_path()), when)
        return
    with moved_store.write() as tx:
        _REQUEST.put(tx, {"singleton": True, "requested_at": when})


def _read_status():
    """The published printer states, as the file holds them."""
    if not moved_store.in_database("O29"):
        return operational_state.read(_guard_status(_live_path()), {})
    with moved_store.read() as tx:
        # The publication first: rows read after it are never older than it.
        publication = _PUBLICATION.get(tx, True)
        rows = _STATUS.rows(tx)
    if publication is None:
        return {}
    state = {key: publication[key] for key in ("sampled", "sampled_mark") if publication[key] is not None}
    state["printers"] = {row["printer_id"]: {key: value for key, value in row.items()
                                             if key != "printer_id" and value is not None} for row in rows}
    return state


def request_time():
    try:
        when = _read_request()
        return when if type(when) in (int, float) and 0 <= time.time()-when <= 20 else 0
    except (ValueError, OSError, StoreError):
        return 0


def refresh(printers):
    if not any(p.configured for p in printers.values()):
        return
    other = [pid for pid, p in printers.items() if p.configured and p.family not in ("bambu", "klipper")]
    if other:
        raise _blocked("The configured printer provider has no verified live job-state source", printers, other)
    started = time.time()
    _guard_status(_live_path())
    _write_request(started)
    begun = time.monotonic()
    until = begun + 18
    asked = False
    while time.monotonic() < until:
        state = _read_status()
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
    silent = [pid for pid, p in printers.items() if p.configured and rows.get(pid, {}).get("observed", 0) < started]
    raise _blocked("A printer did not confirm its current job state during update preflight", printers,
                   silent or [pid for pid, p in printers.items() if p.configured])


def _ask_klipper(printers, started):
    """Read print_stats.state straight from each configured Klipper printer that no watcher has confirmed,
    and publish the receipts the way the watcher would. A printer that does not answer is left unconfirmed
    as a state-less receipt, which `check_idle` refuses."""
    from .bridge.klipper.moonraker import Moonraker, MoonrakerError
    rows = dict(_read_status().get("printers", {}))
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
        rows[pid] = {**source(pid, marked=True), "online": online}
    publish(rows, time.time())


def _live_path():
    return config.paths().state / "printer-maintenance-status.json"


def publish(rows, wall):
    if demo.is_on():
        return
    if not moved_store.in_database("O29"):
        operational_state.write(_guard_status(_live_path()), {"sampled": wall, "sampled_mark": elapsed.seconds(),
                                                              "printers": rows})
        return
    with moved_store.write() as tx:
        # The publication first: its row lock makes a second publisher wait, then replace this whole set.
        _PUBLICATION.put(tx, {"singleton": True, "sampled": wall, "sampled_mark": elapsed.seconds()})
        _STATUS.delete(tx, {})
        for pid, row in rows.items():
            _STATUS.add(tx, {"printer_id": pid, **{key: row.get(key)
                                                   for key in ("family", "state", "online", "observed", "mark")}})


def _is_time(value):
    return type(value) in (int, float)


def _fresh(now, mark, row_wall, row_mark, limit):
    """Within `limit` seconds on the date and time and, when the row has one, on the clock that no setting moves."""
    return 0 <= now-row_wall <= limit and (not _is_time(row_mark) or 0 <= mark-row_mark <= limit)


def _after_command(row, pid, mark):
    """Whether the state came after the printer's last command. On the clock that no setting moves when both have a
    time on it from this run of the computer (a setting of the date and time between them changes nothing then), else on
    the date and time."""
    if moved_store.in_database("O28"):
        with moved_store.read() as tx:
            stored = _BARRIERS.get(tx, _ref(pid))
        barrier = 0 if stored is None else stored["wall"]
        marked = {} if stored is None else {"wall": stored["wall"], "mark": stored["mark"]}
    else:
        path = _barrier(pid)
        barrier = operational_state.read(_guard_barrier(path), 0)
        marked = operational_state.read(_guard_barrier(_barrier_mark(path)), {})
    if (isinstance(marked, dict) and marked.get("wall") == barrier and _is_time(marked.get("mark"))
            and _is_time(row.get("mark")) and marked["mark"] <= mark):
        return row["mark"] > marked["mark"]
    return row.get("observed", 0) > barrier


def check_idle(printers, *, now=None):
    expected = {pid: p.family for pid, p in printers.items() if p.configured}
    if not expected:
        return
    now = time.time() if now is None else now
    mark = elapsed.seconds()
    state = _read_status()
    if not _fresh(now, mark, state.get("sampled", 0), state.get("sampled_mark"), 15):
        raise WorkBusy("Fresh printer connection status is unavailable")
    rows = state.get("printers", {})
    blocking = []
    for pid, family in expected.items():
        row = rows.get(pid, {})
        if (row.get("family") != family or row.get("online") is not True
                or row.get("state") not in ("IDLE", "FINISH", "FAILED")
                or not _fresh(now, mark, row.get("observed", 0), row.get("mark"), FRESH_SECONDS)
                or not _after_command(row, pid, mark)):
            blocking.append(pid)
    if blocking:
        raise _blocked("A configured printer is active or has unknown job status", printers, blocking)
