"""Step 4 never-wider rules, disaster-mode invalidation, and last-administrator guard."""
from __future__ import annotations

import secrets
import tempfile
from pathlib import Path
from typing import Any

from ..errors import StoreError
from .live_state import LiveNotInitialised, _capture_live_state, _encode_scalar_attr, _read_live_state
from .models import (
    _LIVE_REPLACED_TABLES,
    _LIVE_UNION_TABLES,
    _LIVE_USER_COLS,
    _build_conninfo_for_role,
    _psycopg,
    _sha256_file,
    _to_bytes,
    _unlink_path,
    find_pg_binary,
)
from .pg_dump_restore import (
    _prepare_restore_load,
    _restore_script_events,
    _secret_table_cols,
)


def _canon(val: Any) -> tuple[str, Any]:
    """A value from the database or from live.xml in one comparable form."""
    kind, text = _encode_scalar_attr(val)
    if kind == "list":
        return kind, tuple(str(item) for item in val)
    return kind, text


def _live_credentials_canon(
    creds: list[dict[str, Any]],
    secrets_by_cred: dict[str, list[tuple[str, dict[str, Any]]]],
) -> set[tuple[Any, ...]]:
    out: set[tuple[Any, ...]] = set()
    for c in creds:
        out.add((str(c["id"]), str(c["type"]), str(c["state"]), _canon(c["changed_at"]), _canon(c["expires_at"])))
        for st_table, srow in secrets_by_cred.get(str(c["id"]), []):
            out.add((st_table, tuple((k, _canon(v)) for k, v in srow.items())))
    return out


def _restored_credentials_canon(cur: Any, user_id: str, live: dict[str, Any]) -> set[tuple[Any, ...]]:
    _psycopg_mod, sql, _ts = _psycopg()
    cur.execute(
        "SELECT id, type, state, changed_at, expires_at FROM identity.credential WHERE user_id = %s",
        (user_id,),
    )
    rows = cur.fetchall()
    out: set[tuple[Any, ...]] = {
        (str(r[0]), str(r[1]), str(r[2]), _canon(r[3]), _canon(r[4])) for r in rows
    }
    ids = [str(r[0]) for r in rows]
    for _ctype, st_table, _rows in live.get("credential_secrets") or []:
        if "." not in st_table or not ids:
            continue
        st_sch, st_tbl = st_table.split(".", 1)
        cols = _secret_table_cols(cur, st_sch, st_tbl)
        if "credential_id" not in cols:
            continue
        cur.execute(
            sql.SQL("SELECT {cols} FROM {sch}.{tbl} WHERE credential_id = ANY (%s)").format(
                cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                sch=sql.Identifier(st_sch),
                tbl=sql.Identifier(st_tbl),
            ),
            (ids,),
        )
        for row in cur.fetchall():
            out.add((st_table, tuple((c, _canon(v)) for c, v in zip(cols, row))))
    return out


def _carry_live_sets(cur: Any, live: dict[str, Any]) -> list[str]:
    """Step 4, same host: carry the live revocations (the later time wins), configuration secrets (the live set
    replaces the dump's) and replay caches (the union: more entries only refuse more replays)."""
    carried: list[str] = []
    for r in live.get("session-revocations") or []:
        cur.execute(
            "INSERT INTO auth.session_revocation (subject, at) VALUES (%s, %s) "
            "ON CONFLICT (subject) DO UPDATE SET at = greatest(auth.session_revocation.at, EXCLUDED.at)",
            (r["subject"], r["at"]),
        )
    cur.execute("SELECT name, value_enc FROM policy.config_secret")
    restored_secrets = {(str(r[0]), str(r[1])) for r in cur.fetchall()}
    cur.execute("DELETE FROM policy.config_secret")
    live_secrets: set[tuple[str, str]] = set()
    for r in live.get("config-secrets") or []:
        cur.execute(
            "INSERT INTO policy.config_secret (name, value_enc, updated_at, updated_by) VALUES (%s, %s, %s, %s)",
            (r["name"], r["value_enc"], r["updated_at"], r["updated_by"]),
        )
        live_secrets.add((str(r["name"]), str(r["value_enc"])))
    for name in sorted({n for n, _v in restored_secrets ^ live_secrets}):
        carried.append(f"config_secret_carried:{name}")
    for r in live.get("saml-assertions-seen") or []:
        cur.execute(
            "INSERT INTO federation.saml_assertion_seen (assertion_id, expires_at) VALUES (%s, %s) "
            "ON CONFLICT (assertion_id) DO UPDATE "
            "SET expires_at = greatest(federation.saml_assertion_seen.expires_at, EXCLUDED.expires_at)",
            (r["assertion_id"], r["expires_at"]),
        )
    for r in live.get("oidc-logout-jtis") or []:
        cur.execute(
            "INSERT INTO federation.oidc_logout_jti (jti_hash, until) VALUES (%s, %s) "
            "ON CONFLICT (jti_hash) DO UPDATE SET until = greatest(federation.oidc_logout_jti.until, EXCLUDED.until)",
            (r["jti_hash"], r["until"]),
        )
    carried.extend(_carry_live_tables(cur, live))
    return carried


def _carry_live_tables(cur: Any, live: dict[str, Any]) -> list[str]:
    """Step 4, same host: the live ACME account keys, conditions, forwarding cursors and chain starts replace the
    dump's, and the live drained spool ids are added to them; a table whose rows differed from the live ones is
    listed (``live_carried:<table>``). A live.xml without a table's element (an older one) leaves it as loaded."""
    _psycopg_mod, sql, _ts = _psycopg()
    carried: list[str] = []
    for el_name, sch, tbl in _LIVE_REPLACED_TABLES + _LIVE_UNION_TABLES:
        if el_name not in live:
            continue
        rows = live.get(el_name) or []
        tcols = _secret_table_cols(cur, sch, tbl)
        ident = sql.SQL("{}.{}").format(sql.Identifier(sch), sql.Identifier(tbl))
        cur.execute(sql.SQL("SELECT {cols} FROM {t}").format(
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in tcols), t=ident))
        restored = {tuple(_canon(v) for v in row) for row in cur.fetchall()}
        live_set = {tuple(_canon(r.get(c)) for c in tcols) for r in rows}
        union = (el_name, sch, tbl) in _LIVE_UNION_TABLES
        if union and live_set <= restored or not union and live_set == restored:
            continue
        if not union:
            cur.execute(sql.SQL("DELETE FROM {}").format(ident))
        for r in rows:
            cols = [c for c in tcols if c in r]
            cur.execute(
                sql.SQL("INSERT INTO {t} ({cols}) VALUES ({ph}){tail}").format(
                    t=ident,
                    cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                    ph=sql.SQL(", ").join(sql.Placeholder() for _ in cols),
                    tail=sql.SQL(" ON CONFLICT DO NOTHING") if union else sql.SQL(""),
                ),
                [r[c] for c in cols],
            )
        carried.append(f"live_carried:{sch}.{tbl}")
    return carried


