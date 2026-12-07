"""PostgreSQL repository for Stage 3 gateway protocol qualification, endpoint profiles, and virtual files."""
from __future__ import annotations

from .. import jsonb

DEFAULT_PROFILE_REVISION = 1  # Initial immutable protocol qualification revision.


def list_qualifications(tx) -> list[dict] | None:
    """Return sanitized protocol qualification records for gateway admins."""
    tx.cur.execute("SELECT ctx.production_gateway_qualification_list()")
    return tx.cur.fetchone()[0]


def record_qualification(
    tx,
    *,
    profile_id: str,
    profile_revision: int = DEFAULT_PROFILE_REVISION,
    slicer_build: str,
    slicer_sha256: str | None = None,
    source_commit: str | None = None,
    plugin_version: str | None = None,
    plugin_sha256: str | None = None,
    os_platform: str | None = None,
    printer_family: str | None = None,
    printer_model: str | None = None,
    firmware_version: str | None = None,
    printer_authorization_mode: str | None = None,
    gateway_version: str,
    auth_mode: str,
    tls_mode: str,
    acl_revision: str | None = None,
    preserves_admission_context: bool = False,
    status: str = "not_tested",
    evidence_level: str = "D",
    feature_results: dict,
    evidence_refs: list | tuple = (),
) -> dict:
    """Insert or update a versioned protocol qualification record."""
    tx.cur.execute(
        "SELECT api.production_record_slicer_qualification("
        "%s, %s::bigint, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            profile_id,
            int(profile_revision),
            slicer_build,
            slicer_sha256,
            source_commit,
            plugin_version,
            plugin_sha256,
            os_platform,
            printer_family,
            printer_model,
            firmware_version,
            printer_authorization_mode,
            gateway_version,
            auth_mode,
            tls_mode,
            acl_revision,
            bool(preserves_admission_context),
            status,
            evidence_level,
            jsonb(feature_results),
            jsonb(list(evidence_refs)),
        ),
    )
    return tx.cur.fetchone()[0]


def invalidate_qualification(
    tx,
    *,
    profile_id: str,
    profile_revision: int,
    reason: str,
) -> dict:
    """Invalidate a protocol qualification profile and cascade-disable native endpoints."""
    tx.cur.execute(
        "SELECT api.production_invalidate_slicer_qualification(%s, %s::bigint, %s)",
        (profile_id, int(profile_revision), reason),
    )
    return tx.cur.fetchone()[0]


def bind_endpoint_profile(
    tx,
    *,
    endpoint_id: str,
    profile_id: str,
    profile_revision: int,
    allow_upload: bool = False,
    allow_status: bool = False,
    allow_control: bool = False,
    allow_camera: bool = False,
    allow_typed_gcode_start: bool = False,
) -> dict:
    """Bind a reviewed gateway endpoint to a specific protocol qualification profile."""
    tx.cur.execute(
        "SELECT api.production_bind_endpoint_profile("
        "%s::uuid, %s, %s::bigint, %s, %s, %s, %s, %s)",
        (
            endpoint_id,
            profile_id,
            int(profile_revision),
            bool(allow_upload),
            bool(allow_status),
            bool(allow_control),
            bool(allow_camera),
            bool(allow_typed_gcode_start),
        ),
    )
    return tx.cur.fetchone()[0]


def configure_endpoint_native(
    tx,
    *,
    endpoint_id: str,
    revision: int,
    native_enabled: bool,
    allowed_host: str | None = None,
) -> dict:
    """Toggle native_enabled and allowed_host on a reviewed, qualified gateway endpoint."""
    tx.cur.execute(
        "SELECT api.production_configure_endpoint_native(%s::uuid, %s::bigint, %s, %s)",
        (endpoint_id, int(revision), bool(native_enabled), allowed_host),
    )
    return tx.cur.fetchone()[0]


def register_virtual_file(
    tx,
    *,
    alias: str,
    endpoint_id: str,
    project_key: str = "",
    artifact_id: str,
    reference_id: str,
    attempt_id: str | None = None,
    job_id: str | None = None,
    quarantine_only: bool = True,
    origin_epoch: str,
    submission_key: str | None = None,
    context_id: str | None = None,
    display_name: str,
    expires_at,
) -> dict:
    """Register an opaque virtual file alias for a scoped native protocol upload."""
    tx.cur.execute(
        "SELECT api.production_register_virtual_file("
        "%s, %s::uuid, %s, %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s::uuid, %s::uuid, %s::uuid, %s, %s)",
        (
            alias,
            endpoint_id,
            project_key,
            artifact_id,
            reference_id,
            attempt_id,
            job_id,
            bool(quarantine_only),
            origin_epoch,
            submission_key,
            context_id,
            display_name,
            expires_at,
        ),
    )
    return tx.cur.fetchone()[0]


def list_virtual_files(tx, endpoint_id: str) -> list[dict] | None:
    """List non-expired owned virtual file aliases for an authorized gateway endpoint."""
    tx.cur.execute("SELECT ctx.production_list_virtual_files(%s::uuid)", (endpoint_id,))
    return tx.cur.fetchone()[0]
