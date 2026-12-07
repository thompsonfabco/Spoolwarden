"""PostgreSQL repository for identity credentials, TOTP, WebAuthn, recovery codes, enrolment codes & helper attempts."""
from __future__ import annotations

import secrets
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Literal

from ...auth.types import CredentialMeta
from ..types import AuthChallengeRecord, WebAuthnCredentialRecord
from . import _as_bytes, _pg_sql, _require_hash32, _resolve_read_rel, _with_id_retry

if TYPE_CHECKING:
    from ..tx import Tx


def _row_to_meta(row: tuple[Any, ...]) -> CredentialMeta:
    return CredentialMeta(
        id=str(row[0]),
        user_id=str(row[1]),
        type=str(row[2]),
        state=row[3],
        name=str(row[4] or ""),
        created_at=row[5],
        changed_at=row[6],
        last_used_at=row[7],
        expires_at=row[8],
    )


def list_meta(
    tx: Tx,
    user_id: str,
    *,
    cred_type: str | None = None,
    state: Literal["active", "pending", "previous"] | None = "active",
) -> list[CredentialMeta]:
    """List credential metadata for an account. Consistency: R(fresh) / HR."""
    sql = _pg_sql()
    rel = _resolve_read_rel(tx, "identity", "credential", manager_scope="enterprise.users")
    if rel is None:
        return []
    schema, table, cols = rel

    def _col(name: str, default_sql: str) -> Any:
        if name in cols:
            return sql.Identifier(name)
        return sql.SQL(default_sql)

    select_list = sql.SQL(", ").join([
        _col("id", "''"),
        _col("user_id", "%s"),
        _col("type", "''"),
        _col("state", "'active'"),
        _col("name", "''"),
        _col("created_at", "now()"),
        _col("changed_at", "now()"),
        _col("last_used_at", "NULL::timestamptz"),
        _col("expires_at", "NULL::timestamptz"),
    ])

    params: list[Any] = []
    if "user_id" not in cols:
        params.append(user_id)

    where_clauses: list[Any] = []
    if "user_id" in cols:
        where_clauses.append(sql.SQL("user_id = %s"))
        params.append(user_id)
    if cred_type is not None:
        where_clauses.append(sql.SQL("type = %s"))
        params.append(cred_type)
    if state is not None:
        where_clauses.append(sql.SQL("state = %s"))
        params.append(state)

    parts: list[Any] = [
        sql.SQL("SELECT "),
        select_list,
        sql.SQL(" FROM "),
        sql.Identifier(schema, table),
    ]
    if where_clauses:
        parts.append(sql.SQL(" WHERE "))
        parts.append(sql.SQL(" AND ").join(where_clauses))
    parts.append(sql.SQL(" ORDER BY created_at ASC, id ASC"))

    tx.cur.execute(sql.Composed(parts), tuple(params))
    return [_row_to_meta(r) for r in tx.cur.fetchall()]


def second_factor_required(tx: Tx, user_id: str) -> bool:
    """Query the single DB rule auth.second_factor_required. Handle: HR / HW."""
    tx.cur.execute("SELECT auth.second_factor_required(%s)", (user_id,))
    row = tx.cur.fetchone()
    return bool(row and row[0])


def get_password_phc(tx: Tx, user_id: str) -> tuple[str, str, datetime] | None:
    """Return active (credential_id, phc, changed_at) for a local user. Handle: HR."""
    tx.cur.execute(
        "SELECT c.id, p.phc, c.changed_at "
        "FROM identity.credential c "
        "JOIN identity.credential_password p ON p.credential_id = c.id "
        "WHERE c.user_id = %s AND c.type = 'password' AND c.state = 'active'",
        (user_id,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1]), row[2]


def get_password_history(tx: Tx, user_id: str, *, limit: int = 10) -> list[str]:
    """Return PHC strings for active and previous passwords, newest first. Handle: HR."""
    tx.cur.execute(
        "SELECT p.phc "
        "FROM identity.credential c "
        "JOIN identity.credential_password p ON p.credential_id = c.id "
        "WHERE c.user_id = %s AND c.type = 'password' AND c.state IN ('active', 'previous') "
        "ORDER BY c.changed_at DESC, c.id DESC "
        "LIMIT %s",
        (user_id, limit),
    )
    return [str(r[0]) for r in tx.cur.fetchall()]


