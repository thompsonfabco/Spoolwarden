"""Slot mapping: the slot test (`slottest.run`) then the calibration job (`calib3mf.run`) as one job per printer.

`Mapper.start(serial)` runs it on a background thread (the API), `Mapper.run(serial, on_step)` in the caller's
thread (the CLI). One writer per printer: a mapping job holds the printer for the whole job and a load holds it
for its write phase (`load_guard`), each refusing at once while the other holds it (`AlreadyRunning`, or
`LoadRunning` for a mapping refused by a load), in this process (`_WRITERS`) and across processes on Linux
(`mapping.lock`: loads LOCK_SH, mapping LOCK_EX, both non-blocking). A job is refused before anything is touched
unless the printer is in the registry (`UnknownPrinter`), its leaf matches the pin (state `cert_changed` ->
`CertChanged`), connected (`PrinterOffline`) and idle (`PrinterBusy`). `in_progress(serial)` says whether a job
runs for that printer in this or another process (the API refuses loading and unloading meanwhile).

Interruptions never leave a test colour silently: `abort(serial)` (the CLI on SIGINT / SIGTERM / SIGHUP) and
`shutdown()` (the service, before its printer connections close) stop the job cooperatively, and the slot test /
calibration restore every slot before the job ends `failed`; a KeyboardInterrupt still restores first. For a
process killed outright, the slot snapshot on disk (`snapshot`, saved before the first write, deleted after a
confirmed restore) is restored at the next job's start (the job is refused unless that restore is confirmed) and
by the service at start (`recover_pending`) once the printer is connected and idle; a calibration snapshot also
gets the killed job's file deleted from the printer then (best effort). `abort` takes no lock, so a signal
handler may call it at any moment.

Outcome (a job that ends `failed` never leaves a trusted map):
  - slot test could not put every slot back -> `failed`, problems name each slot, no calibration; the saved
    slot map keeps its slots but is downgraded to `calibrated: false, observe: true` (a slot may still hold a
    test colour, so what the map says can no longer be trusted); also `failed` when no slot was confirmed
    (offline, busy, Developer Mode ...) or the job broke, again with the saved map downgraded;
  - calibration consistent -> SlotMap of the confirmed slots and the empty ones (the slot test writes nothing to an
    empty slot, `SlotTestResult.empty`: its address is the report's), global ids from the calibration's decoding (a
    slot the calibration left out, an empty one or an external holder, takes the proven scheme's number: an external
    holder its own id), `calibrated: true, observe: false`;
  - calibration inconsistent or refused -> the same slots, default global ids, `calibrated: false, observe:
    true` (filament use is only logged), the reason in problems;
  - a calibration that left something changed (`CalibResult.restored` false: a filament left loaded in the
    toolhead; the calibration writes no slot, so a slot changed meanwhile is only reported) -> `failed`, the map saved
    with `calibrated: false, observe: true` even when the decoding was consistent.
Slots the slot test did not confirm are left out of the map and listed in problems.

Progress (`view`): in memory while the job runs, and in `state/printers/<serial>/mapping.xml` (state, step,
problems), so after a restart `view` shows the last finished result (slots / calibrated / observe always come
from the saved SlotMap). A status file still saying "running" whose job no process holds is reported as
`failed` (interrupted), never "running" forever."""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Callable

from .. import __version__, config, datastore_mode, demo, moved_store
from ..pairing import make_state_dir, open_lock
from ..profiles import statexml
from . import ams, calib3mf, hardware, layout, printer_report, registry, slottest, snapshot, status
from .connection import PrinterOffline, UnknownPrinter
from .slottest import PrinterBusy

try:
    import fcntl
except ImportError:  # Windows dev PCs: one process only (the service runs on Linux)
    fcntl = None

log = logging.getLogger(__name__)
_STARTED = time.time()     # this server process's start: a job that ended before it is an earlier run's

STATUS_FILE = "mapping.json"      # the JSON name: `statexml` keeps the data in mapping.xml and moves this file on first read
LOCK_FILE = "mapping.lock"
INTERRUPTED = ("the mapping was interrupted (the server or command stopped); the slots may still hold test "
               "colours: the next run restores them first, so run it again")
OBSERVE_NOTE = "slot numbering not confirmed: filament use is only logged until mapping succeeds"
STOPPED = "mapping was stopped (the server or command is stopping); the slots were put back first"
SHUTDOWN_WAIT = 60.0      # seconds the service waits at shutdown for a stopped job's restore
ABORT_PENDING_TTL = 5.0   # seconds a stop that found no job stays pending for a job about to register
RECOVER_WAIT = 60.0       # seconds the service waits at start for a printer with a pending snapshot to connect
RECOVER_RETRY = 5.0       # seconds between tries of the start-up check after a database error
RECOVER_WARN_EVERY = 3600.0   # seconds before a printer's failing snapshot recovery is logged again
# What the map view's `outcome` and `reason` can be. Each client keeps its own words for them; OUTCOME_TEXT and
# NEXT_STEP are the CLI's and the web app's. A client that meets a value it does not know falls back to the flags.
OUTCOMES = ("none", "running", "confirmed", "partial", "not_confirmed", "failed", "stale", "suspect")
REASONS = ("developer_mode", "busy", "offline", "not_configured", "cert_changed", "job_refused", "no_mapping",
           "job_failed", "numbers_unfit", "interrupted", "restore_failed", "kit_error", "none")
OUTCOME_TEXT = {
    "none": "Not mapped yet.",
    "running": "Mapping the slots…",
    "confirmed": "Mapped and confirmed: filament use comes off the spools.",
    "partial": "Mapped, with something left to settle (below).",
    "not_confirmed": "Mapped, but the slot numbering is not confirmed: filament use is only logged.",
    "failed": "The last mapping failed.",
    "stale": "The AMS layout changed since the map was made.",
    "suspect": "Recent prints disagreed with the map: filament use is only logged until it is mapped again.",
}
NEXT_STEP = {
    "developer_mode": "Turn on Developer Mode on the printer (in its LAN-only settings), then map again.",
    "busy": "Map again when the printer is idle.",
    "offline": "Map again when the printer is on and online.",
    "not_configured": "Finish setting up this printer (its address and Access Code), then map again.",
    "cert_changed": "If the printer was reset or repaired, forget its certificate on the Printers tab, then map again.",
    "job_refused": "This printer did not accept the check job: please collect a printer report and send it.",
    "no_mapping": "This printer did not report its slot numbers: please collect a printer report and send it.",
    "job_failed": "The check job failed on the printer: map again, and if it fails again, collect a printer report.",
    "numbers_unfit": "Map again after loading a second AMS unit or an HT; if it repeats, collect a printer report.",
    "interrupted": "Map again.",
    "restore_failed": "Check the slots on the printer (one may still show a test colour), then map again.",
    "kit_error": "Map again; if it repeats, the server log says what went wrong.",
}
# printer_report.WANTED, as a reason
_FROM_WANTED = {"job_refused": "job_refused", "no_mapping": "no_mapping", "job_failed": "job_failed",
                "no_scheme": "numbers_unfit"}


