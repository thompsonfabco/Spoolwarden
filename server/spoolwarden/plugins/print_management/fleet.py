"""Private production observations from the Hub's existing printer dispatcher."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from threading import Lock
from uuid import UUID

from ... import elapsed
from ...bridge import provider_status, registry
from ...core.plugins import enabled_trusted_plugins
from . import service


# Released provider job states, translated without inventing an idle transition.
_EXECUTION = {
    "IDLE": "idle", "PREPARE": "preparing", "SLICING": "preparing", "RUNNING": "printing",
    "PAUSE": "paused", "FINISH": "finished", "FAILED": "failed",
}
_STALE_SECONDS = 15  # Initial observation-age limit; never confers readiness.
_CLOCK_STEP = 1.0  # Seconds the Hub's date and time may differ from a report's age before they count as set anew.


class SupersededObservation(Exception):
    """The caller must discard this read and resolve the current registration."""


@dataclass(frozen=True)
class ManagedRunEvidence:
    """A trusted adapter can attach this typed record to the same read that supplies its private status."""
    observation_id: UUID  # Stable identity of the source record, including repeated delivery.
    attempt_id: UUID  # Managed attempt matched by the adapter's trusted operation correlation.
    plate_id: UUID  # Target physical work unit.
    operation_id: UUID  # Server-issued start operation independently identified by the adapter.
    artifact_digest: str  # Immutable artifact confirmed by the matched device record.
    run: str  # Exact source run identity.
    state: str  # Explicit observed outcome; ambiguous samples must use uncertain.
    proof: str  # Correlated observation, reconciliation, or affirmative no-start evidence.


@dataclass(frozen=True)
class PhysicalSnapshot:
    """A qualified adapter's complete report from the current connection."""
    tool: str  # Installed tool identity.
    slot: str  # Actual selected material slot.
    mapping: str  # Revision of the verified material mapping.
    configuration: str  # Digest of the effective executable configuration.
    physical_revision: str  # Changes on bed, door, plate, tool or power-related evidence loss.


@dataclass(frozen=True)
class Observation:
    family: str                       # Source family from the existing printer registry.
    generation: int                   # Registration generation supplied by the production owner.
    revision: int                     # Ordering within this Hub dispatcher's lifetime.
    sampled_at: float                 # Wall time of this read, including failed observations.
    reported_at: float | None         # Producer timestamp when explicitly available.
    connectivity: str                 # online, offline, stale, unknown, or unsupported.
    execution: str                    # Current job state, unknown for unavailable samples.
    percent: float | None             # Bounded progress from the released common shape.
    slot_presence: tuple[bool | None, ...]  # Advisory ordered slots; never spool identities.
    session: str | None = None        # Opaque source connection epoch when proven by the adapter.
    profile_revision: int = 8         # Release profile contract for these observations.
    readiness: str = "unconfirmed"    # Printer status cannot establish operator clearance.
    stage: bool = False               # No production staging qualification in this release.
    start: bool = False               # No production start qualification in this release.
    remaining_min: int | None = None  # Adapter estimate from the common projection.
    layer: int | None = None          # Current layer when reported.
    total_layers: int | None = None   # Declared layer count when reported.
    slots_reported: bool = False      # An explicitly reported empty list differs from missing slot data.
    temperatures: tuple = ()          # Normalized current nozzle, bed and chamber readings.
    physical_snapshot: PhysicalSnapshot | None = None  # No physical eligibility from advisory display slots.
    managed_evidence: ManagedRunEvidence | None = None  # Private adapter evidence, never projected to status readers.
    temperature_targets: tuple[float | None, float | None] = (None, None)  # Nozzle and bed in this session.
    targets_at: float | None = None   # Last status of any kind: the age of temperatures and targets, never of the job state.
    reported_mark: float | None = None  # `reported_at` on the clock that no setting moves.
    targets_mark: float | None = None  # `targets_at` on the clock that no setting moves.
    reported_first: float | None = None  # Never later than the time the report came with, also after the Hub's clock was set forward.
    reported_settled: bool = True     # Nothing set the Hub's date and time since the job report came, as far as the Hub can tell.