def set_password(
    tx: Tx,
    user_id: str,
    phc: str,
    *,
    history_keep: int = 5,
    clear_must_change: bool = True,
) -> str:
    """Replace active password, demote old password to previous, trim history, return new credential_id. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.credential "
        "SET state = 'previous' "
        "WHERE user_id = %s AND type = 'password' AND state = 'active'",
        (user_id,),
    )

    # changed_at from the clock, not the transaction start: a password set in the transaction that wrote the one it
    # replaces is still the newest (get_password_history orders by changed_at; the ids are random)
    def _insert_cred() -> str:
        tx.cur.execute(
            "INSERT INTO identity.credential (user_id, type, state, changed_at) "
            "VALUES (%s, 'password', 'active', clock_timestamp()) RETURNING id",
            (user_id,),
        )
        row = tx.cur.fetchone()
        return str(row[0])

    cred_id = _with_id_retry(
        tx,
        _insert_cred,
        pk_constraints=("credential_pkey", "credential_id_pk"),
    )

    tx.cur.execute(
        "INSERT INTO identity.credential_password (credential_id, phc) VALUES (%s, %s)",
        (cred_id, phc),
    )

    if history_keep <= 0:
        tx.cur.execute(
            "DELETE FROM identity.credential "
            "WHERE user_id = %s AND type = 'password' AND state = 'previous'",
            (user_id,),
        )
    else:
        tx.cur.execute(
            "DELETE FROM identity.credential "
            "WHERE id IN ("
            "  SELECT id FROM identity.credential "
            "  WHERE user_id = %s AND type = 'password' AND state = 'previous' "
            "  ORDER BY changed_at DESC, id DESC OFFSET %s"
            ")",
            (user_id, history_keep),
        )

    if clear_must_change:
        tx.cur.execute(
            "UPDATE identity.app_user "
            "SET must_change_password = false, updated_at = now() "
            "WHERE id = %s",
            (user_id,),
        )

    return cred_id


def get_totp_for_update(tx: Tx, user_id: str) -> tuple[str, str, int] | None:
    """Lock and return active (credential_id, seed_enc, last_step) for TOTP verification. Handle: HW."""
    tx.cur.execute(
        "SELECT c.id, t.seed_enc, t.last_step "
        "FROM identity.credential c "
        "JOIN identity.credential_totp t ON t.credential_id = c.id "
        "WHERE c.user_id = %s AND c.type = 'totp' AND c.state = 'active' "
        "FOR UPDATE OF t",
        (user_id,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1]), int(row[2])


def update_totp_step(tx: Tx, credential_id: str, last_step: int) -> None:
    """Advance TOTP last_step and update last_used_at. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.credential_totp SET last_step = %s WHERE credential_id = %s",
        (last_step, credential_id),
    )
    tx.cur.execute(
        "UPDATE identity.credential SET last_used_at = now() WHERE id = %s",
        (credential_id,),
    )


def begin_pending_totp(
    tx: Tx,
    user_id: str,
    seed_enc: str | Callable[[str], str],
    *,
    name: str = "",
    ttl_s: int = 600,
) -> tuple[str, datetime]:
    """Create a pending TOTP enrolment credential, replacing any prior pending TOTP. `seed_enc` may be a function of
    the new credential's id, so the seed is sealed to that credential. Handle: HW."""
    if ttl_s < 1:
        raise ValueError("ttl_s must be positive")
    tx.cur.execute(
        "DELETE FROM identity.credential "
        "WHERE user_id = %s AND type = 'totp' AND state = 'pending'",
        (user_id,),
    )

    def _insert_pending() -> tuple[str, datetime]:
        tx.cur.execute(
            "INSERT INTO identity.credential (user_id, type, state, name, expires_at) "
            "VALUES (%s, 'totp', 'pending', %s, now() + make_interval(secs => %s)) "
            "RETURNING id, expires_at",
            (user_id, name, ttl_s),
        )
        row = tx.cur.fetchone()
        return str(row[0]), row[1]

    cred_id, expires_at = _with_id_retry(
        tx,
        _insert_pending,
        pk_constraints=("credential_pkey", "credential_id_pk"),
    )

    if callable(seed_enc):
        seed_enc = seed_enc(cred_id)
    tx.cur.execute(
        "INSERT INTO identity.credential_totp (credential_id, seed_enc, last_step) "
        "VALUES (%s, %s, 0)",
        (cred_id, seed_enc),
    )
    return cred_id, expires_at