def _revoke_all_restored_sessions(cur: Any) -> None:
    """Every restore signs everyone out (revision 5 §11.1): a revoke-all row at now(), in every mode, so a grant or
    session issued before the restore is refused."""
    cur.execute(
        "INSERT INTO auth.session_revocation (subject, at) VALUES ('*', statement_timestamp()) "
        "ON CONFLICT (subject) DO UPDATE SET at = greatest(auth.session_revocation.at, EXCLUDED.at)"
    )


def _insert_live_policy_doc(cur: Any, pol: dict[str, Any], live_doc: dict[str, Any]) -> int:
    """Insert the carried live policy.document, source_setting, and group_rule rows; return new version."""
    cur.execute(
        "INSERT INTO policy.document ("
        "actor_type, actor_id, actor_name, reason, document, document_sha256, "
        "toggles_on, admins_local_only, password_max_age_days, "
        "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
        "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
        "manager_min_aal, admin_min_aal, audit_keep_days, auditor_min_aal, "
        "sso_mfa_contexts, step_up_directory_exempt, step_up_service_accounts_exempt, "
        "service_accounts_delegated_max_days"
        ") VALUES ("
        "'restore', 'restore', 'restore', 'restore: live policy carried', "
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s"
        ") RETURNING version",
        (
            live_doc["document"],
            live_doc["document_sha256"],
            live_doc["toggles_on"],
            live_doc["admins_local_only"],
            live_doc["password_max_age_days"],
            live_doc["browser_idle_s"],
            live_doc["browser_abs_s"],
            live_doc["client_sliding_s"],
            live_doc["client_abs_s"],
            live_doc["sso_client_sliding_s"],
            live_doc["sso_client_abs_s"],
            live_doc["max_sessions_per_user"],
            live_doc["manager_min_aal"],
            live_doc["admin_min_aal"],
            live_doc["audit_keep_days"],
            live_doc.get("auditor_min_aal", 1),
            list(live_doc.get("sso_mfa_contexts") or []),
            bool(live_doc.get("step_up_directory_exempt", False)),
            bool(live_doc.get("step_up_service_accounts_exempt", True)),
            int(live_doc.get("service_accounts_delegated_max_days", 90)),
        ),
    )
    carried_ver = int(cur.fetchone()[0])

    for ss in pol.get("source_settings") or []:
        cur.execute(
            "INSERT INTO policy.source_setting (version, source, issuer, jit, default_role) "
            "VALUES (%s, %s, %s, %s, %s)",
            (carried_ver, ss["source"], ss["issuer"], ss["jit"], ss["default_role"]),
        )
    for gr in pol.get("group_rules") or []:
        cur.execute(
            "INSERT INTO policy.group_rule (version, source, kind, ord, group_exact, role_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (carried_ver, gr["source"], gr["kind"], gr["ord"], gr["group_exact"], gr["role_id"]),
        )
    return carried_ver


def _ensure_missing_live_roles(
    cur: Any,
    live_roles: dict[str, dict[str, Any]],
    restored_roles: dict[str, dict[str, Any]],
    role_changes: list[str],
) -> None:
    """Step 4a: insert missing non-builtin live roles without grants so admin_class stays false until grants apply."""
    for rid, lr in sorted(live_roles.items()):
        if lr.get("builtin"):
            continue
        if rid not in restored_roles:
            cur.execute(
                "INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, %s)",
                (rid, lr["name"], bool(lr.get("device", False))),
            )
            role_changes.append(f"role_added:{rid}")


