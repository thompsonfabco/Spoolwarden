"""PostgreSQL repository for auth.session, seals, revocations, PKCE codes, and code grants."""
from __future__ import annotations

import hmac
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from ..types import PkceExchangeResult, SessionRecord, UserRow
from . import (
    _as_ip_str,
    _opt_utc,
    _pg_sql,
    _require_hash32,
    _require_utc,
    _resolve_read_rel,
)

if TYPE_CHECKING:
    from ..tx import Tx


def _row_to_user_row(row: tuple[Any, ...]) -> UserRow:
    return UserRow(
        session_id=str(row[0]),
        user_id=str(row[1]),
        username=str(row[2]),
        source=row[3],
        role_id=str(row[4]),
        role_admin_class=bool(row[5]),
        kind=row[6],
        client_type=str(row[7] or ""),
        auth_method=row[8],
        amr=tuple(row[9] or ()),
        aal=int(row[10]),
        phishing_resistant=bool(row[11]),
        auth_time=row[12],
        expires_at=row[13],
        abs_expires_at=row[14],
        has_second_factor=bool(row[15]),
        sealed=bool(row[16]),
        restrictions=tuple(row[17] or ()),
        policy_version=int(row[18]),
    )


def _row_to_session(row: tuple[Any, ...]) -> SessionRecord:
    return SessionRecord(
        id=str(row[0]),
        user_id=str(row[1] or ""),
        kind=row[2],
        client_type=str(row[3] or ""),
        auth_method=row[4],
        amr=tuple(row[5] or ()),
        aal=int(row[6]),
        phishing_resistant=bool(row[7]),
        auth_time=row[8],
        idp_acr=str(row[9] or ""),
        client_ip=_as_ip_str(row[10]),
        user_agent=str(row[11] or ""),
        created_at=row[12],
        last_seen_at=row[13],
        expires_at=row[14],
        abs_expires_at=row[15],
        idle_s=int(row[16]),
        sliding_s=int(row[17]),
        saml_name_id=str(row[18] or ""),
        saml_session_index=str(row[19] or ""),
        oidc_sid=str(row[20] or ""),
    )


def validate(tx: Tx, token_hash: bytes) -> UserRow | None:
    """Validate a session token hash via ctx.begin_user. Consistency: R(fresh) / HR."""
    h = _require_hash32(token_hash, "token_hash")
    tx.cur.execute(
        "SELECT session_id, user_id, username, source, role_id, role_admin_class, "
        "kind, client_type, auth_method, amr, aal, phishing_resistant, auth_time, "
        "expires_at, abs_expires_at, has_second_factor, sealed, restrictions, policy_version "
        "FROM ctx.begin_user(%s)",
        (h,),
    )
    row = tx.cur.fetchone()
    return _row_to_user_row(row) if row is not None else None


def list_sessions(tx: Tx, *, user_id: str | None = None) -> list[SessionRecord]:
    """List sessions visible to the current context. Consistency: R(lagging) / HR."""
    sql = _pg_sql()
    rel = _resolve_read_rel(tx, "auth", "session", manager_scope="enterprise.users")
    if rel is None:
        return []
    schema, table, cols = rel

    def _col(name: str, default_sql: str) -> Any:
        if name in cols:
            return sql.Identifier(name)
        return sql.SQL(default_sql)

    select_list = sql.SQL(", ").join([
        _col("id", "''"),
        _col("user_id", "coalesce((SELECT ctx.user_id()), '')"),
        _col("kind", "'browser'"),
        _col("client_type", "''"),
        _col("auth_method", "'local'"),
        _col("amr", "'{}'::text[]"),
        _col("aal", "1::smallint"),
        _col("phishing_resistant", "false"),
        _col("auth_time", "created_at"),
        _col("idp_acr", "''"),
        _col("client_ip", "NULL::inet"),
        _col("user_agent", "''"),
        _col("created_at", "now()"),
        _col("last_seen_at", "created_at"),
        _col("expires_at", "created_at"),
        _col("abs_expires_at", "expires_at"),
        _col("idle_s", "0"),
        _col("sliding_s", "0"),
        _col("saml_name_id", "''"),
        _col("saml_session_index", "''"),
        _col("oidc_sid", "''"),
    ])

    parts: list[Any] = [
        sql.SQL("SELECT "),
        select_list,
        sql.SQL(" FROM "),
        sql.Identifier(schema, table),
    ]
    params: list[Any] = []
    if user_id is not None:
        if "user_id" in cols:
            parts.append(sql.SQL(" WHERE user_id = %s"))
            params.append(user_id)
        else:
            parts.append(sql.SQL(" WHERE (SELECT ctx.user_id()) = %s"))
            params.append(user_id)
    parts.append(sql.SQL(" ORDER BY created_at DESC, id DESC"))

    tx.cur.execute(sql.Composed(parts), tuple(params))
    return [_row_to_session(r) for r in tx.cur.fetchall()]


