"""Proving tests for PostgreSQL context functions, per-request validity, RLS, and renderer."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.store import render


def _sha256(val: bytes | str) -> bytes:
    raw = val.encode("utf-8") if isinstance(val, str) else val
    return hashlib.sha256(raw).digest()


def _seed_policy(
    cur,
    *,
    toggles_on: list[str] | None = None,
    admins_local_only: bool = False,
    password_max_age_days: int = 0,
    manager_min_aal: int = 1,
    admin_min_aal: int = 1,
    device_roles: dict[str, str] | None = None,
) -> int:
    doc = "<enterprise version='1'/>"
    cur.execute(
        "INSERT INTO policy.document ("
        "  actor_type, actor_id, actor_name, reason, document, document_sha256, "
        "  toggles_on, admins_local_only, password_max_age_days, "
        "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
        "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
        "  manager_min_aal, admin_min_aal, audit_keep_days"
        ") VALUES ("
        "  'cli', 'root', 'root', 'test', %s, %s, "
        "  %s, %s, %s, "
        "  1800, 28800, 86400, 604800, "
        "  86400, 604800, 10, "
        "  %s, %s, 400"
        ") RETURNING version",
        (
            doc,
            _sha256(doc),
            list(toggles_on or []),
            admins_local_only,
            password_max_age_days,
            manager_min_aal,
            admin_min_aal,
        ),
    )
    ver = cur.fetchone()[0]
    for kind, role_id in (device_roles or {}).items():
        cur.execute(
            "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)",
            (ver, kind, role_id),
        )
    return int(ver)


def _seed_role(
    cur,
    role_id: str,
    name: str,
    *,
    sections: dict[str, int] | None = None,
    functions: dict[str, int] | None = None,
    device: bool = False,
) -> None:
    cur.execute(
        "INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (role_id, name, device),
    )
    for sec, lvl in (sections or {}).items():
        cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) "
            "VALUES (%s, 'section', %s, %s) "
            "ON CONFLICT (role_id, scope, name) DO UPDATE SET level = EXCLUDED.level",
            (role_id, sec, lvl),
        )
    for fn, lvl in (functions or {}).items():
        cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) "
            "VALUES (%s, 'function', %s, %s) "
            "ON CONFLICT (role_id, scope, name) DO UPDATE SET level = EXCLUDED.level",
            (role_id, fn, lvl),
        )


def _seed_user(
    cur,
    *,
    username: str,
    role_id: str,
    source: str = "local",
    issuer: str | None = None,
    subject: str | None = None,
    active: bool = True,
    must_change_password: bool = False,
) -> str:
    cur.execute(
        "INSERT INTO identity.app_user ("
        "  username, display_name, email, source, issuer, subject, "
        "  role_id, active, must_change_password"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            username,
            username,
            f"{username}@example.test",
            source,
            issuer,
            subject,
            role_id,
            active,
            must_change_password,
        ),
    )
    return str(cur.fetchone()[0])


def _seed_credential(
    cur,
    user_id: str,
    cred_type: str,
    *,
    state: str = "active",
    changed_at: datetime | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=10) if state == "pending" else None
    cur.execute(
        "INSERT INTO identity.credential (user_id, type, state, changed_at, expires_at) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (user_id, cred_type, state, changed_at or now, expires_at),
    )
    return str(cur.fetchone()[0])


def _seed_session(
    cur,
    user_id: str,
    *,
    kind: str = "browser",
    auth_method: str = "local",
    amr: list[str] | None = None,
    aal: int = 1,
    phishing_resistant: bool = False,
    created_at: datetime | None = None,
    last_seen_at: datetime | None = None,
    expires_at: datetime | None = None,
    abs_expires_at: datetime | None = None,
    idle_s: int = 1800,
    sliding_s: int = 0,
) -> tuple[str, bytes]:
    now = datetime.now(timezone.utc)
    tok_hash = secrets.token_bytes(32)
    c_at = created_at or now
    ls_at = last_seen_at or now
    exp = expires_at or (now + timedelta(hours=4))
    abs_exp = abs_expires_at or (now + timedelta(hours=8))
    cur.execute(
        "INSERT INTO auth.session ("
        "  token_hash, user_id, kind, client_type, auth_method, amr, aal, "
        "  phishing_resistant, auth_time, created_at, last_seen_at, "
        "  expires_at, abs_expires_at, idle_s, sliding_s"
        ") VALUES (%s, %s, %s, 'web', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING id",
        (
            _sha256(tok_hash),   # stored as sha256 of the presented hash (session_mint), returned as presented
            user_id,
            kind,
            auth_method,
            amr or (["pwd", "otp"] if aal >= 2 else ["pwd"]),
            aal,
            phishing_resistant,
            c_at,
            c_at,
            ls_at,
            exp,
            abs_exp,
            idle_s,
            sliding_s,
        ),
    )
    return (str(cur.fetchone()[0]), tok_hash)


def _seed_seal(
    cur,
    session_id: str,
    token_hash: bytes,
    user_id: str,
    credential_ids: list[str],
    *,
    factor_count: int | None = None,
    aal: int = 2,
    last_used_at: datetime | None = None,
    expires_at: datetime | None = None,
    idle_s: int = 1800,
) -> None:
    now = datetime.now(timezone.utc)
    fc = factor_count if factor_count is not None else len(credential_ids)
    cur.execute(
        "INSERT INTO auth.session_seal ("
        "  session_id, token_hash, user_id, factor_count, aal, amr, "
        "  last_used_at, idle_s, expires_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            session_id,
            _sha256(token_hash),   # the session's stored hash
            user_id,
            fc,
            aal,
            ["pwd", "otp"] if fc >= 2 else ["hwk", "uv"],
            last_used_at or now,
            idle_s,
            expires_at or (now + timedelta(hours=4)),
        ),
    )
    for cid in credential_ids:
        cur.execute(
            "INSERT INTO auth.seal_credential (session_id, credential_id) VALUES (%s, %s)",
            (session_id, cid),
        )


# ---------------------------------------------------------------- context binding & forgery


def test_context_rejects_none_forged_cross_tx_cross_conn_cross_role_and_rotated_key(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid = _seed_user(cur, username="alice", role_id="operator")
            _, tok_hash = _seed_session(cur, uid, aal=1)

    svc_r1 = pg_role_conn("sw_service_r")
    svc_r2 = pg_role_conn("sw_service_r")
    svc_w = pg_role_conn("sw_service_w")

    # 1. No context -> fail closed
    with svc_r1.transaction():
        with svc_r1.cursor() as cur:
            cur.execute("SELECT ctx.kind(), ctx.user_id(), ctx.restricted(), ctx.is_admin()")
            assert cur.fetchone() == (None, None, True, False)
            cur.execute("SELECT count(*) FROM v_self.app_user")
            assert cur.fetchone()[0] == 0

    # 2. Valid begin_user captures raw app.ctx setting
    with svc_r1.transaction():
        with svc_r1.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_hash,))
            assert cur.fetchone() == (uid,)
            cur.execute("SELECT current_setting('app.ctx', true)")
            captured_ctx = cur.fetchone()[0]
            assert captured_ctx and captured_ctx.startswith("c1|user|")

            # Tamper a field (raise aal or set admin flag) -> rejected
            parts = captured_ctx.split("|")
            assert len(parts) == 13
            forged_admin = "|".join([*parts[:7], "1", *parts[8:]])
            cur.execute("SELECT set_config('app.ctx', %s, true)", (forged_admin,))
            cur.execute("SELECT ctx.kind(), ctx.is_admin(), ctx.restricted()")
            assert cur.fetchone() == (None, False, True)

            # Truncated / wrong version prefix -> rejected
            cur.execute("SELECT set_config('app.ctx', 'c2|user|bad', true)")
            cur.execute("SELECT ctx.kind()")
            assert cur.fetchone() == (None,)

    # 3. Replay captured context in a DIFFERENT transaction on the SAME connection -> rejected
    with svc_r1.transaction():
        with svc_r1.cursor() as cur:
            cur.execute("SELECT set_config('app.ctx', %s, true)", (captured_ctx,))
            cur.execute("SELECT ctx.kind(), ctx.user_id()")
            assert cur.fetchone() == (None, None)

    # 4. Replay captured context on a DIFFERENT connection (backend_pid mismatch) -> rejected
    with svc_r2.transaction():
        with svc_r2.cursor() as cur:
            cur.execute("SELECT set_config('app.ctx', %s, true)", (captured_ctx,))
            cur.execute("SELECT ctx.kind()")
            assert cur.fetchone() == (None,)

    # 5. Replay captured context on a DIFFERENT login role (session_user mismatch) -> rejected
    with svc_w.transaction():
        with svc_w.cursor() as cur:
            cur.execute("SELECT set_config('app.ctx', %s, true)", (captured_ctx,))
            cur.execute("SELECT ctx.kind()")
            assert cur.fetchone() == (None,)

    # 6. Rotating ctx.key immediately invalidates an active app.ctx signed by the old key
    with svc_r1.transaction():
        with svc_r1.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_hash,))
            assert cur.fetchone() == (uid,)
            with owner.transaction():
                with owner.cursor() as ocur:
                    new_k = secrets.token_bytes(32) + b"\x00" * 32
                    ocur.execute(
                        "UPDATE ctx.key SET ikey = %s, okey = %s",
                        (bytes(b ^ 0x36 for b in new_k), bytes(b ^ 0x5C for b in new_k)),
                    )
            cur.execute("SELECT ctx.kind(), ctx.user_id()")
            assert cur.fetchone() == (None, None)


# ---------------------------------------------------------------- per-request validity (ctx.begin_user)


def test_begin_user_validity_revocations_f064_and_restrictions(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    now = datetime.now(timezone.utc)

    with owner.transaction():
        with owner.cursor() as cur:
            pol_v = _seed_policy(cur, password_max_age_days=30)
            uid_ok = _seed_user(cur, username="ok_user", role_id="operator")
            _seed_credential(cur, uid_ok, "password", changed_at=now - timedelta(days=5))
            sid_ok, tok_ok = _seed_session(cur, uid_ok, aal=1)

            # Expired session, abs-expired session, idle browser session, sliding client session
            _, tok_exp = _seed_session(cur, uid_ok, expires_at=now - timedelta(seconds=5))
            _, tok_abs = _seed_session(
                cur, uid_ok,
                expires_at=now - timedelta(seconds=10),
                abs_expires_at=now - timedelta(seconds=10),
            )
            _, tok_idle = _seed_session(
                cur, uid_ok, kind="browser",
                last_seen_at=now - timedelta(seconds=1900), idle_s=1800,
            )
            _, tok_client = _seed_session(
                cur, uid_ok, kind="client",
                last_seen_at=now - timedelta(hours=2), idle_s=0, sliding_s=86400,
            )

            # Inactive user
            uid_inactive = _seed_user(cur, username="inactive_user", role_id="operator", active=False)
            _, tok_inactive = _seed_session(cur, uid_inactive)

            # Revoked user (revocation newer than session vs older than session)
            uid_rev = _seed_user(cur, username="rev_user", role_id="operator")
            _, tok_rev_old = _seed_session(cur, uid_rev, created_at=now - timedelta(minutes=10))
            _, tok_rev_new = _seed_session(cur, uid_rev, created_at=now + timedelta(seconds=30))
            cur.execute(
                "INSERT INTO auth.session_revocation (subject, at) VALUES (%s, %s)",
                (uid_rev, now),
            )

            # F-064: local user with active TOTP credential
            uid_mfa = _seed_user(cur, username="mfa_user", role_id="operator")
            _seed_credential(cur, uid_mfa, "password")
            _seed_credential(cur, uid_mfa, "totp")
            _, tok_mfa_aal1 = _seed_session(cur, uid_mfa, aal=1)
            _, tok_mfa_aal2 = _seed_session(cur, uid_mfa, aal=2)

            # Federated user at AAL 1 (no local factors)
            uid_fed = _seed_user(
                cur, username="fed_user", role_id="operator",
                source="oidc", issuer="https://idp.example", subject="sub-1",
            )
            _, tok_fed = _seed_session(cur, uid_fed, auth_method="oidc", amr=["fed"], aal=1)

            # Restricted user: must_change_password
            uid_mcp = _seed_user(
                cur, username="mcp_admin", role_id="administrator", must_change_password=True,
            )
            _seed_credential(cur, uid_mcp, "password")
            _, tok_mcp = _seed_session(cur, uid_mcp, aal=2)

            # Restricted user: expired password age
            uid_oldpw = _seed_user(cur, username="oldpw_user", role_id="operator")
            _seed_credential(cur, uid_oldpw, "password", changed_at=now - timedelta(days=45))
            _, tok_oldpw = _seed_session(cur, uid_oldpw, aal=1)

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            # Exact 19-column shape
            cur.execute("SELECT * FROM ctx.begin_user(%s)", (tok_ok,))
            row = cur.fetchone()
            assert row is not None and len(row) == 19
            assert row[0] == sid_ok
            assert row[1] == uid_ok
            assert row[2] == "ok_user"
            assert row[3] == "local"
            assert row[4] == "operator"
            assert row[5] is False
            assert row[6] == "browser"
            assert row[10] == 1
            assert row[15] is False  # has_second_factor
            assert row[16] is False  # sealed
            assert row[17] == []     # restrictions
            assert row[18] == pol_v

            # Bad / unknown token clears prior valid context
            cur.execute("SELECT * FROM ctx.begin_user(%s)", (b"short",))
            assert cur.fetchone() is None
            cur.execute("SELECT ctx.kind()")
            assert cur.fetchone() == (None,)

            for bad_tok in (secrets.token_bytes(32), tok_exp, tok_abs, tok_idle, tok_inactive, tok_rev_old, tok_mfa_aal1):
                cur.execute("SELECT * FROM ctx.begin_user(%s)", (bad_tok,))
                assert cur.fetchone() is None

            # Sliding client session valid despite old last_seen_at
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_client,))
            assert cur.fetchone() == (uid_ok,)

            # Session created after revocation timestamp is accepted
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_rev_new,))
            assert cur.fetchone() == (uid_rev,)

            # F-064: AAL 2 accepted for user with TOTP, has_second_factor = true
            cur.execute("SELECT has_second_factor, restrictions FROM ctx.begin_user(%s)", (tok_mfa_aal2,))
            assert cur.fetchone() == (True, [])

            # Federated AAL 1 accepted with no restrictions
            cur.execute("SELECT source, aal, restrictions FROM ctx.begin_user(%s)", (tok_fed,))
            assert cur.fetchone() == ("oidc", 1, [])

            # Expired password triggers change_password restriction
            cur.execute("SELECT restrictions FROM ctx.begin_user(%s)", (tok_oldpw,))
            assert cur.fetchone() == (["change_password"],)

            # Restricted admin reaches ONLY self (not admin, not manager, not auditor)
            cur.execute("SELECT restrictions FROM ctx.begin_user(%s)", (tok_mcp,))
            assert cur.fetchone() == (["change_password"],)
            cur.execute(
                "SELECT ctx.restricted(), ctx.is_admin(), "
                "       ctx.at_least('admin', NULL), ctx.at_least('manager', 'enterprise.users'), "
                "       ctx.at_least('auditor', NULL), ctx.at_least('member', NULL)"
            )
            assert cur.fetchone() == (True, False, False, False, False, True)
            cur.execute("SELECT ctx.visible_users('enterprise.users')")
            assert [r[0] for r in cur.fetchall()] == [uid_mcp]
            cur.execute("SELECT count(*) FROM v_admin.app_user")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM v_manager.app_user")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT id FROM v_self.app_user")
            assert [r[0] for r in cur.fetchall()] == [uid_mcp]

    # Global '*' revocation blocks sessions created earlier
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute(
                "INSERT INTO auth.session_revocation (subject, at) VALUES ('*', %s)",
                (now + timedelta(minutes=5),),
            )
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT * FROM ctx.begin_user(%s)", (tok_ok,))
            assert cur.fetchone() is None


def test_second_factor_required_matrix_and_enrol_factor_restriction(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, toggles_on=[])
            uid_local_admin = _seed_user(cur, username="l_admin", role_id="administrator")
            uid_local_op = _seed_user(cur, username="l_op", role_id="operator")
            uid_fed_admin = _seed_user(
                cur, username="f_admin", role_id="administrator",
                source="saml", issuer="https://idp.example", subject="fa1",
            )
            _, tok_admin = _seed_session(cur, uid_local_admin, aal=1)
            _, tok_op = _seed_session(cur, uid_local_op, aal=1)
            _, tok_fed = _seed_session(cur, uid_fed_admin, auth_method="saml", amr=["fed"], aal=1)

    helper_r = pg_role_conn("sw_helper_r")
    svc_r = pg_role_conn("sw_service_r")

    cases = [
        ([], False, False, False),
        (["mfa_require_admins"], True, False, False),
        (["mfa_require_all_local"], True, True, False),
        (["mfa_enabled"], True, True, False),
    ]
    for toggles, exp_admin, exp_op, exp_fed in cases:
        with owner.transaction():
            with owner.cursor() as cur:
                _seed_policy(cur, toggles_on=toggles)
        with helper_r.transaction():
            with helper_r.cursor() as cur:
                cur.execute(
                    "SELECT auth.second_factor_required(%s), "
                    "       auth.second_factor_required(%s), "
                    "       auth.second_factor_required(%s)",
                    (uid_local_admin, uid_local_op, uid_fed_admin),
                )
                assert cur.fetchone() == (exp_admin, exp_op, exp_fed)
        with svc_r.transaction():
            with svc_r.cursor() as cur:
                for tok, expected_req in ((tok_admin, exp_admin), (tok_op, exp_op), (tok_fed, exp_fed)):
                    cur.execute("SELECT restrictions FROM ctx.begin_user(%s)", (tok,))
                    restrictions = cur.fetchone()[0]
                    assert ("enrol_factor" in restrictions) is expected_req


# ---------------------------------------------------------------- R5-01 1-credential seal rule


def test_begin_user_seal_validity_and_r501_single_cred_guard(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    now = datetime.now(timezone.utc)

    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            # Add a non-phishing-resistant first+second type and a passkey-like phishing-resistant type
            cur.execute(
                "INSERT INTO identity.credential_type (id, roles, phishing_resistant, secret_table) VALUES "
                "  ('weak_combo', ARRAY['first','second'], false, 'identity.credential_password'), "
                "  ('passkey_test', ARRAY['first','second'], true, 'identity.credential_password')"
            )
            uid = _seed_user(cur, username="seal_admin", role_id="administrator")
            pw_cid = _seed_credential(cur, uid, "password")
            totp_cid = _seed_credential(cur, uid, "totp")
            weak_cid = _seed_credential(cur, uid, "weak_combo")
            pk_cid = _seed_credential(cur, uid, "passkey_test")

            # 1. Valid 2-cred browser seal
            sid_2, tok_2 = _seed_session(cur, uid, kind="browser", aal=2)
            _seed_seal(cur, sid_2, tok_2, uid, [pw_cid, totp_cid], factor_count=2)

            # 2. Client session with a seal row -> never sealed
            sid_cli, tok_cli = _seed_session(cur, uid, kind="client", aal=2)
            _seed_seal(cur, sid_cli, tok_cli, uid, [pw_cid, totp_cid], factor_count=2)

            # 3. Expired seal
            sid_exp, tok_exp = _seed_session(cur, uid, kind="browser", aal=2)
            _seed_seal(
                cur, sid_exp, tok_exp, uid, [pw_cid, totp_cid],
                factor_count=2, expires_at=now - timedelta(seconds=10),
            )

            # 4. R5-01: 1-cred seal with password-only -> MUST be false
            sid_1pw, tok_1pw = _seed_session(cur, uid, kind="browser", aal=2)
            _seed_seal(cur, sid_1pw, tok_1pw, uid, [pw_cid], factor_count=1)

            # 5. R5-01: 1-cred seal with non-phishing-resistant first+second -> MUST be false
            sid_1weak, tok_1weak = _seed_session(cur, uid, kind="browser", aal=2)
            _seed_seal(cur, sid_1weak, tok_1weak, uid, [weak_cid], factor_count=1)

            # 6. R5-01: 1-cred seal with phishing-resistant first+second -> MUST be true
            sid_1pk, tok_1pk = _seed_session(cur, uid, kind="browser", aal=2, phishing_resistant=True)
            _seed_seal(cur, sid_1pk, tok_1pk, uid, [pk_cid], factor_count=1)

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            for tok, expected_sealed in (
                (tok_2, True),
                (tok_cli, False),
                (tok_exp, False),
                (tok_1pw, False),
                (tok_1weak, False),
                (tok_1pk, True),
            ):
                cur.execute("SELECT sealed FROM ctx.begin_user(%s)", (tok,))
                assert cur.fetchone() == (expected_sealed,)

    # Marking password credential as 'previous' voids the 2-cred seal immediately
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("UPDATE identity.credential SET state = 'previous' WHERE id = %s", (pw_cid,))
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT sealed FROM ctx.begin_user(%s)", (tok_2,))
            assert cur.fetchone() == (False,)
            # 1-cred passkey seal unaffected by password rotation
            cur.execute("SELECT sealed FROM ctx.begin_user(%s)", (tok_1pk,))
            assert cur.fetchone() == (True,)


# ---------------------------------------------------------------- R5-02 role_is_subset & begin_service_account


def test_role_is_subset_matches_rbac_and_handles_overrides(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            # Custom role with section spools=2, override spools.labels=0
            _seed_role(
                cur, "custom_sub", "Custom Sub",
                sections={"spools": 2},
                functions={"spools.labels": 0},
            )
            # Custom role with section spools=2, override spools.labels=0, plus extra printers.manage=1
            _seed_role(
                cur, "custom_sup", "Custom Sup",
                sections={"spools": 2},
                functions={"spools.labels": 0, "printers.manage": 1},
            )
            # Custom role with section spools=1 only
            _seed_role(
                cur, "custom_narrow", "Custom Narrow",
                sections={"spools": 1},
            )

    helper_r = pg_role_conn("sw_helper_r")
    with helper_r.transaction():
        with helper_r.cursor() as cur:
            # Cross-check built-in roles against rbac.is_subset_of
            builtin_ids = list(rbac.BUILTIN_ROLES.keys())
            for r_sub in builtin_ids:
                for r_sup in builtin_ids:
                    cur.execute("SELECT ctx.role_is_subset(%s, %s)", (r_sub, r_sup))
                    assert cur.fetchone()[0] is rbac.is_subset_of(r_sub, r_sup)

            # Custom overrides & missing roles
            cur.execute("SELECT ctx.role_is_subset('custom_sub', 'custom_sup')")
            assert cur.fetchone()[0] is True
            cur.execute("SELECT ctx.role_is_subset('custom_sup', 'custom_sub')")
            assert cur.fetchone()[0] is False
            cur.execute("SELECT ctx.role_is_subset('custom_narrow', 'custom_sub')")
            # custom_narrow has spools.labels=1 > custom_sub's override spools.labels=0
            assert cur.fetchone()[0] is False
            cur.execute("SELECT ctx.role_is_subset('missing_role', 'administrator')")
            assert cur.fetchone()[0] is False
            cur.execute("SELECT ctx.role_is_subset('operator', 'missing_role')")
            assert cur.fetchone()[0] is False
            cur.execute("SELECT ctx.role_is_subset(NULL, 'administrator')")
            assert cur.fetchone()[0] is False


def test_begin_service_account_expiry_owner_subset_and_cidr(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    now = datetime.now(timezone.utc)
    future = now + timedelta(days=30)
    past = now - timedelta(seconds=5)

    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur)
            uid_admin = _seed_user(cur, username="sa_owner", role_id="administrator")
            uid_op = _seed_user(cur, username="sa_op_owner", role_id="operator")

            def _make_sa(name, role_id, owner_id, created_by, expires_at, active=True, cidrs=()):
                th = secrets.token_bytes(32)
                cur.execute(
                    "INSERT INTO identity.service_account "
                    "(name, token_hash, role_id, owner_id, created_by, expires_at, active) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (name, _sha256(th), role_id, owner_id, created_by, expires_at, active),
                )
                sid = str(cur.fetchone()[0])
                for cidr in cidrs:
                    cur.execute(
                        "INSERT INTO identity.service_account_cidr (service_account_id, cidr) VALUES (%s, %s)",
                        (sid, cidr),
                    )
                return sid, th

            sa_ok_id, tok_ok = _make_sa("sa-ok", "operator", uid_admin, "usr", future, cidrs=("10.0.0.0/24",))
            _, tok_null_exp = _make_sa("sa-null-exp", "operator", uid_admin, "usr", None)
            _, tok_expired = _make_sa("sa-expired", "operator", uid_admin, "usr", past)
            sa_dis_id, tok_disabled = _make_sa("sa-disabled", "operator", uid_admin, "usr", future)
            cur.execute(
                "INSERT INTO identity.service_account_disable (service_account_id, reason) VALUES (%s, 'revoked')",
                (sa_dis_id,),
            )
            _, tok_wider = _make_sa("sa-wider", "administrator", uid_op, "usr", future)
            sa_cli_id, tok_cli = _make_sa("sa-cli", "operator", None, "cli", future)
            _, tok_noncli_orphan = _make_sa("sa-orphan", "operator", None, "web", future)

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            # Valid key + matching CIDR
            cur.execute("SELECT service_account_id, role_id FROM ctx.begin_service_account(%s, '10.0.0.42'::inet)", (tok_ok,))
            assert cur.fetchone() == (sa_ok_id, "operator")
            cur.execute("SELECT ctx.kind(), ctx.role_id()")
            assert cur.fetchone() == ("service_account", "operator")

            # Non-matching CIDR or NULL IP refused
            cur.execute("SELECT * FROM ctx.begin_service_account(%s, '192.168.1.5'::inet)", (tok_ok,))
            assert cur.fetchone() is None
            cur.execute("SELECT * FROM ctx.begin_service_account(%s, NULL)", (tok_ok,))
            assert cur.fetchone() is None

            # R5-02: NULL expires_at MUST be refused
            cur.execute("SELECT * FROM ctx.begin_service_account(%s, '10.0.0.1'::inet)", (tok_null_exp,))
            assert cur.fetchone() is None

            # Expired, disabled, owner not superset (R5-02), non-CLI ownerless -> all refused
            for bad_tok in (tok_expired, tok_disabled, tok_wider, tok_noncli_orphan):
                cur.execute("SELECT * FROM ctx.begin_service_account(%s, '10.0.0.1'::inet)", (bad_tok,))
                assert cur.fetchone() is None

            # CLI-created ownerless key with valid expiry -> allowed
            cur.execute("SELECT service_account_id, role_id FROM ctx.begin_service_account(%s, '10.0.0.1'::inet)", (tok_cli,))
            assert cur.fetchone() == (sa_cli_id, "operator")

    # Demoting owner below SA role immediately invalidates SA
    with owner.transaction():
        with owner.cursor() as cur:
            _seed_role(cur, "tiny_role", "Tiny", sections={"spools": 1})
            cur.execute("UPDATE identity.app_user SET role_id = 'tiny_role' WHERE id = %s", (uid_admin,))
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT * FROM ctx.begin_service_account(%s, '10.0.0.42'::inet)", (tok_ok,))
            assert cur.fetchone() is None


# ---------------------------------------------------------------- Device refusal & other openers


def test_device_context_cannot_reach_manager_level_review3_7(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            # Non-admin device role with enterprise.users RO (level 1, not admin_class)
            _seed_role(
                cur, "dev_ro_users", "Device RO Users",
                functions={"enterprise.users": 1},
                device=True,
            )
            _seed_policy(cur, device_roles={"station_role": "dev_ro_users"})
            _seed_user(cur, username="target_u", role_id="operator")

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT ctx.begin_device('station_role')")
            assert cur.fetchone() == ("dev_ro_users",)
            cur.execute(
                "SELECT ctx.kind(), ctx.has('enterprise.users', 1::smallint), "
                "       ctx.at_least('manager', 'enterprise.users'), ctx.is_admin()"
            )
            assert cur.fetchone() == ("device", True, False, False)
            cur.execute("SELECT count(*) FROM v_manager.app_user")
            assert cur.fetchone()[0] == 0


def test_setup_code_task_and_public_policy(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    now = datetime.now(timezone.utc)
    grant_admin = secrets.token_bytes(32)
    grant_noadmin = secrets.token_bytes(32)
    grant_exp = secrets.token_bytes(32)

    with owner.transaction():
        with owner.cursor() as cur:
            _seed_policy(cur, toggles_on=["multiuser_login"], admins_local_only=False)
            _seed_user(
                cur, username="sso_admin", role_id="administrator",
                source="oidc", issuer="https://idp.example", subject="s1",
            )
            cur.execute(
                "INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) VALUES "
                "  (%s, 'hub', true, %s, %s), "
                "  (%s, 'hub', false, %s, %s), "
                "  (%s, 'hub', true, %s, %s)",
                (
                    _sha256(grant_admin), now, now + timedelta(seconds=45),
                    _sha256(grant_noadmin), now, now + timedelta(seconds=45),
                    _sha256(grant_exp), now - timedelta(seconds=55), now - timedelta(seconds=5),
                ),
            )

    svc_r = pg_role_conn("sw_service_r")
    helper_r = pg_role_conn("sw_helper_r")

    with svc_r.transaction():
        with svc_r.cursor() as cur:
            # public_policy with admins_local_only=false counts federated admin
            cur.execute("SELECT toggles_on, admins_local_only, active_admin_exists FROM ctx.public_policy()")
            assert cur.fetchone() == (["multiuser_login"], False, True)

            # setup_code admin_level=true, for the client it was issued to only
            cur.execute("SELECT ctx.begin_setup_code(%s, 'other-client')", (grant_admin,))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT ctx.begin_setup_code(%s, NULL)", (grant_admin,))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT ctx.begin_setup_code(%s, 'hub')", (grant_admin,))
            assert cur.fetchone() == (True,)
            cur.execute("SELECT ctx.kind(), ctx.is_admin()")
            assert cur.fetchone() == ("setup_code", True)

            # setup_code admin_level=false
            cur.execute("SELECT ctx.begin_setup_code(%s, 'hub')", (grant_noadmin,))
            assert cur.fetchone() == (True,)
            cur.execute("SELECT ctx.kind(), ctx.is_admin()")
            assert cur.fetchone() == ("setup_code", False)

            # expired setup_code refused and clears context
            cur.execute("SELECT ctx.begin_setup_code(%s, 'hub')", (grant_exp,))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT ctx.kind()")
            assert cur.fetchone() == (None,)

            # task grants: service_r allowed 'siem' and 'status', refused 'signin'
            cur.execute("SELECT ctx.begin_task('siem')")
            assert cur.fetchone() == (True,)
            cur.execute("SELECT ctx.task(), ctx.at_least('auditor', NULL)")
            assert cur.fetchone() == ("siem", True)
            cur.execute("SELECT ctx.begin_task('signin')")
            assert cur.fetchone() == (False,)

    # helper_r allowed 'maintenance'
    with helper_r.transaction():
        with helper_r.cursor() as cur:
            cur.execute("SELECT ctx.begin_task('maintenance')")
            assert cur.fetchone() == (True,)

    # Switching admins_local_only=true excludes federated admin from active_admin_exists
    with owner.transaction():
        with owner.cursor() as cur:
            # Demote federated admin first so admins_local_only_guard allows toggling
            cur.execute("UPDATE identity.app_user SET role_id = 'operator' WHERE username = 'sso_admin'")
            _seed_policy(cur, toggles_on=["multiuser_login"], admins_local_only=True)
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT admins_local_only, active_admin_exists FROM ctx.public_policy()")
            assert cur.fetchone() == (True, False)


# ---------------------------------------------------------------- multi-tenant RLS & view isolation


def test_rls_multi_tenant_views_and_step_up_aal(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    now = datetime.now(timezone.utc)

    with owner.transaction():
        with owner.cursor() as cur:
            _seed_role(cur, "user_mgr", "User Manager", functions={"enterprise.users": 1})
            _seed_role(cur, "auditor_ro", "Auditor RO", functions={"enterprise.audit": 1})
            _seed_policy(cur, manager_min_aal=2, admin_min_aal=2)

            uid_a = _seed_user(cur, username="user_a", role_id="operator")
            uid_b = _seed_user(cur, username="user_b", role_id="operator")
            uid_mgr = _seed_user(cur, username="mgr_u", role_id="user_mgr")
            uid_aud = _seed_user(cur, username="aud_u", role_id="auditor_ro")
            uid_adm = _seed_user(cur, username="adm_u", role_id="administrator")

            _, tok_a = _seed_session(cur, uid_a, aal=1)
            _, tok_b = _seed_session(cur, uid_b, aal=1)
            _, tok_mgr_1 = _seed_session(cur, uid_mgr, aal=1)
            _, tok_mgr_2 = _seed_session(cur, uid_mgr, aal=2)
            _, tok_aud = _seed_session(cur, uid_aud, aal=1)
            _, tok_adm_1 = _seed_session(cur, uid_adm, aal=1)
            _, tok_adm_2 = _seed_session(cur, uid_adm, aal=2)

            # Seed one non-security event and one security event (acted by user_a)
            cur.execute(
                "INSERT INTO audit.event ("
                "  id, stored_at, at, kind, severity, subject_type, actor_type, "
                "  actor_user_id, security, chain_version, prev_hash, hash"
                ") VALUES "
                "  (1, %s, %s, 'hub.started', 'info', 'hub', 'system', NULL, false, 2, NULL, NULL), "
                "  (2, %s, %s, 'auth.login', 'info', 'user', 'user', %s, true, 2, %s, %s), "
                "  (3, %s, %s, 'auth.login', 'info', 'user', 'user', %s, true, 2, %s, %s)",
                (
                    now, now,
                    now, now, uid_a, b"\x00" * 32, b"\x11" * 32,
                    now, now, uid_b, b"\x11" * 32, b"\x22" * 32,
                ),
            )

    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            # User A sees only A in v_self, never B; v_manager/v_admin empty
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_a,))
            assert cur.fetchone() == (uid_a,)
            cur.execute("SELECT id FROM v_self.app_user")
            assert [r[0] for r in cur.fetchall()] == [uid_a]
            cur.execute("SELECT count(*) FROM v_manager.app_user")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM v_admin.app_user")
            assert cur.fetchone()[0] == 0
            # User A sees the non-security event (1) only: security events, A's own (2) and B's (3), are read at
            # auditor level (F-076; v_self.event is WHERE NOT security)
            cur.execute("SELECT id FROM v_self.event ORDER BY id")
            assert [r[0] for r in cur.fetchall()] == [1]
            cur.execute("SELECT count(*) FROM v_auditor.event")
            assert cur.fetchone()[0] == 0

            # Manager at AAL 1 blocked by manager_min_aal=2
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_mgr_1,))
            assert cur.fetchone() == (uid_mgr,)
            cur.execute("SELECT count(*) FROM v_manager.app_user")
            assert cur.fetchone()[0] == 0

            # Manager at AAL 2 sees non-admin users (A, B, mgr, aud) and NEVER admin
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_mgr_2,))
            assert cur.fetchone() == (uid_mgr,)
            cur.execute("SELECT id FROM v_manager.app_user ORDER BY id")
            mgr_seen = {r[0] for r in cur.fetchall()}
            assert {uid_a, uid_b, uid_mgr, uid_aud}.issubset(mgr_seen)
            assert uid_adm not in mgr_seen
            cur.execute("SELECT count(*) FROM v_admin.app_user")
            assert cur.fetchone()[0] == 0

            # Auditor sees all 3 events in v_auditor.event
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_aud,))
            assert cur.fetchone() == (uid_aud,)
            cur.execute("SELECT id FROM v_auditor.event ORDER BY id")
            assert [r[0] for r in cur.fetchall()] == [1, 2, 3]

            # Admin at AAL 1 blocked by admin_min_aal=2
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_adm_1,))
            assert cur.fetchone() == (uid_adm,)
            cur.execute("SELECT count(*) FROM v_admin.app_user")
            assert cur.fetchone()[0] == 0

            # Admin at AAL 2 sees every account including self
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok_adm_2,))
            assert cur.fetchone() == (uid_adm,)
            cur.execute("SELECT id FROM v_admin.app_user")
            adm_seen = {r[0] for r in cur.fetchall()}
            assert {uid_a, uid_b, uid_mgr, uid_aud, uid_adm}.issubset(adm_seen)


# ---------------------------------------------------------------- RLS gate, additive mode & backup_spec


def test_rls_gate_refuses_unmanifested_unforced_or_leaked_partition(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    from spoolwarden.enterprise.store import errors as store_errors

    # Clean database passes
    render.check_rls_gate(owner)

    # 1. Unmanifested table fails gate
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("CREATE TABLE ops._rogue_table (id int PRIMARY KEY)")
            with pytest.raises(store_errors.RoleCheckError, match="unmanifested"):
                render.check_rls_gate(owner)
            cur.execute("DROP TABLE ops._rogue_table")

    # 2. Missing FORCE RLS fails gate
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("ALTER TABLE ops.note NO FORCE ROW LEVEL SECURITY")
            with pytest.raises(store_errors.RoleCheckError, match="FORCE RLS"):
                render.check_rls_gate(owner)
            cur.execute("ALTER TABLE ops.note FORCE ROW LEVEL SECURITY")

    # 3. Missing policies fails gate
    from psycopg import sql

    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute(
                "SELECT policyname FROM pg_catalog.pg_policies "
                "WHERE schemaname = 'ops' AND tablename = 'note'"
            )
            pols = [r[0] for r in cur.fetchall()]
            assert pols
            for p in pols:
                cur.execute(sql.SQL("DROP POLICY {} ON ops.note").format(sql.Identifier(p)))
            with pytest.raises(store_errors.RoleCheckError, match="no RLS policies"):
                render.check_rls_gate(owner)
        render.apply_manifest(owner)
        render.check_rls_gate(owner)

    # 4. Partition ACL leaked to sw_service_r fails gate
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute(
                "SELECT c.relname FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'audit' AND c.relispartition AND c.relkind = 'r' LIMIT 1"
            )
            part = cur.fetchone()[0]
            cur.execute(
                sql.SQL("GRANT SELECT ON TABLE audit.{} TO sw_service_r").format(sql.Identifier(part))
            )
            with pytest.raises(store_errors.RoleCheckError, match="partition"):
                render.check_rls_gate(owner)
            cur.execute(
                sql.SQL("REVOKE SELECT ON TABLE audit.{} FROM sw_service_r").format(sql.Identifier(part))
            )


def test_additive_render_mode_preserves_newer_release_objects(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("CREATE POLICY note_newer_release_pol ON ops.note FOR SELECT TO sw_owner USING (true)")
            cur.execute("GRANT SELECT ON TABLE ops.note TO sw_service_r")

        # Older release additive render must NOT drop newer policies or revoke grants (§9.2)
        render.apply_manifest(owner, additive=True)

        with owner.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM pg_catalog.pg_policies "
                "WHERE schemaname = 'ops' AND tablename = 'note' AND policyname = 'note_newer_release_pol'"
            )
            assert cur.fetchone() is not None
            cur.execute("SELECT has_table_privilege('sw_service_r', 'ops.note', 'SELECT')")
            assert cur.fetchone()[0] is True

        # Non-additive render reconciles cleanly back to manifest
        render.apply_manifest(owner, additive=False)
        with owner.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM pg_catalog.pg_policies "
                "WHERE schemaname = 'ops' AND tablename = 'note' AND policyname = 'note_newer_release_pol'"
            )
            assert cur.fetchone() is None
            cur.execute("SELECT has_table_privilege('sw_service_r', 'ops.note', 'SELECT')")
            assert cur.fetchone()[0] is False


def test_backup_spec_excludes_ctx_and_restore_state():
    spec = render.backup_spec()
    assert "ctx" not in spec.schemas
    assert "restore_state" not in spec.schemas
    assert "identity" in spec.schemas
    assert "policy" in spec.schemas
    assert "audit" in spec.schemas
    assert "auth.session" in spec.exclude_table_data
