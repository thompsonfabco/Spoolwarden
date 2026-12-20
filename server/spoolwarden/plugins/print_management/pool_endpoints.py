"""Logical pool endpoint projections, authorized assignment binding, and cursor invalidation."""
from __future__ import annotations

import hashlib
import hmac
import json

from ...enterprise.store.repos import production_assignment

# Honest null telemetry for unassigned pools, with the same keys as a printer's frame.
_NULL_TEMPERATURES = {"nozzle": None, "bed": None, "chamber": None, "nozzle_target": None, "bed_target": None}


class PoolCursorResetRequired(ValueError):
    """Raised when a pool cursor no longer matches the current revision, epoch, or assignment."""

    reason = "snapshot_required"  # Public SSE reset / HTTP 409 error reason.


def fetch_pool_status(tx, endpoint_id) -> dict:
    """Fetch scoped pool summary and authorized assigned jobs from PostgreSQL."""
    return production_assignment.pool_status(tx, endpoint_id)


def _assignment_key(pool_data: dict) -> str:
    jobs = pool_data.get("assigned_jobs") or []
    if not jobs:
        return "unassigned"
    normalized = sorted(
        (
            str(j.get("plate_id") or ""),
            str(j.get("attempt_id") or ""),
            str(j.get("assigned_endpoint_id") or ""),
            str(j.get("assigned_endpoint_revision") or ""),
        )
        for j in jobs
    )
    return hashlib.sha256(
        json.dumps(normalized, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]


def pool_cursor_token(
    secret: bytes,
    *,
    endpoint_id: str,
    endpoint_revision: int,
    event_epoch: str,
    pool_data: dict,
    collector_epoch: str = "",
    sequence: int = 0,
    session_scope: str = "",
) -> str:
    """Build an HMAC-bound cursor tied to pool revision, epochs, sequence, caller scope, and active assignment."""
    akey = _assignment_key(pool_data)
    seq_int = int(sequence)
    payload = json.dumps(
        [endpoint_id, endpoint_revision, event_epoch, akey, str(collector_epoch), seq_int, str(session_scope)],
        separators=(",", ":"),
    ).encode("utf-8")
    tag = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return f"{endpoint_revision}.{akey}.{collector_epoch}.{seq_int}.{tag}"


def validate_pool_cursor(
    cursor: str,
    secret: bytes,
    *,
    endpoint_id: str,
    endpoint_revision: int,
    event_epoch: str,
    pool_data: dict,
    collector_epoch: str = "",
    sequence: int = 0,
    session_scope: str = "",
) -> int:
    """Validate pool cursor against revision, epochs, sequence, caller scope, and assignment; raise on mismatch."""
    if not isinstance(cursor, str) or not cursor.isascii():
        raise PoolCursorResetRequired("snapshot_required")
    parts = cursor.split(".")
    if len(parts) != 5 or not parts[3].isdigit():
        raise PoolCursorResetRequired("snapshot_required")
    cursor_epoch = parts[2]
    cursor_seq = int(parts[3])
    expected = pool_cursor_token(
        secret,
        endpoint_id=endpoint_id,
        endpoint_revision=endpoint_revision,
        event_epoch=event_epoch,
        pool_data=pool_data,
        collector_epoch=cursor_epoch,
        sequence=cursor_seq,
        session_scope=session_scope,
    )
    if not hmac.compare_digest(cursor, expected):
        raise PoolCursorResetRequired("snapshot_required")
    if cursor_epoch != str(collector_epoch) or int(sequence) < cursor_seq:
        raise PoolCursorResetRequired("snapshot_required")
    return cursor_seq


def project_pool_snapshot(
    pool_data: dict,
    *,
    broker=None,
    physical_binding=None,
    collector_epoch: str = "",
    sequence: int = 0,
) -> dict:
    """Project honest pool status before assignment, or authorized physical status after assignment."""
    endpoint_id = str(pool_data.get("endpoint_id") or "")
    revision = int(pool_data.get("endpoint_revision") or 0)
    pool_id = pool_data.get("pool_id")
    allowed_profiles = list(pool_data.get("allowed_profile_ids") or [])
    member_count = int(pool_data.get("member_count") or 0)
    queued_count = int(pool_data.get("queued_count") or 0)
    assigned_count = int(pool_data.get("assigned_count") or 0)
    assigned_jobs = list(pool_data.get("assigned_jobs") or [])

    if assigned_jobs and broker is not None and physical_binding is not None:
        job = assigned_jobs[0]
        job_ep_id = str(job.get("assigned_endpoint_id") or "")
        job_ep_rev = job.get("assigned_endpoint_revision")
        if (
            job_ep_id == str(physical_binding.endpoint)
            and job_ep_rev is not None
            and int(job_ep_rev) == int(physical_binding.revision)
        ):
            physical_frame = broker.snapshot(physical_binding)
            return {
                **physical_frame,
                "endpoint_id": endpoint_id,
                "endpoint_revision": revision,
                "endpoint_kind": "pool",
                "pool_id": pool_id,
                "pool_state": "assigned",
                "allowed_profile_ids": allowed_profiles,
                "member_count": member_count,
                "queued_count": queued_count,
                "assigned_count": assigned_count,
                "assigned_printer_endpoint_id": job_ep_id,
                "assigned_endpoint_revision": int(job_ep_rev),
                "assigned_jobs": assigned_jobs,
            }

    reason = "unassigned_pool"
    nulls = {
        "printer_state": reason,
        "progress_percent": reason,
        "eta_seconds": reason,
        "layer": reason,
        "total_layers": reason,
        "slot_presence": reason,
        "speed_percent": "unsupported",
        "alerts": "unsupported",
        **{"temperatures_c." + key: reason for key in _NULL_TEMPERATURES},
    }
    return {
        "schema_version": 1,
        "endpoint_id": endpoint_id,
        "endpoint_revision": revision,
        "endpoint_kind": "pool",
        "pool_id": pool_id,
        "pool_state": "queued",
        "allowed_profile_ids": allowed_profiles,
        "member_count": member_count,
        "queued_count": queued_count,
        "assigned_count": assigned_count,
        "assigned_jobs": assigned_jobs,
        "collector_epoch": collector_epoch,
        "sequence": sequence,
        "observed_at_utc": None,
        "received_at_utc": None,
        "age_ms": None,
        "stale": False,
        "connection_state": "pooled",
        "printer_state": None,
        "source": None,
        "capabilities": {"progress": False, "camera": False},
        "eta_quality": None,
        "temperatures_c": dict(_NULL_TEMPERATURES),
        "progress_percent": None,
        "eta_seconds": None,
        "layer": None,
        "total_layers": None,
        "speed_percent": None,
        "alerts": None,
        "slot_presence": None,
        "job_reference": None,
        "job_reference_reason": reason,
        "null_reasons": nulls,
    }
