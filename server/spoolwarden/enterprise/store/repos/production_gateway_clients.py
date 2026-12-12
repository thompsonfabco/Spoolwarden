"""PostgreSQL repository for Stage 3 gateway client bindings, media tickets, and companion admission."""
from __future__ import annotations

from .. import jsonb

DEFAULT_MEDIA_TICKET_TTL_S = 60  # Default short-lived camera relay ticket lifetime in seconds.
MAX_MEDIA_TICKET_TTL_S = 900  # Maximum allowed camera relay ticket lifetime (15 minutes).


def effective_actor(
    tx,
    *,
    action: str,
    min_level: int = 1,
    endpoint_id: str | None = None,
    project: str | None = None,
    profile: str | None = None,
    op: str,
) -> dict | None:
    """Resolve the effective owner and principal for a user session or bound service account."""
    tx.cur.execute(
        "SELECT actor_id, principal_kind, principal_id "
        "FROM ctx.production_effective_actor(%s, %s::smallint, %s::uuid, %s, %s, %s) LIMIT 1",
        (action, min_level, endpoint_id, project, profile, op),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return {
        "actor_id": str(row[0]),
        "principal_kind": str(row[1]),
        "principal_id": str(row[2]),
    }


def scope_match(tx, *, owner_id: str, project_key: str | None, pool_id: str | None = None) -> bool:
    """Say whether the caller's production scope covers a project (and pool); true on a Hub without scoping."""
    tx.cur.execute(
        "SELECT ctx.production_gateway_scope_match(%s, %s, %s)",
        (owner_id, project_key or None, pool_id or None),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])


def upsert_binding(
    tx,
    *,
    service_account_id: str,
    owner_id: str,
    client_kind: str,
    allowed_endpoints: tuple[str, ...] | list[str] = (),
    allowed_projects: tuple[str, ...] | list[str] = (),
    allowed_profiles: tuple[str, ...] | list[str] = (),
    allowed_operations: tuple[str, ...] | list[str] = ("status",),
    require_mtls: bool = False,
    max_requests_per_min: int = 60,
) -> dict:
    """Create or update a scoped gateway client binding for an existing service account."""
    tx.cur.execute(
        "SELECT api.production_upsert_gateway_client_binding("
        "%s, %s, %s, %s::uuid[], %s::text[], %s::text[], %s::text[], %s, %s)",
        (
            service_account_id,
            owner_id,
            client_kind,
            list(allowed_endpoints),
            list(allowed_projects),
            list(allowed_profiles),
            list(allowed_operations),
            bool(require_mtls),
            int(max_requests_per_min),
        ),
    )
    return tx.cur.fetchone()[0]


def revoke_binding(tx, service_account_id: str) -> dict:
    """Revoke and disable a gateway client binding."""
    tx.cur.execute("SELECT api.production_revoke_gateway_client_binding(%s)", (service_account_id,))
    return tx.cur.fetchone()[0]


def list_bindings(tx) -> list[dict] | None:
    """Return scoped gateway client bindings visible to the current admin user."""
    tx.cur.execute("SELECT ctx.production_gateway_client_binding_list()")
    return tx.cur.fetchone()[0]


