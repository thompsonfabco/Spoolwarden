"""Bounded normalized production telemetry sample ingestion and single-acquisition fan-out."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import logging
import math
import threading

from ... import demo, hardware_readers
from ...enterprise import store
from ...enterprise.store.repos import production_analytics

log = logging.getLogger(__name__)  # Module logger omitting sensitive payloads.
MAX_READINGS = hardware_readers.MAX_READINGS  # Maximum samples accepted per ingest batch.
DEFAULT_QUEUE_LIMIT = 200  # Bounded per-source in-memory buffer depth before dropping.
RETENTION_DAYS = 30  # Default raw telemetry sample retention window in days.
MAX_FUTURE_SKEW_SECONDS = 60.0  # Maximum allowed future clock skew for observed_at_utc.
ALLOWED_SOURCE_KINDS = frozenset({"printer", "meter", "environment"})  # Permitted sample source kinds.
ALLOWED_QUALITIES = frozenset({"valid", "stale", "gap", "reset", "suspect", "unavailable"})  # Permitted quality states.
ALLOWED_SEQUENCE_ORIGINS = frozenset({"device", "host_generated"})  # Permitted sequence provenance values.
ALLOWED_TIME_ORIGINS = frozenset({"device", "hub_acquisition"})  # Permitted timestamp provenance values.


class SampleIngestError(ValueError):
    """Raised when a telemetry sample or batch violates ingress invariants."""


@dataclass(frozen=True)
class ProductionSampleEnvelope:
    """Normalized production telemetry sample envelope persisted to PostgreSQL."""

    owner_id: str  # Scoped owner identifier for RLS isolation.
    source_kind: str  # Source category: printer, meter, or environment.
    source_id: str  # Authenticated source identifier.
    provider: str  # Collecting adapter or poller provider name.
    acquisition_id: str  # Single-acquisition correlation identifier.
    boot_epoch: str  # Device or host boot epoch for sequence continuity.
    source_sequence: int  # Non-negative monotonic sequence within boot_epoch.
    sequence_origin: str  # Provenance of source_sequence: device or host_generated.
    observed_at_utc: datetime  # Observation timestamp in UTC.
    received_at_utc: datetime  # Server-derived receipt timestamp in UTC.
    time_origin: str  # Provenance of observed_at_utc: device or hub_acquisition.
    quantity: str  # Physical quantity name (e.g. power_w, energy_wh, nozzle_temp_c).
    unit: str  # Canonical measurement unit.
    quality: str  # Sample quality flag (valid, stale, gap, reset, suspect, unavailable).
    calibration_revision: str  # Active calibration revision identifier.
    schema_version: int = 1  # Envelope schema version.
    project_key: str = ""  # Optional scoped project key.
    pool_id: str | None = None  # Optional scoped pool identifier.
    value: float | None = None  # Generic scalar numeric value when applicable.
    counter_wh: float | None = None  # Cumulative energy counter in Wh when applicable.
    power_w: float | None = None  # Instantaneous active power in W when applicable.
    null_reason: str | None = None  # Explicit reason when measurement value is null.
    binding_revision: int | None = None  # Active meter or printer binding revision.
    attempt_id: str | None = None  # Optional correlated print attempt UUID.

    def to_db_row(self, *, dropped_count: int = 0, late_count: int = 0, gap_count: int = 0) -> dict:
        """Serialize envelope into the JSONB payload expected by api.production_ingest_samples."""
        return {
            "owner_id": self.owner_id,
            "project_key": self.project_key,
            "pool_id": self.pool_id,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "provider": self.provider,
            "acquisition_id": self.acquisition_id,
            "boot_epoch": self.boot_epoch,
            "source_sequence": self.source_sequence,
            "sequence_origin": self.sequence_origin,
            "observed_at_utc": self.observed_at_utc.astimezone(timezone.utc).isoformat(),
            "received_at_utc": self.received_at_utc.astimezone(timezone.utc).isoformat(),
            "time_origin": self.time_origin,
            "quantity": self.quantity,
            "unit": self.unit,
            "numeric_value": self.value,
            "counter_wh": self.counter_wh,
            "power_w": self.power_w,
            "quality": self.quality,
            "null_reason": self.null_reason,
            "calibration_revision": self.calibration_revision,
            "binding_revision": self.binding_revision,
            "attempt_id": self.attempt_id,
            "schema_version": self.schema_version,
            "dropped_count": dropped_count,
            "late_count": late_count,
            "gap_count": gap_count,
        }


def _require_non_empty_printable(value: object, name: str, max_len: int = 160) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len or not value.isprintable():
        raise SampleIngestError(f"invalid {name}")
    return value


def _check_finite_non_negative(value: object, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise SampleIngestError(f"invalid {name}")
    return float(value)


def normalize_envelope(
    raw: dict,
    *,
    allowed_sources: set[str] | frozenset[str] | None = None,
    now_utc: datetime | None = None,
) -> ProductionSampleEnvelope:
    """Validate and normalize a raw sample dict with server-derived received_at_utc."""
    if demo.is_on():
        raise SampleIngestError("real measurements unavailable during demo")
    if not isinstance(raw, dict):
        raise SampleIngestError("sample must be a mapping")
    if "received_at_utc" in raw and raw["received_at_utc"] is not None:
        raise SampleIngestError("client-supplied received_at_utc is not permitted")

    server_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    owner_id = _require_non_empty_printable(raw.get("owner_id"), "owner_id", 160)
    source_kind = raw.get("source_kind")
    if source_kind not in ALLOWED_SOURCE_KINDS:
        raise SampleIngestError("invalid source_kind")
    source_id = _require_non_empty_printable(raw.get("source_id"), "source_id", 160)
    if allowed_sources is not None and source_id not in allowed_sources:
        raise SampleIngestError("unauthorized telemetry source")

    provider = _require_non_empty_printable(raw.get("provider"), "provider", 64)
    acquisition_id = _require_non_empty_printable(raw.get("acquisition_id"), "acquisition_id", 160)
    boot_epoch = _require_non_empty_printable(raw.get("boot_epoch"), "boot_epoch", 128)

    seq = raw.get("source_sequence")
    if type(seq) is not int or seq < 0:
        raise SampleIngestError("invalid source_sequence")

    seq_origin = raw.get("sequence_origin")
    if seq_origin not in ALLOWED_SEQUENCE_ORIGINS:
        raise SampleIngestError("invalid sequence_origin")

    obs_raw = raw.get("observed_at_utc")
    if isinstance(obs_raw, str):
        obs_dt = datetime.fromisoformat(obs_raw.replace("Z", "+00:00") if obs_raw.endswith("Z") else obs_raw)
    elif isinstance(obs_raw, datetime):
        obs_dt = obs_raw
    else:
        raise SampleIngestError("invalid observed_at_utc")
    if obs_dt.utcoffset() is None:
        raise SampleIngestError("observed_at_utc must be timezone-aware")
    obs_utc = obs_dt.astimezone(timezone.utc)
    if (obs_utc - server_now).total_seconds() > MAX_FUTURE_SKEW_SECONDS:
        raise SampleIngestError("hostile future observed_at_utc")

    time_origin = raw.get("time_origin")
    if time_origin not in ALLOWED_TIME_ORIGINS:
        raise SampleIngestError("invalid time_origin")

    quantity = _require_non_empty_printable(raw.get("quantity"), "quantity", 64)
    unit = _require_non_empty_printable(raw.get("unit"), "unit", 32)
    quality = raw.get("quality")
    if quality not in ALLOWED_QUALITIES:
        raise SampleIngestError("invalid quality")
    calibration_revision = _require_non_empty_printable(raw.get("calibration_revision"), "calibration_revision", 64)

    raw_val = raw.get("value")
    if raw_val is not None and (
        isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)) or not math.isfinite(raw_val)
    ):
        raise SampleIngestError("invalid value")
    val = float(raw_val) if raw_val is not None else None
    counter_wh = _check_finite_non_negative(raw.get("counter_wh"), "counter_wh")
    power_w = _check_finite_non_negative(raw.get("power_w"), "power_w")

    schema_version = raw.get("schema_version", 1)
    if type(schema_version) is not int or schema_version <= 0:
        raise SampleIngestError("invalid schema_version")

    project_key = raw.get("project_key", "")
    if not isinstance(project_key, str) or len(project_key) > 160:
        raise SampleIngestError("invalid project_key")

    pool_id = raw.get("pool_id")
    if pool_id is not None:
        pool_id = _require_non_empty_printable(pool_id, "pool_id", 160)

    null_reason = raw.get("null_reason")
    if null_reason is not None:
        null_reason = _require_non_empty_printable(null_reason, "null_reason", 160)

    binding_revision = raw.get("binding_revision")
    if binding_revision is not None and (type(binding_revision) is not int or binding_revision < 0):
        raise SampleIngestError("invalid binding_revision")

    attempt_id = raw.get("attempt_id")
    if attempt_id is not None:
        attempt_id = _require_non_empty_printable(attempt_id, "attempt_id", 64)

    return ProductionSampleEnvelope(
        owner_id=owner_id,
        source_kind=source_kind,
        source_id=source_id,
        provider=provider,
        acquisition_id=acquisition_id,
        boot_epoch=boot_epoch,
        source_sequence=seq,
        sequence_origin=seq_origin,
        observed_at_utc=obs_utc,
        received_at_utc=server_now,
        time_origin=time_origin,
        quantity=quantity,
        unit=unit,
        quality=quality,
        calibration_revision=calibration_revision,
        schema_version=schema_version,
        project_key=project_key,
        pool_id=pool_id,
        value=val,
        counter_wh=counter_wh,
        power_w=power_w,
        null_reason=null_reason,
        binding_revision=binding_revision,
        attempt_id=attempt_id,
    )


class BoundedSampleQueue:
    """Per-source bounded queue tracking explicit drop, late, and sequence-gap counters."""

    def __init__(self, max_per_source: int = DEFAULT_QUEUE_LIMIT):
        if type(max_per_source) is not int or max_per_source < 1:
            raise ValueError("max_per_source must be a positive integer")
        self._max_per_source = max_per_source
        self._lock = threading.Lock()
        self._queues: dict[str, deque[ProductionSampleEnvelope]] = {}
        self._last_seq: dict[tuple[str, str, str], int] = {}
        self._last_obs: dict[str, datetime] = {}
        self._loss: dict[str, dict[str, int]] = {}

    def push(self, envelope: ProductionSampleEnvelope) -> dict[str, int]:
        """Enqueue a normalized envelope and return current loss deltas for its source."""
        key = envelope.source_id
        seq_key = (envelope.source_id, envelope.boot_epoch, envelope.quantity)
        with self._lock:
            q = self._queues.setdefault(key, deque())
            counters = {"dropped_count": 0, "late_count": 0, "gap_count": 0}
            prev_seq = self._last_seq.get(seq_key)
            if prev_seq is not None and envelope.source_sequence > prev_seq + 1:
                counters["gap_count"] = envelope.source_sequence - prev_seq - 1
            self._last_seq[seq_key] = max(prev_seq, envelope.source_sequence) if prev_seq is not None else envelope.source_sequence

            prev_obs = self._last_obs.get(key)
            if prev_obs is not None and envelope.observed_at_utc < prev_obs:
                counters["late_count"] = 1
            elif prev_obs is None or envelope.observed_at_utc > prev_obs:
                self._last_obs[key] = envelope.observed_at_utc

            if len(q) >= self._max_per_source:
                q.popleft()
                counters["dropped_count"] = 1

            q.append(envelope)
            loss_rec = self._loss.setdefault(key, {"dropped_count": 0, "late_count": 0, "gap_count": 0})
            for k, v in counters.items():
                loss_rec[k] += v
            return counters

    def drain(self, source_id: str, limit: int = MAX_READINGS) -> list[ProductionSampleEnvelope]:
        """Drain up to `limit` (<= MAX_READINGS) envelopes for a source."""
        cap = min(max(1, limit), MAX_READINGS)
        with self._lock:
            q = self._queues.get(source_id)
            if not q:
                return []
            out = []
            while q and len(out) < cap:
                out.append(q.popleft())
            return out

    def loss_summary(self, source_id: str) -> dict[str, int]:
        """Return cumulative drop, late, and gap counters for a source."""
        with self._lock:
            return dict(self._loss.get(source_id, {"dropped_count": 0, "late_count": 0, "gap_count": 0}))


def ingest_batch(
    envelopes: list[ProductionSampleEnvelope],
    *,
    tx=None,
    queue: BoundedSampleQueue | None = None,
) -> dict:
    """Persist up to MAX_READINGS envelopes to the production ledger."""
    if demo.is_on():
        raise SampleIngestError("real measurements unavailable during demo")
    if len(envelopes) > MAX_READINGS:
        raise SampleIngestError(f"batch exceeds MAX_READINGS ({MAX_READINGS})")
    if not envelopes:
        return {"outcome": "ok", "inserted": 0, "deduped": 0}

    payload = []
    for env in envelopes:
        deltas = queue.push(env) if queue is not None else {"dropped_count": 0, "late_count": 0, "gap_count": 0}
        payload.append(env.to_db_row(**deltas))

    if tx is not None:
        return production_analytics.ingest_samples(tx, payload)
    with store.get("service").write.task("production_telemetry_ingest") as write_tx:
        return production_analytics.ingest_samples(write_tx, payload)


def fan_out_observation(
    raw_samples: list[dict],
    *,
    allowed_sources: set[str] | frozenset[str] | None = None,
    tx=None,
    queue: BoundedSampleQueue | None = None,
    scalar_history=None,
    scalar_metric_map: dict[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict:
    """Single-acquisition fan-out: write rich envelopes to PostgreSQL before scalar projection.

    Scalar TelemetryHistory projection failures never drop or roll back the rich ledger write.
    """
    if demo.is_on():
        raise SampleIngestError("real measurements unavailable during demo")
    if len(raw_samples) > MAX_READINGS:
        raise SampleIngestError(f"batch exceeds MAX_READINGS ({MAX_READINGS})")

    envelopes = [
        normalize_envelope(item, allowed_sources=allowed_sources, now_utc=now_utc)
        for item in raw_samples
    ]
    ledger_result = ingest_batch(envelopes, tx=tx, queue=queue)

    scalar_written = 0
    scalar_failed = False
    if scalar_history is not None and envelopes:
        metric_map = scalar_metric_map or {}
        scalar_rows = []
        for env in envelopes:
            metric_key = metric_map.get(env.quantity)
            numeric = env.value if env.value is not None else env.power_w
            if metric_key and numeric is not None and env.quality == "valid":
                scalar_rows.append((metric_key, env.source_id, numeric))
        if scalar_rows:
            try:
                scalar_written = scalar_history.record_many(scalar_rows, real_only=True)
            except Exception:
                scalar_failed = True
                log.warning("scalar telemetry projection failed; rich ledger preserved")

    return {
        "outcome": ledger_result.get("outcome", "ok"),
        "inserted": ledger_result.get("inserted", 0),
        "deduped": ledger_result.get("deduped", 0),
        "scalar_written": scalar_written,
        "scalar_failed": scalar_failed,
    }


def prune_expired_samples(*, now: datetime | None = None, limit: int = 1000, tx=None) -> dict:
    """Prune expired 30-day raw samples while respecting active recovery holds."""
    if demo.is_on():
        return {"outcome": "skipped", "pruned": 0}
    if tx is not None:
        return production_analytics.prune_telemetry_samples(tx, now=now, limit=limit)
    with store.get("service").write.task("production_telemetry_ingest") as write_tx:
        return production_analytics.prune_telemetry_samples(write_tx, now=now, limit=limit)
