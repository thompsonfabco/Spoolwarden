"""PostgreSQL repository for identity credentials, TOTP, recovery codes, enrolment codes & helper attempts."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Literal

from ...auth.types import CredentialMeta
from . import _pg_sql, _resolve_read_rel, _with_id_retry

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

    for idx, code_hash in enumerate(recovery_hashes, start=1):
        tx.cur.execute(
            "INSERT INTO identity.recovery_code (credential_id, n, code_hash) "
            "VALUES (%s, %s, %s)",
            (recovery_cred_id, idx, code_hash),
        )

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
    """Delete all active and pending non-password credentials for user_id. Handle: HW."""
    tx.cur.execute(
        "DELETE FROM identity.credential "
        "WHERE user_id = %s AND type <> 'password' AND state IN ('active', 'pending')",
        (user_id,),
    )
    return int(tx.cur.rowcount)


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