def update_pending_totp_seed(tx: Tx, credential_id: str, seed_enc: str) -> None:
    """Update encrypted seed ciphertext for a pending TOTP credential. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.credential_totp SET seed_enc = %s WHERE credential_id = %s",
        (seed_enc, credential_id),
    )


def get_pending_totp(
    tx: Tx,
    user_id: str,
    *,
    credential_id: str | None = None,
) -> tuple[str, str] | None:
    """Lock and return (credential_id, seed_enc) for an unexpired pending TOTP credential. Handle: HW."""
    if credential_id is not None:
        tx.cur.execute(
            "SELECT c.id, t.seed_enc "
            "FROM identity.credential c "
            "JOIN identity.credential_totp t ON t.credential_id = c.id "
            "WHERE c.user_id = %s AND c.id = %s AND c.type = 'totp' AND c.state = 'pending' "
            "AND (c.expires_at IS NULL OR c.expires_at > now()) "
            "ORDER BY c.created_at DESC "
            "LIMIT 1 "
            "FOR UPDATE OF c, t",
            (user_id, credential_id),
        )
    else:
        tx.cur.execute(
            "SELECT c.id, t.seed_enc "
            "FROM identity.credential c "
            "JOIN identity.credential_totp t ON t.credential_id = c.id "
            "WHERE c.user_id = %s AND c.type = 'totp' AND c.state = 'pending' "
            "AND (c.expires_at IS NULL OR c.expires_at > now()) "
            "ORDER BY c.created_at DESC "
            "LIMIT 1 "
            "FOR UPDATE OF c, t",
            (user_id,),
        )
    row = tx.cur.fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1])


def _insert_recovery_codes(tx: Tx, user_id: str, code_hashes: list[str]) -> str:
    """Insert a new active recovery_codes credential and its numbered code rows. Handle: HW."""
    def _insert_recovery_cred() -> str:
        tx.cur.execute(
            "INSERT INTO identity.credential (user_id, type, state) "
            "VALUES (%s, 'recovery_codes', 'active') RETURNING id",
            (user_id,),
        )
        row = tx.cur.fetchone()
        return str(row[0])

    recovery_cred_id = _with_id_retry(
        tx,
        _insert_recovery_cred,
        pk_constraints=("credential_pkey", "credential_id_pk"),
    )

    for idx, code_hash in enumerate(code_hashes, start=1):
        tx.cur.execute(
            "INSERT INTO identity.recovery_code (credential_id, n, code_hash) "
            "VALUES (%s, %s, %s)",
            (recovery_cred_id, idx, code_hash),
        )
    return recovery_cred_id


def confirm_pending_totp(
    tx: Tx,
    user_id: str,
    credential_id: str,
    last_step: int,
    recovery_hashes: list[str],
) -> tuple[CredentialMeta, str]:
    """Promote pending TOTP credential to active and store recovery codes. Handle: HW."""
    tx.cur.execute(
        "SELECT id FROM identity.credential "
        "WHERE id = %s AND user_id = %s AND type = 'totp' "
        "AND state = 'pending' AND expires_at > now() "
        "FOR UPDATE",
        (credential_id, user_id),
    )
    if tx.cur.fetchone() is None:
        raise ValueError("pending TOTP credential not found or expired")

    # Replace any existing active TOTP and recovery_codes credentials cleanly.
    tx.cur.execute(
        "DELETE FROM identity.credential "
        "WHERE user_id = %s AND state = 'active' AND type IN ('totp', 'recovery_codes')",
        (user_id,),
    )

    tx.cur.execute(
        "UPDATE identity.credential "
        "SET state = 'active', expires_at = NULL, changed_at = now(), last_used_at = now() "
        "WHERE id = %s "
        "RETURNING id, user_id, type, state, name, created_at, changed_at, last_used_at, expires_at",
        (credential_id,),
    )
    totp_meta = _row_to_meta(tx.cur.fetchone())

    tx.cur.execute(
        "UPDATE identity.credential_totp SET last_step = %s WHERE credential_id = %s",
        (last_step, credential_id),
    )

    recovery_cred_id = _insert_recovery_codes(tx, user_id, recovery_hashes)
    return totp_meta, recovery_cred_id


def consume_recovery_code(
    tx: Tx,
    user_id: str,
    verifier_fn: Callable[[str], bool],
) -> str | None:
    """Lock unused recovery codes, mark the first verified match used, and return credential_id. Handle: HW."""
    tx.cur.execute(
        "SELECT rc.credential_id, rc.n, rc.code_hash "
        "FROM identity.credential c "
        "JOIN identity.recovery_code rc ON rc.credential_id = c.id "
        "WHERE c.user_id = %s AND c.type = 'recovery_codes' "
        "AND c.state = 'active' AND rc.used_at IS NULL "
        "ORDER BY rc.n ASC "
        "FOR UPDATE OF rc",
        (user_id,),
    )
    for cred_id, n_val, code_hash in tx.cur.fetchall():
        if verifier_fn(str(code_hash)):
            tx.cur.execute(
                "UPDATE identity.recovery_code SET used_at = now() "
                "WHERE credential_id = %s AND n = %s",
                (cred_id, n_val),
            )
            tx.cur.execute(
                "UPDATE identity.credential SET last_used_at = now() WHERE id = %s",
                (cred_id,),
            )
            return str(cred_id)
    return None


def revoke_credential(tx: Tx, user_id: str, credential_id: str) -> bool:
    """Delete a credential belonging to user_id. Handle: HW."""
    tx.cur.execute(
        "DELETE FROM identity.credential WHERE id = %s AND user_id = %s",
        (credential_id, user_id),
    )
    return tx.cur.rowcount > 0


def clear_second_factors(tx: Tx, user_id: str) -> int:
    """Delete all active/pending second-factor credentials (including recovery codes) and pending challenges. Handle: HW."""
    tx.cur.execute(
        "DELETE FROM identity.credential c "
        "USING identity.credential_type ct "
        "WHERE c.user_id = %s AND ct.id = c.type "
        "AND ('second' = ANY(ct.roles) OR c.type = 'recovery_codes') "
        "AND c.state IN ('active', 'pending')",
        (user_id,),
    )
    deleted = int(tx.cur.rowcount)
    tx.cur.execute("DELETE FROM auth.challenge WHERE user_id = %s", (user_id,))
    return deleted


def issue_enrol_code(
    tx: Tx,
    user_id: str,
    code_hash: str,
    issued_by: str,
    ttl_s: int = 900,
) -> datetime:
    """Upsert an enrolment code for user_id and return expires_at. Handle: HW."""
    if ttl_s < 1:
        raise ValueError("ttl_s must be positive")
    tx.cur.execute(
        "INSERT INTO identity.enrol_code (user_id, code_hash, issued_by, issued_at, expires_at) "
        "VALUES (%s, %s, %s, now(), now() + make_interval(secs => %s)) "
        "ON CONFLICT (user_id) DO UPDATE "
        "SET code_hash = EXCLUDED.code_hash, "
        "    issued_by = EXCLUDED.issued_by, "
        "    issued_at = EXCLUDED.issued_at, "
        "    expires_at = EXCLUDED.expires_at "
        "RETURNING expires_at",
        (user_id, code_hash, issued_by, ttl_s),
    )
    return tx.cur.fetchone()[0]


def consume_enrol_code(tx: Tx, user_id: str) -> str | None:
    """Consume user_id's enrolment code single-use and return code_hash if unexpired. Handle: HW."""
    tx.cur.execute(
        "DELETE FROM identity.enrol_code WHERE user_id = %s "
        "RETURNING code_hash, (expires_at > now())",
        (user_id,),
    )
    row = tx.cur.fetchone()
    if row is None or not row[1]:
        return None
    return str(row[0])