def outcome_of(state: str, m, scheme_unsettled: bool, problems: list) -> str:
    """One precedence for every client: a running or failed job first, then what is wrong with the map, then how good
    it is."""
    if state == "running":
        return "running"
    if state == "failed":
        return "failed"
    if state == "none" and not m.slots:
        return "none"
    if m.suspect:
        return "suspect"
    if m.stale:
        return "stale"
    if not m.calibrated:
        return "not_confirmed"
    if scheme_unsettled or problems:
        return "partial"
    return "confirmed"


def owner_since(m) -> float | None:
    """When the owner last confirmed a slot in this map (Map by loading filament), as epoch seconds; None if never."""
    import datetime
    newest = None
    for meta in (m.by_user or {}).values():
        try:
            t = datetime.datetime.strptime(str(meta.get("at") or ""), "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except (ValueError, AttributeError):
            continue
        newest = t if newest is None else max(newest, t)
    return newest


def superseded(st: dict, m) -> bool:
    """A failed job the owner has mapped over since (by loading filament): the map they made is the current one, so
    the old failure no longer decides the outcome or the next step. A job whose end is unknown counts as older."""
    if st.get("state") != "failed":
        return False
    since = owner_since(m)
    ended = st.get("finished")
    return since is not None and (ended is None or since > float(ended))


def owner_step(m, labels: list[str] | None) -> str:
    """The next step for a map the owner made by loading filament and the printer has not proven: what is left.
    `labels`: the printer's positions now (None when it has not reported them)."""
    if labels is None:
        return "Map by loading filament for any position not confirmed yet, or map the slots again."
    left = [lab for lab in labels if lab not in (m.by_user or {})]
    if left:
        n = len(left)
        return (f"{n} position{'' if n == 1 else 's'} not yet confirmed ({', '.join(left)}): map by loading "
                "filament, or map the slots again.")
    return "Every position is confirmed by you; map the slots once so filament use comes off the spools."


def next_step(outcome: str, reason: str, scheme_unsettled: bool = False) -> str:
    """The one next step to show, or ""."""
    if reason in NEXT_STEP:
        return NEXT_STEP[reason]
    if outcome == "partial" and scheme_unsettled:
        return "Map again after loading a second AMS unit or an HT, to settle the numbering."
    if outcome in ("none", "failed", "not_confirmed", "stale", "suspect"):
        return "Map the slots."
    return ""


REMAP_STEP = "Re-mapping: the printer's AMS layout changed"
REMAP_SUSPECT_STEP = "Re-mapping: prints disagreed with the slot map"
REMAP_SETTLE = 30.0       # seconds a new layout must stay unchanged before an automatic re-map
REMAP_RETRY = 600.0       # seconds between automatic re-map attempts for one layout change
REMAP_TRIES = 3           # automatic attempts per layout change; then only a manual Map slots


class AlreadyRunning(Exception):
    """A mapping job is already running for this printer (or a load is writing to it: `LoadRunning`)."""

    message = "slot mapping is in progress for this printer; try again when it has finished"


class LoadRunning(AlreadyRunning):
    """A spool is being loaded into this printer right now: no mapping job may start."""

    message = "a spool is being loaded into this printer; try again in a moment"


class ManualRunning(AlreadyRunning):
    """The owner is mapping this printer by hand (manual.py): no automatic job until that ends."""

    message = "this printer is being mapped by loading filament; finish or stop that first"


_MANUAL: set[str] = set()
_MANUAL_GUARD = threading.Lock()


def manual_begin(serial: str) -> bool:
    """A manual session may open: no job runs for the printer. False when one does."""
    with _MANUAL_GUARD:
        if serial in _MANUAL or serial in _MAPPING_NOW or _ProcessLock.held_elsewhere(serial):
            return False
        _MANUAL.add(serial)
        return True


def manual_end(serial: str) -> None:
    with _MANUAL_GUARD:
        _MANUAL.discard(serial)


_MAPPING_NOW: set[str] = set()     # serials whose automatic job runs in this process


def _migrate_clash_labels(m: ams.SlotMap, labels) -> bool:
    """Migrate legacy `#<id>` clash-suffixed slot labels (e.g. A1#1 -> A1-1) once when absent from `labels`
    and the `-<id>` label is present."""
    if not labels:
        return False
    renamed: dict[str, str] = {}
    for old in list(m.slots):
        head, sep, tail = old.rpartition("#")
        if not (sep and head and tail.isdigit()):
            continue
        new = f"{head}-{tail}"
        if old not in labels and new in labels and new not in m.slots:
            renamed[old] = new
    if not renamed:
        return False
    for old, new in renamed.items():
        m.slots[new] = m.slots.pop(old)
        if old in m.by_user and new not in m.by_user:
            m.by_user[new] = m.by_user.pop(old)
    if m.learned:
        m.learned = {num: renamed.get(lab, lab) for num, lab in m.learned.items()}
    return True


def _keep_owner_entries(serial: str, smap, problems: list[str], model=None) -> None:
    """The owner's entries win over what a job found: kept, and a disagreement is said, never applied.

    The owner proves which slot a label is, not the printer's number for it. A kept entry takes the number this job
    gave the owner's address (proven when the map is calibrated), else the proven scheme's number for it, else none
    (as the job does for a slot it could not number). An uncalibrated map keeps the owner's entry's number."""
    old = ams.load_map(serial)
    _migrate_clash_labels(old, smap.slots)
    hw = None
    for label, meta in old.by_user.items():
        mine = old.slots.get(label)
        if not isinstance(mine, dict):
            continue
        addr = (mine.get("ams_id"), mine.get("tray_id"))
        found = smap.slots.get(label)
        if isinstance(found, dict) and (found.get("ams_id"), found.get("tray_id")) != addr:
            problems.append(f"{label}: the automatic mapping found another slot than you confirmed on "
                            f"{str(meta.get('at', ''))[:10]}; your entry stays (map by loading filament again to change it)")
        at = next((s for s in smap.slots.values() if isinstance(s, dict) and (s.get("ams_id"), s.get("tray_id")) == addr), None)
        if not smap.calibrated:
            gid = mine.get("global_id")
        elif at is not None:
            gid = at.get("global_id")
        else:
            hw = hw or hardware.load()
            a, t = addr
            if calib3mf._external(a, hw.model(model)):
                gid = int(a)
            elif smap.scheme:
                gid = ams.scheme_global(a, t, smap.scheme, model, hw)
            else:
                gid = None
        for other, s in list(smap.slots.items()):      # the owner's address belongs to the owner's label
            if other != label and isinstance(s, dict) and (s.get("ams_id"), s.get("tray_id")) == addr:
                del smap.slots[other]
        smap.slots[label] = {**mine, "global_id": gid}
        smap.by_user[label] = meta


class CertChanged(Exception):
    """The printer's certificate changed (state `cert_changed`): nothing is sent until it is added again."""


class _Flag:
    """A stop flag a signal handler may set: `threading.Event.set` takes a lock (its Condition), which would
    deadlock if the signal landed while the main thread held it. Setting a bool is atomic and takes none."""
    __slots__ = ("_on",)

    def __init__(self):
        self._on = False

    def set(self) -> None:
        self._on = True

    def is_set(self) -> bool:
        return self._on


@dataclass
class _Job:
    id: str
    state: str = "running"          # running | done | failed
    step: str = "Starting"
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)      # not problems: what a good result does not settle yet
    scheme_unsettled: bool = False                      # several numbering schemes fit; the model's first was taken
    report_wanted: str | None = None                    # printer_report.WANTED: why a report would help
    reason: str = "none"                                # REASONS: why it ended short of a confirmed map
    trail: list = field(default_factory=list)           # calib3mf.CalibResult.trail, for a report made later
    started: float = field(default_factory=time.time)
    finished: float | None = None
    abort: _Flag = field(default_factory=_Flag)
    auto: bool = False              # started by LayoutWatch (the printer's layout changed): the app shows re-mapping
    # set once the job has given the printer back; it shows done/failed a moment earlier
    released: threading.Event = field(default_factory=threading.Event)


