"""PostgreSQL repository for identity.app_user."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from ..types import UpsertFederatedResult, UserRecord
from . import _pg_sql, _resolve_read_rel, _with_id_retry

if TYPE_CHECKING:
    from ..tx import Tx

_USER_COLS = (  # the columns every user row is read with
    "id",
    "username",
    "display_name",
    "email",
    "source",
    "issuer",
    "subject",
    "role_id",
    "active",
    "must_change_password",
    "created_at",
    "updated_at",
    "last_login_at",
    "disabled_at",
    "disabled_by",
)


def _row_to_user(row: tuple[Any, ...]) -> UserRecord:
    return UserRecord(
        id=str(row[0]),
        username=str(row[1]),
        display_name=str(row[2] or ""),
        email=str(row[3] or ""),
        source=row[4],
        issuer=row[5],
        subject=row[6],
        role_id=str(row[7]),
        admin_class=bool(row[8]),
        active=bool(row[9]),
        must_change_password=bool(row[10]),
        created_at=row[11],
        updated_at=row[12],
        last_login_at=row[13],
        disabled_at=row[14],
        disabled_by=str(row[15] or ""),
        scim_managed=bool(row[16]),
    )


def _build_user_select(tx: Tx) -> tuple[Any, set[str]] | None:
    """Build SELECT ... FROM <app_user rel> u JOIN <role rel> r ON r.id = u.role_id."""
    sql = _pg_sql()
    u_rel = _resolve_read_rel(tx, "identity", "app_user", manager_scope="enterprise.users")
    if u_rel is None:
        return None
    u_schema, u_table, u_cols = u_rel
    r_rel = _resolve_read_rel(tx, "policy", "role", levels=("admin", "self"))
    if r_rel is None:
        return None
    r_schema, r_table, r_cols = r_rel

    def _ucol(name: str, default_sql: str) -> Any:
        if name in u_cols:
            return sql.Composed([sql.SQL("u."), sql.Identifier(name)])
        return sql.SQL(default_sql)

    admin_expr = (
        sql.Composed([sql.SQL("r."), sql.Identifier("admin_class")])
        if "admin_class" in r_cols
        else sql.SQL("false")
    )

    select_list = sql.SQL(", ").join([
        _ucol("id", "''"),
        _ucol("username", "''"),
        _ucol("display_name", "''"),
        _ucol("email", "''"),
        _ucol("source", "'local'"),
        _ucol("issuer", "NULL::text"),
        _ucol("subject", "NULL::text"),
        _ucol("role_id", "''"),
        admin_expr,
        _ucol("active", "true"),
        _ucol("must_change_password", "false"),
        _ucol("created_at", "now()"),
        _ucol("updated_at", "now()"),
        _ucol("last_login_at", "NULL::timestamptz"),
        _ucol("disabled_at", "NULL::timestamptz"),
        _ucol("disabled_by", "''"),
        _ucol("scim_managed", "false"),
    ])

    base_query = sql.Composed([
        sql.SQL("SELECT "),
        select_list,
        sql.SQL(" FROM "),
        sql.Identifier(u_schema, u_table),
        sql.SQL(" u JOIN "),
        sql.Identifier(r_schema, r_table),
        sql.SQL(" r ON r.id = u.role_id"),
    ])
    return base_query, u_cols


def get_by_id(tx: Tx, user_id: str) -> UserRecord | None:
    """Fetch a single account by id. Consistency: R(fresh) / HR."""
    built = _build_user_select(tx)
    if built is None:
        return None
    base_query, _ = built
    sql = _pg_sql()
    query = sql.Composed([base_query, sql.SQL(" WHERE u.id = %s")])
    tx.cur.execute(query, (user_id,))
    row = tx.cur.fetchone()
    return _row_to_user(row) if row is not None else None


def get_by_username(tx: Tx, username: str) -> UserRecord | None:
    """Fetch a single account by username, folded as `username_key` is (ASCII letters lowered, nothing else).
    Consistency: R(fresh) / HR."""
    built = _build_user_select(tx)
    if built is None:
        return None
    base_query, u_cols = built
    sql = _pg_sql()
    if "username_key" in u_cols:
        query = sql.Composed([base_query, sql.SQL(
            " WHERE u.username_key = translate(%s, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')")])
    else:
        query = sql.Composed([base_query, sql.SQL(
            " WHERE translate(u.username, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"
            " = translate(%s, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')")])
    tx.cur.execute(query, (username,))
    row = tx.cur.fetchone()
    return _row_to_user(row) if row is not None else None


def get_by_federated(tx: Tx, source: str, issuer: str, subject: str) -> UserRecord | None:
    """Fetch a single federated account by (source, issuer, subject). Consistency: R(fresh) / HR."""
    built = _build_user_select(tx)
    if built is None:
        return None
    base_query, _ = built
    sql = _pg_sql()
    query = sql.Composed([
        base_query,
        sql.SQL(" WHERE u.source = %s AND u.issuer = %s AND u.subject = %s"),
    ])
    tx.cur.execute(query, (source, issuer, subject))
    row = tx.cur.fetchone()
    return _row_to_user(row) if row is not None else None


def lock_for_share(tx: Tx, user_ids: list[str]) -> dict[str, tuple[str, bool]]:
    """`{id: (role_id, active)}` of the accounts `user_ids`, their rows held FOR SHARE until `tx` ends (a concurrent
    role change, disable or delete waits). Handle: HW."""
    ids = sorted({u for u in user_ids if isinstance(u, str) and u})
    if not ids:
        return {}
    tx.cur.execute(
        "SELECT id, role_id, active FROM identity.app_user WHERE id = ANY(%s) ORDER BY id FOR SHARE",
        (ids,),
    )
    return {str(r[0]): (str(r[1]), bool(r[2])) for r in tx.cur.fetchall()}


def lock_credentials(tx: Tx, user_id: str) -> None:
    """Take this account's credential lock until the transaction ends: requests that remove or replace the same
    account's credentials take turns. A transaction-scoped advisory lock, not a row lock: the authorization recheck
    already holds the row FOR SHARE, and two requests each upgrading that to FOR UPDATE would deadlock. Handle: HW."""
    tx.cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("credentials:" + user_id,))


def lock_active_builtin_admins(tx: Tx, *, local_only: bool = False) -> int:
    """Lock the rows of the active accounts holding the built-in `administrator` role (FOR UPDATE) and count them,
    in the helper write transaction that is about to change one: a concurrent change of another waits. Handle: HW."""
    if local_only:
        tx.cur.execute(
            "SELECT id FROM identity.app_user WHERE active AND role_id = 'administrator' AND source = 'local' "
            "ORDER BY id FOR UPDATE"
        )
    else:
        tx.cur.execute(
            "SELECT id FROM identity.app_user WHERE active AND role_id = 'administrator' ORDER BY id FOR UPDATE"
        )
    return len(tx.cur.fetchall())


def count_active_admins(tx: Tx, *, local_only: bool = False, builtin_only: bool = True) -> int:
    """Count active accounts holding the built-in `administrator` role (with `builtin_only=False`, every active
    administrator-class account). Consistency: R(fresh) / HR."""
    sql = _pg_sql()
    u_rel = _resolve_read_rel(tx, "identity", "app_user", manager_scope="enterprise.users")
    r_rel = _resolve_read_rel(tx, "policy", "role", levels=("admin", "self"))
    if u_rel is None or r_rel is None:
        return 0
    u_schema, u_table, _ = u_rel
    r_schema, r_table, _ = r_rel
    parts = [
        sql.SQL("SELECT count(*) FROM "),
        sql.Identifier(u_schema, u_table),
        sql.SQL(" u JOIN "),
        sql.Identifier(r_schema, r_table),
        sql.SQL(" r ON r.id = u.role_id WHERE u.active AND r.admin_class"),
    ]
    if local_only:
        parts.append(sql.SQL(" AND u.source = 'local'"))
    if builtin_only:
        parts.append(sql.SQL(" AND r.id = 'administrator'"))
    tx.cur.execute(sql.Composed(parts))
    row = tx.cur.fetchone()
    return int(row[0]) if row else 0


def all_ids(connection) -> tuple[str, ...]:
    """The id of every account, disabled ones too, over a connection of the caller's own (the import has no pool)."""
    return tuple(row[0] for row in connection.execute("SELECT id FROM identity.app_user").fetchall())