def helper_attempt_reserve(
    tx: Tx,
    user_id: str,
    window_s: int,
    max_attempts: int,
    delay_cap_s: int = 900,
) -> tuple[int | None, int]:
    """Reserve a helper-side attempt slot for user_id, returning (attempt_id or None, recent_count). Handle: HW.

    A growing delay, never a hard lock (I9): `max_attempts` unrefunded failures in the window are free; past them each
    further try waits min(delay_cap_s, 2 ** (recent - max_attempts)) seconds after the latest failure, and is refused
    (None) only while that delay runs. Failures older than the window are forgotten."""
    if window_s < 1 or max_attempts < 1 or delay_cap_s < 1:
        raise ValueError("window_s, max_attempts and delay_cap_s must be positive")

    tx.cur.execute(
        "SELECT pg_catalog.pg_advisory_xact_lock("
        "pg_catalog.hashtextextended('sw.helper_attempt:' || %s, 0))",
        (user_id,),
    )
    tx.cur.execute(
        "DELETE FROM identity.helper_attempt "
        "WHERE user_id = %s AND at <= statement_timestamp() - interval '24 hours'",
        (user_id,),
    )
    tx.cur.execute(
        "SELECT count(*)::integer, "
        "COALESCE(EXTRACT(EPOCH FROM statement_timestamp() - max(at)), 0)::double precision "
        "FROM identity.helper_attempt "
        "WHERE user_id = %s AND NOT refunded "
        "AND at > statement_timestamp() - make_interval(secs => %s)",
        (user_id, window_s),
    )
    count_row = tx.cur.fetchone()
    recent = int(count_row[0])
    since_last_s = float(count_row[1] or 0.0)
    if recent >= max_attempts:
        delay_s = min(float(delay_cap_s), 2.0 ** min(recent - max_attempts, 30))
        if since_last_s < delay_s:
            return None, recent

    tx.cur.execute(
        "INSERT INTO identity.helper_attempt (user_id, at) "
        "VALUES (%s, statement_timestamp()) RETURNING id",
        (user_id,),
    )
    attempt_id = int(tx.cur.fetchone()[0])
    return attempt_id, recent + 1


