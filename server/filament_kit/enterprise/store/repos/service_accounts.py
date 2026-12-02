"""PostgreSQL repository for identity.service_account and related tables."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..types import ServiceAccountRecord
from . import (
    _pg_sql,
    _require_hash32,
    _require_utc,
    _resolve_read_rel,
    _with_id_retry,
)

if TYPE_CHECKING:
    from ..tx import Tx


def note_use(tx: Tx, sa_id: str, ip: str | None) -> None:
    """Record throttled service-account usage via api.sa_use_note. Handle: W."""
    tx.cur.execute("SELECT api.sa_use_note(%s, %s)", (sa_id, ip))


def disable(tx: Tx, sa_id: str, reason: str) -> None:
    """Disable a service account via api.sa_disable. Handle: W."""
    tx.cur.execute("SELECT api.sa_disable(%s, %s)", (sa_id, reason))


def disable_as_helper(tx: Tx, sa_id: str, reason: str) -> None:
    """Disable a service account directly as helper_w. Handle: HW."""
    if not sa_id or reason is None or len(reason) > 200:
        raise ValueError("invalid service account disable arguments")
    tx.cur.execute(
        "INSERT INTO identity.service_account_disable (service_account_id, reason, at) "
        "VALUES (%s, %s, statement_timestamp()) "
        "ON CONFLICT (service_account_id) DO NOTHING",
        (sa_id, reason),
    )
    tx.cur.execute(
        "UPDATE identity.service_account SET active = false WHERE id = %s",
        (sa_id,),
    )


def list_accounts(tx: Tx, *, include_inactive: bool = True) -> list[ServiceAccountRecord]:
    """List service accounts visible to the current context. Consistency: R(lagging) / HR."""
    sql = _pg_sql()
    sa_rel = _resolve_read_rel(
        tx,
        "identity",
        "service_account",
        manager_scope="enterprise.users",
        levels=("admin", "manager"),
    )
    if sa_rel is None:
        return []
    sa_schema, sa_table, sa_cols = sa_rel

    def _col(name: str, default_sql: str) -> Any:
        if name in sa_cols:
            return sql.Identifier(name)
        return sql.SQL(default_sql)

    sa_query = sql.Composed([
        sql.SQL("SELECT "),
        sql.SQL(", ").join([
            _col("id", "''"),
            _col("name", "''"),
            _col("role_id", "''"),
            _col("owner_id", "NULL::text"),
            _col("created_by", "''"),
            _col("created_at", "now()"),
            _col("expires_at", "NULL::timestamptz"),
            _col("active", "true"),
            _col("last_used_at", "NULL::timestamptz"),
        ]),
        sql.SQL(" FROM "),
        sql.Identifier(sa_schema, sa_table),
        sql.SQL(" ORDER BY created_at ASC, id ASC"),
    ])
    tx.cur.execute(sa_query)
    sa_rows = tx.cur.fetchall()
    if not sa_rows:
        return []

    cidrs_by_sa: dict[str, list[str]] = {}
    cidr_rel = _resolve_read_rel(
        tx,
        "identity",
        "service_account_cidr",
        manager_scope="enterprise.users",
        levels=("admin", "manager"),
    )
    if cidr_rel is not None:
        c_schema, c_table, _ = cidr_rel
        tx.cur.execute(
            sql.Composed([
                sql.SQL("SELECT service_account_id, cidr::text FROM "),
                sql.Identifier(c_schema, c_table),
                sql.SQL(" ORDER BY service_account_id ASC, cidr ASC"),
            ])
        )
        for sid, cidr_val in tx.cur.fetchall():
            cidrs_by_sa.setdefault(str(sid), []).append(str(cidr_val))

    disabled_by_sa: dict[str, str] = {}
    dis_rel = _resolve_read_rel(
        tx,
        "identity",
        "service_account_disable",
        levels=("admin",),
    )
    if dis_rel is not None:
        d_schema, d_table, _ = dis_rel
        tx.cur.execute(
            sql.Composed([
                sql.SQL("SELECT service_account_id, reason FROM "),
                sql.Identifier(d_schema, d_table),
            ])
        )
        for sid, reason in tx.cur.fetchall():
            disabled_by_sa[str(sid)] = str(reason)

    last_use_by_sa: dict[str, datetime] = {}
    use_rel = _resolve_read_rel(
        tx,
        "identity",
        "service_account_use",
        manager_scope="enterprise.users",
        levels=("admin", "manager"),
    )
    if use_rel is not None:
        u_schema, u_table, _ = use_rel
        tx.cur.execute(
            sql.Composed([
                sql.SQL("SELECT service_account_id, max(at) FROM "),
                sql.Identifier(u_schema, u_table),
                sql.SQL(" GROUP BY service_account_id"),
            ])
        )
        for sid, max_at in tx.cur.fetchall():
            if max_at is not None:
                last_use_by_sa[str(sid)] = max_at

    records: list[ServiceAccountRecord] = []
    for row in sa_rows:
        sid = str(row[0])
        dis_reason = disabled_by_sa.get(sid)
        eff_active = bool(row[7]) and (dis_reason is None)
        if not include_inactive and not eff_active:
            continue

        stored_last = row[8]
        logged_last = last_use_by_sa.get(sid)
        if stored_last is not None and logged_last is not None:
            last_used = max(stored_last, logged_last)
        else:
            last_used = logged_last if logged_last is not None else stored_last

        records.append(
            ServiceAccountRecord(
                id=sid,
                name=str(row[1]),
                role_id=str(row[2]),
                owner_id=row[3],
                created_by=str(row[4] or ""),
                created_at=row[5],
                expires_at=row[6],
                active=eff_active,
                last_used_at=last_used,
                allowed_cidrs=tuple(cidrs_by_sa.get(sid, ())),
                disabled_reason=dis_reason,
            )
        )
    return records


def create_account(
    tx: Tx,
    *,
    name: str,
    token_hash: bytes,
    role_id: str,
    owner_id: str | None,
    created_by: str,
    expires_at: datetime,
    allowed_cidrs: tuple[str, ...] = (),
) -> ServiceAccountRecord:
    """Create a service account with required expires_at and optional CIDRs; stores sha256(token_hash), which
    ctx.begin_service_account compares with sha256 of the presented hash. Handle: HW."""
    th = _require_hash32(token_hash, "token_hash")
    exp_utc = _require_utc(expires_at, "expires_at")

    def _insert_sa() -> tuple[Any, ...]:
        tx.cur.execute(
            "INSERT INTO identity.service_account "
            "(name, token_hash, role_id, owner_id, created_by, expires_at, active) "
            "VALUES (%s, sha256(%s), %s, %s, %s, %s, true) "
            "RETURNING id, name, role_id, owner_id, created_by, created_at, expires_at, active, last_used_at",
            (name, th, role_id, owner_id, created_by, exp_utc),
        )
        return tx.cur.fetchone()

    row = _with_id_retry(
        tx,
        _insert_sa,
        pk_constraints=("service_account_pkey", "service_account_id_pk"),
    )
    sa_id = str(row[0])

    stored_cidrs: list[str] = []
    for cidr in allowed_cidrs:
        tx.cur.execute(
            "INSERT INTO identity.service_account_cidr (service_account_id, cidr) "
            "VALUES (%s, %s::cidr) RETURNING cidr::text",
            (sa_id, cidr),
        )
        stored_cidrs.append(str(tx.cur.fetchone()[0]))

    return ServiceAccountRecord(
        id=sa_id,
        name=str(row[1]),
        role_id=str(row[2]),
        owner_id=row[3],
        created_by=str(row[4] or ""),
        created_at=row[5],
        expires_at=row[6],
        active=bool(row[7]),
        last_used_at=row[8],
        allowed_cidrs=tuple(sorted(stored_cidrs)),
        disabled_reason=None,
    )


def revoke_account(tx: Tx, sa_id: str) -> bool:
    """Mark a service account inactive by id. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.service_account SET active = false WHERE id = %s",
        (sa_id,),
    )
    return tx.cur.rowcount > 0
