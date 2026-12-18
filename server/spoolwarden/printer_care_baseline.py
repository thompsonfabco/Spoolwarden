"""Resolve historical Printer Care baselines without reading or updating the owner store.

Only the owner can supply authenticated service facts and accepted lifetime totals.
Raw counter samples, including readings after a reset, are not lifetime evidence.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from sys import float_info
from uuid import UUID


_MAX_HISTORY = 1024  # Bound work per resolution, including duplicate observations.
_MAX_SOURCE = 100  # Match the Printer Care source label limit.


@dataclass(frozen=True)
class Service:
    """Identity of one verified completion request."""

    printer: str  # Configured printer owning the schedule.
    schedule: UUID  # Schedule serviced on that printer.
    completion: UUID  # Immutable request identity within the printer.
    actor: str  # Verified operator bound to this request.
    fingerprint: str  # Owner's digest of the complete service payload.
    unit: str  # Schedule meter dimension.
    serviced_at: float  # Effective time of service, in Unix seconds.


@dataclass(frozen=True)
class LifetimeReading:
    """An owner-validated lifetime observation after reset and source accounting."""

    printer: str  # Configured printer observed.
    unit: str  # Dimension of the cumulative total.
    at: float  # Observation time in Unix seconds.
    total: float  # Lifetime value across instruments.
    source: str  # Instrument in use at the observation.


@dataclass(frozen=True)
class Resolution:
    """An unknown historical baseline is a completed decision on replay."""

    service: Service  # Original request, including actor and payload identity.
    recorded_at: float  # First recording time, distinct from service time.
    baseline: float | None  # Exact lifetime total or unknown.
    meter_source: str | None  # Source of that exact total, when known.


def _valid_number(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= float_info.max


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_source(value: object) -> bool:
    """Preserve exact instrument identities without trimming or aliasing."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= _MAX_SOURCE
        and value.isprintable()
        and value == value.strip()
    )


def _validated_history(
    printer: str, unit: str, history: Iterable[LifetimeReading], *, latest: float = float_info.max,
) -> dict[float, LifetimeReading]:
    """Validate every observation before deduplication, preserving exact source identities."""
    if not _label(printer) or unit not in ("hours", "grams"):
        raise ValueError("Invalid meter scope.")
    by_time = {}
    for count, row in enumerate(history, start=1):
        if count > _MAX_HISTORY:
            raise ValueError("Too many lifetime observations.")
        if not isinstance(row, LifetimeReading) or (row.printer, row.unit) != (printer, unit):
            raise ValueError("Observation belongs to a different meter.")
        if not _valid_number(row.at) or row.at > latest or not _valid_number(row.total) or not _valid_source(row.source):
            raise ValueError("Invalid lifetime observation.")
        if by_time.setdefault(row.at, row) != row:
            raise ValueError("Conflicting lifetime observations.")

    ordered = dict(sorted(by_time.items()))
    previous = None
    for row in ordered.values():
        if previous is not None and row.total < previous.total:
            raise ValueError("Lifetime totals cannot decrease.")
        previous = row
    return ordered


def history_record(printer: str, unit: str, history: Iterable[LifetimeReading]) -> dict:
    """Return a detached JSON-compatible record for a single meter."""
    rows = _validated_history(printer, unit, history)
    return {
        "version": 1,
        "printer": printer,
        "unit": unit,
        "readings": [{"at": r.at, "total": r.total, "source": r.source} for r in rows.values()],
    }


def restore_history(printer: str, unit: str, record: object) -> tuple[LifetimeReading, ...]:
    """Reject incomplete or foreign records rather than silently resetting history."""
    if type(record) is not dict or record.keys() != {"version", "printer", "unit", "readings"}:
        raise ValueError("Invalid history record.")
    if type(record["version"]) is not int or record["version"] != 1:
        raise ValueError("Unsupported history version.")
    if (record["printer"], record["unit"]) != (printer, unit):
        raise ValueError("History belongs to a different meter.")
    rows = record["readings"]
    if type(rows) is not list or len(rows) > _MAX_HISTORY:
        raise ValueError("Invalid observation list.")
    if any(type(row) is not dict or row.keys() != {"at", "total", "source"} for row in rows):
        raise ValueError("Invalid observation fields.")
    history = (LifetimeReading(printer, unit, **row) for row in rows)
    return tuple(_validated_history(printer, unit, history).values())


def append_reading(history: Iterable[LifetimeReading], reading: LifetimeReading) -> tuple[LifetimeReading, ...]:
    """Accept late evidence in time order. Refuse overflow without evicting earlier evidence."""
    if not isinstance(reading, LifetimeReading):
        raise ValueError("Expected a lifetime observation.")
    rows = _validated_history(reading.printer, reading.unit, history)
    _validated_history(reading.printer, reading.unit, (reading,))
    if rows.get(reading.at) == reading:
        return tuple(rows.values())
    combined = (*rows.values(), reading)
    return tuple(_validated_history(reading.printer, reading.unit, combined).values())


def _service_reading(service: Service, history: Iterable[LifetimeReading], recorded_at: float) -> LifetimeReading | None:
    """An inconsistent or incomplete history cannot establish a service baseline."""
    try:
        rows = _validated_history(service.printer, service.unit, history, latest=recorded_at)
    except ValueError:
        return None
    return rows.get(service.serviced_at)


def resolve_baseline(
    service: Service,
    history: Iterable[LifetimeReading],
    *,
    scheduled_at: float,
    recorded_at: float,
    previous: Resolution | None = None,
) -> Resolution:
    """Resolve a cumulative schedule using only the supplied printer and unit history.

    Supply at most 1,024 accepted observations, including repeats. An oversized
    history leaves the baseline unknown, even when the prefix contains a match.
    Supply the existing resolution for the request UUID on retries. Even a new
    observation at the service instant cannot amend an already recorded decision.
    """
    if not isinstance(service.schedule, UUID) or not isinstance(service.completion, UUID):
        raise ValueError("A schedule and completion UUID are required.")
    if not all(_label(field) for field in (service.printer, service.actor, service.fingerprint)):
        raise ValueError("Missing service identity.")
    if service.unit not in ("hours", "grams"):
        raise ValueError("Expected a cumulative hours or grams schedule.")
    if not all(_valid_number(t) for t in (scheduled_at, service.serviced_at, recorded_at)):
        raise ValueError("Invalid service timestamps.")
    if previous is not None:
        if previous.service != service:
            raise ValueError("The recorded completion belongs to a different request.")
        return previous
    if not scheduled_at <= service.serviced_at <= recorded_at:
        raise ValueError("Service must fall between schedule start and recording.")
    reading = _service_reading(service, history, recorded_at)
    if reading is None:
        return Resolution(service, recorded_at, None, None)
    return Resolution(service, recorded_at, reading.total, reading.source)
