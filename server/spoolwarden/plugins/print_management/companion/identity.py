"""Enrollment, binding, revocation, and rate-limiting for scoped gateway/companion service accounts."""
from __future__ import annotations

import argparse
from collections import deque
import json
from threading import Lock
import time
from uuid import UUID

from ....enterprise import service_accounts, store
from ....enterprise.store.repos import production_gateway_clients

CLIENT_KINDS = frozenset({"companion_submit", "native_slicer", "gateway_status"})  # Allowed gateway client classes.
ALLOWED_OPERATIONS = frozenset({"status", "submit", "control", "camera", "read_own"})  # Allowed scoped operations.
FORBIDDEN_OPERATIONS = frozenset({"arm", "disarm", "manage"})  # Operations never grantable to gateway clients.
MIN_RATE_LIMIT = 1  # Minimum per-minute request limit on a client binding.
MAX_RATE_LIMIT = 600  # Maximum per-minute request limit on a client binding.
DEFAULT_RATE_LIMIT = 60  # Default per-minute request limit on a client binding.


class GatewayClientError(ValueError):
    """Raised when a gateway client binding specification or operation is invalid."""


class RateLimiter:
    """Thread-safe sliding-window per-client request rate limiter."""

    def __init__(self, *, now=time.monotonic) -> None:
        self._now = now
        self._lock = Lock()
        self._windows: dict[str, deque[float]] = {}

    def check(self, client_id: str, max_per_min: int, *, now: float | None = None) -> bool:
        """Record one request for client_id and return False when max_per_min is exceeded."""
        limit = max(MIN_RATE_LIMIT, min(MAX_RATE_LIMIT, int(max_per_min)))
        ts = self._now() if now is None else float(now)
        cutoff = ts - 60.0
        with self._lock:
            bucket = self._windows.setdefault(client_id, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(ts)
            return True

    def reset(self, client_id: str | None = None) -> None:
        """Clear rate-limit history for one client or all clients."""
        with self._lock:
            if client_id is None:
                self._windows.clear()
            else:
                self._windows.pop(client_id, None)


def validate_binding_spec(
    *,
    client_kind: str,
    allowed_operations: tuple[str, ...] | list[str],
    allowed_endpoints: tuple[str, ...] | list[str] = (),
    allowed_projects: tuple[str, ...] | list[str] = (),
    allowed_profiles: tuple[str, ...] | list[str] = (),
    require_mtls: bool = False,
    max_requests_per_min: int = DEFAULT_RATE_LIMIT,
) -> dict:
    """Validate and normalize a gateway client binding specification."""
    if client_kind not in CLIENT_KINDS:
        raise GatewayClientError(f"unsupported client_kind: {client_kind!r}")
    ops = tuple(dict.fromkeys(str(op).strip() for op in allowed_operations if str(op).strip()))
    if not ops:
        raise GatewayClientError("allowed_operations must not be empty")
    if any(op in FORBIDDEN_OPERATIONS or op not in ALLOWED_OPERATIONS for op in ops):
        raise GatewayClientError("allowed_operations contains forbidden or unknown operation")
    if type(require_mtls) is not bool:
        raise GatewayClientError("require_mtls must be a boolean")
    if isinstance(max_requests_per_min, bool) or not (MIN_RATE_LIMIT <= int(max_requests_per_min) <= MAX_RATE_LIMIT):
        raise GatewayClientError("max_requests_per_min out of range")
    norm_endpoints: list[str] = []
    for raw_ep in allowed_endpoints:
        norm_endpoints.append(str(UUID(str(raw_ep))))
    if client_kind in ("native_slicer", "gateway_status") and not norm_endpoints:
        raise GatewayClientError("native_slicer and gateway_status require explicit allowed_endpoints")
    norm_projects = tuple(str(p).strip() for p in allowed_projects if str(p).strip())
    norm_profiles = tuple(str(p).strip() for p in allowed_profiles if str(p).strip())
    return {
        "client_kind": client_kind,
        "allowed_operations": ops,
        "allowed_endpoints": tuple(norm_endpoints),
        "allowed_projects": norm_projects,
        "allowed_profiles": norm_profiles,
        "require_mtls": require_mtls,
        "max_requests_per_min": int(max_requests_per_min),
    }


def enroll_gateway_client(
    *,
    name: str,
    owner_id: str,
    role: str,
    client_kind: str,
    allowed_operations: tuple[str, ...] | list[str],
    allowed_endpoints: tuple[str, ...] | list[str] = (),
    allowed_projects: tuple[str, ...] | list[str] = (),
    allowed_profiles: tuple[str, ...] | list[str] = (),
    require_mtls: bool = False,
    max_requests_per_min: int = DEFAULT_RATE_LIMIT,
    expires_in_days: int = 90,
    allowed_cidrs: list[str] | None = None,
    tx=None,
) -> tuple[str, dict]:
    """Create a scoped fka_ service account and bind it in production.gateway_client_binding."""
    spec = validate_binding_spec(
        client_kind=client_kind,
        allowed_operations=allowed_operations,
        allowed_endpoints=allowed_endpoints,
        allowed_projects=allowed_projects,
        allowed_profiles=allowed_profiles,
        require_mtls=require_mtls,
        max_requests_per_min=max_requests_per_min,
    )

    def _run(wtx) -> tuple[str, dict]:
        raw_token, sa_info = service_accounts.create_service_account(
            name=name,
            role=role,
            expires_in_days=expires_in_days,
            allowed_cidrs=allowed_cidrs,
            created_by=owner_id,
            owner_id=owner_id,
            tx=wtx,
        )
        res = production_gateway_clients.upsert_binding(
            wtx,
            service_account_id=sa_info["id"],
            owner_id=owner_id,
            client_kind=spec["client_kind"],
            allowed_endpoints=spec["allowed_endpoints"],
            allowed_projects=spec["allowed_projects"],
            allowed_profiles=spec["allowed_profiles"],
            allowed_operations=spec["allowed_operations"],
            require_mtls=spec["require_mtls"],
            max_requests_per_min=spec["max_requests_per_min"],
        )
        if res.get("outcome") != "ok":
            raise GatewayClientError(f"gateway client binding failed: {res.get('outcome')}")
        return raw_token, {**sa_info, **spec, "binding_revision": res["revision"]}

    if tx is not None:
        return _run(tx)
    service_accounts._require_root("enrolling a print-management gateway client")
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def list_gateway_clients(tx=None) -> list[dict]:
    """List gateway client bindings visible to the caller."""
    if tx is not None:
        return production_gateway_clients.list_bindings(tx) or []
    service_accounts._require_root("listing print-management gateway clients")
    with store.get("helper").read.helper() as rtx:
        return production_gateway_clients.list_bindings(rtx) or []


def revoke_gateway_client(service_account_id: str, *, reason: str = "revoked", tx=None) -> dict:
    """Disable the service account and revoke its gateway client binding."""
    if not service_account_id:
        raise GatewayClientError("service_account_id is required")

    def _run(wtx) -> dict:
        service_accounts.revoke_service_account(service_account_id, tx=wtx)   # `reason`: kept for callers, not stored
        res = production_gateway_clients.revoke_binding(wtx, service_account_id)
        if res.get("outcome") not in ("ok", "not_found"):
            raise GatewayClientError(f"failed to revoke binding: {res.get('outcome')}")
        return res

    if tx is not None:
        return _run(tx)
    service_accounts._require_root("revoking a print-management gateway client")
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def gateway_client_command(args: list[str]) -> int:
    """CLI handler for `spoolwarden print-management gateway-client {enroll,list,revoke}`."""
    from ....cli import context

    if not context._require_root():
        return 1
    parser = argparse.ArgumentParser(prog="spoolwarden print-management gateway-client")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_enroll = sub.add_parser("enroll")
    p_enroll.add_argument("--name", required=True)
    p_enroll.add_argument("--owner-id", required=True)
    p_enroll.add_argument("--role", required=True)
    p_enroll.add_argument("--kind", required=True, choices=sorted(CLIENT_KINDS))
    p_enroll.add_argument("--op", action="append", dest="ops", required=True)
    p_enroll.add_argument("--endpoint", action="append", dest="endpoints", default=[])
    p_enroll.add_argument("--project", action="append", dest="projects", default=[])
    p_enroll.add_argument("--profile", action="append", dest="profiles", default=[])
    p_enroll.add_argument("--require-mtls", action="store_true")
    p_enroll.add_argument("--rate-limit", type=int, default=DEFAULT_RATE_LIMIT)
    p_enroll.add_argument("--expires-in-days", type=int, default=90)

    sub.add_parser("list")

    p_revoke = sub.add_parser("revoke")
    p_revoke.add_argument("service_account_id")
    p_revoke.add_argument("--reason", default="revoked_by_admin")

    parsed = parser.parse_args(args)
    if parsed.subcommand == "enroll":
        try:
            token, info = enroll_gateway_client(
                name=parsed.name,
                owner_id=parsed.owner_id,
                role=parsed.role,
                client_kind=parsed.kind,
                allowed_operations=parsed.ops,
                allowed_endpoints=parsed.endpoints,
                allowed_projects=parsed.projects,
                allowed_profiles=parsed.profiles,
                require_mtls=parsed.require_mtls,
                max_requests_per_min=parsed.rate_limit,
                expires_in_days=parsed.expires_in_days,
            )
        except ValueError as exc:  # GatewayClientError or an endpoint that is not a UUID; nothing was created
            print(json.dumps({"outcome": "invalid", "error": str(exc)}))
            return 1
        print(json.dumps({"token": token, "client": info}))
        return 0
    if parsed.subcommand == "list":
        print(json.dumps({"clients": list_gateway_clients()}))
        return 0
    res = revoke_gateway_client(parsed.service_account_id, reason=parsed.reason)
    print(json.dumps(res))
    return 0