def _dir(serial: str):
    return demo.where(config.paths().state / "printers" / serial, f"printers/{serial}")


def _old_form(data) -> bytes:
    """mapping.json as the release before wrote it (json.dumps indent 2, no newline), kept current for a rollback."""
    return json.dumps(data, indent=2).encode("utf-8")


def _tables():
    from ..enterprise.store.repos import intake_state_b
    return intake_state_b


def _status_path(serial: str):
    """The status file, guarded; None when the status lives in the database."""
    if moved_store.in_database("M05"):
        return None
    path = _dir(serial) / STATUS_FILE
    datastore_mode.guard_store("M05", statexml.xml_path(path))
    return path


def _save_status(serial: str, job: _Job) -> None:
    try:
        data = {"kit": __version__, "job_id": job.id, "state": job.state, "step": job.step, "problems": job.problems,
                "notes": job.notes, "scheme_unsettled": job.scheme_unsettled,
                "report_wanted": job.report_wanted, "reason": job.reason, "trail": job.trail, "started": job.started,
                "finished": job.finished}
        path = _status_path(serial)
        if path is None:
            tables = _tables()
            with moved_store.write() as tx:      # `saved_at`: what the file's time says
                tables.MAPPING_STATUS.put(tx, {"serial": serial, "doc": tables.clean({**data, "saved_at": time.time()})})
        else:
            statexml.write(path, data, mode=0o600, old_format=_old_form)
    except OSError:
        log.exception("mapping on %s: cannot write the status file", registry.log_label(serial))


def job_held_elsewhere(serial: str) -> bool:
    """A mapping job for `serial` holds the printer in another process (always False on Windows dev PCs)."""
    return _ProcessLock.held_elsewhere(serial)


def _stored_status(serial: str) -> dict | None:
    with moved_store.reading() as tx:
        row = _tables().MAPPING_STATUS.get(tx, serial)
    return None if row is None else row["doc"]


def _status_written(serial: str) -> float | None:
    """When the status was last saved (None: never)."""
    path = _status_path(serial)
    if path is None:
        return (_stored_status(serial) or {}).get("saved_at")
    status_file = statexml.xml_path(path)
    return status_file.stat().st_mtime if status_file.exists() else None


def _load_status(serial: str) -> dict | None:
    path = _status_path(serial)
    # mapping.xml; a mapping.json from before is moved on the way
    d = _stored_status(serial) if path is None else statexml.read(path, mode=0o600)
    if d is None or d.get("state") not in ("running", "done", "failed"):
        return None
    probs, notes = d.get("problems"), d.get("notes")
    finished = d.get("finished")
    kit = d.get("kit")
    return {"kit": kit if isinstance(kit, str) else None,
            "job_id": str(d.get("job_id") or ""), "state": d["state"], "step": str(d.get("step") or ""),
            "problems": [str(p) for p in probs] if isinstance(probs, list) else [],
            "notes": [str(n) for n in notes] if isinstance(notes, list) else [],
            "scheme_unsettled": d.get("scheme_unsettled") is True,
            "report_wanted": d.get("report_wanted") if d.get("report_wanted") in printer_report.WANTED else None,
            "reason": d.get("reason") if d.get("reason") in REASONS else "none",     # older files: none
            "trail": d.get("trail") if isinstance(d.get("trail"), list) else [],
            "finished": finished if isinstance(finished, (int, float)) and not isinstance(finished, bool) else None}


def _unrecognised(report: dict, model) -> str | None:
    """What the kit has no data for, though a mapping may work without it."""
    if not hardware.load().model(model).known:
        return "unknown_model"
    # a module code the file has no type for. Not `known`: that is also false for a first-gen AMS, which the file names
    # but hasn't verified, and for any unit before the printer has said its module code
    if any(u.kind == "generic" and u.module for u in layout.build(report, model).units):
        return "unknown_ams"
    return None


# ---------------------------------------------------------------- one writer per printer
# In this process: `_WRITERS[serial]` counts the loads writing to the printer and says whether a mapping job (or
# the start-up restore) holds it; both sides take it without waiting and refuse when the other holds it. Across
# processes the same rule rides on `mapping.lock`: a load's write phase holds LOCK_SH, a mapping job LOCK_EX, both
# LOCK_NB (flock, so a crashed process releases it; Windows dev PCs have no fcntl and only the in-process part).

_WRITERS: dict[str, dict] = {}
_WRITERS_GUARD = threading.Lock()


def _writer(serial: str) -> dict:
    return _WRITERS.setdefault(serial, {"map": False, "loads": 0})


