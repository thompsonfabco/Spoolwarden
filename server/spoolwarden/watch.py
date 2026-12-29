"""The watcher: writes the events of both printer families' listeners, and the Hub's 5-minute loop.

Printer events (`Watcher`): it listens to the Bambu `Manager` (report listener) and the `KlipperFamily` (`status`
and `job_ended` events) through their existing hooks and writes print.started / paused / runout / resumed /
finished / failed, printer.error and printer.offline / online with their conditions. The first sight of a printer
after the Hub starts writes nothing (it only learns the state; a condition left raised by an earlier run is cleared
as `reconciled` if it is no longer true), and neither do the kit's own slot-mapping (calibration) jobs.

How runout is told from another pause: Bambu, the stage "Paused: filament runout"; Klipper, a
filament switch or motion sensor reporting no filament, or the filament system's active slot reporting none, at the
pause. A pause is decided when the answer is clear or `PAUSE_SETTLE` seconds after it began (Moonraker and Bambu may
send the state and the stage or sensor in separate messages); where the Hub cannot tell, the event is print.paused
with reason `unknown`, so the person is still alerted.

The loop (`Loop`, every 5 minutes): the disk (storage.low / storage.ok), low spools (spool.low / spool.ok), the Weigh
Station (device.down / device.up), the Checks rows (check.failed / check.ok), the reconciliation of raised conditions
and, once a day, the deletion of old month files (`events.keep_days`). No texts are built here (EA3).
"""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import logging
import math
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4, uuid5

from . import alerts, config, database_ask, datastore_mode, elapsed, event_sink, iso_time, rule_execution, safe_fs
from .profiles import statexml
from .bridge import registry, status
from .bridge.usage import CALIB_PREFIXES

log = logging.getLogger("spoolwarden.watch")

PAUSE_SETTLE = 2.0          # seconds to wait for the stage or the sensor that says why a print paused
POLL = 5.0                  # seconds between looks at whether each printer answers
OFFLINE_GRACE = 30.0        # seconds a printer must stay offline before printer.offline (a reconnect is not news)
ERROR_REPEAT = 1800.0       # seconds before the same printer error code of the same printer is told again
BAMBU_ONLINE = ("connected", "needs_developer_mode")
KLIPPER_ONLINE = ("connected", "unknown_model")
ACTIVE = ("RUNNING", "PAUSE")
HUB = {"type": "hub"}
RUNOUT_STAGE = 6            # status.STAGES[6] = "Paused: filament runout"
USER_STAGE = 16             # "Paused by user"


def _subject(pid: str) -> dict:
    p = registry.load().get(pid)
    return {"type": "printer", "id": pid, "name": registry.display_name(p) if p else pid}


class _Printer:
    def __init__(self):
        self.state: str | None = None        # RUNNING / PAUSE / FINISH / FAILED / IDLE / OTHER; None = not seen yet
        self.job = ""
        self.percent = 0                     # the last percent seen while the job was active (for a job that ends unseen)
        self.started_at: float | None = None
        self.pending = False                 # a pause is waiting for its reason
        self.timer: threading.Timer | None = None
        self.errors: set[str] = set()        # printer error codes there now (a code gone and back is new again ...)
        self.told: dict[str, float] = {}     # ... unless it was told in the last ERROR_REPEAT seconds: code -> clock
        self.online: bool | None = None      # None = not known; False = known offline (told or first sight)
        self.offline_told = False
        self.offline_since: float | None = None


def _attempt(paused, name, fn, *args):
    """Keep independent work running and log only changes to a store's refusal or to the database being away."""
    from .enterprise.store.errors import StoreUnavailable

    try:
        value = fn(*args)
    except Exception as exc:
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            state = (refused.reason, refused.action)
        elif isinstance(exc, StoreUnavailable):
            state = (exc.reason or "unavailable", "the database cannot be reached")
        else:
            raise
        if paused.get(name) != state:
            log.warning("watcher: %s paused (%s): %s", name, *state)
            paused[name] = state
        return None
    if paused.pop(name, None) is not None:
        log.info("watcher: %s resumed", name)
    return value


