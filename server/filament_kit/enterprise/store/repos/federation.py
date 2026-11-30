"""PostgreSQL repository for federation SAML/OIDC flows, replay caches, and SCIM token."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from ..types import OidcFlowRow, SamlRequestRow
from . import _as_bytes, _require_hash32, _require_utc

if TYPE_CHECKING:
    from ..tx import Tx


def saml_request_put(
    tx: Tx,
    req_id: str,
    client: str,
    network: str,
    ttl_s: int = 300,
) -> None:
    """Store an outbound SAML AuthnRequest id via api.saml_request_put. Handle: W."""
    tx.cur.execute(
        "SELECT api.saml_request_put(%s, %s, %s, %s)",
        (req_id, client, network, int(ttl_s)),
    )


def saml_request_take(tx: Tx, req_id: str) -> SamlRequestRow | None:
    """Consume a SAML AuthnRequest id single-use via api.saml_request_take. Handle: W."""
    tx.cur.execute(
        "SELECT client, network, created_at, expires_at FROM api.saml_request_take(%s)",
        (req_id,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return SamlRequestRow(
        client=str(row[0] or ""),
        network=str(row[1] or ""),
        created_at=row[2],
        expires_at=row[3],
    )


def saml_assertion_claim(tx: Tx, assertion_id: str, expires_at: datetime) -> bool:
    """Claim a SAML assertion id single-use via api.saml_assertion_claim. Handle: W."""
    exp_utc = _require_utc(expires_at, "expires_at")
    tx.cur.execute("SELECT api.saml_assertion_claim(%s, %s)", (assertion_id, exp_utc))
    row = tx.cur.fetchone()
    return bool(row and row[0])


def oidc_flow_put(
    tx: Tx,
    *,
    state_hash: bytes,
    nonce: str,
    code_verifier: str,
    redirect_uri: str,
    client: str,
    network: str,
    pending_ref: bytes | None,
    ttl_s: int = 300,
) -> None:
    """Store an outbound OIDC authorization flow via api.oidc_flow_put. Handle: W."""
    sh = _require_hash32(state_hash, "state_hash")
    pr = _require_hash32(pending_ref, "pending_ref") if pending_ref is not None else None
    tx.cur.execute(
        "SELECT api.oidc_flow_put(%s, %s, %s, %s, %s, %s, %s, %s)",
        (sh, nonce, code_verifier, redirect_uri, client, network, pr, int(ttl_s)),
    )


def oidc_flow_take(tx: Tx, state_hash: bytes) -> OidcFlowRow | None:
    """Consume an OIDC flow single-use via api.oidc_flow_take. Handle: W."""
    sh = _require_hash32(state_hash, "state_hash")
    tx.cur.execute(
        "SELECT nonce, code_verifier, redirect_uri, client, network, "
        "pending_ref, created_at, expires_at "
        "FROM api.oidc_flow_take(%s)",
        (sh,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return OidcFlowRow(
        nonce=str(row[0]),
        code_verifier=str(row[1]),
        redirect_uri=str(row[2]),
        client=str(row[3] or ""),
        network=str(row[4] or ""),
        pending_ref=_as_bytes(row[5]) if row[5] is not None else None,
        created_at=row[6],
        expires_at=row[7],
    )


def oidc_jti_claim(tx: Tx, jti_hash: bytes, until: datetime) -> bool:
    """Claim an OIDC back-channel logout JTI single-use via api.oidc_jti_claim. Handle: W."""
    jh = _require_hash32(jti_hash, "jti_hash")
    until_utc = _require_utc(until, "until")
    tx.cur.execute("SELECT api.oidc_jti_claim(%s, %s)", (jh, until_utc))
    row = tx.cur.fetchone()
    return bool(row and row[0])


def scim_token_get_hash(tx: Tx) -> bytes | None:
    """Return the stored 32-byte SCIM bearer token SHA-256 hash, or None. Handle: HR."""
    tx.cur.execute("SELECT token_hash FROM federation.scim_token WHERE singleton = true")
    row = tx.cur.fetchone()
    if row is None:
        return None
    return _as_bytes(row[0])


def scim_token_set_hash(tx: Tx, token_hash: bytes | None) -> None:
    """Set (stored as sha256(token_hash), as scim_token_matches compares) or delete the SCIM bearer token hash.
    Handle: HW."""
    if token_hash is None:
        tx.cur.execute("DELETE FROM federation.scim_token WHERE singleton = true")
        return
    h = _require_hash32(token_hash, "token_hash")
    tx.cur.execute(
        "INSERT INTO federation.scim_token (singleton, token_hash, created_at) "
        "VALUES (true, sha256(%s), now()) "
        "ON CONFLICT (singleton) DO UPDATE "
        "SET token_hash = EXCLUDED.token_hash, created_at = EXCLUDED.created_at",
        (h,),
    )


def scim_token_matches(tx: Tx, token_hash: bytes) -> bool:
    """True when sha256(token_hash) is the stored SCIM token hash: the stored value itself (from a dump) never
    matches. Handle: HR."""
    if not isinstance(token_hash, (bytes, bytearray)) or len(token_hash) != 32:
        return False
    tx.cur.execute(
        "SELECT token_hash = sha256(%s) FROM federation.scim_token WHERE singleton = true",
        (bytes(token_hash),),
    )
    row = tx.cur.fetchone()
    return bool(row is not None and row[0] is True)