def helper_attempt_refund(tx: Tx, attempt_id: int) -> None:
    """Mark a reserved helper attempt as refunded. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.helper_attempt SET refunded = true WHERE id = %s",
        (attempt_id,),
    )


def helper_attempt_clear(tx: Tx, user_id: str) -> int:
    """One account's helper failure gate cleared (an administrator's unlock, in the helper op that makes it). Only
    the helper writes `identity.helper_attempt`. Handle: HW."""
    tx.cur.execute("DELETE FROM identity.helper_attempt WHERE user_id = %s", (user_id,))
    return int(tx.cur.rowcount)


def _row_to_webauthn(row: tuple[Any, ...]) -> WebAuthnCredentialRecord:
    return WebAuthnCredentialRecord(
        credential_id=str(row[0]),
        user_id=str(row[1]),
        name=str(row[2] or ""),
        state=str(row[3]),
        cred_id=_as_bytes(row[4]),
        public_key=_as_bytes(row[5]),
        sign_count=int(row[6]),
        rp_id=str(row[7]),
        aaguid=_as_bytes(row[8]) if row[8] is not None else None,
        transports=tuple(str(t) for t in (row[9] or ())),
        uv=bool(row[10]),
        backup_eligible=bool(row[11]),
        backup_state=bool(row[12]),
        created_at=row[13],
        last_used_at=row[14],
    )


def _row_to_challenge(row: tuple[Any, ...]) -> AuthChallengeRecord:
    return AuthChallengeRecord(
        id_hash=_as_bytes(row[0]),
        purpose=str(row[1]),
        pending_ref=_as_bytes(row[2]) if row[2] is not None else None,
        user_id=str(row[3]) if row[3] is not None else None,
        rp_id=str(row[4]),
        uv_required=bool(row[5]),
        challenge=_as_bytes(row[6]),
        created_at=row[7],
        expires_at=row[8],
    )


def ensure_webauthn_handle(tx: Tx, user_id: str) -> bytes:
    """Ensure and return the 64-byte WebAuthn user handle for a local account. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.app_user "
        "SET webauthn_handle = COALESCE(webauthn_handle, %s) "
        "WHERE id = %s AND source = 'local' "
        "RETURNING webauthn_handle",
        (secrets.token_bytes(64), user_id),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        raise ValueError("webauthn_handle is only supported for local accounts")
    return _as_bytes(row[0])


def get_webauthn_handle(tx: Tx, user_id: str) -> bytes | None:
    """Return the 64-byte WebAuthn user handle for a local account, or None. Handle: HR."""
    tx.cur.execute(
        "SELECT webauthn_handle FROM identity.app_user WHERE id = %s AND source = 'local'",
        (user_id,),
    )
    row = tx.cur.fetchone()
    if row is None or row[0] is None:
        return None
    return _as_bytes(row[0])