class _ProcessLock:
    """The per-printer lock file: LOCK_EX for a mapping job (whole job), LOCK_SH for a load's write phase."""

    def __init__(self, serial: str, shared: bool = False):
        from .. import work_admission
        try:
            self.admission = work_admission.acquire(work_admission.printer_lock(), False)
        except work_admission.WorkBusy:
            raise AlreadyRunning(serial) from None
        self.fh = None
        if fcntl is None:
            return
        try:
            d = _dir(serial)
            make_state_dir(d)
            fh = open_lock(d / LOCK_FILE)
        except BaseException:
            self.admission.close()
            raise
        try:
            fcntl.flock(fh.fileno(), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            self.admission.close()
            raise AlreadyRunning(serial) from None
        self.fh = fh

    def release(self) -> None:
        self.admission.close()
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None

    @staticmethod
    def held_elsewhere(serial: str) -> bool:
        """A mapping job (LOCK_EX) holds the lock file in another process; loads (LOCK_SH) do not count."""
        if fcntl is None:
            return False
        f = _dir(serial) / LOCK_FILE
        if not f.exists():
            return False
        try:
            with open(f, "a") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    return True
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            return False
        return False


@contextmanager
def load_guard(serial: str):
    """Hold the printer for a load's (or unload's) write phase. Raises AlreadyRunning at once while a mapping job
    holds it, in this process or another one; loads do not exclude each other."""
    with _WRITERS_GUARD:
        w = _writer(serial)
        if w["map"]:
            raise AlreadyRunning(serial)
        w["loads"] += 1
    plock = None
    try:
        plock = _ProcessLock(serial, shared=True)
        yield
    finally:
        if plock is not None:
            plock.release()
        with _WRITERS_GUARD:
            w["loads"] -= 1


def _take_for_mapping(serial: str) -> _ProcessLock:
    """Hold the printer for a mapping job (or the start-up restore); raises AlreadyRunning / LoadRunning."""
    with _WRITERS_GUARD:
        w = _writer(serial)
        if w["map"]:
            raise AlreadyRunning(serial)
        if w["loads"]:
            raise LoadRunning(serial)
        w["map"] = True
    try:
        return _ProcessLock(serial)
    except BaseException:
        _give_back(serial, None)
        raise


def _give_back(serial: str, plock: _ProcessLock | None) -> None:
    try:
        if plock is not None:
            plock.release()
    finally:
        with _WRITERS_GUARD:
            _writer(serial)["map"] = False


def check_ready(manager, serial: str) -> None:
    """Raise UnknownPrinter / CertChanged / PrinterOffline / PrinterBusy unless mapping may start now."""
    if registry.load().get(serial) is None:
        raise UnknownPrinter(serial)
    if manager.state(serial) == "cert_changed":
        raise CertChanged(serial)
    slottest.check_idle(manager, serial)


def _delete_leftover_job(serial: str) -> None:
    """A pending calibration snapshot means a calibration was killed mid-job: its file may still be on the
    printer (`/cache/sw-calib-<serial>.gcode.3mf`, or the old `fk-calib-` name of a release before the rename).
    `calib3mf.delete_leftover` deletes both names. Delete it, best effort (logged, never fatal); read before the
    restore, which deletes the snapshot."""
    snap = snapshot.load(serial)
    if snap is None or snap.get("kind") != "calibration":
        return
    problems = calib3mf.delete_leftover(serial)
    if problems:
        log.warning("mapping on %s: the killed calibration's file was not deleted: %s",
                    registry.log_label(serial), calib3mf.scrub_problems(serial, problems))
    else:
        log.info("mapping on %s: deleted the file a killed calibration left on the printer", registry.log_label(serial))


def _distrust(serial: str) -> None:
    """After a failed restore: keep the saved map's slots, but never as a trusted (calibrated) map."""
    m = ams.load_map(serial)
    if m.calibrated or not m.observe:
        m.calibrated, m.observe = False, True
        ams.save_map(serial, m)


class Mapper:
    def __init__(self, manager):
        from . import manual
        self.manual = manual.ManualMaps(manager)     # map by loading filament: the owner's fallback, one per process
        self._m = manager
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}
        self._threads: list[threading.Thread] = []
        self._recover_warned: dict[str, float] = {}     # serial -> time.monotonic() of its last logged recovery failure
        self._closing = threading.Event()
        self._abort_pending: dict[str, float] = {}      # serial -> time.monotonic() of a stop that found no job

    # ---------------------------------------------------------------- start / run
    def _begin(self, serial: str, auto: bool = False) -> tuple[_Job, _ProcessLock]:
        if registry.load().get(serial) is None:
            raise UnknownPrinter(serial)
        from ..plugins.print_management import control_gate

        _status_path(serial)
        ams._guard_map(serial)
        with control_gate.acquire_printer(serial, "map_start"):
            self.manual.expire(serial)      # a manual session nobody has touched for a while no longer blocks this
            with self._lock:
                j = self._jobs.get(serial)
                if j is not None and (j.state == "running" or not j.released.wait(5)):
                    raise AlreadyRunning(serial)    # a finished job is still giving the printer back: wait for that
                with _MANUAL_GUARD:
                    if serial in _MANUAL:
                        raise ManualRunning(serial)
                    _MAPPING_NOW.add(serial)
                try:
                    _status_path(serial)
                    plock = _take_for_mapping(serial)
                    try:
                        check_ready(self._m, serial)
                        job = _Job(uuid.uuid4().hex, auto=auto)
                        if auto:
                            saved = ams.load_map(serial)
                            job.step = REMAP_SUSPECT_STEP if saved.suspect and not saved.stale else REMAP_STEP
                    except BaseException:
                        _give_back(serial, plock)
                        raise
                except BaseException:
                    with _MANUAL_GUARD:
                        _MAPPING_NOW.discard(serial)
                    raise
                self._jobs[serial] = job        # registered first: an abort from now on reaches it directly
                asked = self._abort_pending.pop(serial, None)
                if self._closing.is_set() or (asked is not None and time.monotonic() - asked <= ABORT_PENDING_TTL):
                    job.abort.set()
            try:
                _save_status(serial, job)
            except datastore_mode.DatastoreRefused:
                job.state, job.finished = "failed", time.time()
                self._release(serial, job, plock)
                raise
            log.info("mapping on %s: job %s started", registry.log_label(serial), job.id)
            return job, plock

    @staticmethod
    def _release(serial: str, job: _Job, plock: _ProcessLock) -> None:
        try:
            _give_back(serial, plock)
        finally:
            with _MANUAL_GUARD:
                _MAPPING_NOW.discard(serial)
            job.released.set()

    def _run_background(self, serial: str, job: _Job, plock: _ProcessLock) -> None:
        try:
            self._run(serial, job, plock, None)
        except datastore_mode.DatastoreRefused as exc:
            log.warning("mapping on %s refused: %s %s", registry.log_label(serial), exc.reason, exc.action)

    def start(self, serial: str, auto: bool = False) -> str:
        """Start the job on a background thread; returns its id. `auto`: started because the printer's layout
        changed (`LayoutWatch`)."""
        job, plock = self._begin(serial, auto)
        t = threading.Thread(target=self._run_background, args=(serial, job, plock), name=f"mapping-{serial}",
                             daemon=True)
        try:
            t.start()
        except BaseException as e:            # no thread: the job never ran, and must not hold the printer
            job.state, job.finished = "failed", time.time()
            job.problems.append(f"error: the mapping job could not start ({type(e).__name__}: {e})")
            try:
                _save_status(serial, job)
            finally:
                self._release(serial, job, plock)
            raise
        with self._lock:
            self._threads = [x for x in self._threads if x.is_alive()] + [t]
        return job.id

    def run(self, serial: str, on_step: Callable[[str], None] | None = None) -> dict:
        """Run the job here, telling `on_step(text)` each step; returns `view(serial)`."""
        job, plock = self._begin(serial)
        self._run(serial, job, plock, on_step)
        return self.view(serial)

    def abort(self, serial: str, pending: bool = True) -> None:
        """Stop the printer's job as soon as it can: the slots are put back first (CLI signals, shutdown).

        Called from signal handlers, so it takes no lock (the main thread may hold `_lock` in `_begin` or `view`):
        only atomic set / dict operations and `_Flag.set`. The request is left pending for a job not registered
        yet (`_begin` registers the job, then takes up a pending request) and dropped once it reached a running
        job. That covers either order only when the `pending=True` caller runs on the thread that calls `_begin` (the
        CLI's signal handler); from another thread, the check-then-record below could lose the request. A pending request older than ABORT_PENDING_TTL is
        stale and ignored. `pending=False` (a Stop button, not a signal racing `_begin`): with no job running it does
        nothing, so it cannot abort a later mapping."""
        j = self._jobs.get(serial)
        if j is not None and j.state == "running":
            j.abort.set()
            self._abort_pending.pop(serial, None)
        elif pending:
            self._abort_pending[serial] = time.monotonic()

    def shutdown(self, timeout: float = SHUTDOWN_WAIT) -> None:
        """Service stop, BEFORE the printer connections close: stop every job (and the start-up restore) and wait
        up to `timeout` s for their restores."""
        self._closing.set()
        with self._lock:
            for j in self._jobs.values():
                if j.state == "running":
                    j.abort.set()
            threads = list(self._threads)
        deadline = time.monotonic() + timeout
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
            if t.is_alive():
                log.warning("mapping: a mapping job is still running at shutdown; its slots may keep test colours "
                            "until the next run")         # the thread's name holds the serial: not logged

    def running(self, serial: str) -> bool:
        """A job runs for `serial` in this process."""
        with self._lock:
            j = self._jobs.get(serial)
            return j is not None and j.state == "running"

    def in_progress(self, serial: str) -> bool:
        """A job runs for `serial` in this process or another one (`spoolwarden printer map`)."""
        return self.running(serial) or _ProcessLock.held_elsewhere(serial)

    # ---------------------------------------------------------------- start-up restore
    def recover_pending(self, wait: float = RECOVER_WAIT) -> None:
        """Service start: for each printer with a pending slot snapshot (a job was killed), restore the slots from
        it once the printer is connected and idle (on a thread each; logged). Otherwise the next job does it.
        After any database error the check is tried again (on a thread) until it has run once."""
        try:
            self._recover_pending_once(wait)
        except moved_store.StoreError as exc:
            log.warning("mapping: pending slot snapshots not checked yet, trying again: %s", exc)
            self._recover_thread(self._recover_later, (wait,), "mapping-recover-check")

    def _recover_thread(self, target: Callable, args: tuple, name: str) -> None:
        t = threading.Thread(target=target, args=args, name=name, daemon=True)
        t.start()
        with self._lock:
            self._threads.append(t)

    def _recover_later(self, wait: float) -> None:
        while not self._closing.wait(RECOVER_RETRY):
            try:
                self._recover_pending_once(wait)
                return
            except moved_store.StoreError:
                continue
            except datastore_mode.DatastoreRefused as exc:
                log.warning("mapping: pending slot snapshots not checked: %s; %s", exc, exc.action)
                return

    def _recover_pending_once(self, wait: float) -> None:
        """One check for pending slot snapshots; `moved_store.StoreError` when the database fails it."""
        for serial in snapshot.pending_serials():
            self._recover_thread(self._recover, (serial, wait), f"mapping-recover-{serial}")

    def _recover(self, serial: str, wait: float) -> None:
        """Restore one printer's pending snapshot, again after a database error until it has run once."""
        while True:
            try:
                return self._recover_once(serial, wait)
            except moved_store.StoreError as exc:
                last = self._recover_warned.get(serial)     # an error that never goes away is not logged every try
                if last is None or time.monotonic() - last >= RECOVER_WARN_EVERY:
                    self._recover_warned[serial] = time.monotonic()
                    log.warning("mapping on %s: snapshot recovery failed in the database, trying again: %s",
                                registry.log_label(serial), exc)
            if self._closing.wait(RECOVER_RETRY):
                return

    def _recover_once(self, serial: str, wait: float) -> None:
        deadline = time.monotonic() + wait
        while not self._closing.is_set():
            if self._m.state(serial) in slottest.ONLINE and \
                    self._m.wait_report(serial, lambda r: "gcode_state" in r, 0.5) is not None:
                break
            if time.monotonic() >= deadline:
                log.warning("mapping on %s: a slot snapshot is pending but the printer did not connect; the next "
                            "mapping run restores it", registry.log_label(serial))
                return
            self._closing.wait(0.5)
        if self._closing.is_set():
            return
        try:
            plock = _take_for_mapping(serial)
        except AlreadyRunning:
            log.info("mapping on %s: busy; the pending slot snapshot is restored by the job", registry.log_label(serial))
            return
        try:
            try:
                slottest.check_idle(self._m, serial)
            except (PrinterBusy, PrinterOffline) as e:
                log.warning("mapping on %s: a slot snapshot is pending but the printer is not idle (%s); the next "
                            "mapping run restores it", registry.log_label(serial), type(e).__name__)
                return
            log.info("mapping on %s: restoring the slots a stopped mapping left (slot snapshot)", registry.log_label(serial))
            _delete_leftover_job(serial)
            problems = snapshot.restore(self._m, serial)
            if problems:
                log.warning("mapping on %s: restore from the slot snapshot not confirmed: %s",
                            registry.log_label(serial), calib3mf.scrub_problems(serial, problems))
                _distrust(serial)
            else:
                log.info("mapping on %s: slots restored from the slot snapshot", registry.log_label(serial))
        except datastore_mode.DatastoreRefused as exc:
            log.warning("mapping on %s: snapshot recovery paused: %s %s",
                        registry.log_label(serial), exc.reason, exc.action)
        except moved_store.StoreError:
            raise      # `_recover` tries again
        except Exception:
            log.exception("mapping on %s: restore from the slot snapshot failed", registry.log_label(serial))
        finally:
            _give_back(serial, plock)

    # ---------------------------------------------------------------- the job
    def _run(self, serial: str, job: _Job, plock: _ProcessLock, on_step) -> None:
        def step(text: str) -> None:
            job.step = text
            _save_status(serial, job)
            if on_step is not None:
                try:
                    on_step(text)
                except Exception:
                    log.exception("mapping on %s: progress callback failed", registry.log_label(serial))
        refused = False
        try:
            self._map(serial, job, step)
        except datastore_mode.DatastoreRefused as exc:
            refused = True
            job.state = "failed"
            job.problems.append(f"{datastore_mode.REASONS.get(exc.reason, exc.reason)} {exc.action}")
            raise
        except BaseException as e:            # a bug, or Ctrl-C / SystemExit: failed, never a trusted map
            log.exception("mapping on %s: job failed", registry.log_label(serial))
            job.state = "failed"
            job.reason = "kit_error"        # the exception is in the log above
            job.problems.append("The mapping stopped on an error in the kit; nothing from it is trusted.")
            try:
                _distrust(serial)
            except Exception:
                log.exception("mapping on %s: cannot downgrade the slot map", registry.log_label(serial))
            if not isinstance(e, Exception):
                raise
        finally:
            if job.state == "running":   # defensive: never leave a finished job "running"
                job.state = "failed"
            job.finished = time.time()
            final = ("Mapping finished" if job.state == "done" else "Mapping failed")
            try:
                step(final)
            except datastore_mode.DatastoreRefused:
                if not refused:  # keep the original mapping refusal if status storage is also unavailable
                    raise
            finally:
                self._release(serial, job, plock)
            log.info("mapping on %s: job %s %s; problems %s", registry.log_label(serial), job.id, job.state,
                     calib3mf.scrub_problems(serial, job.problems))

    def _map(self, serial: str, job: _Job, step) -> None:
        def fail(problems: list[str], reason: str = "none") -> None:
            job.problems = list(problems)
            job.state = "failed"
            job.reason = reason
            _distrust(serial)

        if job.abort.is_set():      # stopped before the first write: the saved map is still what it was
            job.problems = [STOPPED.split(";")[0] + "; nothing was changed"]
            job.state, job.reason = "failed", "interrupted"
            return
        fp = _fingerprint_now(self._m, serial)
        if snapshot.pending(serial):
            _delete_leftover_job(serial)
            probs = snapshot.restore(self._m, serial, step)
            if probs:
                return fail(["the slots an interrupted mapping changed could not all be restored, so nothing else "
                             "was done; check the slots on the printer and run the mapping again"] + probs, "restore_failed")
        try:
            st = slottest.run(self._m, serial, step, should_stop=job.abort.is_set)
        except PrinterBusy as e:
            return fail([f"The printer started a job ({e}); nothing was changed."], "busy")
        except (PrinterOffline, UnknownPrinter):
            return fail(["The printer went offline; nothing was changed."], "offline")
        if not st.restored:
            step("The slot test could not put every slot back")
            return fail(st.problems or ["the slot test could not confirm that every slot was put back"], "restore_failed")
        if job.abort.is_set():
            return fail([STOPPED] + list(st.problems), "interrupted")
        if not st.confirmed:
            return fail(st.problems or ["no slot was confirmed by the slot test"],
                        "developer_mode" if st.needs_developer_mode else st.reason)

        model = ams.printer_model(serial)
        smap = ams.SlotMap(slots={lab: {"ams_id": a["ams_id"], "tray_id": a["tray_id"],
                                        "global_id": ams.default_global(a["ams_id"], a["tray_id"], model)}
                                  for lab, a in {**st.confirmed, **st.empty}.items()})
        step("Running the calibration job (no heating, no motion)")
        smap.job_file = ams.load_map(serial).job_file     # the file this printer answered last time starts the ladder
        cr = calib3mf.run(self._m, serial, smap, should_stop=job.abort.is_set)
        smap.job_file = cr.answered_file or smap.job_file
        problems = list(st.problems) + list(cr.problems)
        if job.abort.is_set():
            if not cr.restored:
                problems.append("the calibration could not confirm that every slot was put back")
            return fail([STOPPED] + problems, "interrupted")
        if cr.consistent and cr.restored:
            for lab, s in smap.slots.items():
                if lab in cr.decoding:
                    s["global_id"] = cr.decoding[lab]
                elif lab in cr.external:    # a holder keeps its own id, with or without a proven scheme
                    s["global_id"] = s["ams_id"]
                elif cr.scheme:     # a slot the job skipped (empty): the proven scheme's number
                    s["global_id"] = ams.scheme_global(s["ams_id"], s["tray_id"], cr.scheme, model)
                else:               # no scheme: a guess could be another slot's number, so none yet
                    s["global_id"] = None
            smap.calibrated, smap.observe, smap.scheme = True, False, cr.scheme
        else:
            smap.calibrated, smap.observe = False, True
            if not cr.restored:
                problems.append("the calibration could not confirm that every slot was put back")
            elif not cr.problems:
                problems.append("the calibration job did not confirm the slot numbering")
            problems.append(OBSERVE_NOTE)
        step("Saving the slot map")
        _keep_owner_entries(serial, smap, problems, model)
        smap.fingerprint, smap.stale = fp, False
        ams.save_map(serial, smap)
        job.problems = problems
        job.notes = list(cr.notes)
        job.scheme_unsettled = cr.scheme_unsettled
        job.trail = list(cr.trail)
        report = self._m.wait_report(serial, lambda r: True, 0) or {}
        job.report_wanted = cr.report_wanted or _unrecognised(report, model)
        if not (cr.consistent and cr.restored):
            job.reason = (cr.reason if cr.reason != "none" else "restore_failed" if not cr.restored
                          else _FROM_WANTED.get(cr.report_wanted or "", "none"))
            if job.reason == "none" and st.needs_developer_mode:
                job.reason = "developer_mode"
        if job.report_wanted in printer_report.LOUD or not cr.consistent:     # kept here; the owner decides to share it
            self._save_report(serial, report, model, job)
        job.state = "done" if cr.restored else "failed"

    # ---------------------------------------------------------------- the printer report
    def _save_report(self, serial: str, report: dict, model, job: _Job) -> None:
        try:
            printer_report.save(serial, printer_report.build(report, model, trail=job.trail, wanted=job.report_wanted),
                                model)
        except OSError:
            log.exception("mapping on %s: cannot save the printer report", registry.log_label(serial))

    def report(self, serial: str) -> dict:
        """A report from the printer as it is now and the last mapping's attempts: {name, xml, path, live, saved_until}.
        When the printer cannot be reached it is built from what the kit saved (live False, saved_until = the newest
        saved record's time); PrinterOffline only when the kit has never seen it (no slot map, no mapping record)."""
        snap = self._m.wait_report(serial, lambda r: True, 0)
        model = ams.printer_model(serial)
        saved = _load_status(serial) or {}
        if snap is not None:
            wanted = saved.get("report_wanted") or _unrecognised(snap, model)
            data = printer_report.build(snap, model, trail=saved.get("trail"), wanted=wanted)
            path = printer_report.save(serial, data, model)
            return {"name": path.name, "xml": data.decode("utf-8"), "path": str(path), "live": True, "saved_until": None}
        smap = ams.load_map(serial)
        stamps = [t for t in (smap.updated, saved.get("finished"), _status_written(serial))
                  if isinstance(t, (int, float))]
        if not smap.slots and not saved:
            raise PrinterOffline(serial)            # never seen: nothing saved to build from
        until = max(stamps) if stamps else None
        record = {"fingerprint": smap.fingerprint, "slots": smap.slots, "calibrated": smap.calibrated,
                  "scheme": smap.scheme, "state": saved.get("state"), "reason": saved.get("reason")}
        data = printer_report.build(None, model, trail=saved.get("trail"), wanted=saved.get("report_wanted"),
                                    saved=record, saved_until=until)
        path = printer_report.save(serial, data, model)
        return {"name": path.name, "xml": data.decode("utf-8"), "path": str(path), "live": False, "saved_until": until}

    # ---------------------------------------------------------------- progress
    def _position_labels(self, serial: str) -> list[str] | None:
        return _labels_now(self._m, serial)

    def view(self, serial: str) -> dict:
        """`{outcome, reason, outcome_text, next_step, state, step, slots: [{label, ams_id, tray_id, global}], calibrated,
        observe, problems, notes,
        problems_old, finished, stale, remapping, scheme, suspect}`: `stale` = the printer's layout changed since the
        map was made; `remapping` = this process runs a re-map that `LayoutWatch` started (layout change or suspect
        map); `scheme` = the numbering scheme calibration proved (None: none yet); `suspect` = two prints in a row
        disagreed with the map (logging only until the re-map); `notes` = what a good result does not settle yet
        (not problems); `scheme_unsettled` = several numbering schemes fit and the model's first was taken, the reason
        to map again after loading a second unit (a client keys on this, never on a note's text); `report_wanted` =
        why a printer report would help (printer_report.WANTED), None when it wouldn't; `report_why` = that as a sentence;
        `outcome` (OUTCOMES) = the one reading of all the flags, `reason` (REASONS) = why it stopped short ("none" for a
        confirmed or running map), `outcome_text` and `next_step` = the kit's own sentences for them (the CLI and the
        web app show these; the Android app keeps its own words for the codes);
        `kit` = the kit version that ran that job (None: a kit too old to say, or no job yet);
        `problems_old` = the problems are from a job an earlier server run finished, so an update or
        a fix since may have dealt with them: they say what happened then, not what is wrong now, and they never
        stop a new mapping; `finished` = when that job ended (epoch seconds, None: not known or still running)."""
        with self._lock:
            j = self._jobs.get(serial)
            mine = None if j is None else {"kit": __version__, "job_id": j.id, "state": j.state, "step": j.step,
                                           "problems": list(j.problems), "notes": list(j.notes),
                                           "scheme_unsettled": j.scheme_unsettled,
                                           "report_wanted": j.report_wanted, "reason": j.reason, "trail": j.trail,
                                           "finished": j.finished}
        saved = _load_status(serial)
        # this process's own job is the truth unless the file holds a later job (run by another process); the
        # file can lag behind it (a status write that failed, or one not made yet)
        if mine is not None and (mine["state"] == "running" or saved is None or saved["job_id"] == mine["job_id"]):
            st = mine
        else:
            st = saved
            if st is not None and st["state"] == "running" and not _ProcessLock.held_elsewhere(serial):
                st = {**st, "state": "failed", "problems": st["problems"] + [INTERRUPTED], "reason": "interrupted"}
        m = ams.load_map(serial)
        slots = []
        for label, s in m.slots.items():
            if isinstance(s, dict):
                slots.append({"label": label, "ams_id": s.get("ams_id"), "tray_id": s.get("tray_id"),
                              "global": s.get("global_id")})
        st = st or {"state": "none", "step": "", "problems": []}
        remapping = bool(j is not None and j.auto and st is mine and st["state"] == "running")
        # finished before this server started (a `printer map` at the CLI just now is not old)
        ended = st.get("finished")
        old = (st is not mine and bool(st["problems"]) and (ended is None or ended < _STARTED)
               and not (st["state"] == "running" and _ProcessLock.held_elsewhere(serial)))
        # a failed job the owner mapped over since: their map is the current one (the job's problems stay, as old)
        over = superseded(st, m)
        old = old or over
        out = outcome_of("done" if over else st["state"], m, st.get("scheme_unsettled", False),
                         [] if over else st["problems"])
        # a stale or suspect map: mapping again is the step, whatever stopped an earlier job
        reason = "none" if over or out in ("confirmed", "running", "stale", "suspect") else st.get("reason", "none")
        step = next_step(out, reason, st.get("scheme_unsettled", False))
        if m.by_user and out == "not_confirmed" and reason == "none":     # the owner's map: say what is left
            step = owner_step(m, self._position_labels(serial))
        return {"outcome": out, "reason": reason, "outcome_text": OUTCOME_TEXT[out],
                "next_step": step,
                "state": st["state"], "step": st["step"], "slots": slots, "calibrated": m.calibrated,
                "observe": m.observe, "problems": st["problems"], "notes": st.get("notes", []),
                "scheme_unsettled": st.get("scheme_unsettled", False),
                "report_wanted": st.get("report_wanted"), "report_why": printer_report.why(st.get("report_wanted")),
                "problems_old": old,
                "finished": st.get("finished"), "kit": st.get("kit"), "stale": m.stale, "remapping": remapping,
                "scheme": m.scheme, "suspect": m.suspect}