def mint_local(
    tx: Tx,
    *,
    user_id: str,
    token_hash: bytes,
    kind: Literal["browser", "client"],
    client_type: str,
    amr: tuple[str, ...],
    aal: int,
    phishing_resistant: bool,
    auth_time: datetime,
    client_ip: str | None,
    user_agent: str,
    seal: bool = False,
    credential_ids: tuple[str, ...] = (),
) -> tuple[str, bool]:
    """Mint a local session via auth.session_mint; seal ONLY when seal and kind=='browser' and aal>=2. Handle: HW."""
    h = _require_hash32(token_hash, "token_hash")
    at_utc = _require_utc(auth_time, "auth_time")

    tx.cur.execute(
        "SELECT auth.session_mint("
        "%s, %s, %s, %s, 'local', %s, %s, %s, %s, '', %s, %s, '', '', '')",
        (
            user_id,
            h,
            kind,
            client_type,
            list(amr),
            int(aal),
            bool(phishing_resistant),
            at_utc,
            client_ip,
            user_agent,
        ),
    )
    session_id = str(tx.cur.fetchone()[0])

    is_sealed = False
    if seal and kind == "browser" and int(aal) >= 2:
        uniq_creds = tuple(dict.fromkeys(credential_ids))
        if not uniq_creds:
            raise ValueError("credential_ids required to seal a session")
        tx.cur.execute(
            "SELECT idle_s, abs_expires_at, token_hash FROM auth.session WHERE id = %s",
            (session_id,),
        )
        srow = tx.cur.fetchone()
        idle_s = int(srow[0])
        abs_expires_at = srow[1]
        tx.cur.execute(
            "INSERT INTO auth.session_seal "
            "(session_id, token_hash, user_id, factor_count, aal, amr, idle_s, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                session_id,
                srow[2],    # the session's stored hash (session_mint), which ctx.begin_user matches the seal on
                user_id,
                len(uniq_creds),
                int(aal),
                list(amr),
                idle_s,
                abs_expires_at,
            ),
        )
        for cid in uniq_creds:
            tx.cur.execute(
                "INSERT INTO auth.seal_credential (session_id, credential_id) VALUES (%s, %s)",
                (session_id, cid),
            )
        is_sealed = True

    return session_id, is_sealed


def mint_federated(
    tx: Tx,
    *,
    token_hash: bytes,
    user_id: str,
    kind: Literal["browser", "client"],
    client_type: str,
    auth_method: Literal["ldap", "saml", "oidc"],
    amr: tuple[str, ...],
    idp_acr: str,
    auth_time: datetime | None,
    client_ip: str | None,
    user_agent: str,
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
) -> str:
    """Mint a federated session via api.session_from_federated. Handle: W."""
    h = _require_hash32(token_hash, "token_hash")
    at_utc = _opt_utc(auth_time, "auth_time")
    tx.cur.execute(
        "SELECT api.session_from_federated("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            h,
            user_id,
            kind,
            client_type,
            auth_method,
            list(amr),
            idp_acr,
            at_utc,
            client_ip,
            user_agent,
            saml_name_id,
            saml_session_index,
            oidc_sid,
        ),
    )
    return str(tx.cur.fetchone()[0])


