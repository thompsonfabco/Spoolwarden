"""PostgreSQL repository for auth.signin_pending and auth.signin_proof."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from ..types import PendingRow, SigninProofRow
from . import _as_bytes, _as_ip_str, _require_hash32

if TYPE_CHECKING:
    from ..tx import Tx


def _row_to_pending(row: tuple[Any, ...]) -> PendingRow:
    return PendingRow(
        user_id=row[0],
        client_kind=row[1],
        client_type=str(row[2] or ""),
        client_ip=_as_ip_str(row[3]),
        network=str(row[4] or ""),
        pkce_challenge=str(row[5] or ""),
        redirect_uri=str(row[6] or ""),
        first_method=row[7],
        amr=tuple(row[8] or ()),
        phishing_resistant=bool(row[9]),
        satisfied=tuple(row[10] or ()),
        fails=int(row[11]),
        created_at=row[12],
        expires_at=row[13],
    )


def pending_put(
    tx: Tx,
    *,
    ref_hash: bytes,
    user_id: str | None,
    client_kind: Literal["browser", "client"],
    client_type: str,
    client_ip: str | None,
    network: str,
    pkce_challenge: str,
    redirect_uri: str,
    first_method: str | None,
    amr: tuple[str, ...],
    phishing_resistant: bool,
    satisfied: tuple[str, ...],
    ttl_s: int = 300,
) -> None:
    """Create a pending sign-in flow via api.pending_put. Handle: W."""
    h = _require_hash32(ref_hash, "ref_hash")
    tx.cur.execute(
        "SELECT api.pending_put(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            h,
            user_id,
            client_kind,
            client_type,
            client_ip,
            network,
            pkce_challenge,
            redirect_uri,
            first_method,
            list(amr),
            bool(phishing_resistant),
            list(satisfied),
            ttl_s,
        ),
    )


def pending_get(tx: Tx, ref_hash: bytes) -> PendingRow | None:
    """Fetch a live pending sign-in row via api.pending_get. Handle: W."""
    h = _require_hash32(ref_hash, "ref_hash")
    tx.cur.execute(
        "SELECT user_id, client_kind, client_type, client_ip, network, "
        "pkce_challenge, redirect_uri, first_method, amr, phishing_resistant, "
        "satisfied, fails, created_at, expires_at "
        "FROM api.pending_get(%s)",
        (h,),
    )
    row = tx.cur.fetchone()
    return _row_to_pending(row) if row is not None else None


def pending_add_satisfied(
    tx: Tx,
    ref_hash: bytes,
    *,
    user_id: str | None,
    provider_id: str,
    first_method: str | None,
    amr: tuple[str, ...],
    phishing_resistant: bool,
) -> bool:
    """Record a satisfied factor on a pending sign-in row via api.pending_add_satisfied. Handle: W."""
    h = _require_hash32(ref_hash, "ref_hash")
    tx.cur.execute(
        "SELECT api.pending_add_satisfied(%s, %s, %s, %s, %s, %s)",
        (h, user_id, provider_id, first_method, list(amr), bool(phishing_resistant)),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])


def pending_fail(tx: Tx, ref_hash: bytes) -> int | None:
    """Increment the failure counter on a pending sign-in row via api.pending_fail. Handle: W."""
    h = _require_hash32(ref_hash, "ref_hash")
    tx.cur.execute("SELECT api.pending_fail(%s)", (h,))
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def pending_take(tx: Tx, ref_hash: bytes) -> PendingRow | None:
    """Consume a pending sign-in row single-use via api.pending_take. Handle: W."""
    h = _require_hash32(ref_hash, "ref_hash")
    tx.cur.execute(
        "SELECT user_id, client_kind, client_type, client_ip, network, "
        "pkce_challenge, redirect_uri, first_method, amr, phishing_resistant, "
        "satisfied, fails, created_at, expires_at "
        "FROM api.pending_take(%s)",
        (h,),
    )
    row = tx.cur.fetchone()
    return _row_to_pending(row) if row is not None else None


def proof_upsert(
    tx: Tx,
    *,
    ref_hash: bytes,
    user_id: str,
    satisfied: tuple[str, ...],
    amr: tuple[str, ...],
    credential_ids: tuple[str, ...],
    ttl_s: int = 300,
) -> None:
    """Upsert a helper-verified sign-in proof in auth.signin_proof. Handle: HW."""
    h = _require_hash32(ref_hash, "ref_hash")
    if ttl_s < 1:
        raise ValueError("ttl_s must be positive")
    tx.cur.execute(
        "INSERT INTO auth.signin_proof "
        "(ref_hash, user_id, satisfied, amr, credential_ids, created_at, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, statement_timestamp(), "
        "        statement_timestamp() + make_interval(secs => %s)) "
        "ON CONFLICT (ref_hash) DO UPDATE "
        "SET user_id = EXCLUDED.user_id, "
        "    satisfied = EXCLUDED.satisfied, "
        "    amr = EXCLUDED.amr, "
        "    credential_ids = EXCLUDED.credential_ids, "
        "    expires_at = EXCLUDED.expires_at",
        (h, user_id, list(satisfied), list(amr), list(credential_ids), ttl_s),
    )


def proof_take(tx: Tx, ref_hash: bytes) -> SigninProofRow | None:
    """Consume a helper sign-in proof single-use, returning None if missing or expired. Handle: HW."""
    h = _require_hash32(ref_hash, "ref_hash")
    tx.cur.execute(
        "DELETE FROM auth.signin_proof WHERE ref_hash = %s "
        "RETURNING ref_hash, user_id, satisfied, amr, credential_ids, "
        "          created_at, expires_at, (expires_at > statement_timestamp())",
        (h,),
    )
    row = tx.cur.fetchone()
    if row is None or not row[7]:
        return None
    return SigninProofRow(
        ref_hash=_as_bytes(row[0]),
        user_id=str(row[1]),
        satisfied=tuple(row[2] or ()),
        amr=tuple(row[3] or ()),
        credential_ids=tuple(row[4] or ()),
        created_at=row[5],
        expires_at=row[6],
    )


def lookup_account(
    tx: Tx,
    *,
    user_id: str | None = None,
    username: str | None = None,
) -> dict[str, Any] | None:
    """Look up an account and active credential types via api.signin_account_lookup. Handle: W."""
    tx.cur.execute(
        "SELECT * FROM api.signin_account_lookup(%s, %s)",
        (user_id, username),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return {
        "id": str(row[0]),
        "username": str(row[1]),
        "display_name": str(row[2] or ""),
        "email": str(row[3] or ""),
        "source": str(row[4]),
        "issuer": row[5],
        "subject": row[6],
        "role_id": str(row[7]),
        "admin_class": bool(row[8]),
        "active": bool(row[9]),
        "must_change_password": bool(row[10]),
        "credential_types": frozenset(str(c) for c in (row[11] or ())),
        "second_factor_required": bool(row[12]),
    }