def _reconcile_accounts_and_credentials(
    cur: Any,
    sql: Any,
    live: dict[str, Any],
    restored_users: list[tuple[Any, ...]],
    live_users: dict[str, dict[str, Any]],
    live_roles: dict[str, dict[str, Any]],
    live_admin_role_ids: set[str],
    live_admins_local_only: bool,
    removed_accounts: list[str],
    role_changes: list[str],
    kept_live_keys: list[str],
) -> None:
    """Step 4b (strict never-wider): delete accounts absent live or violating admins_local_only, then carry live
    identity/active/role and replace credentials with the live set."""
    live_creds_by_user: dict[str, list[dict[str, Any]]] = {}
    for c in live.get("credentials") or []:
        live_creds_by_user.setdefault(c["user_id"], []).append(c)

    live_secrets_by_cred: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for _ctype, st_table, rows in live.get("credential_secrets") or []:
        for r in rows:
            cid = r.get("credential_id")
            if cid:
                live_secrets_by_cred.setdefault(str(cid), []).append((st_table, r))

    # Security invariant: deletions run first so a carried username/subject never collides with a deleted account's.
    kept_users: list[tuple[str, Any, Any, Any, Any, dict[str, Any]]] = []
    for uid, uname, src, r_active, r_role in restored_users:
        uid_s = str(uid)
        lu = live_users.get(uid_s)
        if (
            lu is None
            or lu["role_id"] not in live_roles
            or (live_admins_local_only and str(src) != "local" and str(lu["role_id"]) in live_admin_role_ids)
        ):
            cur.execute("DELETE FROM identity.app_user WHERE id = %s", (uid_s,))
            removed_accounts.append(str(uname))
            continue
        kept_users.append((uid_s, uname, src, r_active, r_role, lu))

    for uid_s, uname, _src, r_active, r_role, lu in kept_users:
        if all(k in lu for k in _LIVE_USER_COLS):
            cur.execute(
                "UPDATE identity.app_user "
                "SET username = %s, source = %s, issuer = %s, subject = %s, "
                "must_change_password = %s, webauthn_handle = %s, scim_managed = %s "
                "WHERE id = %s AND (username, source, issuer, subject, must_change_password, webauthn_handle, "
                "scim_managed) IS DISTINCT FROM (%s, %s, %s, %s, %s, %s::bytea, %s)",
                (
                    lu["username"], lu["source"], lu["issuer"], lu["subject"],
                    bool(lu["must_change_password"]), lu["webauthn_handle"], bool(lu["scim_managed"]), uid_s,
                    lu["username"], lu["source"], lu["issuer"], lu["subject"],
                    bool(lu["must_change_password"]), lu["webauthn_handle"], bool(lu["scim_managed"]),
                ),
            )
            if cur.rowcount:
                kept_live_keys.append(f"account_carried:{lu['username']}")

        new_active = bool(r_active) and bool(lu["active"])
        new_role = str(lu["role_id"])
        if new_active != bool(r_active) or new_role != str(r_role):
            cur.execute(
                "UPDATE identity.app_user "
                "SET active = %s, role_id = %s, "
                "disabled_at = CASE WHEN NOT %s AND disabled_at IS NULL THEN coalesce(%s, now()) ELSE disabled_at END, "
                "disabled_by = CASE WHEN NOT %s AND disabled_by = '' THEN %s ELSE disabled_by END, "
                "updated_at = now() "
                "WHERE id = %s",
                (
                    new_active,
                    new_role,
                    new_active,
                    lu.get("disabled_at"),
                    new_active,
                    str(lu.get("disabled_by") or "restore"),
                    uid_s,
                ),
            )
            if new_role != str(r_role):
                role_changes.append(f"{uname}:{r_role}->{new_role}")
            if not new_active and bool(r_active):
                removed_accounts.append(f"disabled:{uname}")

        # Replace restored credentials for accounts in both with the live credential set; a set that differs
        # is what --allow-wider would bring back, so it is listed.
        if _restored_credentials_canon(cur, uid_s, live) != _live_credentials_canon(
            live_creds_by_user.get(uid_s, []), live_secrets_by_cred
        ):
            kept_live_keys.append(f"credentials_carried:{lu.get('username', uname)}")
        cur.execute("DELETE FROM identity.credential WHERE user_id = %s", (uid_s,))
        for c in live_creds_by_user.get(uid_s, []):
            cur.execute(
                "INSERT INTO identity.credential "
                "(id, user_id, type, state, name, created_at, changed_at, last_used_at, expires_at, written_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    c["id"],
                    c["user_id"],
                    c["type"],
                    c["state"],
                    c["name"],
                    c["created_at"],
                    c["changed_at"],
                    c["last_used_at"],
                    c["expires_at"],
                    c["written_by"],
                ),
            )
            for st_table, srow in live_secrets_by_cred.get(str(c["id"]), []):
                if "." not in st_table:
                    continue
                st_sch, st_tbl = st_table.split(".", 1)
                col_names = list(srow.keys())
                col_vals = [srow[k] for k in col_names]
                cur.execute(
                    sql.SQL("INSERT INTO {sch}.{tbl} ({cols}) VALUES ({ph})").format(
                        sch=sql.Identifier(st_sch),
                        tbl=sql.Identifier(st_tbl),
                        cols=sql.SQL(", ").join(sql.Identifier(cn) for cn in col_names),
                        ph=sql.SQL(", ").join(sql.Placeholder() for _ in col_names),
                    ),
                    col_vals,
                )


def _reconcile_service_accounts(
    cur: Any,
    live: dict[str, Any],
    live_roles: dict[str, dict[str, Any]],
    kept_live_keys: list[str],
) -> None:
    """Step 4b (strict never-wider): keep service accounts only if present live, carrying token/CIDRs/disables."""
    live_sas = {sa["id"]: sa for sa in (live.get("service_accounts") or [])}
    live_cidrs_by_sa: dict[str, list[str]] = {}
    for row in live.get("service_account_cidrs") or []:
        live_cidrs_by_sa.setdefault(str(row["service_account_id"]), []).append(str(row["cidr"]))
    live_disables = {str(d["service_account_id"]): d for d in (live.get("service_account_disables") or [])}

    cur.execute("SELECT id FROM identity.app_user")
    restored_user_ids = {str(r[0]) for r in cur.fetchall()}
    cur.execute(
        "SELECT id, name, token_hash, role_id, owner_id, created_by, expires_at, active "
        "FROM identity.service_account ORDER BY id"
    )
    for sa_id, sa_name, r_token_hash, r_role, r_owner, r_created_by, r_expires, r_active in cur.fetchall():
        sa_id_s = str(sa_id)
        lsa = live_sas.get(sa_id_s)
        if lsa is None or str(lsa["role_id"]) not in live_roles:
            cur.execute(
                "DELETE FROM production.gateway_client_binding WHERE service_account_id = %s",
                (sa_id_s,),
            )
            cur.execute("DELETE FROM identity.service_account WHERE id = %s", (sa_id_s,))
            kept_live_keys.append(f"removed_sa:{sa_name}")
            continue
        if _to_bytes(r_token_hash) != _to_bytes(lsa["token_hash"]):
            kept_live_keys.append(f"sa_key_carried:{sa_name}")
        cur.execute(
            "SELECT cidr::text FROM identity.service_account_cidr WHERE service_account_id = %s",
            (sa_id_s,),
        )
        if sorted(str(r[0]) for r in cur.fetchall()) != sorted(live_cidrs_by_sa.get(sa_id_s, [])):
            kept_live_keys.append(f"sa_cidrs_carried:{sa_name}")
        live_active = bool(lsa["active"]) and sa_id_s not in live_disables
        if bool(r_active) and not live_active:
            kept_live_keys.append(f"sa_disabled_carried:{sa_name}")
        if _canon(r_expires) != _canon(lsa["expires_at"]):
            kept_live_keys.append(f"sa_expiry_carried:{sa_name}")
        if str(r_role) != str(lsa["role_id"]):
            kept_live_keys.append(f"sa_role_carried:{sa_name}:{r_role}->{lsa['role_id']}")
        live_owner = str(lsa["owner_id"]) if lsa.get("owner_id") is not None else None
        live_created_by = str(lsa.get("created_by") or r_created_by)
        if (str(r_owner) if r_owner is not None else None) != live_owner or str(r_created_by) != live_created_by:
            kept_live_keys.append(f"sa_owner_carried:{sa_name}")
        sa_active = bool(lsa["active"])
        if live_owner is not None and live_owner not in restored_user_ids:
            # Security invariant: never leave an ownerless service-account key enabled when its owner is gone.
            live_owner, sa_active = None, False
            kept_live_keys.append(f"sa_owner_missing:{sa_name}")
        cur.execute(
            "UPDATE identity.service_account "
            "SET token_hash = %s, role_id = %s, expires_at = %s, active = %s, owner_id = %s, created_by = %s "
            "WHERE id = %s",
            (lsa["token_hash"], lsa["role_id"], lsa["expires_at"], sa_active, live_owner, live_created_by, sa_id_s),
        )
        cur.execute("DELETE FROM identity.service_account_cidr WHERE service_account_id = %s", (sa_id_s,))
        for cidr in live_cidrs_by_sa.get(sa_id_s, []):
            cur.execute(
                "INSERT INTO identity.service_account_cidr (service_account_id, cidr) VALUES (%s, %s::cidr)",
                (sa_id_s, cidr),
            )
        ld = live_disables.get(sa_id_s)
        if ld is not None:
            cur.execute(
                "INSERT INTO identity.service_account_disable (service_account_id, reason, at, written_by) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (service_account_id) DO NOTHING",
                (sa_id_s, ld["reason"], ld["at"], ld["written_by"]),
            )
        kept_live_keys.append(f"sa:{sa_id_s}")