def touch_seal(tx: Tx, session_id: str) -> bool:
    """Renew auth.session_seal.last_used_at for a live seal. Handle: HW."""
    tx.cur.execute(
        "UPDATE auth.session_seal "
        "SET last_used_at = statement_timestamp() "
        "WHERE session_id = %s "
        "AND expires_at > statement_timestamp() "
        "AND last_used_at + make_interval(secs => idle_s) > statement_timestamp()",
        (session_id,),
    )
    return tx.cur.rowcount > 0


def step_up_local(
    tx: Tx,
    *,
    session_id: str,
    new_aal: int,
    new_amr: tuple[str, ...],
    new_phishing_resistant: bool,
    auth_time: datetime,
    added_credential_ids: tuple[str, ...],
) -> bool:
    """Raise local session assurance upward; seal/update seal ONLY when kind=='browser' and aal>=2. Handle: HW."""
    at_utc = _require_utc(auth_time, "auth_time")

    tx.cur.execute(
        "SELECT token_hash, user_id, kind, aal, amr, phishing_resistant, auth_time, idle_s, abs_expires_at "
        "FROM auth.session WHERE id = %s FOR UPDATE",
        (session_id,),
    )
    srow = tx.cur.fetchone()
    if srow is None:
        raise KeyError(session_id)

    token_hash = bytes(srow[0])
    user_id = str(srow[1])
    kind = str(srow[2])
    cur_aal = int(srow[3])
    cur_amr = tuple(srow[4] or ())
    cur_phr = bool(srow[5])
    cur_auth_time = srow[6]
    idle_s = int(srow[7])
    abs_expires_at = srow[8]

    merged_aal = max(cur_aal, int(new_aal))
    merged_amr = tuple(dict.fromkeys((*cur_amr, *new_amr)))[:8]
    merged_phr = bool(cur_phr or new_phishing_resistant)
    merged_auth_time = max(cur_auth_time, at_utc)

    tx.cur.execute(
        "UPDATE auth.session "
        "SET aal = %s, amr = %s, phishing_resistant = %s, auth_time = %s, "
        "    last_seen_at = statement_timestamp() "
        "WHERE id = %s",
        (merged_aal, list(merged_amr), merged_phr, merged_auth_time, session_id),
    )

    if kind != "browser" or merged_aal < 2:
        return False

    uniq_added = tuple(dict.fromkeys(added_credential_ids))
    tx.cur.execute(
        "SELECT factor_count FROM auth.session_seal WHERE session_id = %s FOR UPDATE",
        (session_id,),
    )
    existing_seal = tx.cur.fetchone()
    if existing_seal is not None:
        tx.cur.execute(
            "DELETE FROM auth.seal_credential sc "
            "WHERE sc.session_id = %s "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM identity.credential c "
            "     WHERE c.id = sc.credential_id "
            "       AND c.user_id = %s "
            "       AND c.state = 'active'"
            "  )",
            (session_id, user_id),
        )
        if uniq_added:
            tx.cur.execute(
                "INSERT INTO auth.seal_credential (session_id, credential_id) "
                "SELECT %s, c.id "
                "  FROM identity.credential c "
                " WHERE c.id = ANY(%s) "
                "   AND c.user_id = %s "
                "   AND c.state = 'active' "
                "ON CONFLICT DO NOTHING",
                (session_id, list(uniq_added), user_id),
            )
        tx.cur.execute(
            "SELECT count(*)::smallint "
            "  FROM auth.seal_credential sc "
            "  JOIN identity.credential c ON c.id = sc.credential_id "
            " WHERE sc.session_id = %s "
            "   AND c.user_id = %s "
            "   AND c.state = 'active'",
            (session_id, user_id),
        )
        fc = int(tx.cur.fetchone()[0])
        if fc < 1 or fc < int(existing_seal[0]):
            tx.cur.execute("DELETE FROM auth.session_seal WHERE session_id = %s", (session_id,))
            return False
        tx.cur.execute(
            "UPDATE auth.session_seal "
            "SET aal = %s, amr = %s, factor_count = %s, last_used_at = statement_timestamp() "
            "WHERE session_id = %s",
            (merged_aal, list(merged_amr), fc, session_id),
        )
        return True

    if not uniq_added:
        return False

    tx.cur.execute(
        "SELECT c.id, ct.roles, ct.phishing_resistant "
        "  FROM identity.credential c "
        "  JOIN identity.credential_type ct ON ct.id = c.type "
        " WHERE c.id = ANY(%s) "
        "   AND c.user_id = %s "
        "   AND c.state = 'active'",
        (list(uniq_added), user_id),
    )
    active_rows = tx.cur.fetchall()
    active_ids = tuple(str(r[0]) for r in active_rows)
    if not active_ids:
        return False

    single_phr = (
        len(active_ids) == 1
        and "first" in (active_rows[0][1] or ())
        and "second" in (active_rows[0][1] or ())
        and bool(active_rows[0][2])
    )
    if len(active_ids) < 2 and not single_phr:
        return False

    tx.cur.execute(
        "INSERT INTO auth.session_seal "
        "(session_id, token_hash, user_id, factor_count, aal, amr, idle_s, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            session_id,
            token_hash,
            user_id,
            len(active_ids),
            merged_aal,
            list(merged_amr),
            idle_s,
            abs_expires_at,
        ),
    )
    for cid in active_ids:
        tx.cur.execute(
            "INSERT INTO auth.seal_credential (session_id, credential_id) VALUES (%s, %s)",
            (session_id, cid),
        )
    return True


