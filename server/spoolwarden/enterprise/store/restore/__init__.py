"""Manifest-driven PostgreSQL logical dump and 6-step crash-safe in-place restore."""
from __future__ import annotations

from .live_state import _capture_live_state, _read_live_state, resume_live_state
from .models import (
    DEFAULT_MARKER_REL,
    WORK_KEEP_DAYS,
    _after_step_hook,
    _atomic_write_bytes,
    _pg_tool_major,
    default_live_conninfo,
    default_marker_path,
    find_pg_binary,
    make_conninfo,
    manifest_sidecar_path,
    parse_dump_manifest,
    pending_marker,
    read_dump_manifest,
    serialize_dump_manifest,
    write_dump_manifest,
)
from .never_wider import _apply_never_wider, last_admin_refusal
from .pg_dump_restore import (
    dump_sha256,
    dump_to_file,
    restore_data_tables,
    seal_dump_at_rest,
    table_digest,
)
from .steps import (
    DestinationRefused,
    _has_restore_pending_row,
    _restore_pending_row_state,
    destination_refusal,
    lock_refusal,
    restore_pending_row,
    run,
)
from .verifier import (
    record_drill_event,
    verify_drill_archive,
    verify_drill_audit_chain,
    verify_drill_counts,
    verify_drill_rls_samples,
    verify_drill_self_check,
    verify_drill_target,
)

# Public restore API and compatibility hooks.
__all__ = [
    "DEFAULT_MARKER_REL",
    "DestinationRefused",
    "WORK_KEEP_DAYS",
    "_after_step_hook",
    "_apply_never_wider",
    "_capture_live_state",
    "_has_restore_pending_row",
    "_pg_tool_major",
    "_read_live_state",
    "_restore_pending_row_state",
    "default_live_conninfo",
    "default_marker_path",
    "destination_refusal",
    "lock_refusal",
    "dump_sha256",
    "dump_to_file",
    "find_pg_binary",
    "last_admin_refusal",
    "make_conninfo",
    "manifest_sidecar_path",
    "parse_dump_manifest",
    "pending_marker",
    "read_dump_manifest",
    "record_drill_event",
    "restore_data_tables",
    "restore_pending_row",
    "resume_live_state",
    "run",
    "seal_dump_at_rest",
    "serialize_dump_manifest",
    "table_digest",
    "verify_drill_archive",
    "verify_drill_audit_chain",
    "verify_drill_counts",
    "verify_drill_rls_samples",
    "verify_drill_self_check",
    "verify_drill_target",
    "write_dump_manifest",
]