def _enforce_allow_wider_account_guards(
    cur: Any,
    restored_users: list[tuple[Any, ...]],
    live_users: dict[str, dict[str, Any]],
    live_roles: dict[str, dict[str, Any]],
    live_admin_role_ids: set[str],
    live_admins_local_only: bool,
    removed_accounts: list[str],
    role_changes: list[str],
) -> None:
    """--allow-wider still enforces that no account keeps a role missing from live roles,
    and when live admins_local_only=true, never leaves or resurrects a non-local admin."""
    for uid, uname, src, _r_active, r_role in restored_users:
        uid_s = str(uid)
        r_role_s = str(r_role)
        if r_role_s not in live_roles:
            cur.execute("DELETE FROM identity.app_user WHERE id = %s", (uid_s,))
            removed_accounts.append(str(uname))
            continue
        if live_admins_local_only and str(src) != "local" and r_role_s in live_admin_role_ids:
            lu = live_users.get(uid_s)
            if lu is not None and str(lu["role_id"]) in live_roles and str(lu["role_id"]) not in live_admin_role_ids:
                demoted_role = str(lu["role_id"])
                cur.execute(
                    "UPDATE identity.app_user SET role_id = %s, updated_at = now() WHERE id = %s",
                    (demoted_role, uid_s),
                )
                role_changes.append(f"{uname}:{r_role_s}->{demoted_role}")
            else:
                cur.execute("DELETE FROM identity.app_user WHERE id = %s", (uid_s,))
                removed_accounts.append(str(uname))


def _carry_scim_token(cur: Any, live: dict[str, Any], kept_live_keys: list[str]) -> None:
    """Carry the live SCIM token hash (or none), even with --allow-wider."""
    cur.execute("DELETE FROM federation.scim_token")
    live_scim = live.get("scim_token")
    if live_scim is not None:
        cur.execute(
            "INSERT INTO federation.scim_token (singleton, token_hash, created_at) VALUES (true, %s, %s)",
            (live_scim["token_hash"], live_scim["created_at"]),
        )
        kept_live_keys.append("scim_token")


def _reconcile_roles_and_grants(
    cur: Any,
    pol: dict[str, Any],
    carried_ver: int | None,
    live_roles: dict[str, dict[str, Any]],
    live_grants_by_role: dict[str, set[tuple[str, str, int]]],
    restored_roles: dict[str, dict[str, Any]],
    restored_grants_by_role: dict[str, set[tuple[str, str, int]]],
    role_changes: list[str],
) -> None:
    """Step 4c: carry live role metadata and grants (leaving built-in rows untouched),
    insert carried policy.device_role rows, and remove obsolete unreferenced non-builtin roles."""
    for rid, lr in sorted(live_roles.items()):
        if lr.get("builtin"):
            continue
        existing = restored_roles.get(rid)
        if existing is not None and not existing["builtin"] and (
            existing["name"] != lr["name"] or existing["device"] != bool(lr.get("device", False))
        ):
            cur.execute(
                "UPDATE policy.role SET name = %s, device = %s, updated_at = now() "
                "WHERE id = %s AND NOT builtin",
                (lr["name"], bool(lr.get("device", False)), rid),
            )
            role_changes.append(f"role_updated:{rid}")

        want_grants = live_grants_by_role.get(rid, set())
        have_grants = restored_grants_by_role.get(rid, set())
        if want_grants != have_grants:
            cur.execute("DELETE FROM policy.role_grant WHERE role_id = %s", (rid,))
            for scope, name, level in sorted(want_grants):
                cur.execute(
                    "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, %s, %s, %s)",
                    (rid, scope, name, level),
                )
            role_changes.append(f"role_grants_carried:{rid}")

    if carried_ver is not None:
        for dr in pol.get("device_roles") or []:
            cur.execute(
                "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)",
                (carried_ver, dr["kind"], dr["role_id"]),
            )

    for rid, info in sorted(restored_roles.items()):
        if info["builtin"] or rid in live_roles:
            continue
        cur.execute("DELETE FROM policy.role_grant WHERE role_id = %s", (rid,))
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM policy.device_role WHERE role_id = %s) "
            "OR EXISTS (SELECT 1 FROM identity.service_account WHERE role_id = %s) "
            "OR EXISTS (SELECT 1 FROM identity.app_user WHERE role_id = %s)",
            (rid, rid, rid),
        )
        in_use = bool(cur.fetchone()[0])
        if not in_use:
            cur.execute("DELETE FROM policy.role WHERE id = %s AND NOT builtin", (rid,))
        role_changes.append(f"role_removed:{rid}")