def get_binding_for_service_account(tx, service_account_id: str) -> dict | None:
    """Return raw binding metadata for a service account inside a privileged helper/owner tx."""
    tx.cur.execute(
        "SELECT service_account_id, owner_id, client_kind, allowed_endpoints, allowed_projects, "
        "allowed_profiles, allowed_operations, require_mtls, max_requests_per_min, revision, "
        "enabled, created_at, revoked_at "
        "FROM production.gateway_client_binding WHERE service_account_id = %s",
        (service_account_id,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return {
        "service_account_id": str(row[0]),
        "owner_id": str(row[1]),
        "client_kind": str(row[2]),
        "allowed_endpoints": [str(item) for item in (row[3] or ())],
        "allowed_projects": list(row[4] or ()),
        "allowed_profiles": list(row[5] or ()),
        "allowed_operations": list(row[6] or ()),
        "require_mtls": bool(row[7]),
        "max_requests_per_min": int(row[8]),
        "revision": int(row[9]),
        "enabled": bool(row[10]),
        "created_at": row[11],
        "revoked_at": row[12],
    }


def issue_media_ticket(
    tx,
    *,
    ticket_hash: bytes,
    endpoint_id: str,
    ttl_seconds: int = DEFAULT_MEDIA_TICKET_TTL_S,
) -> dict:
    """Issue a short-lived SHA-256-hashed camera relay ticket bound to an endpoint."""
    tx.cur.execute(
        "SELECT api.production_issue_media_ticket(%s, %s::uuid, %s)",
        (ticket_hash, endpoint_id, int(ttl_seconds)),
    )
    return tx.cur.fetchone()[0]


def verify_media_ticket(tx, *, ticket_hash: bytes, endpoint_id: str) -> dict | None:
    """Verify a short-lived camera relay ticket against live endpoint and principal state."""
    tx.cur.execute(
        "SELECT valid, owner_id, principal_kind, principal_id, endpoint_revision "
        "FROM ctx.production_verify_media_ticket(%s, %s::uuid)",
        (ticket_hash, endpoint_id),
    )
    row = tx.cur.fetchone()
    if row is None or not bool(row[0]):
        return None
    return {
        "valid": bool(row[0]),
        "owner_id": str(row[1]),
        "principal_kind": str(row[2]),
        "principal_id": str(row[3]),
        "endpoint_revision": int(row[4]),
    }


def revoke_media_tickets(
    tx,
    *,
    endpoint_id: str | None = None,
    principal_id: str | None = None,
) -> dict:
    """Revoke active camera relay tickets for an endpoint and/or principal."""
    tx.cur.execute(
        "SELECT api.production_revoke_media_tickets(%s::uuid, %s)",
        (endpoint_id, principal_id),
    )
    return tx.cur.fetchone()[0]


def companion_context(
    tx,
    *,
    epoch: str,
    project: str,
    destination: str,
    key: str,
    payload: dict,
) -> dict:
    """Mint or replay a companion admission context for a user or bound service account."""
    tx.cur.execute(
        "SELECT api.production_companion_context(%s::uuid, %s, %s, %s::uuid, %s)",
        (epoch, project, destination, key, jsonb(payload)),
    )
    return tx.cur.fetchone()[0]


def companion_submit(
    tx,
    *,
    context_id: str,
    live_epoch: str,
    claimed_epoch: str,
    project: str,
    destination: str,
    key: str,
    payload: dict,
) -> dict:
    """Submit a companion or native-slicer job under an epoch-bound admission context."""
    tx.cur.execute(
        "SELECT api.production_companion_submit(%s::uuid, %s::uuid, %s::uuid, %s, %s, %s::uuid, %s)",
        (context_id, live_epoch, claimed_epoch, project, destination, key, jsonb(payload)),
    )
    return tx.cur.fetchone()[0]


def gateway_enqueue_command(
    tx,
    *,
    endpoint_id: str,
    attempt_id: str,
    action: str,
    attempt_revision: int,
    operation_key: str,
    epoch: str,
    readiness_id: str | None = None,
    circuit_id: str | None = None,
    circuit_revision: int | None = None,
    config_revision: int | None = None,
    observation_id: str | None = None,
    confirm_intervention: bool = False,
) -> dict:
    """Enqueue a typed gateway command bound to endpoint_id and attempt_id, with its observation proof."""
    tx.cur.execute(
        "SELECT api.production_gateway_enqueue_command("
        "%s::uuid, %s::uuid, %s, %s::bigint, %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::bigint, %s::bigint,"
        " %s::uuid, %s::boolean)",
        (
            endpoint_id,
            attempt_id,
            action,
            int(attempt_revision),
            operation_key,
            epoch,
            readiness_id,
            circuit_id,
            circuit_revision,
            config_revision,
            observation_id,
            bool(confirm_intervention),
        ),
    )
    return tx.cur.fetchone()[0]


def find_binding_for_service_account(tx, service_account_id: str) -> dict | None:
    """Find a gateway client binding for service_account_id via ctx.production_gateway_client_binding_list."""
    rows = list_bindings(tx) or []
    for row in rows:
        if str(row.get("service_account_id")) == service_account_id:
            return row
    return None


def resolve_endpoint_target(tx, endpoint_id: str) -> dict | None:
    """Resolve endpoint ownership, enabled state, and real printer/pool target via ctx.production_gateway_endpoint_target."""
    tx.cur.execute(
        "SELECT ctx.production_gateway_endpoint_target(%s::uuid)",
        (endpoint_id,),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return None
    return row[0]


def companion_job_get(tx, job_id) -> dict | None:
    """Return companion-scoped job metadata and current state for a user or bound service account."""
    tx.cur.execute(
        "SELECT ctx.production_companion_job_get(%s::uuid)",
        (str(job_id),),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return None
    return row[0]


def companion_reconciliation(tx, project: str = "", limit: int = 50) -> dict:
    """Return companion-scoped submission reconciliation entries for a user or bound service account."""
    tx.cur.execute(
        "SELECT ctx.production_companion_reconciliation(%s, %s::integer)",
        (project, int(limit)),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return {"outcome": "denied"}
    return row[0]


def get_native_endpoint_context(tx, endpoint_id: str, profile_id: str) -> dict | None:
    """Load native_enabled, allowed_host, and endpoint_profile flags via ctx.production_gateway_native_endpoint_context."""
    tx.cur.execute(
        "SELECT ctx.production_gateway_native_endpoint_context(%s::uuid, %s)",
        (endpoint_id, profile_id),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return None
    return row[0]


def has_camera_permission(tx, endpoint_id: str) -> bool:
    """Return True when the current user or bound service account is authorized for endpoint camera access."""
    tx.cur.execute(
        "SELECT ctx.production_camera_actor(%s::uuid)",
        (str(endpoint_id),),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])


def has_permission(tx, action: str, min_level: int = 1) -> bool:
    """Return True when the current transaction context holds at least min_level for action."""
    tx.cur.execute(
        "SELECT ctx.has(%s, %s::smallint)",
        (action, int(min_level)),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])