# ---------------------------------------------------------------- layout fingerprint: stale map, auto re-map

def _labels_now(manager, serial: str) -> list[str] | None:
    """The printer's positions in its current report, in layout order (None when there is none to read)."""
    try:
        r = manager.wait_report(serial, lambda r: True, 0)
    except Exception:  # noqa: BLE001 - a fake or a dropped printer: not known
        return None
    if not isinstance(r, dict) or not isinstance(status._d(r.get('ams')).get('ams'), list):
        return None
    lay = layout.build(r, ams.printer_model(serial))
    return [sl.label for u in lay.units for sl in u.slots]


def _fingerprint_now(manager, serial: str) -> list | None:
    """The layout fingerprint of the printer's current report (None when there is none to read)."""
    try:
        r = manager.wait_report(serial, lambda r: True, 0)
    except Exception:  # noqa: BLE001 - a fake or a dropped printer: no fingerprint, never a failed job
        return None
    if not isinstance(r, dict) or not isinstance(status._d(r.get('ams')).get('ams'), list):
        return None
    return layout.build(r, ams.printer_model(serial)).fingerprint


_REMAP_REQUESTS: set[str] = set()
_REMAP_GUARD = threading.Lock()


def request_remap(serial: str) -> None:
    """Ask `LayoutWatch` to look at the printer's slot map again at its next report (`usage` marked it suspect):
    a stale or suspect map is re-mapped once the printer is idle. Cheap and safe from any thread."""
    with _REMAP_GUARD:
        _REMAP_REQUESTS.add(serial)