def list_webauthn_credentials(
    tx: Tx,
    user_id: str,
    *,
    rp_id: str | None = None,
    active_only: bool = True,
) -> list[WebAuthnCredentialRecord]:
    """List WebAuthn credentials for user_id, optionally filtered by rp_id and active state. Handle: HR."""
    tx.cur.execute(
        "SELECT c.id, c.user_id, c.name, c.state, "
        "w.cred_id, w.public_key, w.sign_count, w.rp_id, "
        "w.aaguid, w.transports, w.uv, w.backup_eligible, w.backup_state, "
        "c.created_at, c.last_used_at "
        "FROM identity.credential c "
        "JOIN identity.credential_webauthn w ON w.credential_id = c.id "
        "WHERE c.user_id = %s AND c.type = 'webauthn' "
        "AND (%s::text IS NULL OR w.rp_id = %s) "
        "AND (NOT %s::boolean OR c.state = 'active') "
        "ORDER BY c.created_at ASC, c.id ASC",
        (user_id, rp_id, rp_id, bool(active_only)),
    )
    return [_row_to_webauthn(r) for r in tx.cur.fetchall()]


def get_webauthn_by_cred_id_for_update(
    tx: Tx,
    rp_id: str,
    cred_id: bytes,
) -> WebAuthnCredentialRecord | None:
    """Lock and return an active WebAuthn credential by (rp_id, cred_id). Handle: HW."""
    tx.cur.execute(
        "SELECT c.id, c.user_id, c.name, c.state, "
        "w.cred_id, w.public_key, w.sign_count, w.rp_id, "
        "w.aaguid, w.transports, w.uv, w.backup_eligible, w.backup_state, "
        "c.created_at, c.last_used_at "
        "FROM identity.credential c "
        "JOIN identity.credential_webauthn w ON w.credential_id = c.id "
        "WHERE c.state = 'active' AND w.rp_id = %s AND w.cred_id = %s "
        "FOR UPDATE OF w",
        (rp_id, bytes(cred_id)),
    )
    row = tx.cur.fetchone()
    return _row_to_webauthn(row) if row is not None else None


def create_webauthn_credential(
    tx: Tx,
    user_id: str,
    *,
    name: str,
    cred_id: bytes,
    public_key: bytes,
    sign_count: int,
    rp_id: str,
    aaguid: bytes | None,
    transports: tuple[str, ...],
    uv: bool,
    backup_eligible: bool,
    backup_state: bool,
) -> CredentialMeta:
    """Create an active WebAuthn credential and its webauthn secret row. Handle: HW."""
    def _insert_cred() -> CredentialMeta:
        tx.cur.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) "
            "VALUES (%s, 'webauthn', 'active', %s) "
            "RETURNING id, user_id, type, state, name, created_at, changed_at, last_used_at, expires_at",
            (user_id, name),
        )
        return _row_to_meta(tx.cur.fetchone())

    meta = _with_id_retry(
        tx,
        _insert_cred,
        pk_constraints=("credential_pkey", "credential_id_pk"),
    )
    tx.cur.execute(
        "INSERT INTO identity.credential_webauthn ("
        "credential_id, cred_id, public_key, sign_count, rp_id, "
        "aaguid, transports, uv, backup_eligible, backup_state"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            meta.id,
            bytes(cred_id),
            bytes(public_key),
            int(sign_count),
            rp_id,
            bytes(aaguid) if aaguid is not None else None,
            list(transports),
            bool(uv),
            bool(backup_eligible),
            bool(backup_state),
        ),
    )
    return meta


