"""PostgreSQL repository for policy.document and its derived tables."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from ...auth.types import DeviceKind
from ..types import PolicyDocumentRecord, PublicPolicyRow
from . import _as_bytes, _pg_sql, _require_hash32, _resolve_read_rel

if TYPE_CHECKING:
    from ..handles import ReadHandle
    from ..tx import Tx


def _row_to_policy(row: tuple[Any, ...]) -> PolicyDocumentRecord:
    return PolicyDocumentRecord(
        version=int(row[0]),
        created_at=row[1],
        written_by=str(row[2] or ""),
        actor_type=str(row[3] or ""),
        actor_id=str(row[4] or ""),
        actor_name=str(row[5] or ""),
        reason=str(row[6] or ""),
        document=str(row[7] or ""),
        document_sha256=_as_bytes(row[8]) if row[8] is not None else b"",
        toggles_on=tuple(row[9] or ()),
        admins_local_only=bool(row[10]),
        password_max_age_days=int(row[11]),
        browser_idle_s=int(row[12]),
        browser_abs_s=int(row[13]),
        client_sliding_s=int(row[14]),
        client_abs_s=int(row[15]),
        sso_client_sliding_s=int(row[16]),
        sso_client_abs_s=int(row[17]),
        max_sessions_per_user=int(row[18]),
        manager_min_aal=int(row[19]),
        admin_min_aal=int(row[20]),
        audit_keep_days=int(row[21]),
        auditor_min_aal=int(row[22]),
        sso_mfa_contexts=tuple(row[23] or ()),
        step_up_directory_exempt=bool(row[24]),
        step_up_service_accounts_exempt=bool(row[25]),
        service_accounts_delegated_max_days=int(row[26]),
    )


def _build_policy_select(tx: Tx) -> Any | None:
    sql = _pg_sql()
    rel = _resolve_read_rel(
        tx,
        "policy",
        "document",
        view_names=("document", "policy"),
        levels=("admin", "self"),
    )
    if rel is None:
        return None
    schema, table, cols = rel

    def _col(name: str, default_sql: str) -> Any:
        if name in cols:
            return sql.Identifier(name)
        return sql.SQL(default_sql)

    select_list = sql.SQL(", ").join([
        _col("version", "0::bigint"),
        _col("created_at", "now()"),
        _col("written_by", "''"),
        _col("actor_type", "''"),
        _col("actor_id", "''"),
        _col("actor_name", "''"),
        _col("reason", "''"),
        _col("document", "''"),
        _col("document_sha256", "''::bytea"),
        _col("toggles_on", "'{}'::text[]"),
        _col("admins_local_only", "false"),
        _col("password_max_age_days", "0"),
        _col("browser_idle_s", "0"),
        _col("browser_abs_s", "0"),
        _col("client_sliding_s", "0"),
        _col("client_abs_s", "0"),
        _col("sso_client_sliding_s", "0"),
        _col("sso_client_abs_s", "0"),
        _col("max_sessions_per_user", "0"),
        _col("manager_min_aal", "1"),
        _col("admin_min_aal", "1"),
        _col("audit_keep_days", "365"),
        _col("auditor_min_aal", "1"),
        _col("sso_mfa_contexts", "'{}'::text[]"),
        _col("step_up_directory_exempt", "false"),
        _col("step_up_service_accounts_exempt", "true"),
        _col("service_accounts_delegated_max_days", "90"),
    ])

    return sql.Composed([
        sql.SQL("SELECT "),
        select_list,
        sql.SQL(" FROM "),
        sql.Identifier(schema, table),
    ])


def public_policy(read: ReadHandle) -> PublicPolicyRow:
    """Fetch anonymous pre-sign-in toggles and active_admin_exists via ctx.public_policy(). Consistency: R(fresh)."""
    return read.public_policy()


def current(tx: Tx) -> PolicyDocumentRecord | None:
    """Return the latest policy document version, or None if none exists. Consistency: R(fresh) / HR."""
    base = _build_policy_select(tx)
    if base is None:
        return None
    sql = _pg_sql()
    query = sql.Composed([base, sql.SQL(" ORDER BY version DESC LIMIT 1")])
    tx.cur.execute(query)
    row = tx.cur.fetchone()
    return _row_to_policy(row) if row is not None else None


def newest_document(cur: Any) -> str | None:
    """The newest policy document over the cursor of a caller that has its own connection (a move), or None."""
    cur.execute("SELECT document FROM policy.document ORDER BY version DESC LIMIT 1")
    row = cur.fetchone()
    return None if row is None else str(row[0])


def history(tx: Tx, *, limit: int = 50) -> list[PolicyDocumentRecord]:
    """Return policy document versions newest-first up to limit. Consistency: R(lagging) / HR."""
    base = _build_policy_select(tx)
    if base is None:
        return []
    sql = _pg_sql()
    query = sql.Composed([base, sql.SQL(" ORDER BY version DESC LIMIT %s")])
    tx.cur.execute(query, (int(limit),))
    return [_row_to_policy(r) for r in tx.cur.fetchall()]


# The key of the transaction-level advisory lock every policy save takes before it reads the version it builds on (one
# fixed key for all of them: "policy save"). It ends with the transaction (commit or rollback), so it needs no
# privilege beyond pg_advisory_xact_lock(bigint), which sw_helper_w and sw_owner hold (bootstrap.sql), and is never
# a hard lock (RTA-X0009).
POLICY_SAVE_LOCK = "sw.policy_save"


def lock_saves(tx: Tx) -> None:
    """Take the policy save lock for this transaction: a second save waits here until the first one has committed or
    rolled back, then reads the version that one stored. Taken again in the same transaction it is a no-op wait.
    Handle: HW."""
    tx.cur.execute("SELECT pg_catalog.pg_advisory_xact_lock(hashtextextended(%s, 0))", (POLICY_SAVE_LOCK,))


def append_version(
    tx: Tx,
    *,
    document: str,
    document_sha256: bytes,
    typed_cols: dict[str, Any],
    source_settings: list[dict[str, Any]],
    group_rules: list[dict[str, Any]],
    device_roles: dict[DeviceKind, str],
    actor_type: Literal["user", "cli", "installer", "restore"],
    actor_id: str,
    actor_name: str,
    reason: str,
) -> int:
    """Append a new immutable policy document version and its derived tables in one tx. Handle: HW. Takes the policy
    save lock (a writer that did not take it before its read still cannot append past one that compares)."""
    lock_saves(tx)
    return _insert_version(
        tx.cur,
        document=document,
        document_sha256=document_sha256,
        typed_cols=typed_cols,
        source_settings=source_settings,
        group_rules=group_rules,
        device_roles=device_roles,
        actor_type=actor_type,
        actor_id=actor_id,
        actor_name=actor_name,
        reason=reason,
    )


def ensure_installer_version(cur: Any) -> int | None:
    """Write the installer's first policy version (today's defaults) when policy.document is empty. Role: sw_owner.

    The document, its typed copies and its derived rows come from the same code as `policy.save_policy`, so the
    first version is exactly what saving the default policy would store. Returns the version, or None if one existed.
    """
    import hashlib

    from ... import policy as policy_mod

    cur.execute("LOCK TABLE policy.document IN SHARE ROW EXCLUSIVE MODE")
    cur.execute("SELECT EXISTS (SELECT 1 FROM policy.document)")
    row = cur.fetchone()
    if row and row[0]:
        return None
    pol = policy_mod._normalize_policy(None)
    doc_bytes = policy_mod._render_xml(pol)
    typed_cols, source_settings, group_rules, device_roles = policy_mod._extract_pg_rows(pol)
    return _insert_version(
        cur,
        document=doc_bytes.decode("utf-8"),
        document_sha256=hashlib.sha256(doc_bytes).digest(),
        typed_cols=typed_cols,
        source_settings=source_settings,
        group_rules=group_rules,
        device_roles=device_roles,  # type: ignore[arg-type]
        actor_type="installer",
        actor_id="",
        actor_name="installer",
        reason="installer: default policy",
    )


def _insert_version(
    cur: Any,
    *,
    document: str,
    document_sha256: bytes,
    typed_cols: dict[str, Any],
    source_settings: list[dict[str, Any]],
    group_rules: list[dict[str, Any]],
    device_roles: dict[DeviceKind, str],
    actor_type: Literal["user", "cli", "installer", "restore"],
    actor_id: str,
    actor_name: str,
    reason: str,
) -> int:
    sha = _require_hash32(document_sha256, "document_sha256")
    toggles_on = list(typed_cols["toggles_on"])

    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, "
        "  toggles_on, admins_local_only, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
        "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
        "  manager_min_aal, admin_min_aal, audit_keep_days, auditor_min_aal, "
        "  sso_mfa_contexts, step_up_directory_exempt, step_up_service_accounts_exempt, "
        "  service_accounts_delegated_max_days"
        ") VALUES ("
        "  %s, %s, %s, %s, %s, %s, "
        "  %s, %s, %s, "
        "  %s, %s, %s, %s, "
        "  %s, %s, %s, "
        "  %s, %s, %s, %s, "
        "  %s, %s, %s, "
        "  %s"
        ") RETURNING version",
        (
            actor_type,
            actor_id,
            actor_name,
            reason,
            document,
            sha,
            toggles_on,
            bool(typed_cols.get("admins_local_only", False)),
            int(typed_cols.get("password_max_age_days", 0)),
            int(typed_cols["browser_idle_s"]),
            int(typed_cols["browser_abs_s"]),
            int(typed_cols["client_sliding_s"]),
            int(typed_cols["client_abs_s"]),
            int(typed_cols["sso_client_sliding_s"]),
            int(typed_cols["sso_client_abs_s"]),
            int(typed_cols["max_sessions_per_user"]),
            int(typed_cols.get("manager_min_aal", 1)),
            int(typed_cols.get("admin_min_aal", 1)),
            int(typed_cols.get("audit_keep_days", 400)),
            int(typed_cols.get("auditor_min_aal", 1)),
            [str(c) for c in (typed_cols.get("sso_mfa_contexts") or ())],
            bool(typed_cols.get("step_up_directory_exempt", False)),
            bool(typed_cols.get("step_up_service_accounts_exempt", True)),
            int(typed_cols.get("service_accounts_delegated_max_days", 90)),
        ),
    )
    version = int(cur.fetchone()[0])

    for ss in source_settings:
        cur.execute(
            "INSERT INTO policy.source_setting (version, source, issuer, jit, default_role) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                version,
                str(ss["source"]),
                str(ss.get("issuer", "")),
                bool(ss.get("jit", False)),
                str(ss["default_role"]),
            ),
        )

    for gr in group_rules:
        cur.execute(
            "INSERT INTO policy.group_rule (version, source, kind, ord, group_exact, role_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                version,
                str(gr["source"]),
                str(gr["kind"]),
                int(gr["ord"]),
                str(gr["group_exact"]),
                str(gr["role_id"]),
            ),
        )

    for dev_kind, role_id in sorted(device_roles.items()):
        cur.execute(
            "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)",
            (version, str(dev_kind), str(role_id)),
        )

    return version