def _apply_never_wider(
    cur: Any,
    live: dict[str, Any],
    *,
    allow_wider: bool,
) -> tuple[list[str], list[str], list[str], bool]:
    """Apply step 4 never-wider rules in strict order:

    1. Insert any missing non-builtin live ``policy.role`` rows (no grants yet so
       ``admin_class`` stays false) so account updates have valid FK targets.
    2. When live ``admins_local_only`` is false, carry the live policy document first;
       otherwise reconcile/demote/remove accounts BEFORE inserting the live policy
       document or updating role grants so ``admins_local_only_role_guard`` never aborts
       and ``--allow-wider`` never resurrects a non-local admin.
    3. Reconcile role grants and insert ``policy.device_role`` rows for the carried
       policy version, then remove obsolete unreferenced non-builtin roles.
    """
    _psycopg_mod, sql, _ts = _psycopg()
    removed_accounts: list[str] = []
    role_changes: list[str] = []
    kept_live_keys: list[str] = []
    policy_carried = False

    pol = live.get("policy") or {}
    live_doc = pol.get("document")
    live_admins_local_only = bool(live_doc["admins_local_only"]) if live_doc is not None else False
    carried_ver: int | None = None

    live_roles = {r["id"]: r for r in (live.get("roles") or [])}
    live_admin_role_ids = {rid for rid, r in live_roles.items() if bool(r.get("admin_class"))}
    live_grants_by_role: dict[str, set[tuple[str, str, int]]] = {rid: set() for rid in live_roles}
    for g in live.get("role_grants") or []:
        live_grants_by_role.setdefault(g["role_id"], set()).add((g["scope"], g["name"], int(g["level"])))

    cur.execute("SELECT id, name, builtin, device FROM policy.role")
    restored_roles = {str(r[0]): {"name": str(r[1]), "builtin": bool(r[2]), "device": bool(r[3])} for r in cur.fetchall()}

    cur.execute("SELECT role_id, scope, name, level FROM policy.role_grant")
    restored_grants_by_role: dict[str, set[tuple[str, str, int]]] = {}
    for rid, scope, name, level in cur.fetchall():
        restored_grants_by_role.setdefault(str(rid), set()).add((str(scope), str(name), int(level)))

    _ensure_missing_live_roles(cur, live_roles, restored_roles, role_changes)

    if not live_admins_local_only and live_doc is not None:
        carried_ver = _insert_live_policy_doc(cur, pol, live_doc)
        policy_carried = True

    live_users = {u["id"]: u for u in (live.get("users") or [])}
    cur.execute("SELECT id, username, source, active, role_id FROM identity.app_user ORDER BY id")
    restored_users = cur.fetchall()

    if not allow_wider:
        _reconcile_accounts_and_credentials(
            cur, sql, live, restored_users, live_users, live_roles, live_admin_role_ids,
            live_admins_local_only, removed_accounts, role_changes, kept_live_keys,
        )
        _reconcile_service_accounts(cur, live, live_roles, kept_live_keys)
    else:
        _enforce_allow_wider_account_guards(
            cur, restored_users, live_users, live_roles, live_admin_role_ids,
            live_admins_local_only, removed_accounts, role_changes,
        )

    _carry_scim_token(cur, live, kept_live_keys)

    if live_admins_local_only and live_doc is not None and carried_ver is None:
        carried_ver = _insert_live_policy_doc(cur, pol, live_doc)
        policy_carried = True

    _reconcile_roles_and_grants(
        cur, pol, carried_ver, live_roles, live_grants_by_role,
        restored_roles, restored_grants_by_role, role_changes,
    )

    kept_live_keys.extend(_reconcile_production_gateway_and_automation(cur, live, disaster=False))

    return removed_accounts, role_changes, kept_live_keys, policy_carried


def _table_exists(cur: Any, schema: str, table: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{schema}.{table}",))
    return bool(cur.fetchone()[0])


def _column_exists(cur: Any, schema: str, table: str, column: str) -> bool:
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) "
        "AND attname = %s AND NOT attisdropped)",
        (f"{schema}.{table}", column),
    )
    return bool(cur.fetchone()[0])


def _intersect_wildcard_allowlist(dump_vals: Any, live_vals: Any) -> tuple[list[str], bool]:
    """Intersect two allowlists where ``[]`` means unrestricted wildcard.

    Returns ``(result, disjoint)``. When both lists are non-empty and their
    intersection is empty, ``disjoint`` is ``True`` so the caller revokes the
    binding rather than emitting ``[]`` (which would widen to wildcard).
    """
    dump_list = [str(x) for x in (dump_vals or [])]
    live_list = [str(x) for x in (live_vals or [])]
    if not dump_list and not live_list:
        return [], False
    if not dump_list:
        return live_list, False
    if not live_list:
        return dump_list, False
    live_set = set(live_list)
    inter = [x for x in dump_list if x in live_set]
    if not inter:
        return [], True
    return inter, False