def _enabled_provider(cfg, family):
    if family in ("bambu", "klipper"):
        module = "printers" if family == "bambu" else "klipper"
        return cfg["modules"].get(module) is True
    return any(key == family for plugin in enabled_trusted_plugins(cfg)
               if cfg["modules"].get(plugin.meta.name) is True for key, _factory in plugin.printer_factories)


def _slot_presence(raw, common):
    if "slots" in common:
        return tuple(slot["present"] for slot in common["slots"])
    units = raw.get("ams")
    if not isinstance(units, list) or len(units) > 64:
        return ()
    presence = []
    for unit in units:
        slots = unit.get("slots") if isinstance(unit, dict) else None
        if not isinstance(slots, list) or len(slots) + len(presence) > 64:
            return ()
        for slot in slots:
            if not isinstance(slot, dict):
                return ()
            value = slot.get("present")
            presence.append(value if type(value) is bool else None)
    return tuple(presence)


def _is_time(value):
    return type(value) in (int, float) and 0 < value and math.isfinite(value)


class _ReportTimes:
    """When each printer's reports arrived, as [wall time, mark on the clock that no setting moves]. A set Hub clock
    moves the wall time of a report; it never changes the report's age."""

    def __init__(self):
        self._known = {}        # {(printer, kind): (what the provider gave, wall time, mark)} of the last report read

    def read(self, key, wall, mark, sampled_at, now):
        """[wall time, mark] of the report with the provider's `wall` and, when it gives one, `mark`; [None, None] when
        its time is not known. A provider that gives the wall time alone is trusted at the first read of a report."""
        if not _is_time(wall):
            return None, None
        given, known = (wall, mark), self._known.get(key)
        if known is not None and known[0] == given:
            _given, shown, marked = known
        else:
            shown = wall
            if _is_time(mark) and mark <= now:
                marked = mark
            elif wall <= sampled_at:
                marked = now - (sampled_at - wall)
            else:
                return None, None
        due = sampled_at - (now - marked)
        if shown > sampled_at or abs(due - shown) > _CLOCK_STEP:
            shown = due             # the Hub's clock was set since: the same moment on the clock of now
        self._known[key] = (given, shown, marked)
        return shown, marked


def _read(provider, pid, family):
    try:
        state = provider.state(pid)
        if state == "offline":
            return "offline", {}
        if state != "connected" and not (family == "klipper" and state == "unknown_model"):
            return "unknown", {}
        reader = provider.production_status if family in ("bambu", "klipper") else provider.status
        report = reader(pid)
        return ("online", report) if isinstance(report, dict) else ("unknown", {})
    except Exception:  # Provider errors can carry private upstream URLs or response bodies.
        return "unknown", {}


