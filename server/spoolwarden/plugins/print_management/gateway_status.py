"""One bounded, in-process projection of observations from the existing fleet collector."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import secrets
from threading import Lock
import time
from uuid import uuid4

from ... import elapsed


MAX_SOURCES = 256  # Bounded _sources cap; holds 250-printer exploratory soak without evicting active sources.


@dataclass
class _Source:
    epoch: str           # Public opaque epoch, rotated on continuity loss.
    sequence: int        # Monotonic change number inside the epoch.
    identity: tuple      # Private store, generation, collector and adapter connection.
    observation: object  # Immutable, normalized producer observation.
    expired: bool        # A time-only freshness transition advances the sequence.
    watermark: int       # Last accepted dispatcher revision, including unchanged samples.
    targets_at: float | None  # Last status of any kind; renews temperatures and targets, never the job state.
    targets_expired: bool  # Like `expired`, for the temperatures and targets alone.
    targets_mark: float | None  # `targets_at` on the clock that no setting moves, when the producer gives it.


def _assignment_enabled():
    from ... import modules
    from . import service

    check = getattr(service, "capability_enabled", None)
    if callable(check):
        return bool(check("assignment"))
    try:
        service.require_capability("assignment", during_drain=True)
        return True
    except modules.ModuleError:
        return False


def _utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z") if value is not None else None


class StatusBroker:
    def __init__(self, *, now=time.time, max_sources=MAX_SOURCES):
        self._now = now
        self._max_sources = max_sources
        self._lock = Lock()
        self._sources = OrderedDict()
        self._subscribers = {}
        self._secret = secrets.token_bytes(32)
        self._idle_epoch = uuid4().hex

    def reset(self):
        with self._lock:
            self._sources.clear()
            self._idle_epoch = uuid4().hex

    def publish(self, printer, store_epoch, collector, enrollment, observation):
        with self._lock:
            prior = self._sources.get(printer)
            identity = (store_epoch, observation.generation, enrollment, collector, observation.session)
            if prior and observation.revision <= prior.watermark:
                return
            continuity = prior and prior.identity == identity and (
                (prior.observation.connectivity == "online") == (observation.connectivity == "online"))
            if continuity and self._values(prior.observation) == self._values(observation):
                prior.watermark = observation.revision
                renewed, mark = getattr(observation, "targets_at", None), getattr(observation, "targets_mark", None)
                later = (mark > prior.targets_mark if None not in (mark, prior.targets_mark) else
                         renewed is not None and (prior.targets_at is None or renewed > prior.targets_at))
                if later:
                    prior.targets_at, prior.targets_mark = renewed, mark
                    if prior.targets_expired and not self._aged(renewed, mark):
                        prior.targets_expired = False
                        prior.sequence += 1
                return
            epoch = prior.epoch if continuity else uuid4().hex
            seq = prior.sequence + 1 if continuity else 1
            targets_at, mark = getattr(observation, "targets_at", None), getattr(observation, "targets_mark", None)
            self._sources[printer] = _Source(epoch, seq, identity, observation, self._expired(observation), observation.revision,
                                             targets_at, self._aged(targets_at, mark), mark)
            self._sources.move_to_end(printer)
            if len(self._sources) > self._max_sources:
                self._sources.popitem(last=False)

    @staticmethod
    def _values(sample):
        return (sample.connectivity, sample.execution, sample.reported_at, sample.percent, sample.slot_presence,
                sample.remaining_min, sample.layer, sample.total_layers, sample.temperatures, sample.slots_reported,
                getattr(sample, "temperature_targets", (None, None)))

    def _expired(self, sample):
        return sample.connectivity == "stale" or self._aged(sample.reported_at, getattr(sample, "reported_mark", None))

    def _age(self, at, mark):
        """Seconds since a report. The wall clock measures only a report without a mark: a set clock falsifies that."""
        return elapsed.seconds() - mark if mark is not None else self._now() - at

    def _aged(self, at, mark):
        return at is not None and not 0 <= self._age(at, mark) <= 15

    def reserve(self, user):
        with self._lock:
            if sum(self._subscribers.values()) >= 100 or self._subscribers.get(user, 0) >= 20:
                return False
            self._subscribers[user] = self._subscribers.get(user, 0) + 1
            return True

    def release(self, user):
        with self._lock:
            count = self._subscribers.get(user, 0)
            if count <= 1:
                self._subscribers.pop(user, None)
            else:
                self._subscribers[user] = count - 1

    def snapshot(self, binding, *, pool_data=None, physical_binding=None):
        if getattr(binding, "reason", None) == "pooled_endpoint" and _assignment_enabled():
            from . import pool_endpoints

            return pool_endpoints.project_pool_snapshot(
                pool_data or {"endpoint_id": binding.endpoint, "endpoint_revision": binding.revision},
                broker=self,
                physical_binding=physical_binding,
                collector_epoch=self._idle_epoch,
                sequence=0,
            )
        with self._lock:
            src = self._sources.get(binding.source)
            sample = None
            epoch, seq = self._idle_epoch, 0
            if src and src.identity[:3] == (binding.epoch, binding.generation, binding.enrollment):
                sample = src.observation
                # Clock corrections cannot restore a previously expired observation.
                expired = src.expired or self._expired(sample)
                targets_expired = src.targets_expired or self._aged(src.targets_at, src.targets_mark)
                if (expired, targets_expired) != (src.expired, src.targets_expired):
                    src.expired, src.targets_expired = expired, targets_expired
                    src.sequence += 1
                epoch, seq = src.epoch, src.sequence
            stale = bool(sample and src.expired)
            live = bool(sample and sample.connectivity == "online" and sample.reported_at is not None and not stale)
            # A stale job state leaves temperatures and targets alone while other status of the printer keeps arriving.
            # A source that gives no such time has the job state's age only.
            heat_live = not src.targets_expired if sample and src.targets_at is not None else live
        connection = "connected" if live else "stale" if stale else sample.connectivity if sample else "unknown"
        reason = binding.reason or (connection if connection != "connected" else "not_reported")
        observed = sample.reported_at if sample else None
        temps = sample.temperatures if heat_live and len(sample.temperatures) == 3 else (None, None, None)
        remaining = sample.remaining_min if live else None
        fields = {"progress_percent": sample.percent if live else None,
                  "eta_seconds": 60 * remaining if remaining is not None else None,
                  "layer": sample.layer if live else None, "total_layers": sample.total_layers if live else None}
        nulls = {key: reason if not live else "not_reported" for key, value in fields.items() if value is None}
        fields.update({"speed_percent": None, "alerts": None,
                       "slot_presence": list(sample.slot_presence) if live and sample.slots_reported else None})
        nulls.update({"speed_percent": "unsupported", "alerts": "unsupported"})
        if fields["slot_presence"] is None:
            nulls["slot_presence"] = "not_reported" if live else reason
        temperature = dict(zip(("nozzle","bed","chamber"), temps))
        targets = getattr(sample, "temperature_targets", (None, None)) if heat_live else (None, None)
        temperature["nozzle_target"], temperature["bed_target"] = targets
        nulls.update({"temperatures_c."+key: reason if not heat_live else "not_reported"
                      for key, value in temperature.items() if value is None})
        return {"schema_version": 1, "endpoint_id": binding.endpoint, "endpoint_revision": binding.revision,
                "collector_epoch": epoch, "sequence": seq, "observed_at_utc": _utc(observed),
                "received_at_utc": _utc(sample.sampled_at) if sample else None,
                "age_ms": max(0, int(self._age(observed, getattr(sample, "reported_mark", None))*1000)) if observed is not None else None,
                "stale": stale, "connection_state": connection,
                "printer_state": sample.execution if live else "unknown",
                "source": "fleet_adapter" if sample else None, "capabilities": {"progress": fields["progress_percent"] is not None,
                "camera": False}, "eta_quality": "estimated" if remaining is not None else None,
                "temperatures_c": temperature,
                "job_reference": None, "job_reference_reason": "not_authorized", "null_reasons": nulls, **fields}

    def cursor(self, proof, binding, epoch, sequence):
        # The tag binds credentials, target, scope, restore epoch and configuration without exposing them.
        payload = json.dumps([proof[0].hex(), proof[1], binding.endpoint, binding.revision, binding.epoch,
                              binding.generation, binding.enrollment, binding.source, binding.scope, epoch, sequence], separators=(",", ":")).encode()
        tag = hmac.new(self._secret, payload, hashlib.sha256).hexdigest()
        return f"{epoch}.{sequence}.{tag}"

    def position(self, cursor, proof, binding, frame):
        if not isinstance(cursor, str) or len(cursor) > 128 or not cursor.isascii():
            raise ValueError
        parts = cursor.split(".")
        if len(parts) != 3 or not parts[1].isascii() or not parts[1].isdigit():
            raise ValueError
        epoch, sequence = parts[0], int(parts[1])
        if epoch != frame["collector_epoch"] or sequence not in (frame["sequence"], frame["sequence"]-1):
            raise ValueError
        if not hmac.compare_digest(self.cursor(proof, binding, epoch, sequence), cursor):
            raise ValueError
        return sequence