def _reconcile_production_gateway_and_automation(
    cur: Any,
    live: dict[str, Any],
    *,
    disaster: bool,
) -> list[str]:
    """Enforce Stage 3 (gateway) and Stage 5 (automation) never-wider invariants on restore."""
    changes: list[str] = []

    if _table_exists(cur, "production", "gateway_endpoint"):
        if _column_exists(cur, "production", "gateway_endpoint", "native_enabled"):
            cur.execute(
                "UPDATE production.gateway_endpoint "
                "SET enabled = false, native_enabled = false, binding_digest = NULL, revision = revision + 1 "
                "WHERE enabled OR native_enabled OR binding_digest IS NOT NULL"
            )
        else:
            cur.execute(
                "UPDATE production.gateway_endpoint "
                "SET enabled = false, binding_digest = NULL, revision = revision + 1 "
                "WHERE enabled OR binding_digest IS NOT NULL"
            )
        if cur.rowcount:
            changes.append("gateway_endpoint_disabled")

    if _table_exists(cur, "production", "gateway_media_ticket"):
        cur.execute("DELETE FROM production.gateway_media_ticket")
        if cur.rowcount:
            changes.append("gateway_media_tickets_cleared")

    if _table_exists(cur, "production", "gateway_client_binding"):
        if disaster:
            cur.execute(
                "UPDATE production.gateway_client_binding "
                "SET enabled = false, revoked_at = COALESCE(revoked_at, clock_timestamp()), revision = revision + 1 "
                "WHERE enabled OR revoked_at IS NULL"
            )
            if cur.rowcount:
                changes.append("gateway_client_bindings_revoked")
        else:
            cur.execute(
                "UPDATE production.gateway_client_binding b "
                "SET enabled = false, revoked_at = COALESCE(b.revoked_at, clock_timestamp()), revision = b.revision + 1 "
                "FROM identity.service_account sa "
                "WHERE b.service_account_id = sa.id "
                "AND (NOT sa.active OR EXISTS ("
                "  SELECT 1 FROM identity.service_account_disable d WHERE d.service_account_id = sa.id"
                ")) AND (b.enabled OR b.revoked_at IS NULL)"
            )
            if cur.rowcount:
                changes.append("gateway_client_bindings_disabled_sa")
            if "gateway_client_bindings" in live:
                live_bindings = {
                    str(b["service_account_id"]): b for b in (live.get("gateway_client_bindings") or [])
                }
                cur.execute(
                    "SELECT service_account_id, allowed_endpoints, allowed_projects, allowed_profiles, "
                    "allowed_operations, require_mtls, max_requests_per_min, enabled, revoked_at "
                    "FROM production.gateway_client_binding"
                )
                for sa_id, eps, projs, profs, ops, mtls, rpm, enabled, revoked_at in cur.fetchall():
                    lb = live_bindings.get(str(sa_id))
                    if lb is None or not bool(lb.get("enabled", True)) or lb.get("revoked_at") is not None:
                        if enabled or revoked_at is None:
                            cur.execute(
                                "UPDATE production.gateway_client_binding "
                                "SET enabled = false, revoked_at = COALESCE(revoked_at, %s, clock_timestamp()), "
                                "revision = revision + 1 WHERE service_account_id = %s",
                                (lb.get("revoked_at") if lb else None, sa_id),
                            )
                            changes.append(f"gateway_client_binding_revoked:{sa_id}")
                        continue
                    new_eps, eps_disjoint = _intersect_wildcard_allowlist(eps, lb.get("allowed_endpoints"))
                    new_projs, projs_disjoint = _intersect_wildcard_allowlist(projs, lb.get("allowed_projects"))
                    new_profs, profs_disjoint = _intersect_wildcard_allowlist(profs, lb.get("allowed_profiles"))
                    if eps_disjoint or projs_disjoint or profs_disjoint:
                        if enabled or revoked_at is None:
                            cur.execute(
                                "UPDATE production.gateway_client_binding "
                                "SET enabled = false, revoked_at = COALESCE(revoked_at, clock_timestamp()), "
                                "revision = revision + 1 WHERE service_account_id = %s",
                                (sa_id,),
                            )
                            changes.append(f"gateway_client_binding_revoked:{sa_id}")
                        continue
                    live_ops = {str(x) for x in (lb.get("allowed_operations") or [])}
                    new_ops = [str(x) for x in (ops or []) if str(x) in live_ops]
                    new_mtls = bool(mtls) or bool(lb.get("require_mtls", False))
                    new_rpm = min(int(rpm), int(lb.get("max_requests_per_min", rpm)))
                    if (
                        new_eps != [str(x) for x in (eps or [])]
                        or new_projs != [str(x) for x in (projs or [])]
                        or new_profs != [str(x) for x in (profs or [])]
                        or new_ops != [str(x) for x in (ops or [])]
                        or new_mtls != bool(mtls)
                        or new_rpm != int(rpm)
                    ):
                        cur.execute(
                            "UPDATE production.gateway_client_binding "
                            "SET allowed_endpoints = %s::uuid[], allowed_projects = %s::text[], "
                            "allowed_profiles = %s::text[], allowed_operations = %s::text[], "
                            "require_mtls = %s, max_requests_per_min = %s, revision = revision + 1 "
                            "WHERE service_account_id = %s",
                            (new_eps, new_projs, new_profs, new_ops, new_mtls, new_rpm, sa_id),
                        )
                        changes.append(f"gateway_client_binding_narrowed:{sa_id}")

    if not disaster and _table_exists(cur, "production", "gateway_protocol_profile"):
        if "gateway_protocol_profiles" in live:
            for lp in live.get("gateway_protocol_profiles") or []:
                if lp.get("status") == "invalidated" or lp.get("invalidated_at") is not None:
                    cur.execute(
                        "UPDATE production.gateway_protocol_profile "
                        "SET status = 'invalidated', "
                        "invalidated_reason = COALESCE(%s, invalidated_reason, 'invalidated on live host before restore'), "
                        "invalidated_at = COALESCE(%s, invalidated_at, clock_timestamp()) "
                        "WHERE profile_id = %s AND profile_revision = %s AND status = 'pass'",
                        (
                            lp.get("invalidated_reason"),
                            lp.get("invalidated_at"),
                            lp["profile_id"],
                            int(lp["profile_revision"]),
                        ),
                    )
                    if cur.rowcount:
                        changes.append(f"gateway_protocol_profile_invalidated:{lp['profile_id']}@{lp['profile_revision']}")

    latch_disarmed = _table_exists(cur, "production", "automation_latch")
    if latch_disarmed:
        cur.execute(
            "UPDATE production.automation_latch "
            "SET armed = false, active_grant_id = NULL, latch_generation = latch_generation + 1, "
            "disarmed_at = COALESCE(disarmed_at, clock_timestamp()), "
            "disarm_reason = COALESCE(disarm_reason, 'restore: latch disarmed') "
            "WHERE armed OR active_grant_id IS NOT NULL"
        )
        if cur.rowcount:
            changes.append("automation_latches_disarmed")

    if _table_exists(cur, "production", "automation_grant"):
        if not disaster and "automation_grants" in live:
            for lg in live.get("automation_grants") or []:
                if lg.get("revoked_at") is not None:
                    cur.execute(
                        "UPDATE production.automation_grant "
                        "SET revoked_at = COALESCE(%s, clock_timestamp()), "
                        "revoked_by = COALESCE(%s, 'restore'), "
                        "revoke_reason = COALESCE(%s, 'restore: live revocation carried') "
                        "WHERE grant_id = %s AND revoked_at IS NULL",
                        (
                            lg.get("revoked_at"),
                            lg.get("revoked_by") or None,
                            lg.get("revoke_reason") or None,
                            lg["grant_id"],
                        ),
                    )
                    if cur.rowcount:
                        changes.append(f"automation_grant_revoked:{lg['grant_id']}")
        if latch_disarmed or disaster:
            reason = "disaster restore: grant revoked" if disaster else "restore: latch disarmed, grant revoked"
            cur.execute(
                "UPDATE production.automation_grant "
                "SET revoked_at = clock_timestamp(), revoked_by = 'restore', "
                "revoke_reason = %s "
                "WHERE revoked_at IS NULL",
                (reason,),
            )
            if cur.rowcount:
                changes.append("automation_grants_revoked")

    return changes