def touch(tx: Tx, session_id: str) -> bool:
    """Touch own session via api.session_touch. Handle: W."""
    tx.cur.execute("SELECT api.session_touch(%s)", (session_id,))
    row = tx.cur.fetchone()
    return bool(row and row[0])


def revoke(tx: Tx, session_id: str) -> bool:
    """Revoke a single session via api.session_revoke. Handle: W."""
    tx.cur.execute("SELECT api.session_revoke(%s)", (session_id,))
    row = tx.cur.fetchone()
    return bool(row and row[0])


def revoke_user(tx: Tx, user_id: str, *, except_session_id: str | None = None) -> int:
    """Revoke a user's sessions via api.session_revoke_user. Handle: W."""
    tx.cur.execute("SELECT api.session_revoke_user(%s, %s)", (user_id, except_session_id))
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def revoke_by_sid(
    tx: Tx,
    source: Literal["saml", "oidc"],
    name_id_or_sid: str,
    session_index: str = "",
) -> int:
    """Revoke federated sessions by SAML NameID/SessionIndex or OIDC sid. Handle: W."""
    tx.cur.execute(
        "SELECT api.session_revoke_by_sid(%s, %s, %s)",
        (source, name_id_or_sid, session_index),
    )
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def revoke_by_subject(tx: Tx, issuer: str, subject: str, sid: str = "") -> int:
    """Revoke OIDC sessions named by a back-channel logout token (sub and/or sid), only of accounts at the current
    policy issuer; with both, only that account's sessions with that sid (or stored without one). Handle: W."""
    tx.cur.execute("SELECT api.session_revoke_by_subject(%s, %s, %s)", (issuer, subject, sid))
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def revocation_note(tx: Tx, subject: str) -> datetime:
    """Record a monotonic revocation watermark via api.revocation_note. Handle: W."""
    tx.cur.execute("SELECT api.revocation_note(%s)", (subject,))
    return tx.cur.fetchone()[0]


def revoked_at(tx: Tx, subject: str) -> datetime | None:
    """Query the revocation watermark via api.revoked_at. Handle: W only."""
    tx.cur.execute("SELECT api.revoked_at(%s)", (subject,))
    row = tx.cur.fetchone()
    return row[0] if row is not None else None