class FleetObservations:
    """Project observations without a background poller or another device connection."""

    def __init__(self, printers):
        from .gateway_status import StatusBroker
        self.gateway = StatusBroker()
        self._printers = printers
        self._lock = Lock()
        self._latest = {}
        self._times = _ReportTimes()
        self._revision = 0
        self._asked = {}        # {printer: mark of the last time its job state was asked for again}

    def ask(self, pid: str) -> None:
        """Ask the printer for its job state again, at most once per `_STALE_SECONDS`. A report the collector cannot
        place after the enrollment is then followed by one it can, also from a printer that reports only changes."""
        now = elapsed.seconds()
        with self._lock:
            if now - self._asked.get(pid, -math.inf) < _STALE_SECONDS:
                return
            self._asked[pid] = now
        provider = self._printers.provider_for(self._printers.family_of(pid, missing=""))
        ask = getattr(provider, "ask_job_state", None)
        if callable(ask):
            try:
                ask(pid)
            except Exception:  # noqa: BLE001 - provider errors can carry private upstream URLs
                pass

    def observe(self, pid: str, *, generation: int, enrollment: int | None = None,
                event_epoch=None, station=None) -> Observation:
        """Read for a trusted registration generation. Discard superseded completions."""
        cfg = service.require_capability("core", during_drain=True)
        if type(generation) is not int or generation < 1:
            raise ValueError("positive printer registration generation required")
        record = registry.load().get(pid)
        family = self._printers.family_of(pid, missing="")
        if record is None or record.family != family:
            raise SupersededObservation("printer registration is unavailable")

        with self._lock:
            previous = self._latest.get(pid)
            if previous and generation < previous[0]:
                raise SupersededObservation("obsolete printer registration")
            self._revision += 1
            revision = self._revision
            reported_floor = previous[2] if previous and previous[0] == generation else None
            self._latest[pid] = (generation, revision, reported_floor)

        provider = self._printers.provider_for(family)
        if provider is None or not _enabled_provider(cfg, family):
            connectivity, raw = "unsupported", {}
        elif not record.configured:
            connectivity, raw = "unknown", {}
        else:
            connectivity, raw = _read(provider, pid, family)
        with self._lock:
            sampled_at, now = time.time(), elapsed.seconds()
            reported, reported_mark = self._times.read((pid, "job"), raw.get("updated"), raw.get("updated_mark"), sampled_at, now)
            # Only the system can tell: comparing the two clocks misses a setting that was undone before the read.
            settled = reported_mark is None or elapsed.last_set() < reported_mark
            heard, heard_mark = ((reported, reported_mark) if "status_at" not in raw else
                                 self._times.read((pid, "status"), raw["status_at"], raw.get("status_mark"), sampled_at, now))
        if connectivity == "online" and reported is not None and now - reported_mark > _STALE_SECONDS:
            connectivity = "stale"
        # A cache read alone never establishes when its device data was observed.
        if connectivity == "online" and reported is None:
            connectivity = "unknown"

        common = provider_status.normalize(raw)
        execution = _EXECUTION.get(common["gcode_state"], "unknown") if connectivity == "online" else "unknown"
        session = raw.get("session")
        if not isinstance(session, str) or len(session) != 32 or any(c not in "0123456789abcdef" for c in session):
            session = None
        from . import station_feed
        snapshot = (station_feed.observe(provider, pid, generation, enrollment, event_epoch, session, raw["updated"], station)
                    if connectivity == "online" else None)
        temps = common["temps"]
        sensors = ((temps["nozzle"] or [None])[0], temps["bed"], temps["chamber"])
        # Printers report changed fields only, so a set target stays current while any status keeps arriving.
        targets, targets_at, targets_mark = (None, None), None, None
        if connectivity in ("online", "stale") and session is not None:
            targets_at, targets_mark = heard, heard_mark
            if targets_at is not None and now - targets_mark <= _STALE_SECONDS:
                targets = tuple(sensor["target"] if sensor else None for sensor in sensors[:2])
        presence = _slot_presence(raw, common)
        observation = Observation(family, generation, revision, sampled_at, reported, connectivity,
                                  execution, common["percent"], presence, session,
                                  physical_snapshot=snapshot,
                                  managed_evidence=(raw["managed_evidence"] if connectivity=="online" and
                                    type(raw.get("managed_evidence")) is ManagedRunEvidence else None),
                                  slots_reported=bool(presence) or raw.get("slots") == [] or raw.get("ams") == [],
                                  remaining_min=common["remaining_min"], layer=common["layer"],
                                  total_layers=common["total_layers"],
                                  temperatures=tuple(s["current"] if s else None for s in sensors),
                                  temperature_targets=targets, targets_at=targets_at,
                                  reported_mark=reported_mark, targets_mark=targets_mark,
                                  reported_first=min(raw["updated"], reported) if reported is not None else None,
                                  reported_settled=settled)
        if registry.load().get(pid) != record:
            raise SupersededObservation("printer registration changed during observation")
        with self._lock:
            current = self._latest[pid]
            if current[:2] != (generation, revision) or (
                    reported_mark is not None and reported_floor is not None and reported_mark < reported_floor):
                raise SupersededObservation("obsolete printer report")
            self._latest[pid] = (generation, revision, reported_mark if reported_mark is not None else reported_floor)
        return observation
