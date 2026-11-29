"""Pending sign-in record and repository bridge helpers."""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .types import ClientContext, ClientKind

PENDING_PREFIX = "pnd_"
DEFAULT_PENDING_TTL_S = 300
MAX_PENDING_FAILS = 5


@dataclass(frozen=True)
class PendingSignIn:
    """Server-side state for an in-progress multi-step sign-in."""

    ref: str
    ref_hash: bytes
    user_id: str | None
    client_kind: ClientKind
    client_type: str
    client_ip: str
    network: str
    pkce_challenge: str
    redirect_uri: str
    first_method: str | None
    amr: tuple[str, ...]
    phishing_resistant: bool
    satisfied: tuple[str, ...]
    fails: int
    created_at: datetime
    expires_at: datetime


def hash_ref(ref: str) -> bytes:
    """Return the raw 32-byte SHA-256 digest of a pending sign-in reference."""
    if not isinstance(ref, str) or not ref:
        raise ValueError("pending reference must be a non-empty string")
    return hashlib.sha256(ref.encode("utf-8")).digest()


def new_ref() -> tuple[str, bytes]:
    """Generate a fresh opaque pending sign-in reference and its SHA-256 digest."""
    ref = f"{PENDING_PREFIX}{secrets.token_urlsafe(32)}"
    return ref, hash_ref(ref)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware (UTC)")
    return value.astimezone(timezone.utc)


def from_row(ref: str, ref_hash: bytes, row: Any) -> PendingSignIn:
    """Build a PendingSignIn dataclass from a `store.types.PendingRow`."""
    return PendingSignIn(
        ref=ref,
        ref_hash=ref_hash,
        user_id=row.user_id,
        client_kind=row.client_kind,
        client_type=str(row.client_type or ""),
        client_ip=str(row.client_ip or ""),
        network=str(row.network or ""),
        pkce_challenge=str(row.pkce_challenge or ""),
        redirect_uri=str(row.redirect_uri or ""),
        first_method=row.first_method,
        amr=tuple(row.amr or ()),
        phishing_resistant=bool(row.phishing_resistant),
        satisfied=tuple(row.satisfied or ()),
        fails=int(row.fails or 0),
        created_at=_utc(row.created_at),
        expires_at=_utc(row.expires_at),
    )


def create(
    tx: Any,
    *,
    user_id: str | None,
    client: ClientContext,
    pkce_challenge: str = "",
    redirect_uri: str = "",
    first_method: str | None = None,
    amr: tuple[str, ...] = (),
    phishing_resistant: bool = False,
    satisfied: tuple[str, ...] = (),
    ttl_s: int = DEFAULT_PENDING_TTL_S,
) -> PendingSignIn:
    """Persist a new pending sign-in row via `repos.signin.pending_put` and return PendingSignIn."""
    from ..store.repos import signin as signin_repo

    ref, digest = new_ref()
    now = datetime.now(timezone.utc)
    ttl = max(1, int(ttl_s))
    signin_repo.pending_put(
        tx,
        ref_hash=digest,
        user_id=user_id,
        client_kind=client.kind,
        client_type=client.client_type,
        client_ip=client.client_ip or None,
        network=client.network,
        pkce_challenge=pkce_challenge,
        redirect_uri=redirect_uri,
        first_method=first_method,
        amr=tuple(amr),
        phishing_resistant=bool(phishing_resistant),
        satisfied=tuple(satisfied),
        ttl_s=ttl,
    )
    return PendingSignIn(
        ref=ref,
        ref_hash=digest,
        user_id=user_id,
        client_kind=client.kind,
        client_type=client.client_type,
        client_ip=client.client_ip,
        network=client.network,
        pkce_challenge=pkce_challenge,
        redirect_uri=redirect_uri,
        first_method=first_method,
        amr=tuple(amr),
        phishing_resistant=bool(phishing_resistant),
        satisfied=tuple(satisfied),
        fails=0,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl),
    )


def get(tx: Any, ref: str) -> PendingSignIn | None:
    """Fetch a live (non-expired) PendingSignIn by opaque reference, or None."""
    if not isinstance(ref, str) or not ref:
        return None
    from ..store.repos import signin as signin_repo

    digest = hash_ref(ref)
    row = signin_repo.pending_get(tx, digest)
    if row is None:
        return None
    rec = from_row(ref, digest, row)
    if rec.expires_at <= datetime.now(timezone.utc):
        return None
    return rec


def add_satisfied(
    tx: Any,
    ref: str,
    *,
    user_id: str | None,
    provider_id: str,
    first_method: str | None,
    amr: tuple[str, ...],
    phishing_resistant: bool,
) -> bool:
    """Append a verified factor to a live pending sign-in row."""
    from ..store.repos import signin as signin_repo

    digest = hash_ref(ref)
    return bool(
        signin_repo.pending_add_satisfied(
            tx,
            digest,
            user_id=user_id,
            provider_id=provider_id,
            first_method=first_method,
            amr=tuple(amr),
            phishing_resistant=bool(phishing_resistant),
        )
    )


def record_fail(tx: Any, ref: str) -> int | None:
    """Increment the failure count on a pending sign-in row; returns new count or None."""
    if not isinstance(ref, str) or not ref:
        return None
    from ..store.repos import signin as signin_repo

    digest = hash_ref(ref)
    return signin_repo.pending_fail(tx, digest)


def take(tx: Any, ref: str) -> PendingSignIn | None:
    """Atomically consume a single-use pending sign-in row; returns None if missing or expired."""
    if not isinstance(ref, str) or not ref:
        return None
    from ..store.repos import signin as signin_repo

    digest = hash_ref(ref)
    row = signin_repo.pending_take(tx, digest)
    if row is None:
        return None
    rec = from_row(ref, digest, row)
    if rec.expires_at <= datetime.now(timezone.utc):
        return None
    return rec
