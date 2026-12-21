"""Shared principal resolver for Enterprise user sessions and bound fka_ service accounts."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from typing import Any, Iterator

from ....enterprise import store
from ....enterprise.store.repos import production_gateway_clients

_SERVICE_USER_TYPES = frozenset({"service", "service_account"})  # Middleware types for fka_ service accounts.


@dataclass(frozen=True)
class PrincipalProof:
    """Verified request principal proof bound to a user session or scoped service account."""

    token_hash: bytes  # SHA-256 digest of the presented bearer/API token.
    principal_kind: str  # Either 'user' or 'service_account'.
    principal_id: str  # User ID (usr_...) or service account ID (sa_...).
    owner_id: str | None  # Owning user ID when known at request ingress.
    client_ip: str | None  # Client IP address for service-account CIDR checks.
    mtls_verified: bool  # True when the TLS listener verified a trusted client certificate.


def proof(request) -> PrincipalProof | None:
    """Extract a PrincipalProof from request.state, rejecting device preset-sync tokens."""
    raw = getattr(request.state, "token", None)
    user = getattr(request.state, "user", None)
    if not raw or not isinstance(user, dict) or not user.get("id"):
        return None
    utype = str(user.get("type") or "user")
    if utype == "device":
        return None
    token_hash = hashlib.sha256(str(raw).encode("utf-8")).digest()
    client_ip = getattr(request.state, "client_ip", None)
    if client_ip is None and getattr(request, "client", None) is not None:
        client_ip = request.client.host
    mtls_verified = bool(getattr(request.state, "mtls_verified", False))
    if utype == "user":
        return PrincipalProof(
            token_hash=token_hash,
            principal_kind="user",
            principal_id=str(user["id"]),
            owner_id=str(user["id"]),
            client_ip=client_ip,
            mtls_verified=mtls_verified,
        )
    if utype in _SERVICE_USER_TYPES:
        owner = user.get("owner_id")
        return PrincipalProof(
            token_hash=token_hash,
            principal_kind="service_account",
            principal_id=str(user["id"]),
            owner_id=str(owner) if owner else None,
            client_ip=client_ip,
            mtls_verified=mtls_verified,
        )
    return None


def resolve_companion_actor(
    tx,
    *,
    action: str,
    min_level: int = 1,
    op: str,
    endpoint_id: str | None = None,
    project: str | None = None,
    profile: str | None = None,
) -> dict | None:
    """Resolve effective actor via PostgreSQL ctx.production_effective_actor."""
    return production_gateway_clients.effective_actor(
        tx,
        action=action,
        min_level=min_level,
        endpoint_id=endpoint_id,
        project=project,
        profile=profile,
        op=op,
    )


def scoped_tx(
    principal: PrincipalProof,
    *,
    action: str,
    min_level: int = 1,
    op: str,
    endpoint_id: str | None = None,
    project: str | None = None,
    profile: str | None = None,
    callback,
):
    """Run a callback inside a fresh sealed read transaction scoped to user or bound service account."""
    svc = store.get("service")
    if principal.principal_kind == "user":
        with svc.read.user(principal.token_hash, consistency="fresh") as (tx, row):
            if not row or row.user_id != principal.principal_id:
                raise store.PermissionDenied("session unavailable")
            actor = resolve_companion_actor(
                tx,
                action=action,
                min_level=min_level,
                op=op,
                endpoint_id=endpoint_id,
                project=project,
                profile=profile,
            )
            if actor is None:
                raise store.PermissionDenied("companion/gateway scope denied")
            return callback(tx, actor)
    if principal.principal_kind == "service_account":
        with svc.read.service_account(principal.token_hash, principal.client_ip, consistency="fresh") as (tx, sa_row):
            if not sa_row or sa_row.service_account_id != principal.principal_id:
                raise store.PermissionDenied("service account unavailable")
            actor = resolve_companion_actor(
                tx,
                action=action,
                min_level=min_level,
                op=op,
                endpoint_id=endpoint_id,
                project=project,
                profile=profile,
            )
            if actor is None:
                raise store.PermissionDenied("gateway client scope denied")
            return callback(tx, actor)
    raise store.PermissionDenied("unsupported principal kind")


@contextmanager
def scoped_write(
    principal: PrincipalProof,
    *,
    action: str,
    min_level: int = 2,
    op: str,
    endpoint_id: str | None = None,
    project: str | None = None,
    profile: str | None = None,
) -> Iterator[tuple[Any, dict]]:
    """A write transaction scoped to the user or bound service account, as (tx, actor): the session or key and the
    right are read inside it, so a change made in it is refused once either was taken away."""
    svc = store.get("service")
    if principal.principal_kind == "user":
        with svc.write.user(principal.token_hash, expected_user_id=principal.principal_id) as (tx, _):
            actor = resolve_companion_actor(
                tx,
                action=action,
                min_level=min_level,
                op=op,
                endpoint_id=endpoint_id,
                project=project,
                profile=profile,
            )
            if actor is None:
                raise store.PermissionDenied("companion/gateway scope denied")
            yield tx, actor
        return
    if principal.principal_kind == "service_account":
        with svc.write.service_account(principal.token_hash, principal.client_ip) as (tx, sa_row):
            if sa_row.service_account_id != principal.principal_id:
                raise store.PermissionDenied("service account mismatch")
            actor = resolve_companion_actor(
                tx,
                action=action,
                min_level=min_level,
                op=op,
                endpoint_id=endpoint_id,
                project=project,
                profile=profile,
            )
            if actor is None:
                raise store.PermissionDenied("gateway client scope denied")
            yield tx, actor
        return
    raise store.PermissionDenied("unsupported principal kind")


def scoped_write_tx(
    principal: PrincipalProof,
    *,
    action: str,
    min_level: int = 2,
    op: str,
    endpoint_id: str | None = None,
    project: str | None = None,
    profile: str | None = None,
    callback,
):
    """Run a callback inside a write transaction scoped to user or bound service account."""
    with scoped_write(principal, action=action, min_level=min_level, op=op, endpoint_id=endpoint_id,
                      project=project, profile=profile) as (tx, actor):
        return callback(tx, actor)
