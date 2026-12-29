"""Ingest private facts on the existing printer watcher; never change inventory or dispatch work."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
from uuid import uuid4

from ... import config, datastore_mode, demo, elapsed
from ...bridge import usage
from ...bridge.klipper import usage as klipper_usage
from ...enterprise import store
from ...enterprise.store.repos import production_gateway_status, production_jobs, production_runs
from ...modules import ModuleError
from . import service
from .fleet import FleetObservations, SupersededObservation


log = logging.getLogger(__name__)  # Keep private printer identifiers and upstream exceptions out of shared diagnostics.
_TASK = "production_ingest"  # Process-granted PostgreSQL task with owner-defined narrow functions.
_CLOCK_STEP = 1.0  # Seconds an enrollment's time may lie ahead of the Hub's clock before the clock counts as set back.


def _references(family, pid, offset, material=None, limit=128):
    """Read registered source history once for bounded observation and accounting batches."""
    from ...analytics import configured_usage_registry

    readers = configured_usage_registry()
    if family not in {"bambu", "klipper"} or family not in readers.keys():
        return [], 0
    rows = readers.get(family)(pid, 400)
    # Iterate oldest first. Rotate bounded DB batches so a large history cannot
    # permanently hide older records behind the latest page. IDs dedupe on restart.
    rows = list(reversed(rows))
    unsure = usage.repeats(rows, undone_charged=True) if family == "bambu" else set()  # not a run until it is known to be one
    if offset >= len(rows):
        offset = 0
    batch = rows[offset:offset + limit]
    references = []
    for row in batch:
        key = row.get("id")
        if row.get("error") in ("deduction_uncertain", "settlement_unsaved"):  # not final: its id is taken in once, with its outcome
            continue
        if "print_repeated" in (row.get("error"), row.get("why")) or row.get("print_id") in unsure:  # no print of its own, or perhaps none
            continue
        if not isinstance(key, str) or not 1 <= len(key) <= 160:
            continue
        at = row.get("ended")
        if family == "bambu":
            try:
                when = datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
                at = when.timestamp() if when.tzinfo else None
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                continue
        if type(at) not in (float, int) or not math.isfinite(at) or not 0 < at <= 253402300799:
            continue
        source_run = row.get("job" if family == "klipper" else "print_id")
        if not isinstance(source_run, str) or not 1 <= len(source_run) <= 160:
            source_run = None
        references.append({"id": key, "at": at, "run": source_run})
        if material is not None:
            material.append(row)
    following = offset + len(batch)
    return references, following if following < len(rows) else 0


def _before(sample, changed_at, known):
    """Whether the sample's job report may have come before the enrollment. One that came after this collector had read
    the enrollment (`known`, on the clock that no setting moves) cannot, whatever the date and time say."""
    first = getattr(sample, "reported_first", None)
    if first is None:
        return False
    mark = getattr(sample, "reported_mark", None)
    if mark is not None and mark >= known:
        return False
    # A clock set forward moves a report's time past an enrollment that came after the report. The times compare only
    # while nothing has set the clock since the report: an enrollment after it then has a later time on the same clock.
    return first < changed_at or not getattr(sample, "reported_settled", True)


def _moved(sample, changed_at, known):
    """Whether the Hub's date and time may have been set since this collector read the enrollment: the system reported
    a setting since, or the enrollment's time lies ahead of the clock (it was stamped while the clock stood ahead). The
    times of the sample and the enrollment then say nothing about their order; this collector's own order does: the
    sample was taken after the read."""
    return elapsed.last_set() >= known or changed_at > sample.sampled_at + _CLOCK_STEP


class ExternalRuns:
    def __init__(self, fleet):
        self.fleet = fleet
        self.session = None
        self.after = ""
        self.offsets = {}
        self.known = {}  # {printer: (enrollment, mark when this collector first read that enrollment)}

    def tick(self):
        cfg = config.load()
        if not isinstance(cfg.get("modules"), dict) or cfg["modules"].get("print_management") is not True or demo.is_on():
            self.reset()
            return
        try:
            cfg = service.require_capability("core", during_drain=True)
            writer = store.get().write
            if writer is None:
                self.reset()
                return
            with writer.task(_TASK) as tx:
                production_runs.publish_health(tx, draining=cfg.get("print_management", {}).get("draining") is True)
                if self.fleet is None:
                    return
                rows = production_runs.targets(tx, self.after)
                gateway = getattr(self.fleet, "gateway", None)
                ids = [r[0] for r in rows]
                enrollments = production_gateway_status.enrollments(tx, ids)
                stations = (production_runs.reviewed_stations(tx, ids) if isinstance(self.fleet, FleetObservations)
                            and service.capability_enabled("manual_execution", cfg, during_drain=True) else {})
        except (ModuleError, store.StoreError):
            self.reset()
            return
        read = elapsed.seconds()        # after the read: every enrollment it returned was made before this mark
        for pid, (enrollment, _changed) in enrollments.items():
            if self.known.get(pid, (None,))[0] != enrollment:
                self.known[pid] = (enrollment, read)
        if self.session is None:
            self.session = uuid4().hex
        blocked = None
        for pid, generation, epoch in rows:
            try:
                if pid not in enrollments:
                    continue
                enrollment, changed_at = enrollments[pid]
                if isinstance(self.fleet, FleetObservations):
                    sample = self.fleet.observe(pid, generation=generation, enrollment=enrollment, event_epoch=epoch, station=stations.get(pid))
                else:
                    sample = self.fleet.observe(pid, generation=generation)
                references, following = [], 0
                if sample.connectivity != "unsupported":
                    try:
                        references, following = _references(sample.family, pid, self.offsets.get(pid, 0))
                    except (usage.UsageError, OSError, ValueError) as exc:
                        if datastore_mode.refusal_from(exc) is not None:
                            raise
                        log.warning("print management usage reader unavailable")
                before = _before(sample, changed_at, self.known[pid][1])
                moved = lambda: _moved(sample, changed_at, self.known[pid][1])  # noqa: E731 - read only where a branch needs it, as `sampled_at` was before
                if before and sample.connectivity in ("online", "stale") and hasattr(self.fleet, "ask"):
                    self.fleet.ask(pid)
                if not before:
                    with writer.task(_TASK) as tx:
                        production_runs.record(tx, pid, epoch, self.session, sample, references, enrollment,
                                               **({"station":stations[pid]} if pid in stations else {}))
                evidence = getattr(sample, "managed_evidence", None)
                if (evidence is not None and not before and sample.connectivity=="online" and sample.reported_at is not None
                        and (moved() or sample.reported_at>=changed_at)
                        and service.capability_enabled("manual_execution", cfg, during_drain=True)):
                    with writer.task("production_run_observe") as tx:
                        production_jobs.observe_attempt(tx,observation_id=evidence.observation_id,attempt_id=evidence.attempt_id,
                            printer_id=pid,generation=generation,run=evidence.run,state=evidence.state,
                            artifact_digest=evidence.artifact_digest,plate_id=evidence.plate_id,operation_id=evidence.operation_id,
                            occurred_at=datetime.fromtimestamp(sample.reported_at,timezone.utc),proof=evidence.proof,
                            epoch=epoch,enrollment=enrollment)
                if gateway is not None and not before and (moved() or sample.sampled_at >= changed_at and (
                        sample.reported_at is None or sample.reported_at >= changed_at)):
                    gateway.publish(pid, str(epoch), self.session, enrollment, sample)
                if following:
                    self.offsets[pid] = following
                else:
                    self.offsets.pop(pid, None)
            except Exception as exc:  # noqa: BLE001 - preserve wrapped inventory refusals too
                refused = datastore_mode.refusal_from(exc)
                if refused is not None:
                    blocked = blocked or refused
                    continue
                if not isinstance(exc, (SupersededObservation, ModuleError, store.StoreError, usage.UsageError, OSError, ValueError)):
                    raise
                log.warning("print management observation could not be recorded")
        self.after = rows[-1][0] if len(rows) == 32 else ""
        if blocked is not None:
            raise blocked  # Report once through the watcher without starving other printers.

    def reset(self):
        if self.session is not None:
            gateway = getattr(self.fleet, "gateway", None)
            if gateway is not None:
                gateway.reset()
        # A disabled/unavailable interval breaks knowledge of run continuity.
        self.session = None
        self.after = ""
        self.offsets.clear()
        self.known.clear()