def _take_request(serial: str) -> bool:
    with _REMAP_GUARD:
        if serial in _REMAP_REQUESTS:
            _REMAP_REQUESTS.discard(serial)
            return True
        return False


def _merge_fp(old: list, new: list) -> list:
    """`new`, keeping a unit type `old` knew (from a module code) where `new` has none (same layout)."""
    return [[n[0], n[1] if n[1] is not None else o[1], n[2]] for o, n in zip(old, new)]


@dataclass
class _Seen:
    fp: list | None = None
    labels: frozenset | None = None
    since: float = 0.0
    pending: bool = False          # the saved map is stale: an automatic re-map may be due
    refusal: tuple[str, str] | None = None  # log once per refusal until a report succeeds
    last_try: float | None = None
    tries: int = 0


class LayoutWatch:
    """A report listener (`Manager.add_listener`): keeps each printer's slot map in step with its hardware.

    On a layout change (`layout.same_layout` of the fingerprints: unit ids, slot counts, module-code types) the
    fingerprint saved in the slot map decides: a map made for other hardware is marked `stale` (`calibrated` and
    the slots stay: units that did not move keep their numbers), a map that matches again is un-marked, and an
    old map without a fingerprint adopts the current one. While stale, and with config `auto_remap` (default
    on), the mapper re-runs (`Mapper.start(serial, auto=True)`; the app shows re-mapping) once the printer is
    connected and idle, no job maps it already, and the new layout held for REMAP_SETTLE s; at most REMAP_TRIES
    attempts, REMAP_RETRY s apart, per layout change. A printer that was never mapped is left alone. A map `usage`
    marked `suspect` (two prints in a row disagreed with it; `request_remap`) is re-mapped the same way, with no
    layout change needed (and found at start from the saved map). Runs on the MQTT thread: the slot map is only
    read when the layout changes, a re-map was requested or one is due, and the job starts on a thread of its own
    (`sync=True`: in the caller's thread, for tests)."""

    def __init__(self, manager, mapper, *, clock=time.monotonic, settle: float = REMAP_SETTLE,
                 retry: float = REMAP_RETRY, sync: bool = False):
        self._m, self._mapper, self._clock = manager, mapper, clock
        self._settle, self._retry, self._sync = settle, retry, sync
        self._seen: dict[str, _Seen] = {}
        self._lock = threading.Lock()

    def _model(self, serial: str):
        fn = getattr(self._m, 'model', None)
        return fn(serial) if callable(fn) else ams.printer_model(serial)

    def __call__(self, serial: str, report: dict, first: bool) -> None:
        if not isinstance(status._d(status._d(report).get('ams')).get('ams'), list):
            return
        with self._lock:
            previous = self._seen.setdefault(serial, _Seen())
            seen = replace(previous)
            asked = _take_request(serial)
            try:
                self._observe(serial, report, seen, asked)
            except datastore_mode.DatastoreRefused as exc:
                if asked:
                    request_remap(serial)
                refusal = (exc.reason, exc.action)
                if previous.refusal != refusal:
                    log.warning("mapping on %s: layout check paused: %s %s", registry.log_label(serial), *refusal)
                    previous.refusal = refusal
                return
            # Keep the prior fingerprint and retry budget until the full check succeeds.
            seen.refusal = None
            self._seen[serial] = seen

    def _observe(self, serial: str, report: dict, seen: _Seen, asked: bool) -> None:
        lay = layout.build(report, self._model(serial))
        fp = lay.fingerprint
        labels = frozenset(s.label for u in lay.units for s in u.slots)
        now = self._clock()
        if seen.fp is not None and layout.same_layout(seen.fp, fp) and labels == seen.labels:
            merged = _merge_fp(seen.fp, fp)
            learned = merged != seen.fp            # a module code told a unit's type: remember it
            seen.fp, changed = merged, False
        else:
            seen.fp, seen.labels, changed, learned = fp, labels, True, False
            seen.since, seen.tries, seen.last_try = now, 0, None
        if asked and not (changed or learned):
            seen.tries, seen.last_try = 0, None    # a new reason to re-map: a fresh set of attempts
        if changed or learned or asked:
            if self._mapper.in_progress(serial):
                seen.fp = None             # look again once the job is over
                if asked:
                    request_remap(serial)
                return
            seen.pending = self._check_map(serial, seen.fp, labels)
        if seen.pending and self._due(serial, seen, report, now):
            seen.last_try, seen.tries = now, seen.tries + 1
            self._start(serial)

    def _check_map(self, serial: str, fp: list, labels=None) -> bool:
        """Compare with the saved map, marking it stale or not; True = a re-map is due (stale, or suspect). Stale:
        the map was made for other hardware (fingerprint), or one of its labels is not a slot of the current layout
        (a renamed label; keys under an older external label were already renamed by `ams.load_map`)."""
        m = ams.load_map(serial)
        if not m.slots:
            return False
        migrated = _migrate_clash_labels(m, labels)
        same = m.fingerprint is None or layout.same_layout(m.fingerprint, fp)
        missing = sorted(k for k in m.slots if labels is not None and k not in labels)
        stale = not same or bool(missing)
        if m.fingerprint is None:
            new_fp = fp
            log.info("mapping on %s: the slot map adopted the printer's current layout", registry.log_label(serial))
        else:
            new_fp = _merge_fp(m.fingerprint, fp) if same else m.fingerprint
        if not migrated and new_fp == m.fingerprint and stale == m.stale:
            return stale or m.suspect
        if stale and not m.stale:
            log.warning("mapping on %s: the slot map is stale (%s)", registry.log_label(serial),
                        "the printer's AMS layout changed" if not same else f"no slot {', '.join(missing)} now")
        m.fingerprint, m.stale = new_fp, stale
        try:
            ams.save_map(serial, m)
        except OSError:
            log.exception("mapping on %s: cannot save the slot map", registry.log_label(serial))
        return m.stale or m.suspect

    def _due(self, serial: str, seen: _Seen, report: dict, now: float) -> bool:
        if seen.tries >= REMAP_TRIES or now - seen.since < self._settle:
            return False
        if seen.last_try is not None and now - seen.last_try < self._retry:
            return False
        gs = status._s(status._d(report).get('gcode_state'))
        if not gs or gs == 'UNKNOWN' or gs in status.ACTIVE:
            return False
        if self._m.state(serial) not in slottest.ONLINE or self._mapper.in_progress(serial):
            return False
        if not config.load().get('auto_remap', True):
            seen.last_try = now                  # off: look at the config again a retry interval later
            return False
        m = ams.load_map(serial)
        if not (m.stale or m.suspect):           # a job (manual or ours) already made a fresh map
            seen.pending = False
            return False
        from ..plugins.print_management import control_gate

        try:
            with control_gate.acquire_printer(serial, "auto_remap"):
                return True
        except control_gate.ControlBlocked:
            return False

    def _start(self, serial: str) -> None:
        def go():
            try:
                self._mapper.start(serial, auto=True)
                log.info("mapping on %s: re-mapping, the AMS layout changed", registry.log_label(serial))
            except Exception as e:  # noqa: BLE001 - busy, offline, a load running: tried again later
                log.warning("mapping on %s: automatic re-map not started (%s: %s)", registry.log_label(serial), type(e).__name__, e)
        if self._sync:
            go()
        else:
            threading.Thread(target=go, name=f"remap-{serial}", daemon=True).start()