def update_webauthn_usage(
    tx: Tx,
    credential_id: str,
    *,
    sign_count: int,
    backup_state: bool,
) -> None:
    """Advance WebAuthn sign_count and backup_state and touch last_used_at. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.credential_webauthn "
        "SET sign_count = %s, backup_state = %s "
        "WHERE credential_id = %s",
        (int(sign_count), bool(backup_state), credential_id),
    )
    tx.cur.execute(
        "UPDATE identity.credential SET last_used_at = now() WHERE id = %s",
        (credential_id,),
    )


def count_webauthn_credentials(
    tx: Tx,
    *,
    rp_id: str | None = None,
    exclude_rp_id: str | None = None,
) -> int:
    """Count active WebAuthn credentials, optionally filtered by or excluding an rp_id. Handle: HR."""
    tx.cur.execute(
        "SELECT count(*)::integer "
        "FROM identity.credential c "
        "JOIN identity.credential_webauthn w ON w.credential_id = c.id "
        "WHERE c.type = 'webauthn' AND c.state = 'active' "
        "AND (%s::text IS NULL OR w.rp_id = %s) "
        "AND (%s::text IS NULL OR w.rp_id <> %s)",
        (rp_id, rp_id, exclude_rp_id, exclude_rp_id),
    )
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def retire_webauthn_for_other_rp_ids(tx: Tx, new_rp_id: str) -> list[tuple[str, str]]:
    """Delete WebAuthn credentials bound to RP IDs other than new_rp_id, returning (credential_id, user_id). Handle: HW."""
    tx.cur.execute(
        "DELETE FROM identity.credential "
        "WHERE type = 'webauthn' AND id IN ("
        "  SELECT credential_id FROM identity.credential_webauthn WHERE (%s = '' OR rp_id <> %s)"
        ") "
        "RETURNING id, user_id",
        (new_rp_id, new_rp_id),
    )
    return [(str(r[0]), str(r[1])) for r in tx.cur.fetchall()]


def has_recovery_codes(tx: Tx, user_id: str) -> bool:
    """Return True if user_id has at least one unused active recovery code. Handle: HR."""
    tx.cur.execute(
        "SELECT EXISTS ("
        "  SELECT 1 FROM identity.credential c "
        "  JOIN identity.recovery_code rc ON rc.credential_id = c.id "
        "  WHERE c.user_id = %s AND c.type = 'recovery_codes' "
        "    AND c.state = 'active' AND rc.used_at IS NULL"
        ")",
        (user_id,),
    )
    row = tx.cur.fetchone()
    return bool(row and row[0])


def ensure_recovery_codes_if_missing(
    tx: Tx,
    user_id: str,
    code_hashes: list[str],
) -> bool:
    """Insert recovery codes for user_id only if none are currently unused; return True if created. Handle: HW."""
    if has_recovery_codes(tx, user_id):
        return False
    tx.cur.execute(
        "DELETE FROM identity.credential "
        "WHERE user_id = %s AND type = 'recovery_codes' AND state = 'active'",
        (user_id,),
    )
    _insert_recovery_codes(tx, user_id, code_hashes)
    return True


def challenge_put(
    tx: Tx,
    id_hash: bytes,
    *,
    purpose: str,
    pending_ref: bytes | None,
    user_id: str | None,
    rp_id: str,
    uv_required: bool,
    challenge: bytes,
    ttl_s: int = 120,
) -> AuthChallengeRecord:
    """Prune up to 500 expired challenges and store a single-use challenge (max 120s TTL). Handle: HW."""
    h = _require_hash32(id_hash, "id_hash")
    ch = _require_hash32(challenge, "challenge")
    pref = _require_hash32(pending_ref, "pending_ref") if pending_ref is not None else None
    bounded_ttl = max(1, min(120, int(ttl_s)))

    tx.cur.execute(
        "DELETE FROM auth.challenge "
        "WHERE id_hash IN ("
        "  SELECT id_hash FROM auth.challenge WHERE expires_at <= now() LIMIT 500"
        ")"
    )
    tx.cur.execute(
        "INSERT INTO auth.challenge ("
        "  id_hash, purpose, pending_ref, user_id, rp_id, uv_required, challenge, created_at, expires_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now() + make_interval(secs => %s)) "
        "RETURNING id_hash, purpose, pending_ref, user_id, rp_id, uv_required, challenge, created_at, expires_at",
        (h, purpose, pref, user_id, rp_id, bool(uv_required), ch, bounded_ttl),
    )
    return _row_to_challenge(tx.cur.fetchone())


def challenge_take(
    tx: Tx,
    id_hash: bytes,
    *,
    purpose: str,
) -> AuthChallengeRecord | None:
    """Atomically consume and return an unexpired challenge for purpose, or None. Handle: HW."""
    h = _require_hash32(id_hash, "id_hash")
    tx.cur.execute(
        "DELETE FROM auth.challenge "
        "WHERE id_hash = %s AND purpose = %s AND expires_at > statement_timestamp() "
        "RETURNING id_hash, purpose, pending_ref, user_id, rp_id, uv_required, challenge, created_at, expires_at",
        (h, purpose),
    )
    row = tx.cur.fetchone()
    return _row_to_challenge(row) if row is not None else None