def revoke_all(tx: Tx) -> int:
    """Delete all sessions and record a global '*' revocation mark. Handle: HW."""
    tx.cur.execute("DELETE FROM auth.session")
    removed = int(tx.cur.rowcount)
    tx.cur.execute(
        "INSERT INTO auth.session_revocation (subject, at) "
        "VALUES ('*', statement_timestamp()) "
        "ON CONFLICT (subject) DO UPDATE "
        "SET at = greatest(auth.session_revocation.at, EXCLUDED.at)"
    )
    return removed


def delete_user_sessions(
    tx: Tx,
    user_id: str,
    *,
    except_session_id: str | None = None,
) -> int:
    """Delete a user's sessions directly as helper_w (noting revocation when revoking all). Handle: HW.

    Whatever else the account holds that could become a session ends in the same transaction: its unredeemed client
    hand-off codes (`auth.pkce_code`) and its known-device and known-network markers (`known:<user>|`). Keeping the
    caller's own session writes no revocation note, so without this a code minted earlier (a stolen browser session's)
    would still exchange after a password change."""
    tx.cur.execute("DELETE FROM auth.pkce_code WHERE user_id = %s", (user_id,))
    tx.cur.execute("DELETE FROM auth.network_marker WHERE starts_with(key, %s)", (f"known:{user_id}|",))
    if except_session_id is not None:
        tx.cur.execute(
            "DELETE FROM auth.session WHERE user_id = %s AND id <> %s",
            (user_id, except_session_id),
        )
        return int(tx.cur.rowcount)

    tx.cur.execute("DELETE FROM auth.session WHERE user_id = %s", (user_id,))
    removed = int(tx.cur.rowcount)
    tx.cur.execute(
        "INSERT INTO auth.session_revocation (subject, at) "
        "VALUES (%s, statement_timestamp()) "
        "ON CONFLICT (subject) DO UPDATE "
        "SET at = greatest(auth.session_revocation.at, EXCLUDED.at)",
        (user_id,),
    )
    return removed


def user_ids_of_sessions(tx: Tx, session_ids: list[str]) -> list[str]:
    """The accounts the sessions `session_ids` belong to. Handle: HR / HW."""
    if not session_ids:
        return []
    tx.cur.execute("SELECT DISTINCT user_id FROM auth.session WHERE id = ANY(%s)", (list(session_ids),))
    return [str(r[0]) for r in tx.cur.fetchall() if r[0]]


def delete_sessions_by_id(tx: Tx, session_ids: list[str]) -> list[str]:
    """Delete the sessions `session_ids` directly as helper_w (the Hub page's per-session revoke, with their seals in
    the same transaction); the ids deleted. Handle: HW."""
    tx.cur.execute("DELETE FROM auth.session WHERE id = ANY(%s) RETURNING id", (list(session_ids),))
    return [str(r[0]) for r in tx.cur.fetchall()]


def clear_seals(
    tx: Tx,
    *,
    user_id: str | None = None,
    session_ids: list[str] | None = None,
    all_seals: bool = False,
) -> int:
    """Delete session seals by global flag, session_id list, or user_id. Handle: HW."""
    if all_seals:
        tx.cur.execute("DELETE FROM auth.session_seal")
        return int(tx.cur.rowcount)
    if session_ids is not None:
        if not session_ids:
            return 0
        tx.cur.execute("DELETE FROM auth.session_seal WHERE session_id = ANY(%s)", (list(session_ids),))
        return int(tx.cur.rowcount)
    if user_id is not None:
        tx.cur.execute("DELETE FROM auth.session_seal WHERE user_id = %s", (user_id,))
        return int(tx.cur.rowcount)
    return 0