def list_users(tx: Tx, *, include_inactive: bool = True) -> list[UserRecord]:
    """List accounts visible to the current context. Consistency: R(lagging) / HR."""
    built = _build_user_select(tx)
    if built is None:
        return []
    base_query, _ = built
    sql = _pg_sql()
    parts = [base_query]
    if not include_inactive:
        parts.append(sql.SQL(" WHERE u.active"))
    parts.append(sql.SQL(" ORDER BY lower(u.username) ASC, u.id ASC"))
    tx.cur.execute(sql.Composed(parts))
    return [_row_to_user(r) for r in tx.cur.fetchall()]


def list_non_local_admins(tx: Tx) -> list[UserRecord]:
    """List active non-local accounts holding an admin-class role. Handle: HR / HW."""
    tx.cur.execute(
        "SELECT u.id, u.username, u.display_name, u.email, u.source, u.issuer, u.subject, "
        "u.role_id, r.admin_class, u.active, u.must_change_password, u.created_at, "
        "u.updated_at, u.last_login_at, u.disabled_at, u.disabled_by, u.scim_managed "
        "FROM identity.app_user u "
        "JOIN policy.role r ON r.id = u.role_id "
        "WHERE u.active AND u.source <> 'local' AND r.admin_class "
        "ORDER BY u.username_key ASC, u.id ASC"
    )
    return [_row_to_user(r) for r in tx.cur.fetchall()]