def _apply_disaster_invalidation(cur: Any) -> list[str]:
    """Disaster mode (§11.5): invalidate all service-account keys and the SCIM token."""
    invalidated: list[str] = []
    cur.execute("SELECT id FROM identity.service_account ORDER BY id")
    sa_ids = [str(r[0]) for r in cur.fetchall()]
    if sa_ids:
        cur.execute("UPDATE identity.service_account SET active = false")
        for sa_id in sa_ids:
            cur.execute(
                "INSERT INTO identity.service_account_disable (service_account_id, reason) "
                "VALUES (%s, 'disaster restore: key invalidated') "
                "ON CONFLICT (service_account_id) DO NOTHING",
                (sa_id,),
            )
            invalidated.append(f"sa_invalidated:{sa_id}")
    cur.execute("DELETE FROM federation.scim_token RETURNING singleton")
    if cur.fetchone() is not None:
        invalidated.append("scim_token_invalidated")
    invalidated.extend(_reconcile_production_gateway_and_automation(cur, {}, disaster=True))
    return invalidated


def _write_fresh_ctx_key(cur: Any) -> None:
    """Write a brand-new RFC 2104 HMAC-SHA256 pad key pair to ``ctx.key``."""
    raw = secrets.token_bytes(32)
    padded = raw + b"\x00" * 32
    ikey = bytes(b ^ 0x36 for b in padded)
    okey = bytes(b ^ 0x5c for b in padded)
    cur.execute(
        "INSERT INTO ctx.key (singleton, ikey, okey, created_at) "
        "VALUES (true, %s, %s, now()) "
        "ON CONFLICT (singleton) DO UPDATE "
        "SET ikey = EXCLUDED.ikey, okey = EXCLUDED.okey, created_at = EXCLUDED.created_at",
        (ikey, okey),
    )


_NO_ADMIN_LEFT = (
    "the restore would leave no active built-in administrator who can sign in under the live policy; nothing was "
    "changed (restore with --disaster to keep the dump's accounts as they are)"
)
_NO_ADMIN_LEFT_RESUMED = (
    "the restore would leave no active built-in administrator who can sign in under the live policy, so this resumed "
    "restore stopped before loading the dump again: the database stays as the earlier attempt left it and the store "
    "stays closed; --abandon puts the pre-restore state back"
)
_NO_ADMIN_LEFT_STEP_4 = (
    "the restore would leave no active built-in administrator who can sign in under the live policy; step 4 was "
    "rolled back and the store stays closed, with the restore left at its loaded step: --abandon puts the "
    "pre-restore database back, or restore with --disaster to keep the dump's accounts as they are"
)
_NO_ADMIN_LEFT_ZIP = (
    "this backup's Enterprise database would leave no active built-in administrator who can sign in under this "
    "Hub's policy (root can restore that database alone on the Hub itself: "
    "sudo spoolwarden enterprise db restore ZIP --disaster, then sudo spoolwarden restore ZIP)"
)
_EMPTY_LIVE_REFUSAL = (  # Instructions before a fresh restore replaces any data.
    "the live Enterprise database has no users or service accounts, while the dump has some; "
    "choose the recovery mode explicitly. Verify this is the intended fresh Enterprise host, "
    "then run sudo spoolwarden enterprise db restore DUMP --disaster. Nothing was changed."
)
_EMPTY_LIVE_BOUND = (  # the same on a Hub on PostgreSQL, where `enterprise db restore` is refused
    "the live Enterprise database has no users or service accounts, while the dump has some; "
    "choose the recovery mode explicitly. Verify this is the intended fresh Enterprise host, "
    "then run sudo spoolwarden restore FILE --disaster. Nothing was changed."
)
_EMPTY_LIVE_RESUMED = (  # Tell the operator how to end the prior attempt before a fresh restore.
    "the saved live state has no users or service accounts, while the dump has some; "
    "choose the recovery mode explicitly. Use --abandon first. If this is the intended fresh "
    "Enterprise host, then run sudo spoolwarden enterprise db restore DUMP --disaster."
)


_MISSING_LIVE_REFUSAL = (  # The same way on for a live database whose tables or policy are gone.
    "the live Enterprise database is not initialised or has no policy, so who can sign in cannot be read from it; "
    "choose the recovery mode explicitly: sudo spoolwarden enterprise db restore DUMP --disaster. Nothing was changed."
)


def missing_live_backup_refusal(named: str) -> str:
    """`_MISSING_LIVE_REFUSAL` for a backup file, `named` as it is typed on the command line."""
    return ("the live Enterprise database is not initialised or has no policy, so who can sign in cannot be read from "
            "it; choose the recovery mode explicitly. Verify this is the intended Hub, then run sudo spoolwarden "
            f"enterprise db restore {named} --disaster and after it sudo spoolwarden restore {named}")


def empty_live_backup_refusal(named: str) -> str:
    """`_EMPTY_LIVE_REFUSAL` for a backup zip, `named` as it is typed on the command line."""
    return ("the live Enterprise database has no users or service accounts, while the backup has some; "
            "choose the recovery mode explicitly. Verify this is the intended fresh Enterprise host, "
            f"then run sudo spoolwarden enterprise db restore {named} --disaster and after it "
            f"sudo spoolwarden restore {named}")


_COPY_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _live_toggles(live: dict[str, Any]) -> dict[str, bool]:
    """The live policy's toggles (the policy a same-host restore carries), as `policy.admin_login_path_exists`
    reads them."""
    doc = (live.get("policy") or {}).get("document") or {}
    toggles = {str(name): True for name in (doc.get("toggles_on") or [])}
    toggles["admins_local_only"] = bool(doc.get("admins_local_only"))
    return toggles


def _takes_admin_sign_in_to_zero(live: dict[str, Any], accounts: list[dict[str, Any]]) -> bool:
    """The last-administrator rule (`policy.takes_admin_sign_in_to_zero`, the one predicate): the live accounts had
    an active built-in administrator who can sign in under the live policy, and `accounts` (`id`, `source`,
    `active`, `role`), what the restore leaves, have none. A live database with none is not blocked."""
    from ... import policy

    toggles = _live_toggles(live)
    before = [
        {"id": str(u.get("id") or ""), "source": str(u.get("source") or ""), "active": bool(u.get("active")),
         "role": str(u.get("role_id") or "")}
        for u in (live.get("users") or [])
    ]
    return policy.takes_admin_sign_in_to_zero(toggles, before, toggles, accounts)