def pkce_put_local(
    tx: Tx,
    *,
    code_hash: bytes,
    user_id: str,
    client_type: str,
    code_challenge: str,
    redirect_uri: str,
    amr: tuple[str, ...],
    aal: int,
    phishing_resistant: bool,
    auth_time: datetime,
    ttl_s: int = 120,
) -> None:
    """Store a helper-minted local PKCE authorization code (as sha256(code_hash), like api.pkce_put_federated).
    Handle: HW."""
    h = _require_hash32(code_hash, "code_hash")
    at_utc = _require_utc(auth_time, "auth_time")
    if not (1 <= ttl_s <= 120):
        raise ValueError("ttl_s must be between 1 and 120")

    tx.cur.execute("DELETE FROM auth.pkce_code WHERE expires_at <= statement_timestamp()")
    tx.cur.execute(
        "INSERT INTO auth.pkce_code "
        "(code_hash, user_id, client_type, code_challenge, redirect_uri, "
        " auth_method, amr, aal, phishing_resistant, auth_time, expires_at) "
        "VALUES (sha256(%s), %s, %s, %s, %s, 'local', %s, %s, %s, %s, "
        "        statement_timestamp() + make_interval(secs => %s))",
        (
            h,
            user_id,
            client_type,
            code_challenge,
            redirect_uri,
            list(amr),
            int(aal),
            bool(phishing_resistant),
            at_utc,
            ttl_s,
        ),
    )


def pkce_exchange_local(
    tx: Tx,
    *,
    code_hash: bytes,
    verifier_s256: str,
    redirect_uri: str | None,
    token_hash: bytes,
    client_ip: str | None,
    user_agent: str,
) -> PkceExchangeResult:
    """Consume a helper-minted PKCE code single-use and mint an unsealed client session. Handle: HW."""
    ch = _require_hash32(code_hash, "code_hash")
    th = _require_hash32(token_hash, "token_hash")

    tx.cur.execute(
        "DELETE FROM auth.pkce_code pc "
        "WHERE pc.code_hash = sha256(%s) "
        "AND EXISTS ("
        "  SELECT 1 FROM ops.process_role pr "
        "  WHERE pr.process = 'helper_w' AND pr.role = pc.minted_by"
        ") "
        "RETURNING pc.user_id, pc.client_type, pc.code_challenge, pc.redirect_uri, "
        "          pc.auth_method, pc.amr, pc.aal, pc.phishing_resistant, pc.auth_time, "
        "          (pc.expires_at > statement_timestamp()), "
        "          EXISTS (SELECT 1 FROM auth.session_revocation v "
        "                   WHERE v.subject IN (pc.user_id, '*') AND v.at >= pc.auth_time)",
        (ch,),
    )
    row = tx.cur.fetchone()
    if row is None:
        return PkceExchangeResult(status="invalid")
    if bool(row[10]):       # the account's sessions were revoked (password change, ...) after the sign-in it carries
        return PkceExchangeResult(status="invalid")

    user_id = str(row[0])
    client_type = str(row[1] or "")
    expected_challenge = str(row[2])
    expected_redirect = str(row[3])
    auth_method = row[4]
    amr = tuple(row[5] or ())
    aal = int(row[6])
    phr = bool(row[7])
    auth_time = row[8]
    not_expired = bool(row[9])

    if not not_expired:
        return PkceExchangeResult(status="invalid")
    if not isinstance(verifier_s256, str) or not hmac.compare_digest(expected_challenge, verifier_s256):
        return PkceExchangeResult(status="invalid")
    if redirect_uri is not None and redirect_uri != expected_redirect:
        return PkceExchangeResult(status="invalid")

    tx.cur.execute(
        "SELECT auth.session_mint("
        "%s, %s, 'client', %s, %s, %s, %s, %s, %s, '', %s, %s, '', '', '')",
        (
            user_id,
            th,
            client_type,
            auth_method,
            list(amr),
            aal,
            phr,
            auth_time,
            client_ip,
            user_agent,
        ),
    )
    session_id = str(tx.cur.fetchone()[0])
    return PkceExchangeResult(
        status="ok",
        session_id=session_id,
        user_id=user_id,
        auth_method=auth_method,
        amr=amr,
        aal=aal,
        phishing_resistant=phr,
        auth_time=auth_time,
        client_type=client_type,
    )


