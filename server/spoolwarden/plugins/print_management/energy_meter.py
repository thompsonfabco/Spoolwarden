"""Read-only energy meter port, endpoint allowlist validation, and counter rollover/reset detection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import logging
import re
from typing import Protocol, runtime_checkable

from ... import demo, hardware_readers
from .sample_ingest import ProductionSampleEnvelope

MAX_READINGS = hardware_readers.MAX_READINGS  # Maximum meter readings processed per poll cycle.
MAX_CLOCK_DRIFT_SECONDS = 60.0  # Maximum allowed drift between meter timestamp and hub UTC.
ALLOWED_PROTOCOLS = frozenset({"local_pdu_ro", "shelly_ro", "tasmota_ro", "ha_ro", "fixture_ro"})  # Read-only protocols.
ALLOWED_UNITS = frozenset({"Wh", "kWh", "W"})  # Permitted meter measurement units.
ALLOWED_COUNTER_BITS = frozenset({16, 24, 32, 48, 64})  # Documented hardware counter bit widths.
_ENDPOINT_REF_RE = re.compile(r"^[a-z0-9][a-z0-9_.:/-]{0,255}$")  # Safe non-URL endpoint reference pattern.
_FORBIDDEN_SCHEMES = ("http://", "https://", "ws://", "wss://", "ftp://", "ssh://")  # Disallowed arbitrary URLs.
_FORBIDDEN_CONTROL_TOKENS = ("relay", "switch", "outlet", "toggle", "turn_on", "turn_off", "reboot")  # Control verbs.


class MeterSecurityError(ValueError):
    """Raised when a meter configuration or endpoint violates read-only or allowlist rules."""


@dataclass(frozen=True)
class MeterReading:
    """Single-read snapshot from a read-only energy meter."""

    meter_id: str  # Registered meter UUID or identifier.
    owner_id: str  # Scoped owner identifier.
    observed_at_utc: datetime  # Observation timestamp in UTC.
    unit: str  # Reported unit: Wh, kWh, or W.
    calibration_revision: str  # Active meter calibration revision.
    boot_epoch: str  # Meter boot epoch for sequence continuity.
    source_sequence: int  # Non-negative sequence number.
    acquisition_id: str  # Single-acquisition correlation ID.
    counter_wh: Decimal | None = None  # Cumulative energy counter in Wh (or kWh before normalization).
    power_w: Decimal | None = None  # Instantaneous active power in W.
    quality: str = "valid"  # Sample quality flag.
    null_reason: str | None = None  # Reason when counter_wh or power_w is unavailable.
    binding_revision: int | None = None  # Active meter binding revision.
    project_key: str = ""  # Optional scoped project key.
    pool_id: str | None = None  # Optional scoped pool identifier.


@runtime_checkable
class ReadOnlyMeterPort(Protocol):
    """Strict read-only meter adapter protocol with zero outlet, switch, or relay control methods."""

    def read_meter(self, endpoint_ref: str) -> MeterReading:
        """Perform one bounded read-only measurement acquisition from an allowlisted endpoint."""
        ...


def validate_endpoint_ref(
    protocol: str,
    endpoint_ref: str,
    *,
    allowlist: set[str] | frozenset[str] | None = None,
) -> str:
    """Validate that a meter endpoint is read-only, non-arbitrary, and allowlisted."""
    if protocol not in ALLOWED_PROTOCOLS:
        raise MeterSecurityError("unsupported or non-read-only meter protocol")
    if not isinstance(endpoint_ref, str) or not endpoint_ref.strip() or len(endpoint_ref) > 256:
        raise MeterSecurityError("invalid endpoint_ref")
    lowered = endpoint_ref.lower()
    if any(scheme in lowered for scheme in _FORBIDDEN_SCHEMES):
        raise MeterSecurityError("arbitrary URLs are forbidden for meter endpoints")
    if any(tok in lowered for tok in _FORBIDDEN_CONTROL_TOKENS):
        raise MeterSecurityError("control-capable endpoint paths are forbidden")
    if not _ENDPOINT_REF_RE.fullmatch(endpoint_ref):
        raise MeterSecurityError("endpoint_ref contains disallowed characters")
    if allowlist is not None and endpoint_ref not in allowlist:
        raise MeterSecurityError("endpoint_ref is not in configured root-owned allowlist")
    return endpoint_ref


def assert_read_only_port(port: object) -> None:
    """Verify a meter adapter exposes no outlet, relay, or switch control methods."""
    if not isinstance(port, ReadOnlyMeterPort):
        raise MeterSecurityError("adapter does not implement ReadOnlyMeterPort")
    for attr in dir(port):
        if attr.startswith("_"):
            continue
        low = attr.lower()
        if any(tok in low for tok in ("switch", "outlet", "relay", "toggle", "actuate", "turn_", "set_state")):
            raise MeterSecurityError(f"forbidden control method on read-only meter port: {attr}")


def normalize_reading_values(
    reading: MeterReading,
    *,
    now_utc: datetime | None = None,
) -> tuple[Decimal | None, Decimal | None, str]:
    """Normalize counter_wh/power_w to Wh/W in Decimal and validate clock drift and non-negativity."""
    if demo.is_on():
        raise MeterSecurityError("real meter readings unavailable during demo")
    if reading.unit not in ALLOWED_UNITS:
        raise ValueError("invalid meter unit")

    obs = reading.observed_at_utc
    if obs.utcoffset() is None:
        raise ValueError("observed_at_utc must be timezone-aware")
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    quality = reading.quality
    if quality == "valid" and abs((obs.astimezone(timezone.utc) - now).total_seconds()) > MAX_CLOCK_DRIFT_SECONDS:
        quality = "stale"

    counter_wh = Decimal(str(reading.counter_wh)) if reading.counter_wh is not None else None
    power_w = Decimal(str(reading.power_w)) if reading.power_w is not None else None
    if counter_wh is not None and counter_wh < Decimal("0"):
        raise ValueError("negative counter_wh is invalid")
    if power_w is not None and power_w < Decimal("0"):
        raise ValueError("negative power_w is invalid")

    if counter_wh is not None and reading.unit == "kWh":
        counter_wh = counter_wh * Decimal("1000")

    return counter_wh, power_w, quality


def reading_to_envelopes(
    reading: MeterReading,
    *,
    provider: str = "read_only_meter",
    now_utc: datetime | None = None,
) -> list[ProductionSampleEnvelope]:
    """Single-read fan-out: emit counter_wh and power_w envelopes from one cached MeterReading."""
    counter_wh, power_w, quality = normalize_reading_values(reading, now_utc=now_utc)
    received = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    obs_utc = reading.observed_at_utc.astimezone(timezone.utc)
    envelopes: list[ProductionSampleEnvelope] = []

    if counter_wh is not None:
        envelopes.append(
            ProductionSampleEnvelope(
                owner_id=reading.owner_id,
                project_key=reading.project_key,
                pool_id=reading.pool_id,
                source_kind="meter",
                source_id=reading.meter_id,
                provider=provider,
                acquisition_id=reading.acquisition_id,
                boot_epoch=reading.boot_epoch,
                source_sequence=reading.source_sequence,
                sequence_origin="device",
                observed_at_utc=obs_utc,
                received_at_utc=received,
                time_origin="device",
                quantity="energy_wh",
                unit="Wh",
                value=float(counter_wh),
                counter_wh=float(counter_wh),
                power_w=float(power_w) if power_w is not None else None,
                quality=quality,
                null_reason=reading.null_reason,
                calibration_revision=reading.calibration_revision,
                binding_revision=reading.binding_revision,
            )
        )
    if power_w is not None:
        envelopes.append(
            ProductionSampleEnvelope(
                owner_id=reading.owner_id,
                project_key=reading.project_key,
                pool_id=reading.pool_id,
                source_kind="meter",
                source_id=reading.meter_id,
                provider=provider,
                acquisition_id=reading.acquisition_id,
                boot_epoch=reading.boot_epoch,
                source_sequence=reading.source_sequence,
                sequence_origin="device",
                observed_at_utc=obs_utc,
                received_at_utc=received,
                time_origin="device",
                quantity="power_w",
                unit="W",
                value=float(power_w),
                counter_wh=float(counter_wh) if counter_wh is not None else None,
                power_w=float(power_w),
                quality=quality,
                null_reason=reading.null_reason,
                calibration_revision=reading.calibration_revision,
                binding_revision=reading.binding_revision,
            )
        )
    return envelopes


def classify_counter_transition(
    prev_wh: Decimal,
    curr_wh: Decimal,
    *,
    width_bits: int | None = None,
) -> tuple[str, Decimal | None]:
    """Distinguish monotonic advance, documented bit-width rollover, and unconfirmed counter reset.

    Unconfirmed decreases return ('reset_break', None) so resets are never billed as consumption.
    """
    prev = Decimal(str(prev_wh))
    curr = Decimal(str(curr_wh))
    if prev < Decimal("0") or curr < Decimal("0"):
        raise ValueError("counter values must be non-negative")
    if curr >= prev:
        return "monotonic", curr - prev

    if width_bits is not None and width_bits in ALLOWED_COUNTER_BITS:
        modulus = Decimal(1 << width_bits)
        if prev >= modulus * Decimal("0.9") and curr <= modulus * Decimal("0.1"):
            return "rollover", (modulus - prev) + curr

    return "reset_break", None


def poll_meters(
    port: ReadOnlyMeterPort | None,
    endpoints: list[tuple[str, str]],
    *,
    allowlist: set[str] | frozenset[str] | None = None,
    now_utc: datetime | None = None,
    registrations: dict[str, dict] | None = None,
) -> list[ProductionSampleEnvelope]:
    """Poll up to MAX_READINGS allowlisted read-only meter endpoints once per cycle."""
    if port is None and not endpoints:
        logging.getLogger(__name__).warning("Meter acquisition unavailable: no meter adapter")
        return []
    if demo.is_on():
        raise MeterSecurityError("real meter polling unavailable during demo")
    assert_read_only_port(port)
    if len(endpoints) > MAX_READINGS:
        raise ValueError(f"meter poll count exceeds MAX_READINGS ({MAX_READINGS})")

    out: list[ProductionSampleEnvelope] = []
    for protocol, endpoint_ref in endpoints:
        validate_endpoint_ref(protocol, endpoint_ref, allowlist=allowlist)
        reading = port.read_meter(endpoint_ref)
        if registrations is not None:
            registered = registrations[endpoint_ref]
            for field in ("owner_id", "meter_id", "project_key", "pool_id", "calibration_revision", "binding_revision"):
                if getattr(reading, field) != registered[field]:
                    raise MeterSecurityError("meter identity or binding changed")
        out.extend(reading_to_envelopes(reading, now_utc=now_utc))
    if len(out) > MAX_READINGS:
        raise ValueError(f"meter reading envelopes exceed MAX_READINGS ({MAX_READINGS}): {len(out)} > {MAX_READINGS}")
    return out


# A qualified provider installs its port and root-owned allowlist together.
# No network provider is selected from a database-supplied reference.
_meter_provider: tuple[ReadOnlyMeterPort, frozenset[str]] | None = None


def configure_meter_port(port: ReadOnlyMeterPort, allowlist: frozenset[str]) -> None:
    global _meter_provider
    assert_read_only_port(port)
    if not isinstance(allowlist, frozenset) or not allowlist:
        raise MeterSecurityError("explicit meter allowlist required")
    _meter_provider = port, allowlist


def configured_meter_port():
    return _meter_provider


def acquire_meters():
    """Publish only availability to shared telemetry. Scoped samples stay in the ledger."""
    from ...enterprise import store
    from ...enterprise.store.repos import production_analytics
    from . import sample_ingest, service

    if not service.capability_enabled("metering"):
        return []
    unavailable = [("metering", 0.0)]
    configured = configured_meter_port()
    if not configured:
        poll_meters(None, [])
        return unavailable
    port, allowlist = configured
    if not allowlist:
        return unavailable
    # A single acquisition can emit both power and counter samples.
    with store.get("service").write.task("production_telemetry_ingest") as tx:
        meters = production_analytics.acquisition_meters(tx, limit=MAX_READINGS // 2)
    if not meters or len(meters) > MAX_READINGS // 2:
        return unavailable

    by_ref = {}
    for meter in meters:
        ref = meter["endpoint_ref"]
        if ref in by_ref or ref not in allowlist:
            return unavailable
        by_ref[ref] = meter

    endpoints = [(m["protocol"], m["endpoint_ref"]) for m in meters]
    envelopes = poll_meters(port, endpoints, allowlist=allowlist, registrations=by_ref)
    if not envelopes or not service.capability_enabled("metering"):
        return unavailable
    result = sample_ingest.ingest_batch(envelopes)
    return [("metering", float(result["outcome"] == "ok"))]