def _copy_text_field(raw: bytes) -> str | None:
    """One field of a COPY text row: NULL is a backslash and N; other backslash escapes as COPY writes them."""
    if raw == b"\\N":
        return None
    text = raw.decode("utf-8")
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append(_COPY_ESCAPES.get(text[i + 1], text[i + 1]))
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _dump_principals(
    pg_restore_bin: Path, dump_path: Path, list_path: Path, tables: set[tuple[str, str]]
) -> tuple[list[dict[str, Any]], bool]:
    """Read the dump's user account fields and the presence of service accounts without loading the dump."""
    accounts: list[dict[str, Any]] = []
    cols: list[str] | None = None
    service_table = False
    has_service_accounts = False
    for kind, a, b in _restore_script_events(pg_restore_bin, dump_path, list_path, tables):
        if kind == "copy":
            cols = list(b) if a == ("identity", "app_user") else None
            service_table = a == ("identity", "service_account")
        elif kind == "row" and cols is not None:
            row = dict(zip(cols, (_copy_text_field(f) for f in a[:-1].split(b"\t"))))
            accounts.append({
                "id": str(row.get("id") or ""),
                "source": str(row.get("source") or ""),
                "active": row.get("active") == "t",
                "role_id": str(row.get("role_id") or ""),
            })
        elif kind == "row" and service_table:
            has_service_accounts = True
        elif kind == "end":
            cols = None
            service_table = False
    return accounts, has_service_accounts


def _empty_live_needs_disaster(
    live: dict[str, Any], dump_accounts: list[dict[str, Any]], has_service_accounts: bool
) -> bool:
    """A principal-bearing dump needs explicit disaster mode when none exist on the target."""
    return (
        not live.get("users") and not live.get("service_accounts")
        and bool(dump_accounts or has_service_accounts)
    )


def _accounts_after_never_wider(
    dump_accounts: list[dict[str, Any]], live: dict[str, Any], *, allow_wider: bool
) -> list[dict[str, Any]]:
    """The accounts `_apply_never_wider`'s account rules leave of `dump_accounts` (`id`, `source`, `active`,
    `role`), worked out before step 2 changes anything; step 4 works it out again on the same inputs (the dump's
    accounts and the live state saved before step 2, which the closed store cannot change in between)."""
    live_roles = {str(r["id"]): r for r in (live.get("roles") or [])}
    live_admin_role_ids = {rid for rid, r in live_roles.items() if bool(r.get("admin_class"))}
    live_users = {str(u["id"]): u for u in (live.get("users") or [])}
    live_doc = (live.get("policy") or {}).get("document")
    live_admins_local_only = bool(live_doc["admins_local_only"]) if live_doc is not None else False
    out: list[dict[str, Any]] = []
    for d in dump_accounts:
        lu = live_users.get(d["id"])
        non_local = d["source"] != "local"
        if not allow_wider:
            if (lu is None or str(lu["role_id"]) not in live_roles
                    or (live_admins_local_only and non_local and str(lu["role_id"]) in live_admin_role_ids)):
                continue
            out.append({"id": d["id"], "source": str(lu.get("source") or d["source"]),
                        "active": bool(d["active"]) and bool(lu["active"]), "role": str(lu["role_id"])})
            continue
        role = d["role_id"]
        if role not in live_roles:
            continue
        if live_admins_local_only and non_local and role in live_admin_role_ids:
            if lu is None or str(lu["role_id"]) not in live_roles or str(lu["role_id"]) in live_admin_role_ids:
                continue
            role = str(lu["role_id"])
        out.append({"id": d["id"], "source": d["source"], "active": bool(d["active"]), "role": role})
    return out


def _refuse_preflight(
    marker_path: Path, work_dir: Path, dump_sha256: str, reason: str, *, resumed: bool
) -> None:
    """Before step 2: the restore is refused. A fresh one changed nothing and leaves no marker and no work files
    behind, as a refused dump does; a resumed one keeps its marker and work files, so --abandon can end it."""
    from .steps import _record_refused_restore, _remove_work_dir

    if not resumed:
        try:
            _unlink_path(marker_path)
        except OSError:
            pass
        _remove_work_dir(work_dir)
    _record_refused_restore(reason, dump_sha256)
    raise StoreError(reason)


def last_admin_refusal(dump_path: Path, *, conninfo_str: str | None = None) -> str:
    """Explain a principal-loss refusal before the zip restore swaps any files, or return an empty string.

    Reads the live state and the dump only (scratch beside the dump, removed again).
    A check that cannot decide raises, after recording the refusal as a security event (the caller refuses).
    """
    from .steps import _call_capture_live_state, _record_refused_restore, _remove_work_dir

    try:
        t_conninfo = conninfo_str if conninfo_str is not None else _build_conninfo_for_role("owner")[0]
        scratch = Path(tempfile.mkdtemp(prefix=".last-admin-", dir=str(Path(dump_path).parent)))
        try:
            live_xml = scratch / "live.xml"
            _call_capture_live_state(t_conninfo, live_xml)
            live = _read_live_state(live_xml)
            pg_restore_bin = find_pg_binary("pg_restore")
            list_path, tables = _prepare_restore_load(pg_restore_bin, Path(dump_path), scratch)
            accounts, has_service_accounts = _dump_principals(pg_restore_bin, Path(dump_path), list_path, tables)
            if _empty_live_needs_disaster(live, accounts, has_service_accounts):
                return _EMPTY_LIVE_REFUSAL
            left = _accounts_after_never_wider(accounts, live, allow_wider=False)
            return _NO_ADMIN_LEFT_ZIP if _takes_admin_sign_in_to_zero(live, left) else ""
        finally:
            _remove_work_dir(scratch)
    except LiveNotInitialised:
        _record_refused_restore("the live Enterprise database is not initialised or has no policy; nothing was changed",
                                _sha256_file(Path(dump_path)))
        return _MISSING_LIVE_REFUSAL
    except Exception as exc:
        try:
            sha = _sha256_file(Path(dump_path))
        except OSError:
            sha = ""
        _record_refused_restore(
            f"the backup's database could not be checked against this Hub first ({type(exc).__name__}); "
            "nothing was changed",
            sha,
        )
        raise