def pkce_put_federated(
    tx: Tx,
    *,
    code_hash: bytes,
    user_id: str,
    client_type: str,
    code_challenge: str,
    redirect_uri: str,
    auth_method: Literal["ldap", "saml", "oidc"],
    amr: tuple[str, ...],
    idp_acr: str,
    auth_time: datetime,
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    ttl_s: int = 120,
) -> None:
    """Store a federated PKCE code via api.pkce_put_federated. Handle: W."""
    ch = _require_hash32(code_hash, "code_hash")
    at_utc = _require_utc(auth_time, "auth_time")
    tx.cur.execute(
        "SELECT api.pkce_put_federated("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            ch,
            user_id,
            client_type,
            code_challenge,
            redirect_uri,
            auth_method,
            list(amr),
            idp_acr,
            at_utc,
            saml_name_id,
            saml_session_index,
            oidc_sid,
            ttl_s,
        ),
    )


def pkce_exchange_federated(
    tx: Tx,
    *,
    code_hash: bytes,
    verifier_s256: str,
    redirect_uri: str | None,
    token_hash: bytes,
    client_ip: str | None,
    user_agent: str,
) -> PkceExchangeResult:
    """Exchange a federated PKCE code via api.pkce_exchange (returns helper_required for local codes). Handle: W."""
    ch = _require_hash32(code_hash, "code_hash")
    th = _require_hash32(token_hash, "token_hash")
    tx.cur.execute(
        "SELECT status, session_id, user_id, auth_method, amr, aal, "
        "phishing_resistant, auth_time, client_type "
        "FROM api.pkce_exchange(%s, %s, %s, %s, %s, %s)",
        (ch, verifier_s256, redirect_uri, th, client_ip, user_agent),
    )
    row = tx.cur.fetchone()
    if row is None:
        return PkceExchangeResult(status="invalid")
    return PkceExchangeResult(
        status=row[0],
        session_id=row[1],
        user_id=row[2],
        auth_method=row[3],
        amr=tuple(row[4] or ()),
        aal=int(row[5]) if row[5] is not None else None,
        phishing_resistant=bool(row[6]) if row[6] is not None else False,
        auth_time=row[7],
        client_type=str(row[8] or ""),
    )


def code_grant_issue(
    tx: Tx,
    *,
    ref_hash: bytes,
    client: str,
    admin_level: bool,
    ttl_s: int = 60,
) -> datetime:
    """Issue a short-lived per-request setup-code grant, stored as sha256(ref_hash) (ctx.begin_setup_code hashes the
    presented one again). Handle: HW."""
    h = _require_hash32(ref_hash, "ref_hash")
    if not (1 <= ttl_s <= 60):
        raise ValueError("ttl_s must be between 1 and 60")
    tx.cur.execute(
        "INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) "
        "VALUES (sha256(%s), %s, %s, statement_timestamp(), statement_timestamp() + make_interval(secs => %s)) "
        "RETURNING expires_at",
        (h, client, bool(admin_level), ttl_s),
    )
    return tx.cur.fetchone()[0]


def code_grant_admin_level(tx: Tx, ref_hash: bytes, client: str | None = None) -> bool:
    """True when `ref_hash` names a live, unexpired code grant with admin_level = true (and, with `client`, one
    issued to that client). Handle: HR / HW."""
    h = _require_hash32(ref_hash, "ref_hash")
    if client is None:
        tx.cur.execute(
            "SELECT admin_level FROM auth.code_grant "
            "WHERE ref_hash = sha256(%s) AND expires_at > statement_timestamp()",
            (h,),
        )
    else:
        tx.cur.execute(
            "SELECT admin_level FROM auth.code_grant "
            "WHERE ref_hash = sha256(%s) AND client = %s AND expires_at > statement_timestamp()",
            (h, client),
        )
    row = tx.cur.fetchone()
    return bool(row is not None and row[0] is True)
