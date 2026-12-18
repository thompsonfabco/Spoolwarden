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


def _service_reading(service: Service, history: Iterable[LifetimeReading], recorded_at: float) -> LifetimeReading | None:
    """Require one unambiguous service observation within a consistent lifetime history."""
    by_time = {}
    for count, row in enumerate(history, start=1):
        if count > _MAX_HISTORY:
            # An unseen record could contradict an otherwise exact match.
            return None
        if not isinstance(row, LifetimeReading) or (row.printer, row.unit) != (service.printer, service.unit):
            return None
        if not _valid_number(row.at) or row.at > recorded_at or not _valid_number(row.total) or not _valid_source(row.source):
            return None
        if by_time.setdefault(row.at, row) != row:
            return None

    previous = None
    for at in sorted(by_time):
        row = by_time[at]
        if previous is not None and row.total < previous.total:
            return None
        previous = row
    return by_time.get(service.serviced_at)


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