def create_local(
    tx: Tx,
    *,
    username: str,
    display_name: str,
    email: str,
    role_id: str,
    phc: str,
    must_change_password: bool = False,
    active: bool = True,
) -> UserRecord:
    """Create a local account and its initial active password credential. Handle: HW."""
    def _insert_user() -> str:
        tx.cur.execute(
            "INSERT INTO identity.app_user "
            "(username, display_name, email, source, role_id, active, must_change_password) "
            "VALUES (%s, %s, %s, 'local', %s, %s, %s) "
            "RETURNING id",
            (username, display_name, email, role_id, active, must_change_password),
        )
        row = tx.cur.fetchone()
        return str(row[0])

    user_id = _with_id_retry(
        tx,
        _insert_user,
        pk_constraints=("app_user_pkey", "app_user_id_pk"),
    )

    def _insert_cred() -> str:
        tx.cur.execute(
            "INSERT INTO identity.credential (user_id, type, state) "
            "VALUES (%s, 'password', 'active') RETURNING id",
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

    tx.cur.execute(
        "SELECT u.id, u.username, u.display_name, u.email, u.source, u.issuer, u.subject, "
        "u.role_id, r.admin_class, u.active, u.must_change_password, u.created_at, "
        "u.updated_at, u.last_login_at, u.disabled_at, u.disabled_by, u.scim_managed "
        "FROM identity.app_user u "
        "JOIN policy.role r ON r.id = u.role_id "
        "WHERE u.id = %s",
        (user_id,),
    )
    return _row_to_user(tx.cur.fetchone())


def create_external(
    tx: Tx,
    *,
    source: Literal["ldap", "saml", "oidc", "scim"],
    issuer: str,
    subject: str,
    username: str,
    display_name: str,
    email: str,
    role_id: str,
    active: bool = True,
    scim_managed: bool = False,
) -> UserRecord:
    """Create an external (LDAP/SAML/OIDC/SCIM) account; `scim_managed`: SCIM is its role's only source. Handle: HW."""
    def _insert_user() -> str:
        tx.cur.execute(
            "INSERT INTO identity.app_user "
            "(username, display_name, email, source, issuer, subject, role_id, active, must_change_password, "
            "scim_managed) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false, %s) "
            "RETURNING id",
            (username, display_name, email, source, issuer, subject, role_id, active, bool(scim_managed)),
        )
        row = tx.cur.fetchone()
        return str(row[0])

    user_id = _with_id_retry(
        tx,
        _insert_user,
        pk_constraints=("app_user_pkey", "app_user_id_pk"),
    )

    tx.cur.execute(
        "SELECT u.id, u.username, u.display_name, u.email, u.source, u.issuer, u.subject, "
        "u.role_id, r.admin_class, u.active, u.must_change_password, u.created_at, "
        "u.updated_at, u.last_login_at, u.disabled_at, u.disabled_by, u.scim_managed "
        "FROM identity.app_user u "
        "JOIN policy.role r ON r.id = u.role_id "
        "WHERE u.id = %s",
        (user_id,),
    )
    return _row_to_user(tx.cur.fetchone())


def update_user(
    tx: Tx,
    user_id: str,
    *,
    display_name: str | None = None,
    email: str | None = None,
    role_id: str | None = None,
    active: bool | None = None,
    must_change_password: bool | None = None,
    disabled_by: str | None = None,
    scim_managed: bool | None = None,
) -> UserRecord:
    """Update mutable account attributes and return the updated record. Handle: HW."""
    sql = _pg_sql()
    assignments: list[Any] = [sql.SQL("updated_at = now()")]
    params: list[Any] = []

    if display_name is not None:
        assignments.append(sql.SQL("display_name = %s"))
        params.append(display_name)
    if email is not None:
        assignments.append(sql.SQL("email = %s"))
        params.append(email)
    if role_id is not None:
        assignments.append(sql.SQL("role_id = %s"))
        params.append(role_id)
    if active is not None:
        assignments.append(sql.SQL("active = %s"))
        params.append(active)
        if not active:
            assignments.append(sql.SQL("disabled_at = now()"))
            if disabled_by is not None:
                assignments.append(sql.SQL("disabled_by = %s"))
                params.append(disabled_by)
        else:
            assignments.append(sql.SQL("disabled_at = NULL"))
            assignments.append(sql.SQL("disabled_by = ''"))
    elif disabled_by is not None:
        assignments.append(sql.SQL("disabled_by = %s"))
        params.append(disabled_by)
    if must_change_password is not None:
        assignments.append(sql.SQL("must_change_password = %s"))
        params.append(must_change_password)
    if scim_managed is not None:
        assignments.append(sql.SQL("scim_managed = %s"))
        params.append(bool(scim_managed))

    params.append(user_id)
    query = sql.Composed([
        sql.SQL("UPDATE identity.app_user SET "),
        sql.SQL(", ").join(assignments),
        sql.SQL(" WHERE id = %s RETURNING id"),
    ])
    tx.cur.execute(query, tuple(params))
    if tx.cur.fetchone() is None:
        raise KeyError(user_id)

    tx.cur.execute(
        "SELECT u.id, u.username, u.display_name, u.email, u.source, u.issuer, u.subject, "
        "u.role_id, r.admin_class, u.active, u.must_change_password, u.created_at, "
        "u.updated_at, u.last_login_at, u.disabled_at, u.disabled_by, u.scim_managed "
        "FROM identity.app_user u "
        "JOIN policy.role r ON r.id = u.role_id "
        "WHERE u.id = %s",
        (user_id,),
    )
    return _row_to_user(tx.cur.fetchone())


def delete_user(tx: Tx, user_id: str) -> bool:
    """Delete an account by id. Handle: HW."""
    tx.cur.execute("DELETE FROM identity.app_user WHERE id = %s", (user_id,))
    return tx.cur.rowcount > 0


def claim_ldap_issuer(tx: Tx, old_issuer: str, new_issuer: str) -> list[str]:
    """Re-key LDAP accounts from old_issuer to new_issuer and return claimed user ids. Handle: HW."""
    tx.cur.execute(
        "UPDATE identity.app_user "
        "SET issuer = %s, updated_at = now() "
        "WHERE source = 'ldap' AND issuer = %s "
        "RETURNING id",
        (new_issuer, old_issuer),
    )
    return [str(r[0]) for r in tx.cur.fetchall()]


def upsert_federated(
    tx: Tx,
    *,
    source: Literal["ldap", "saml", "oidc"],
    issuer: str,
    subject: str,
    username: str,
    display_name: str,
    email: str,
    groups: tuple[str, ...] | list[str],
) -> UpsertFederatedResult:
    """Create or update a federated account via api.user_upsert_federated. Handle: W."""
    tx.cur.execute(
        "SELECT user_id, created, role_id "
        "FROM api.user_upsert_federated(%s, %s, %s, %s, %s, %s, %s)",
        (source, issuer, subject, username, display_name, email, list(groups)),
    )
    row = tx.cur.fetchone()
    return UpsertFederatedResult(
        user_id=str(row[0]),
        created=bool(row[1]),
        role_id=str(row[2]),
    )


def touch_login(tx: Tx, user_id: str) -> None:
    """Record last_login_at via api.user_touch_login. Handle: W."""
    tx.cur.execute("SELECT api.user_touch_login(%s)", (user_id,))