class Watcher:
    """Turns what the printers report into events. `sink` (default: the sink in force) takes them; `mapping_busy(id)`
    says the kit's own slot mapping runs on a printer (its jobs write no event)."""

    def __init__(self, sink=None, *, mapping_busy=None, settle: float = PAUSE_SETTLE, grace: float = OFFLINE_GRACE,
                 clock=time.monotonic):
        self._sink = sink
        self._busy = mapping_busy or (lambda pid: False)
        self.settle, self.grace, self._clock = settle, grace, clock
        self._lock = threading.RLock()
        self._p: dict[str, _Printer] = {}
        self._production_ingest = None  # Opt-in ingestion shares the watcher and its live dispatcher.
        self._bambu = None
        self._klipper = None
        from .printer_observations import Recorder
        self._observations = Recorder()  # Retained connection and print-state intervals for this watcher.
        self._extension_seen = set()  # reset after disconnect; never infer unseen job transitions
        self._paused = {}  # Last refusal per periodic job, cleared when the job recovers.
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- wiring
    @property
    def sink(self):
        return self._sink if self._sink is not None else event_sink.sink()

    def attach(self, bambu=None, klipper=None, providers=None) -> "Watcher":
        """Listen to the Bambu Manager and the KlipperFamily (either may be None)."""
        self._bambu, self._klipper = bambu, klipper
        self._providers = providers
        self._production_ingest = None
        if providers is not None and hasattr(providers, "production_fleet"):
            from .plugins.print_management.external_runs import ExternalRuns
            self._production_ingest = ExternalRuns(providers.production_fleet)
        if bambu is not None:
            bambu.add_listener(self.on_report)
        if klipper is not None:
            klipper.add_listener(self.on_klipper)
        return self

    def start(self) -> None:
        """Look at whether each printer answers every POLL seconds, on a thread of its own."""
        self._stop.clear()

        def run():
            while not self._stop.wait(POLL):
                try:
                    self.poll()
                except Exception:  # noqa: BLE001 - the watcher must outlive an odd printer
                    log.exception("watcher: poll failed")
        self._thread = threading.Thread(target=run, name="event-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for p in self._p.values():
                if p.timer is not None:
                    p.timer.cancel()
        if self._thread is not None:
            self._thread.join(2)
            self._thread = None

    def flush(self) -> None:
        """Decide every waiting pause now (tests, shutdown)."""
        for pid in [k for k, p in list(self._p.items()) if p.pending]:
            self._decide(pid, final=True)

    # ---- writing
    def _write(self, kind: str, pid: str, data: dict | None = None, **kw):
        return self.sink.write(kind, _subject(pid), HUB, data, **kw)

    def _run(self, pid: str, job: str = "") -> str:
        run = event_sink.runs.current(pid)
        return run or event_sink.runs.begin(pid, job)

    def _clear(self, pid: str, key: str, reason: str = "reconciled") -> None:
        self.sink.write("condition.cleared", _subject(pid), HUB, {"key": key, "reason": reason})

    # ---- Bambu
    @staticmethod
    def bambu_view(report: dict) -> dict:
        """The report as the watcher reads it: state, job, percent, stage number and text, print error, HMS codes."""
        p = status._d(report)
        gs = status._s(p.get("gcode_state")) or "UNKNOWN"
        stg = status._int(p.get("stg_cur"), -1)
        active = gs in ("RUNNING", "PAUSE", "PREPARE", "SLICING")
        return {"state": {"PREPARE": "RUNNING", "SLICING": "RUNNING"}.get(gs, gs) if active
                else gs if gs in ("FINISH", "FAILED", "IDLE") else "OTHER",
                "job": status._s(p.get("subtask_name")) or "", "percent": status._int(p.get("mc_percent"), 0) or 0,
                "stage_no": stg if active else -1,
                "stage": status.STAGES.get(stg, f"Stage {stg}") if active and 0 <= stg < 255 else "",
                "error": status._print_error(p),
                "hms": {status.hms_code(e): status.hms_text(status.hms_code(e)) for e in status._l(p.get("hms"))}}

    def on_report(self, serial: str, report: dict, first: bool) -> None:
        """The Bambu Manager's report listener (the MQTT thread of that printer)."""
        if not isinstance(report.get("gcode_state"), str):
            return
        try:
            _attempt(self._paused, f"report {serial}", self._step, serial, self.bambu_view(report), first,
                     lambda: self.bambu_view(self._bambu.wait_report(serial, lambda r: True, 0) or report), True)
        except Exception:  # noqa: BLE001 - never break the printer's report thread
            log.exception("watcher: report of %s", serial)

    # ---- Klipper
    @staticmethod
    def klipper_view(v: dict) -> dict:
        """`KlipperFamily.live()` as the watcher reads it. A sensor or the active slot saying no filament is runout
        evidence; sensors or a slot all saying filament is present is evidence the pause is not a runout."""
        ps = v.get("print")
        state = {"printing": "RUNNING", "paused": "PAUSE", "complete": "FINISH", "cancelled": "FAILED",
                 "error": "FAILED", "standby": "IDLE"}.get(ps, "OTHER")
        evidence = list(v.get("sensors", {}).values()) + ([v["slot"]["present"]] if v.get("slot") else [])
        return {"state": state, "job": v.get("job") or "", "percent": v.get("percent") or 0,
                "fail": ps if ps in ("cancelled", "error") else None, "error": v.get("message") or "",
                "runout": (False in evidence) if evidence else None, "slot": (v.get("slot") or {}).get("label", ""),
                "hms": {}}

    def on_klipper(self, pid: str, event: str, data) -> None:
        """The KlipperFamily's listener: `status` (a delta arrived) and `job_ended` matter."""
        if event not in ("status", "job_ended") or self._klipper is None:
            return
        def handle():
            v = self._klipper.live(pid, slot=False)
            if v is None:
                return
            if v["print"] == "paused":                  # the filament system is read only for a pause
                v = self._klipper.live(pid) or v
            if event == "job_ended":
                self._ended_without_state(pid)
            elif v["state"] in KLIPPER_ONLINE:
                self._step(pid, self.klipper_view(v), False,
                           lambda: self.klipper_view(self._klipper.live(pid) or v))

        try:
            _attempt(self._paused, f"klipper {pid}", handle)
        except Exception:  # noqa: BLE001
            log.exception("watcher: klipper %s", pid)

    def _ended_without_state(self, pid: str) -> None:
        """Klipper shut down in the middle of a job: no end state arrives, the job just ended (an error)."""
        with self._lock:
            p = self._p.get(pid)
            if p is None or p.state not in ACTIVE or self._skip(pid, p.job):
                return
            self._finish(pid, p, "FAILED", {"percent": p.percent, "job": p.job, "fail": "error",
                                       "error": "klippy_shutdown"})

    # ---- the one state machine
    def _skip(self, pid: str, job: str) -> bool:
        return self._busy(pid) or bool(job) and job.startswith(CALIB_PREFIXES)

    def _step(self, pid: str, obs: dict, first: bool, reader, bambu: bool = False) -> None:
        with self._lock:
            p = self._p.setdefault(pid, _Printer())
            prev, new = p.state, obs["state"]
            p.observed_at = self._clock()
            p.observed_fault = bool(obs.get("error") or obs.get("hms"))
            if obs["job"]:
                p.job = obs["job"]
            if new in ACTIVE and obs.get("percent"):
                p.percent = obs["percent"]
            if prev is None or first:                         # first sight: learn, write nothing
                p.state = new
                p.errors = (set(obs["hms"]) | ({obs["error"]} if obs["error"] else set())) if bambu else set()
                if new != "PAUSE" and self.sink.is_raised(f"print-paused:{pid}"):
                    self._clear(pid, f"print-paused:{pid}")
                if new in ACTIVE:
                    p.started_at = None
                return
            if not self._skip(pid, obs["job"]):
                if p.pending and prev == new == "PAUSE":          # the stage or sensor that says why may just have come
                    self._decide(pid, final=p.timer is None, obs=obs)
                self._transition(pid, p, prev, new, obs, reader)
                # A refused transition can retry. A later error event must not repeat a completed transition.
                p.state = new
                if bambu:
                    self._errors(pid, p, obs)
            else:
                p.state = new
            if new not in ACTIVE and p.pending:
                self._cancel_pause(p)

    def _transition(self, pid, p, prev, new, obs, reader) -> None:
        was = prev in ACTIVE
        if new == "RUNNING":
            if prev == "PAUSE":
                self._cancel_pause(p)               # paused and running again before its reason came: no news
                if self.sink.is_raised(f"print-paused:{pid}"):
                    self._write("print.resumed", pid, {"job": p.job, "run": self._run(pid, p.job)})
            elif not was:
                run = event_sink.runs.begin(pid, p.job)
                p.started_at = time.time()
                self._write("print.started", pid, {"job": p.job, "printer": pid, "run": run})
        elif new == "PAUSE" and prev == "RUNNING":
            p.state = new  # A pending pause has its own retry path.
            p.pending = True
            if not self._decide(pid, final=False, obs=obs):
                p.timer = threading.Timer(self.settle, self._decide, (pid, True, None, reader))
                p.timer.daemon = True
                p.timer.start()
        elif new in ("FINISH", "FAILED") and was:
            self._finish(pid, p, new, obs)
        elif new in ("IDLE", "OTHER") and was and self.sink.is_raised(f"print-paused:{pid}"):
            self._clear(pid, f"print-paused:{pid}")            # the print is gone without an end state
            event_sink.runs.end(pid)

    def _finish(self, pid: str, p: _Printer, new: str, obs: dict) -> None:
        self._cancel_pause(p)
        run = self._run(pid, p.job)
        if new == "FINISH":
            mins = round((time.time() - p.started_at) / 60) if p.started_at else None
            self._write("print.finished", pid, {"job": p.job, "minutes": mins, "run": run})
        else:
            reason = obs.get("fail") or ("error" if obs.get("error") else "unknown")   # Bambu: see the module doc
            self._write("print.failed", pid, {"job": p.job, "percent": obs["percent"], "reason": reason,
                                              "error": obs.get("error") or None, "run": run})
        p.state = new
        event_sink.runs.end(pid)

    def _cancel_pause(self, p: _Printer) -> None:
        p.pending = False
        if p.timer is not None:
            p.timer.cancel()
            p.timer = None

    def _decide(self, pid: str, final: bool, obs: dict | None = None, reader=None) -> bool:
        """Keep a refused pause pending for the next report, timer or flush."""
        return bool(_attempt(self._paused, f"pause {pid}", self._write_pause, pid, final, obs, reader))

    def _write_pause(self, pid, final, obs, reader) -> bool:
        with self._lock:
            p = self._p.get(pid)
            if p is None or not p.pending or p.state != "PAUSE":
                return False
            if final and p.timer is not None:
                p.timer.cancel()
                p.timer = None  # If refused, the next pause report is already due for a final decision.
            if obs is None:
                try:
                    obs = reader() if reader else None
                except Exception as exc:  # noqa: BLE001
                    if datastore_mode.refusal_from(exc) is not None:
                        raise
                    log.exception("watcher: reading %s for its pause", pid)
                    obs = None
                if obs is None:
                    obs = {"state": "PAUSE", "job": p.job, "percent": p.percent, "hms": {}}
                if obs["state"] != "PAUSE":
                    return False
            kind, data = self._reason(obs, final)
            if kind is None:
                return False
            data.update(job=obs["job"] or p.job, percent=obs["percent"], run=self._run(pid, p.job))
            self._write(kind, pid, data)
            self._cancel_pause(p)
            return True

    @staticmethod
    def _reason(obs: dict, final: bool) -> tuple[str | None, dict]:
        """(event kind, its values) for a pause, or (None, {}) while the reason may still arrive."""
        if "stage_no" in obs:                                   # Bambu
            n = obs["stage_no"]
            if n == RUNOUT_STAGE:
                return "print.runout", {}
            if obs["error"] or (obs["stage"].startswith("Paused:")):
                return "print.paused", {"reason": "error", "stage": obs["stage"] or None}
            if n == USER_STAGE:
                return "print.paused", {"reason": "user", "stage": obs["stage"]}
            return ("print.paused", {"reason": "unknown", "stage": obs["stage"] or None}) if final else (None, {})
        if obs.get("runout"):                                   # Klipper: a sensor or the slot says no filament
            return "print.runout", ({"slot": obs["slot"]} if obs.get("slot") else {})
        if not final:
            return None, {}
        if obs.get("error"):
            return "print.paused", {"reason": "error", "stage": obs["error"]}
        if obs.get("runout") is False:                          # the sensors say filament is there: not a runout
            return "print.paused", {"reason": "user"}
        return "print.paused", {"reason": "unknown"}            # no sensor to ask (the fallback)

    def _errors(self, pid: str, p: _Printer, obs: dict) -> None:
        """printer.error for each error code that was not there before (HMS codes and the print error)."""
        now = {**obs["hms"], **({obs["error"]: obs.get("stage") or ""} if obs["error"] else {})}
        at = self._clock()
        # Remember cleared codes and each completed alert even if a later write is refused.
        p.errors.intersection_update(now)
        p.told = {c: t for c, t in p.told.items() if at - t < ERROR_REPEAT}
        for code, text in now.items():
            if code not in p.errors and code not in p.told:
                self._write("printer.error", pid, {"code": code, "text": text})
                p.told[code] = at
            p.errors.add(code)

    # ---- do the printers answer
    def _online(self, pid: str, family: str) -> bool | None:
        """True answering, False offline, None not decided (connecting, wrong code ...)."""
        if family == "klipper":
            st = self._klipper.state(pid) if self._klipper is not None else None
            return True if st in KLIPPER_ONLINE else False if st == "offline" else None
        if family != "bambu":
            dispatcher = getattr(self, "_providers", None)
            st = dispatcher.state(pid) if dispatcher is not None else None
            return True if st == "connected" else False if st == "offline" else None
        st = self._bambu.state(pid) if self._bambu is not None else None
        return True if st in BAMBU_ONLINE else False if st == "offline" else None

    def _poll_extension_job(self, pid, online):
        """Use observed common states only; a disconnect is not a failed print."""
        dispatcher = getattr(self, "_providers", None)
        if dispatcher is None or online is not True:
            self._extension_seen.discard(pid)
            p = self._p.get(pid)
            if p is not None:
                self._cancel_pause(p)
            return
        report = dispatcher.status(pid)
        if not report or report.get("gcode_state") not in ("RUNNING", "PAUSE", "FINISH", "FAILED", "IDLE"):
            self._extension_seen.discard(pid)
            p = self._p.get(pid)
            if p is not None:
                self._cancel_pause(p)
            return
        obs = {"state": report["gcode_state"], "job": report.get("job") or "",
               "percent": report.get("percent") or 0, "hms": {}, "error": "", "runout": None}
        first = pid not in self._extension_seen
        self._extension_seen.add(pid)
        self._step(pid, obs, first, None)

    def poll(self) -> None:
        """Write printer.offline / printer.online, and clear what a removed printer left raised."""
        _attempt(self._paused, "printer poll", self._poll_printers)
        if self._production_ingest is not None:
            _attempt(self._paused, "production ingest", self._production_ingest.tick)

    def _poll_printers(self):
        printers = {s: p for s, p in registry.load().items() if p.configured}
        now = self._clock()
        with self._lock:
            from . import work_admission
            admission = {}
            requested = 0
            if self._thread is not None and printers:
                requested = _attempt(self._paused, "admission request", work_admission.request_time) or 0
            for pid, pr in printers.items():
                on = self._online(pid, pr.family)
                if pr.family not in ("bambu", "klipper"):
                    self._poll_extension_job(pid, on)
                if self._thread is not None:
                    status = self._p.get(pid)
                    fresh = status and now - getattr(status, "observed_at", -float("inf")) <= 120
                    phase = status.state if fresh else None
                    if fresh and phase not in ACTIVE and getattr(status, "observed_fault", False):
                        phase = "ERROR"
                    _attempt(self._paused, f"observation {pid}", self._observations.observe,
                             pid, on, phase, now, time.time())
                    source = work_admission.source(pid, marked=True)
                    if pr.family == "bambu" and requested > source.get("observed", 0) and on is True:
                        self._bambu.request_pushall(pid)
                    if source.get("family") == pr.family:
                        admission[pid] = {**source, "online": on}
                if on is None:
                    continue
                p = self._p.setdefault(pid, _Printer())
                key = f"printer-offline:{pid}"
                if on:
                    p.offline_since = None
                    if p.online is not True and self.sink.is_raised(key):
                        if p.online is False and p.offline_told:
                            self._write("printer.online", pid)
                        else:
                            self._clear(pid, key)
                    p.online, p.offline_told = True, False
                elif p.online is None:
                    p.online = False                               # first sight: learn, write nothing
                elif p.online:
                    p.offline_since = p.offline_since if p.offline_since is not None else now
                    if now - p.offline_since >= self.grace:
                        self._write("printer.offline", pid)
                        p.online, p.offline_told = False, True
            if printers and self._thread is not None and requested:
                _attempt(self._paused, "admission publish", work_admission.publish, admission, time.time())
            self._extension_seen.intersection_update(printers)
            self._forget_removed(printers)

    def _forget_removed(self, printers: dict) -> None:
        """A removed printer: its raised conditions are cleared at once (`subject_removed`), its state forgotten."""
        for ev in self.sink.conditions():
            key = ev["condition"]["key"]
            base, _, pid = key.partition(":")
            if base in ("print-paused", "printer-offline") and pid and pid not in printers:
                self._clear(pid, key, "subject_removed")
        for pid in [k for k in self._p if k not in printers]:
            if self._p[pid].timer is not None:
                self._p[pid].timer.cancel()
            del self._p[pid]
            event_sink.runs.forget(pid)

    def reconcile(self) -> None:
        """Clear a print-paused condition whose printer is known and not paused (the loop's every-5-minutes check)."""
        with self._lock:
            for ev in self.sink.conditions():
                base, _, pid = ev["condition"]["key"].partition(":")
                p = self._p.get(pid)
                if base == "print-paused" and p is not None and p.state not in (None, "PAUSE") and not p.pending:
                    self._clear(pid, ev["condition"]["key"])


# ---------------------------------------------------------------- the 5-minute loop

EVERY = 300.0               # seconds between rounds
PRUNE_EVERY = 86400.0       # old month files are deleted once a day
FIRST_AFTER = 30.0          # seconds after the Hub starts until the first round (services are still starting)
HUMIDITY_HYSTERESIS = 3     # % RH below humidity_high_pct before humidity.ok clears the condition


class _Away(Exception):
    """Rows could not be read: an empty list of conditions is no answer to compare with."""


def _conditions(sink) -> list:
    """The raised conditions; _Away when they, or anything read for this step before them, could not be read."""
    out = sink.conditions()
    if database_ask.step_missed():
        raise _Away
    return out


def _raised(sink, base: str) -> dict:
    """{suffix: the event that raised it} of the raised conditions whose key starts with `base:`."""
    out = {}
    for ev in _conditions(sink):
        b, _, rest = ev["condition"]["key"].partition(":")
        if b == base:
            out[rest] = ev
    return out


def check_disk(sink, settings: dict | None = None) -> None:
    """storage.low / storage.ok from the disk in the worst state: one event per limit passed; the
    disk falling from bad back to warn writes storage.low again, severity warn, `direction` down (never an alert)."""
    s = settings or alerts.load()
    fs = alerts.worst(alerts.filesystems(s))
    if fs is None:
        return
    raised = next((e for e in _conditions(sink) if e["condition"]["key"] == "storage-low"), None)
    data = {"free": fs["free"], "total": fs["total"], "percent": fs["percent_used"]}
    subject = {"type": "hub"}
    if fs["state"] == "ok":
        if raised is not None:
            sink.write("storage.ok", subject, HUB, {"free": fs["free"], "total": fs["total"]})
    elif raised is None or (raised["severity"] == "warn" and fs["state"] == "bad"):
        sink.write("storage.low", subject, HUB, data, severity=fs["state"])
    elif raised["severity"] == "bad" and fs["state"] == "warn":
        sink.write("storage.low", subject, HUB, {**data, "direction": "down"}, severity="warn")


def check_low(sm, sink=None, settings: dict | None = None) -> None:
    """spool.low for each opened spool that is at or under the threshold and not raised yet; spool.ok (or
    condition.cleared when the spool is gone) for each raised one that is not low any more. Nothing when Spoolman
    cannot be read."""
    from .inventory_client import InventoryError
    sink = sink if sink is not None else event_sink.sink()
    s = settings or alerts.load()
    try:
        spools = inventory_provider(sm).list_spools() or []
    except InventoryError as e:
        log.info("spools are not checked for running low: %s", e)
        return
    low = {r["id"]: r for r in alerts.running_low(spools, s)["spools"]}
    raised = _raised(sink, "spool-low")
    by_id = {sp.get("id"): sp for sp in spools}
    for sid, r in low.items():
        if str(sid) not in raised:
            sink.write("spool.low", event_sink.spool_subject(by_id[sid]), HUB,
                       {"spool": sid, "filament": r["filament"], "material": r["material"], "grams": r["remaining_g"],
                        "in_stock": r["in_stock"]})
    for key, ev in raised.items():
        if key.isdigit() and int(key) in low:
            continue
        subject = ev["subject"]
        if key.isdigit() and int(key) in by_id:               # above the threshold again, sealed or emptied
            sink.write("spool.ok", subject, HUB, {"spool": key})
            continue
        try:
            inventory_provider(sm).get_spool(key)
        except InventoryError as e:
            if e.status == 404:
                sink.write("condition.cleared", subject, HUB, {"key": f"spool-low:{key}", "reason": "subject_removed"})
            continue
        sink.write("spool.ok", subject, HUB, {"spool": key})  # archived: emptied


def check_devices(sink, station_url: str | None, devices: list[dict]) -> None:
    """device.down / device.up for the Weigh Station, when the Hub can ask it (its address is set and exactly one
    station is paired: the known limit of 0.6.2). Tag Readers are not covered."""
    from .station_client import station_reach
    reach = station_reach(devices, station_url)
    by_id = {d["id"]: d for d in devices}
    for key, ev in _raised(sink, "device-down").items():
        if key not in by_id:
            sink.write("condition.cleared", ev["subject"], HUB, {"key": f"device-down:{key}",
                                                                 "reason": "subject_removed"})
        elif key not in reach:                               # the address is gone or two stations are paired
            sink.write("condition.cleared", ev["subject"], HUB, {"key": f"device-down:{key}", "reason": "reconciled"})
    for did, up in reach.items():
        d = by_id[did]
        subject = {"type": "device", "id": did, "name": d.get("name") or ""}
        down = f"device-down:{did}"
        if not up and not sink.is_raised(down):
            sink.write("device.down", subject, HUB)
        elif up and sink.is_raised(down):
            sink.write("device.up", subject, HUB)


def _finite_num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _ams_rh(u: dict) -> float | None:
    raw = _finite_num(u.get("humidity_raw"))
    if raw is not None:
        return raw
    h = _finite_num(u.get("humidity"))
    return h if h is not None and h > 5 else None


def _humidity_step(sink, raised: dict, cond_suffix: str, subject: dict, rh: float, limit: int,
                   source: str, unit: str | None = None) -> None:
    data: dict = {"rh": round(rh, 1), "threshold": limit, "source": source}
    if unit is not None:
        data["unit"] = unit
    if cond_suffix not in raised:
        if rh >= limit:
            sink.write("humidity.high", subject, HUB, data, key=cond_suffix)
    elif rh <= limit - HUMIDITY_HYSTERESIS:
        sink.write("humidity.ok", subject, HUB, data, key=cond_suffix)


def check_humidity(sink, station_url: str | None = None, devices: list[dict] | None = None, *,
                   bambu=None, settings: dict | None = None, station_state=None, measurements=None) -> None:
    """humidity.high / humidity.ok with 3 % hysteresis for the Weigh Station's `air.rh` and Bambu AMS `humidity`."""
    s = settings or alerts.load()
    limit = s["humidity_high_pct"]
    raised = _raised(sink, "humidity-high")
    station_devs = [d for d in (devices or []) if d.get("type") == "station"]

    def ended(suffix: str, reason: str) -> None:
        sink.write("condition.cleared", raised[suffix]["subject"], HUB,
                   {"key": f"humidity-high:{suffix}", "reason": reason})

    if devices is not None:    # a station that is gone, or that nothing reads any more, sends no value
        paired = {f"station:{d['id']}" for d in station_devs}
        for suffix in raised:
            if not suffix.startswith("station:"):
                continue
            if suffix not in paired:
                ended(suffix, "subject_removed")
            elif not station_url or len(station_devs) != 1:
                ended(suffix, "reconciled")
    if station_url and len(station_devs) == 1:
        from .station_client import StationClient, StationUnreachable
        dev = station_devs[0]
        did = dev["id"]
        try:
            st = station_state(station_url) if station_state else StationClient(station_url, timeout=2, backoff=0).state()
        except StationUnreachable as e:
            log.debug("station humidity not read: %s", e)
            st = None
        if isinstance(st, dict):
            air = st.get("air")
            rh = _finite_num(air.get("rh")) if isinstance(air, dict) else None
            if rh is not None:
                if measurements is not None:
                    measurements.append(("environment.humidity", f"station:{did}", rh))
                _humidity_step(sink, raised, f"station:{did}",
                               {"type": "device", "id": did, "name": dev.get("name") or ""},
                               rh, limit, dev.get("name") or "Weigh Station")
            elif f"station:{did}" in raised:    # it answers, without a humidity
                ended(f"station:{did}", "reconciled")
    printers = {pid: pr for pid, pr in registry.load().items() if pr.configured and pr.family == "bambu"}
    for suffix in raised:
        if suffix.startswith("ams:") and suffix.split(":")[1] not in printers:
            ended(suffix, "subject_removed")
    if bambu is not None:
        for pid, pr in printers.items():
            # taken before the status: a first report that arrives between the two ends nothing
            report = (bambu.wait_report(pid, lambda r: True, 0)
                      if any(s.startswith(f"ams:{pid}:") for s in raised) else None)
            st = bambu.status(pid)
            if not isinstance(st, dict):
                continue
            pname = registry.display_name(pr)
            subject = {"type": "printer", "id": pid, "name": pname}
            sent = {}    # this printer's units that send a humidity now, and the ones that send none
            for u in st.get("ams") or []:
                if not isinstance(u, dict) or u.get("kind") == "ext":
                    continue
                uid = u.get("unit")
                rh = _ams_rh(u)
                sent[str(uid)] = rh is not None
                if rh is None:
                    continue
                ulabel = u.get("label") or str(uid)
                if measurements is not None:
                    measurements.append(("environment.humidity", f"ams:{pid}:{uid}", rh))
                _humidity_step(sink, raised, f"ams:{pid}:{uid}", subject,
                               rh, limit, f"{pname} AMS {ulabel}", unit=ulabel)
            held = [s for s in raised if s.startswith(f"ams:{pid}:") and not sent.get(s.rsplit(":", 1)[1])]
            # only a report that lists the units can say one is gone: before it, and out of reach, the alert stays
            ams = report.get("ams") if held and isinstance(report, dict) else None
            if isinstance(ams, dict) and isinstance(ams.get("ams"), list):
                for suffix in held:
                    ended(suffix, "reconciled" if suffix.rsplit(":", 1)[1] in sent else "subject_removed")


def row_key(row) -> str:
    """The key of a Checks row: its own `key` (every status.Row has one: the same whether the row is OK or needs a
    look). A row-like object without one (a test's) gets the group and the first two words of its text without digits."""
    k = getattr(row, "key", "")
    if k:
        return k
    words = "".join(c if c.isalpha() or c in " -" else " " for c in str(row.text)).lower().split()[:2]
    return f"{(getattr(row, 'group', '') or 'hub').lower()}.{'-'.join(words)}"


def check_rows(sink, rows) -> set[str]:
    """check.failed when a Checks row needs a look and none is raised for it; check.ok when a raised one is fine
    again; condition.cleared (feature_off) for a raised one whose row no longer exists. Rows that are notes or
    detail lines are not checks. A row that could not be read is left alone, and while anything was not read none is
    cleared as gone; returns the keys left alone."""
    rows = list(rows)                       # all made before what was read for them is looked at
    missed = database_ask.step_missed()     # whether a read failed while the rows were made
    database_ask.step()                     # each row says for itself whether it was read
    seen = {}
    left = set()                            # the keys that are not compared
    for r in rows:
        if getattr(r, "unread", False):
            left.add(row_key(r))
        if r.state in ("ok", "fail"):
            k = row_key(r)
            if not (k in seen and seen[k].state == "fail"):      # one key, one row: a row that needs a look is not hidden
                seen[k] = r
    raised = _raised(sink, "check")
    hub = {"type": "hub"}
    for key, r in seen.items():
        if key in left:
            continue
        if r.state == "fail" and key not in raised:
            sink.write("check.failed", hub, HUB, {"text": r.text}, key=key)
        elif r.state == "ok" and key in raised:
            sink.write("check.ok", hub, HUB, {"text": r.text}, key=key)
    for key, ev in raised.items():
        if key not in seen:
            if missed:                      # it may be missing because what names it was not read
                left.add(key)
            else:
                sink.write("condition.cleared", hub, HUB, {"key": f"check:{key}", "reason": "feature_off"})
    if missed and not left:                 # a read failed and no row says which: the wait is still logged
        left.add("part of the Checks")
    return left


# the file in the state folder that says an outage is open: it outlives a restart of the Hub. Not beside the event
# files, which are sealed in ENTERPRISE_PG
OUTAGE_MARK = "database-away"
# the steps of a round that compare what they see with the raised conditions, which live in the database
COMPARING = frozenset({"printers", "disk", "spools", "devices", "humidity", "checks", "prune"})


def _outage_mark():
    return config.paths().state / OUTAGE_MARK


def _read_mark(keep: bool = False) -> dict | None:
    """The open outage the mark holds: the id of its start event; when it was first seen, on the wall clock ("at") and as
    seconds of this boot ("boot", "run"); the database's clock at its last answer before ("seen"); and the times of the
    two events once they were worked out ("began", "closing"); and, when it began as a refused login, the reason's
    code ("refused"). None when there is no mark. A link, an empty or a damaged
    file is removed, unless `keep`: a reader that is not the watcher changes nothing."""
    path = _outage_mark()
    try:
        st = safe_fs.lstat(path)
        if st is None:
            return None
        if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            held = statexml.loads(safe_fs.read_bytes(path, 4096), OUTAGE_MARK)
            UUID(held["id"])
            if iso_time.parse_utc(held["at"]) and isinstance(held["run"], float):
                return {"id": held["id"], "at": held["at"], "run": held["run"],
                        **{key: held.get(key) or "" for key in ("boot", "seen", "began", "closing", "refused")}}
    except Exception:  # noqa: BLE001 - whatever it holds, it is not a mark
        log.warning("%s is not a note of an open outage", path, exc_info=True)
    if keep:
        return None
    try:
        safe_fs.unlink(path, missing_ok=True)
    except OSError as e:
        log.warning("%s cannot be removed: %s", path, e)
    return None


def _write_mark(held: dict | None) -> None:
    from . import backup_io
    if held is None:
        safe_fs.unlink(_outage_mark(), missing_ok=True)
    else:
        backup_io.write_atomic(_outage_mark(), statexml.dumps(OUTAGE_MARK, held), 0o600)


def _utc(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _boot() -> str:
    """The id of this boot, "" where there is none: `elapsed.seconds` is compared only within one."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return ""


def _began(held: dict, now: datetime) -> datetime:
    """When the outage `held` began, on the database's clock, which reads `now`."""
    if held["boot"] and held["boot"] == _boot():
        return now - timedelta(seconds=max(0.0, elapsed.seconds() - held["run"]))
    at = iso_time.parse_utc(held["at"])     # rebooted since: the wall clock, between the last answer and now
    seen = iso_time.parse_utc(held["seen"]) if held["seen"] else None
    return min(max(at, seen or (at if at.year >= 2000 else now)), now)


def outage_began() -> datetime | None:
    """When the open outage began, from the note the watcher keeps: the time of its start event, or until that is worked
    out the same reckoning on the Hub's clock. None without a note that can be read."""
    try:
        held = _read_mark(keep=True)
        if held is None:
            return None
        if held["began"]:
            return iso_time.parse_utc(held["began"])
        return _began(held, datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001 - a note that says no time: the reader has its own
        log.warning("the note of the open database outage says no time", exc_info=True)
        return None


class Loop:
    """Every 5 minutes: the disk, low spools, the Weigh Station, the Checks rows, the printers' raised conditions
    against the present state, and once a day the deletion of old month files. A step that fails is logged and the
    others still run. `rows()` gives the Checks rows (status.collect in the Hub), `devices()` the paired devices."""

    def __init__(self, sink=None, *, inventory=None, watcher: Watcher | None = None, rows=None, devices=None,
                 bambu=None, every: float = EVERY, first: float = FIRST_AFTER, clock=time.monotonic):
        self._sink = sink
        self.sm, self.watcher, self._rows, self._devices, self._bambu = inventory, watcher, rows, devices, bambu
        self.every, self.first, self._clock = every, first, clock
        self._last_prune: float | None = None
        self.telemetry = None  # optional Hub-owned durable history
        self.rule_journal = None  # optional Hub-owned operational intent journal
        self.hardware_readers = None  # trusted module polling registry
        self.klipper_catch_up = None  # in the Hub: records the jobs of Klipper printers that wait for a catch-up
        self.maintenance = None  # trusted periodic feature tasks
        self.production_health = None  # Optional health publisher on installations without printer families.
        self.build_wake = None  # builds.wake_pending in the Hub: called in every round the database answers
        self._away = False  # a round found the database away, and no build has been woken since
        self._outage: dict | None = None  # the open outage (see _read_mark): its end event is not yet kept
        self._marked: dict | None = None  # what the outage mark on disk says
        self._mark_read = False  # whether the mark of an earlier run has been looked at
        self._waiting: set[str] = set()  # what the alerts wait for, as last logged
        self._paused = {}  # Last refusal per periodic job, cleared when the job recovers.
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def sink(self):
        return self._sink if self._sink is not None else event_sink.sink()

    def start(self) -> None:
        self._stop.clear()

        def run():
            if self._stop.wait(self.first):          # let the services start before the first look at the Checks
                return
            self.tick()
            while not self._stop.wait(self.every):
                self.tick()
        self._thread = threading.Thread(target=run, name="event-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None

    def tick(self) -> None:
        left: set[str] = set()      # the keys and steps this round could not compare
        steps = [("printers", lambda: self.watcher.reconcile() if self.watcher else None),
                 ("disk", lambda: check_disk(self.sink)),
                 ("spools", lambda: check_low(self.sm, self.sink) if self.sm is not None else None),
                 ("idle devices", self._expire_devices),     # before "devices": a removed station is cleared at once
                 ("devices", self._check_devices),
                 ("humidity", self._check_humidity),
                 ("klipper jobs", lambda: self.klipper_catch_up() if self.klipper_catch_up else None),    # before "checks"
                 ("checks", lambda: left.update(check_rows(self.sink, self._rows())) if self._rows else None),
                 ("prune", self._prune),
                 ("hardware", self._check_hardware),
                 ("production health", lambda: self.production_health() if self.production_health else None),
                 ("rules", lambda: self.rule_journal.poll() if self.rule_journal else None),
                 ("rule actions", lambda: rule_execution.dispatch(self.rule_journal) if self.rule_journal else None),
                 ("maintenance", lambda: self.maintenance.tick() if self.maintenance else None)]
        with database_ask.once() as asked:
            database_ask.ask()
            self._note_database(asked)
            self._wake_build(asked)
            for name, step in steps:
                if name in COMPARING and database_ask.whole():
                    continue        # nothing to compare with: nothing is raised or cleared
                database_ask.step()
                try:
                    _attempt(self._paused, name, step)
                except _Away:
                    pass
                except Exception:  # noqa: BLE001 - one step must not stop the rest
                    log.exception("the 5-minute round: %s failed", name)
                if name in COMPARING and database_ask.step_missed():
                    left.add(f"the {name} check")
            self._say_waiting(left)
            self._note_database(asked)

    def _say_waiting(self, left: set[str]) -> None:
        """One log line when alerts begin to wait for something that could not be read, one when they no longer do."""
        if database_ask.whole():    # it hides what else waits: that is said, or taken back, once it is read again
            left = self._waiting | {"the database"}
        why = database_ask.say_unread()[0] if left - self._waiting else ""
        for name in sorted(left - self._waiting):
            log.warning("alerts wait: %s could not be read (%s)", name, why)
        for name in sorted(self._waiting - left):
            log.warning("alerts no longer wait for %s", name)
        self._waiting = left

    def _note_database(self, asked) -> None:
        """One event when an outage begins and one when it ends, none for the rounds between. Nothing here ends the
        round: an event that is refused or fails is tried again in the next one (D611)."""
        try:
            self._record_outage(asked)
        except Exception:  # noqa: BLE001 - the watcher's thread outlives any refusal of the note
            log.warning("the database outage event is not written; tried again in the next round", exc_info=True)

    def _wake_build(self, asked) -> None:
        """Wake the build a recorded request still waits for, and once more for a database that is back (D774). A mode
        that reads nothing from the database is never asked, so nothing is woken in it."""
        if asked.failed or asked.shut:
            self._away = True
        elif asked.answered and self.build_wake is not None:
            try:
                self.build_wake(self._away)
                self._away = False
            except Exception as e:  # noqa: BLE001 - tried again in the next round
                # the request could not be read: away, also when the question was counted as answered (heard just now)
                self._away = True
                log.warning("the pending profile build could not be woken: %s", type(e).__name__)

    def _record_outage(self, asked) -> None:
        """While the database is away only the mark is written; both events are, once it is back (D697). A database that
        refuses the Hub's login while no pool connection answers is the same (D733): one mark, so a refusal that turns
        into an outage or back is one story, told with the reason of its start."""
        if not self._mark_read:
            self._outage = _read_mark()
            self._marked = dict(self._outage) if self._outage else None
            self._mark_read = True
        if asked.failed or asked.shut:
            if self._outage is None:
                seen = database_ask.last_answer()
                self._outage = {"id": str(uuid4()), "at": _utc(datetime.now(timezone.utc)), "boot": _boot(),
                                "run": elapsed.seconds(), "seen": _utc(seen) if seen else "",
                                "refused": "" if asked.failed else database_ask.refusal_code(asked.refusal)}
            self._outage["began"] = self._outage["closing"] = ""    # an end that was not kept did not happen
        elif self._outage is not None:
            if asked.uses is False:     # the mode reads nothing from it: closed for that reason, not as reachable
                self._close({"state": "not used", "reason": f"database mode {asked.mode}"}, "warn",
                            datetime.now(timezone.utc))
            elif asked.answered and (now := asked.server_now()):
                try:    # what waited in the spool goes in first, so the rows of this round find it empty
                    from .enterprise.store import audit_spool
                    audit_spool.drain_service_spool()
                except Exception:  # noqa: BLE001 - it stays due, and the rows of this round say that events wait
                    log.warning("the events spooled during the outage are not written yet", exc_info=True)
                self._close({"state": "reachable"}, "ok", now)
        self._mark()

    def _close(self, data: dict, severity: str, now: datetime) -> None:
        """Write the start and then the end of the open outage; `now` is the time of its end, the first time round."""
        held = self._outage
        if not held["closing"]:
            held["began"], held["closing"] = _utc(_began(held, now)), _utc(now)
            self._mark()    # the file store knows an event sent again by its time, so a restart keeps these
        start = UUID(held["id"])
        began = {"state": "refused", "reason": held["refused"]} if held.get("refused") else {"state": "unreachable"}
        if (self._keep_db_state(began, "bad", start, held["began"])
                and self._keep_db_state(data, severity, uuid5(start, "end"), held["closing"])):
            self._outage = None

    def _keep_db_state(self, data: dict, severity: str, event_id: UUID, at: str) -> bool:
        kept = self.sink.keep("enterprise.db_state", {"type": "hub", "id": "enterprise_db", "name": "Enterprise database"},
                              HUB, data, severity=severity, event_id=event_id, at=iso_time.parse_utc(at))
        if not kept:
            log.warning("the database outage event is not kept; tried again in the next round")
        return kept

    def _mark(self) -> None:
        """Bring the mark on disk up to the outage in memory; a failure is tried again at the next call."""
        if self._outage == self._marked:
            return
        try:
            _write_mark(self._outage)
        except Exception as e:  # noqa: BLE001 - the mark only serves a restart: no end waits for it
            log.warning("the note of the open database outage is not written: %s", e)
            return
        self._marked = dict(self._outage) if self._outage else None

    def _check_hardware(self) -> None:
        if self.hardware_readers is not None:
            from .hardware_readers import poll

            poll(self.hardware_readers, self.telemetry)

    def _expire_devices(self) -> None:
        from . import demo, pairing
        days = (config.load().get("security") or {}).get("device_idle_days", 0)
        if type(days) is not int or not (days == 0 or 7 <= days <= 730) or demo.is_on():
            return              # a value the setting does not take removes nothing
        pairing.expire_idle(days)

    def _check_devices(self) -> None:
        from . import pairing
        devs = self._devices() if self._devices else pairing.devices()
        check_devices(self.sink, (config.load().get("station") or {}).get("url"), devs)

    def _check_humidity(self) -> None:
        from . import pairing
        devs = self._devices() if self._devices else pairing.devices()
        bambu = self._bambu if self._bambu is not None else (self.watcher._bambu if self.watcher is not None else None)
        cfg = config.load()
        measurements = [] if self.telemetry is not None and (cfg.get("telemetry") or {}).get("humidity_history") is True else None
        check_humidity(self.sink, (cfg.get("station") or {}).get("url"), devs, bambu=bambu,
                       **({"measurements": measurements} if measurements is not None else {}))
        if measurements:
            self.telemetry.record_many(measurements)

    def _prune(self) -> None:
        """Delete month files older than `events.keep_days` once a day (the only caller of the store's prune); with
        the Enterprise module on, the audit retention (`siem.retention_days`) when it is shorter (keep_days_now)."""
        from . import events
        now = self._clock()
        if self._last_prune is not None and now - self._last_prune < PRUNE_EVERY:
            return
        events.prune(keep_days_now(config.load()))     # refused while the database is held: asked again next round
        if self.telemetry is not None:
            self.telemetry.prune()
        self._last_prune = now


def keep_days_now(cfg: dict, cur=None) -> int:
    """The days the event store keeps: `events.keep_days`, or the Enterprise audit retention (`siem.retention_days`)
    when the module is on and that is set and shorter (the store keeps at least events.KEEP_MIN days either way).
    `cur`: the cursor of a move, which holds the database, so the policy is read over its own connection. Without
    it a database held by a move or a restore raises DatastoreRefused: nothing is judged by another value."""
    from .enterprise.store.errors import RestorePendingError

    keep = config.keep_days(cfg)
    try:
        from . import enterprise
        if enterprise.is_enabled(cfg):
            if cur is None:
                policy = enterprise.policy.load_policy()
            else:
                from .enterprise.store.repos import policy as policy_repo

                document = policy_repo.newest_document(cur)
                policy = enterprise.policy._parse_xml(document) if document else {}
            retention = int((policy.get("siem") or {}).get("retention_days") or 0)
            if retention > 0:
                keep = min(keep, retention)
    except datastore_mode.DatastoreRefused:
        raise
    except RestorePendingError as e:
        raise datastore_mode.DatastoreRefused(datastore_mode.RESTORE_INTERRUPTED, str(e)) from e
    except Exception:  # noqa: BLE001 - an unreadable policy keeps the setting events.keep_days
        log.warning("the audit retention could not be read; events.keep_days applies", exc_info=True)
    return keep
