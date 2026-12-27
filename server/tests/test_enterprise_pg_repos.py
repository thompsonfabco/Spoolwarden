"""Proving tests for 0003_api_core.sql and the 11 non-audit PostgreSQL repositories."""
from __future__ import annotations

import ast
import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from spoolwarden.enterprise.store import repos
from spoolwarden.enterprise.store.errors import ConstraintViolation, PermissionDenied

_REPO_ROOT = Path(__file__).resolve().parents[1]
_STORE_DIR = _REPO_ROOT / "spoolwarden" / "enterprise" / "store"
_SQL_0003 = _STORE_DIR / "migrations" / "0003_api_core.sql"
_REPOS_DIR = _STORE_DIR / "repos"

_TEST_PHC = "$scrypt$ln=17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
_TEST_PHC_2 = "$scrypt$ln=17,r=8,p=1$CCCCCCCCCCCCCCCCCCCCCC$DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD"
_TEST_SEED = "enc:v2:dGVzdHNlZWQxMjM0NTY="
_TEST_REC_HASHES = [f"$s1$salt{i:02d}$hashvalue{i:02d}" for i in range(1, 5)]


def _sha256(raw: str) -> bytes:
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _pkce_s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")


def _default_typed_cols(**overrides: Any) -> dict[str, Any]:
    cols: dict[str, Any] = {
        "toggles_on": ["multiuser_login", "local_accounts", "oidc_login", "saml_login", "ldap_login"],
        "admins_local_only": False,
        "password_max_age_days": 0,
        "browser_idle_s": 1800,
        "browser_abs_s": 28800,
        "client_sliding_s": 2592000,
        "client_abs_s": 7776000,
        "sso_client_sliding_s": 86400,
        "sso_client_abs_s": 604800,
        "max_sessions_per_user": 10,
        "manager_min_aal": 1,
        "admin_min_aal": 1,
        "audit_keep_days": 400,
    }
    cols.update(overrides)
    return cols


def _seed_policy(
    helper_store: Any,
    *,
    typed_overrides: dict[str, Any] | None = None,
    source_settings: list[dict[str, Any]] | None = None,
    group_rules: list[dict[str, Any]] | None = None,
) -> int:
    doc = "<enterprise-policy version=\"1\"/>"
    ss = source_settings if source_settings is not None else [
        {"source": "oidc", "issuer": "https://idp.example.test", "jit": True, "default_role": "viewer"},
        {"source": "saml", "issuer": "https://saml.example.test", "jit": True, "default_role": "viewer"},
        {"source": "ldap", "issuer": "ldaps://dir.example.test", "jit": True, "default_role": "viewer"},
    ]
    gr = group_rules if group_rules is not None else [
        {"source": "oidc", "kind": "rule", "ord": 1, "group_exact": "OpsExact", "role_id": "operator"},
        {"source": "oidc", "kind": "map", "ord": 1, "group_exact": "team-a", "role_id": "operator"},
        {"source": "oidc", "kind": "map", "ord": 2, "group_exact": "Team-A", "role_id": "viewer"},
    ]
    with helper_store.write.helper() as tx:
        return repos.policy.append_version(
            tx,
            document=doc,
            document_sha256=_sha256(doc),
            typed_cols=_default_typed_cols(**(typed_overrides or {})),
            source_settings=ss,
            group_rules=gr,
            device_roles={
                "legacy_role": "viewer",
                "web_role": "viewer",
                "intake_role": "viewer",
                "station_role": "viewer",
                "cli_role": "viewer",
                "ha_role": "viewer",
                "reader_role": "viewer",
            },
            actor_type="installer",
            actor_id="test",
            actor_name="test",
            reason="seed",
        )


# =========================================================================
# Pure static lint tests (run everywhere, including Windows without PG)
# =========================================================================


def test_0003_sql_static_hygiene() -> None:
    """0003_api_core.sql is expand-only, has zero dynamic SQL, zero RAISE with values, and runs GRANTs before RESET ROLE."""
    text = _SQL_0003.read_text(encoding="utf-8")
    assert "-- kind: expand" in text
    assert "CONCURRENTLY" not in text.upper()

    # Every function body ($$ ... $$) must have zero EXECUTE, zero format(, and zero % in RAISE.
    bodies = re.findall(r"\$\$(.*?)\$\$", text, flags=re.DOTALL)
    # Every body belongs to a named function (no anonymous DO block), and every function is granted in its role's
    # block: the file itself is the list, so a new function needs no count kept in step here.
    created = re.findall(r"^CREATE FUNCTION (\w+\.\w+)\(", text, flags=re.MULTILINE)
    assert len(set(created)) == len(created), f"a function is created twice: {sorted(created)}"
    assert len(bodies) == len(created), f"{len(bodies)} function bodies for {len(created)} CREATE FUNCTION statements"
    assert created[0] == "auth.session_mint" and "policy.role_for_groups" in created
    assert all(name.split(".")[0] in ("policy", "api") for name in created[1:]), created
    for body in bodies:
        assert not re.search(r"\bEXECUTE\b", body, flags=re.IGNORECASE), "dynamic EXECUTE forbidden in function body"
        assert not re.search(r"\bformat\s*\(", body, flags=re.IGNORECASE), "format() forbidden in function body"
        for line in body.splitlines():
            if re.search(r"\bRAISE\b", line, flags=re.IGNORECASE):
                assert "%" not in line, f"RAISE with interpolated value forbidden: {line.strip()}"

    # Every GRANT EXECUTE must appear BEFORE the matching RESET ROLE.
    mint_block = text.split("SET ROLE sw_mint;", 1)[1].split("RESET ROLE;", 1)[0]
    assert "GRANT EXECUTE ON FUNCTION auth.session_mint" in mint_block

    api_block = text.split("SET ROLE sw_api;", 1)[1].split("RESET ROLE;", 1)[0]
    assert "GRANT EXECUTE ON FUNCTION policy.role_for_groups" in api_block
    assert "api.revoked_at(text)" in api_block
    assert "api.cleanup_expired_flows(integer)" in api_block
    granted = " ".join(re.findall(r"GRANT EXECUTE ON FUNCTION(.*?)\bTO\b", api_block, flags=re.DOTALL))
    ungranted = [name for name in created[1:] if not re.search(re.escape(name) + r"\(", granted)]
    assert not ungranted, f"created in 0003 but granted to no role: {ungranted}"
    tail_after_api = text.split("SET ROLE sw_api;", 1)[1].split("RESET ROLE;", 1)[1]
    assert "GRANT EXECUTE" not in tail_after_api


def test_repo_modules_no_formatted_sql() -> None:
    """Every execute() call under store/repos/ uses a literal or Composed, never f-string/%/.format/+."""
    py_files = sorted(_REPOS_DIR.glob("*.py"))
    assert len(py_files) >= 12
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
                assert node.args, f"execute() without query in {path.name}"
                q = node.args[0]
                assert not isinstance(q, ast.JoinedStr), f"f-string SQL in {path.name}:{node.lineno}"
                assert not isinstance(q, ast.BinOp), f"BinOp SQL in {path.name}:{node.lineno}"
                if isinstance(q, ast.Call) and isinstance(q.func, ast.Attribute):
                    assert q.func.attr != "format", f".format() SQL in {path.name}:{node.lineno}"


def test_repo_validators_reject_naive_datetime_and_bad_hash() -> None:
    """UTC datetime and 32-byte hash guards reject invalid inputs before touching DB."""
    naive = datetime(2026, 11, 29, 12, 0, 0)
    with pytest.raises(ValueError, match="UTC"):
        repos._require_utc(naive)
    with pytest.raises(ValueError, match="32 bytes"):
        repos._require_hash32(b"short")


# =========================================================================
# PostgreSQL integration tests (require Linux PG fixture)
# =========================================================================


def test_session_mint_catalogue_and_grants(pg_role_conn: Any) -> None:
    """Only sw_mint (and sw_owner) holds INSERT on auth.session; api.revoked_at is sw_service_w only."""
    conn = pg_role_conn("sw_owner")
    with conn.cursor() as cur:
        for role, expected_insert in (
            ("sw_mint", True),
            ("sw_service_r", False),
            ("sw_service_w", False),
            ("sw_web_r", False),
            ("sw_helper_r", False),
            ("sw_helper_w", False),
            ("sw_api", False),
            ("sw_backup", False),
        ):
            cur.execute(
                "SELECT pg_catalog.has_table_privilege(%s, 'auth.session', 'INSERT')",
                (role,),
            )
            assert bool(cur.fetchone()[0]) is expected_insert, f"auth.session INSERT mismatch for {role}"

        # Plan Review 2 change 3: api.revoked_at granted to sw_service_w ONLY (not sw_service_r or sw_web_r).
        for role, expected_exec in (
            ("sw_service_w", True),
            ("sw_service_r", False),
            ("sw_web_r", False),
            ("sw_helper_r", False),
            ("sw_helper_w", False),
            ("sw_backup", False),
        ):
            cur.execute(
                "SELECT pg_catalog.has_function_privilege(%s, 'api.revoked_at(text)', 'EXECUTE')",
                (role,),
            )
            assert bool(cur.fetchone()[0]) is expected_exec, f"api.revoked_at EXECUTE mismatch for {role}"


def test_session_mint_lifetimes_local_vs_federated_and_admins_local_only(pg_store: Any) -> None:
    """Verify lifetime matrix, caller separation, federated aal=1/phr=false/bounded auth_time, and admins_local_only."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        local_user = repos.users.create_local(
            tx,
            username="alice",
            display_name="Alice",
            email="alice@example.test",
            role_id="administrator",
            phc=_TEST_PHC,
        )
        fed_user = repos.users.create_external(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="sub-bob",
            username="bob",
            display_name="Bob",
            email="bob@example.test",
            role_id="viewer",
        )
        fed_admin = repos.users.create_external(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="sub-carol",
            username="carol",
            display_name="Carol",
            email="carol@example.test",
            role_id="administrator",
        )

    now = datetime.now(timezone.utc)
    t_browser = _sha256("tok-local-browser")
    t_client = _sha256("tok-local-client")
    with helper.write.helper() as tx:
        sid_b, sealed_b = repos.sessions.mint_local(
            tx,
            user_id=local_user.id,
            token_hash=t_browser,
            kind="browser",
            client_type="hub",
            amr=("pwd",),
            aal=1,
            phishing_resistant=False,
            auth_time=now,
            client_ip="127.0.0.1",
            user_agent="pytest",
            seal=True,
        )
        assert sid_b.startswith("ses_")
        assert sealed_b is False  # AAL 1 never seals

        sid_c, sealed_c = repos.sessions.mint_local(
            tx,
            user_id=local_user.id,
            token_hash=t_client,
            kind="client",
            client_type="android",
            amr=("pwd", "otp"),
            aal=2,
            phishing_resistant=False,
            auth_time=now,
            client_ip="127.0.0.1",
            user_agent="pytest",
            seal=True,
            credential_ids=(),
        )
        assert sid_c.startswith("ses_")
        assert sealed_c is False  # Client sessions NEVER seal even at AAL 2

    # Check browser vs local client lifetimes from policy defaults.
    with helper.read.helper() as tx:
        by_id = {s.id: s for s in repos.sessions.list_sessions(tx, user_id=local_user.id)}
        assert by_id[sid_b].idle_s == 1800
        assert by_id[sid_b].sliding_s == 0
        assert abs((by_id[sid_b].abs_expires_at - by_id[sid_b].created_at).total_seconds() - 28800) < 5
        assert by_id[sid_c].idle_s == 0
        assert by_id[sid_c].sliding_s == 2592000
        assert abs((by_id[sid_c].expires_at - by_id[sid_c].created_at).total_seconds() - 2592000) < 5
        assert abs((by_id[sid_c].abs_expires_at - by_id[sid_c].created_at).total_seconds() - 7776000) < 5

    # Helper cannot mint federated sessions; service cannot mint local sessions.
    with pytest.raises(Exception):
        with helper.write.helper() as tx:
            repos.sessions.mint_local(
                tx,
                user_id=fed_user.id,
                token_hash=_sha256("tok-bad-helper-fed"),
                kind="browser",
                client_type="hub",
                amr=("pwd",),
                aal=1,
                phishing_resistant=False,
                auth_time=now,
                client_ip=None,
                user_agent="",
            )

    with pytest.raises(Exception):
        with svc.write.task("signin") as tx:
            repos.sessions.mint_federated(
                tx,
                token_hash=_sha256("tok-bad-svc-local"),
                user_id=local_user.id,
                kind="browser",
                client_type="hub",
                auth_method="oidc",
                amr=("fed",),
                idp_acr="",
                auth_time=now,
                client_ip=None,
                user_agent="",
            )

    # Federated mint takes aal from the identity provider's amr (policy.federated_aal: a multi-factor method gives 2,
    # else 1), forces phishing_resistant=False, bounds auth_time to [now-24h, now], uses sso_client lifetimes.
    t_fed_old = _sha256("tok-fed-old")
    t_fed_future = _sha256("tok-fed-future")
    with svc.write.task("signin") as tx:
        sid_old = repos.sessions.mint_federated(
            tx,
            token_hash=t_fed_old,
            user_id=fed_user.id,
            kind="client",
            client_type="pc-sync",
            auth_method="oidc",
            amr=("fed", "mfa"),
            idp_acr="urn:example:acr",
            auth_time=now - timedelta(hours=72),
            client_ip="10.0.0.5",
            user_agent="sync",
            oidc_sid="sid-123",
        )
        sid_fut = repos.sessions.mint_federated(
            tx,
            token_hash=t_fed_future,
            user_id=fed_user.id,
            kind="browser",
            client_type="hub",
            auth_method="oidc",
            amr=("fed",),
            idp_acr="",
            auth_time=now + timedelta(hours=10),
            client_ip=None,
            user_agent="browser",
        )

    with helper.read.helper() as tx:
        by_id = {s.id: s for s in repos.sessions.list_sessions(tx, user_id=fed_user.id)}
        s_old = by_id[sid_old]
        assert s_old.aal == 2                     # amr ("fed", "mfa")
        assert s_old.phishing_resistant is False
        assert s_old.sliding_s == 86400
        assert abs((s_old.abs_expires_at - s_old.created_at).total_seconds() - 604800) < 5
        assert s_old.created_at - timedelta(hours=24, seconds=5) <= s_old.auth_time <= s_old.created_at
        s_fut = by_id[sid_fut]
        assert s_fut.aal == 1                     # amr ("fed",): no multi-factor method
        assert s_fut.auth_time <= s_fut.created_at + timedelta(seconds=1)

    # admins_local_only = True blocks federated admin minting (after demoting/testing guard).
    with helper.write.helper() as tx:
        repos.users.update_user(tx, fed_admin.id, role_id="viewer")
    _seed_policy(helper, typed_overrides={"admins_local_only": False})
    with helper.write.helper() as tx:
        repos.users.update_user(tx, fed_admin.id, role_id="administrator")
    # While admins_local_only is False, federated admin can mint.
    with svc.write.task("signin") as tx:
        sid_fa = repos.sessions.mint_federated(
            tx,
            token_hash=_sha256("tok-fed-admin-ok"),
            user_id=fed_admin.id,
            kind="browser",
            client_type="hub",
            auth_method="oidc",
            amr=("fed",),
            idp_acr="",
            auth_time=now,
            client_ip=None,
            user_agent="",
        )
        assert sid_fa.startswith("ses_")

    # Revision 5 section 5.6 (b) rule 1: turning admins_local_only on is refused while an active federated
    # account holds an admin-class role (the policy.document guard), so that state never exists.
    from spoolwarden.enterprise.store.errors import ConstraintViolation

    with pytest.raises(ConstraintViolation, match="administrators must be local accounts"):
        _seed_policy(helper, typed_overrides={"admins_local_only": True})

    # Demoted first, the policy goes in; then the federated account can never become an administrator again,
    # and auth.session_mint has no federated administrator to mint for.
    with helper.write.helper() as tx:
        repos.users.update_user(tx, fed_admin.id, role_id="viewer")
    _seed_policy(helper, typed_overrides={"admins_local_only": True})
    with pytest.raises(ConstraintViolation):
        with helper.write.helper() as tx:
            repos.users.update_user(tx, fed_admin.id, role_id="administrator")


def test_local_sealing_and_step_up_browser_only_aal2(pg_store: Any) -> None:
    """Seals exist ONLY for browser sessions at aal>=2; step_up raises upward and seals browser only."""
    helper = pg_store["helper"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        u = repos.users.create_local(
            tx,
            username="sealer",
            display_name="Sealer",
            email="sealer@example.test",
            role_id="administrator",
            phc=_TEST_PHC,
        )
        pw_id, _, _ = repos.credentials.get_password_phc(tx, u.id)
        totp_id, _ = repos.credentials.begin_pending_totp(tx, u.id, _TEST_SEED)
        totp_meta, _ = repos.credentials.confirm_pending_totp(tx, u.id, totp_id, 100, _TEST_REC_HASHES)

    now = datetime.now(timezone.utc)
    tok_b = _sha256("tok-seal-browser")
    tok_c = _sha256("tok-seal-client")
    with helper.write.helper() as tx:
        sid_b, is_sealed = repos.sessions.mint_local(
            tx,
            user_id=u.id,
            token_hash=tok_b,
            kind="browser",
            client_type="hub",
            amr=("pwd", "otp"),
            aal=2,
            phishing_resistant=False,
            auth_time=now,
            client_ip="127.0.0.1",
            user_agent="ua",
            seal=True,
            credential_ids=(pw_id, totp_meta.id),
        )
        assert is_sealed is True
        assert repos.sessions.touch_seal(tx, sid_b) is True

        sid_c, is_sealed_c = repos.sessions.mint_local(
            tx,
            user_id=u.id,
            token_hash=tok_c,
            kind="client",
            client_type="android",
            amr=("pwd", "otp"),
            aal=2,
            phishing_resistant=False,
            auth_time=now,
            client_ip="127.0.0.1",
            user_agent="ua",
            seal=True,
            credential_ids=(pw_id, totp_meta.id),
        )
        assert is_sealed_c is False

    # Validate via ctx.begin_user: browser is sealed, client is not.
    with helper.read.helper() as tx:
        row_b = repos.sessions.validate(tx, tok_b)
        assert row_b is not None and row_b.sealed is True
    with helper.read.helper() as tx:
        row_c = repos.sessions.validate(tx, tok_c)
        assert row_c is not None and row_c.sealed is False

    # Step-up on client session raises AAL/AMR but NEVER seals.
    with helper.write.helper() as tx:
        sealed_after = repos.sessions.step_up_local(
            tx,
            session_id=sid_c,
            new_aal=3,
            new_amr=("hwk",),
            new_phishing_resistant=True,
            auth_time=now + timedelta(seconds=10),
            added_credential_ids=(totp_meta.id,),
        )
        assert sealed_after is False

    # Step-up on browser session updates seal and stays sealed; clear_seals removes it.
    with helper.write.helper() as tx:
        sealed_after_b = repos.sessions.step_up_local(
            tx,
            session_id=sid_b,
            new_aal=3,
            new_amr=("hwk",),
            new_phishing_resistant=True,
            auth_time=now + timedelta(seconds=10),
            added_credential_ids=(totp_meta.id,),
        )
        assert sealed_after_b is True
        assert repos.sessions.clear_seals(tx, session_ids=[sid_b]) == 1

    with helper.read.helper() as tx:
        row_b2 = repos.sessions.validate(tx, tok_b)
        assert row_b2 is not None and row_b2.sealed is False


def test_role_for_groups_and_user_upsert_federated(pg_store: Any) -> None:
    """Verify policy.role_for_groups precedence and api.user_upsert_federated JIT & admin-retention rules."""
    helper = pg_store["helper"]
    svc = pg_store["service"]

    with helper.write.helper() as tx:
        repos.roles.create_role(
            tx,
            role_id="custom_mgr",
            name="Custom Manager",
            sections={"spools": 2},
            functions={},
        )

    _seed_policy(
        helper,
        group_rules=[
            {"source": "oidc", "kind": "rule", "ord": 1, "group_exact": "FirstRule", "role_id": "operator"},
            {"source": "oidc", "kind": "rule", "ord": 2, "group_exact": "SecondRule", "role_id": "custom_mgr"},
            {"source": "oidc", "kind": "map", "ord": 1, "group_exact": "casegroup", "role_id": "viewer"},
            {"source": "oidc", "kind": "map", "ord": 2, "group_exact": "CaseGroup", "role_id": "custom_mgr"},
            {"source": "oidc", "kind": "rule", "ord": 3, "group_exact": "BadAdminGroup", "role_id": "administrator"},
        ],
    )

    # Rule precedence -> map precedence (exact before case-insensitive) -> default_role.
    with svc.write.task("signin") as tx:
        u1 = repos.users.upsert_federated(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="sub-1",
            username="fed1",
            display_name="Fed One",
            email="fed1@example.test",
            groups=("SecondRule", "firstrule"),
        )
        assert u1.created is True
        assert u1.role_id == "operator"  # ord=1 rule wins over ord=2

        u2 = repos.users.upsert_federated(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="sub-2",
            username="fed2",
            display_name="Fed Two",
            email="fed2@example.test",
            groups=("CaseGroup",),
        )
        assert u2.created is True
        assert u2.role_id == "custom_mgr"  # exact match wins over case-insensitive

        u3 = repos.users.upsert_federated(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="sub-3",
            username="fed3",
            display_name="Fed Three",
            email="fed3@example.test",
            groups=("unmatched-group",),
        )
        assert u3.created is True
        assert u3.role_id == "viewer"  # default_role

    # Admin-class mapping result is refused by JIT.
    with pytest.raises(Exception):
        with svc.write.task("signin") as tx:
            repos.users.upsert_federated(
                tx,
                source="oidc",
                issuer="https://idp.example.test",
                subject="sub-admin-attempt",
                username="badadmin",
                display_name="Bad Admin",
                email="",
                groups=("BadAdminGroup",),
            )

    # Wrong issuer is refused.
    with pytest.raises(Exception):
        with svc.write.task("signin") as tx:
            repos.users.upsert_federated(
                tx,
                source="oidc",
                issuer="https://evil.example.test",
                subject="sub-evil",
                username="evil",
                display_name="Evil",
                email="",
                groups=(),
            )

    # Existing Hub-assigned admin keeps admin role on re-upsert; same-role re-upsert preserves sessions.
    with helper.write.helper() as tx:
        repos.users.update_user(tx, u1.user_id, role_id="administrator")
    with svc.write.task("signin") as tx:
        sid = repos.sessions.mint_federated(
            tx,
            token_hash=_sha256("tok-u1-admin"),
            user_id=u1.user_id,
            kind="browser",
            client_type="hub",
            auth_method="oidc",
            amr=("fed",),
            idp_acr="",
            auth_time=datetime.now(timezone.utc),
            client_ip=None,
            user_agent="",
        )
        u1_again = repos.users.upsert_federated(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="sub-1",
            username="fed1",
            display_name="Fed One Updated",
            email="fed1@example.test",
            groups=("unmatched-group",),
        )
        assert u1_again.created is False
        assert u1_again.role_id == "administrator"
        repos.users.touch_login(tx, u1.user_id)

    with helper.read.helper() as tx:
        assert any(s.id == sid for s in repos.sessions.list_sessions(tx, user_id=u1.user_id))


def test_pkce_helper_required_and_real_auth_method(pg_store: Any) -> None:
    """api.pkce_exchange returns helper_required WITHOUT deleting local codes and preserves real first-factor method."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        local_u = repos.users.create_local(
            tx,
            username="pkce_local",
            display_name="PKCE Local",
            email="",
            role_id="viewer",
            phc=_TEST_PHC,
        )
        fed_u = repos.users.create_external(
            tx,
            source="saml",
            issuer="https://saml.example.test",
            subject="sub-pkce",
            username="pkce_fed",
            display_name="PKCE Fed",
            email="",
            role_id="viewer",
        )

    now = datetime.now(timezone.utc)
    verifier = "v" * 64
    challenge = _pkce_s256(verifier)
    local_code_hash = _sha256("pkce-code-local")
    fed_code_hash = _sha256("pkce-code-fed")

    with helper.write.helper() as tx:
        repos.sessions.pkce_put_local(
            tx,
            code_hash=local_code_hash,
            user_id=local_u.id,
            client_type="pc-sync",
            code_challenge=challenge,
            redirect_uri="http://127.0.0.1:45678/cb",
            amr=("pwd",),
            aal=1,
            phishing_resistant=False,
            auth_time=now,
        )

    # Service exchange sees helper_required and MUST NOT delete the row.
    with svc.write.task("signin") as tx:
        res1 = repos.sessions.pkce_exchange_federated(
            tx,
            code_hash=local_code_hash,
            verifier_s256=challenge,
            redirect_uri=None,
            token_hash=_sha256("tok-not-minted"),
            client_ip="127.0.0.1",
            user_agent="sync",
        )
        assert res1.status == "helper_required"
        assert res1.session_id is None

    # Helper exchanges the untouched local code (with redirect_uri=None accepted) and mints auth_method='local'.
    with helper.write.helper() as tx:
        res2 = repos.sessions.pkce_exchange_local(
            tx,
            code_hash=local_code_hash,
            verifier_s256=challenge,
            redirect_uri=None,
            token_hash=_sha256("tok-local-pkce-minted"),
            client_ip="127.0.0.1",
            user_agent="sync",
        )
        assert res2.status == "ok"
        assert res2.session_id is not None and res2.session_id.startswith("ses_")
        assert res2.auth_method == "local"
        assert res2.client_type == "pc-sync"

        # Second attempt is single-use invalid.
        res3 = repos.sessions.pkce_exchange_local(
            tx,
            code_hash=local_code_hash,
            verifier_s256=challenge,
            redirect_uri=None,
            token_hash=_sha256("tok-local-pkce-replay"),
            client_ip="127.0.0.1",
            user_agent="sync",
        )
        assert res3.status == "invalid"

    # Federated PKCE preserves auth_method='saml' and accepts redirect_uri=None.
    with svc.write.task("signin") as tx:
        repos.sessions.pkce_put_federated(
            tx,
            code_hash=fed_code_hash,
            user_id=fed_u.id,
            client_type="android",
            code_challenge=challenge,
            redirect_uri="spoolwarden://auth/callback",
            auth_method="saml",
            amr=("fed", "pwd", "otp"),
            idp_acr="urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport",
            auth_time=now,
            saml_name_id="name-id-1",
            saml_session_index="idx-1",
        )
        fres = repos.sessions.pkce_exchange_federated(
            tx,
            code_hash=fed_code_hash,
            verifier_s256=challenge,
            redirect_uri="spoolwarden://auth/callback",      # the code's own: the exchange requires it
            token_hash=_sha256("tok-fed-pkce-minted"),
            client_ip="10.0.0.1",
            user_agent="android",
        )
        assert fres.status == "ok"
        assert fres.auth_method == "saml"
        assert fres.aal == 2                  # "pwd" and "otp": two factor classes (policy.federated_aal)
        assert fres.phishing_resistant is False


def test_secrets_directory_task_only_and_rotation(pg_store: Any) -> None:
    """api.config_secret_get requires task 'directory' ONLY; rotate_all_encrypted rotates both tables."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        repos.secrets.set_config_secret(tx, "ldap_bind_pw", "enc:v1:bGRhcHB3", "cli")
        assert repos.secrets.get_config_secret(tx, "ldap_bind_pw") == "enc:v1:bGRhcHB3"

    with svc.write.task("directory") as tx:
        assert repos.secrets.get_config_secret(tx, "ldap_bind_pw") == "enc:v1:bGRhcHB3"

    # Plan Review 2 change 3: refused under every other task.
    for forbidden_task in ("signin", "siem", "acme", "maintenance"):
        with pytest.raises(Exception):
            with svc.write.task(forbidden_task) as tx:
                repos.secrets.get_config_secret(tx, "ldap_bind_pw")

    # ACME account put (with p_generation) + get under task 'acme'.
    with svc.write.task("acme") as tx:
        repos.ops.acme_account_put(
            tx,
            "https://acme-v02.api.letsencrypt.org/directory",
            "https://acme-v02.api.letsencrypt.org/acme/acct/1",
            "enc:v1:YWNtZWtleQ==",
            generation=None,
        )
        row = repos.ops.acme_account_get(tx, "https://acme-v02.api.letsencrypt.org/directory")
        assert row is not None
        assert row.key_enc == "enc:v1:YWNtZWtleQ=="

    # Rotate all encrypted values in one tx.
    with helper.write.helper() as tx:
        rotated = repos.secrets.rotate_all_encrypted(
            tx,
            lambda old: "enc:v1:cm90YXRlZA==",
            "cli-rotate",
        )
        assert rotated == 2
        assert repos.secrets.get_config_secret(tx, "ldap_bind_pw") == "enc:v1:cm90YXRlZA=="
        assert repos.secrets.delete_config_secret(tx, "ldap_bind_pw") is True
        assert repos.secrets.delete_config_secret(tx, "ldap_bind_pw") is False

    with svc.write.task("acme") as tx:
        row2 = repos.ops.acme_account_get(tx, "https://acme-v02.api.letsencrypt.org/directory")
        assert row2 is not None and row2.key_enc == "enc:v1:cm90YXRlZA=="


def test_repos_roundtrips_credentials_signin_lockout_federation_sa_ops(pg_store: Any) -> None:
    """Exercise every remaining repository method across all 11 non-audit repos."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    # Roles + Users + Credentials
    with helper.write.helper() as tx:
        r = repos.roles.create_role(
            tx,
            role_id="lab_tech",
            name="Lab Tech",
            sections={"spools": 2},
            functions={"enterprise.users": 1},
        )
        assert r.admin_class is False
        r2 = repos.roles.update_role(tx, "lab_tech", name="Lab Technician")
        assert r2.name == "Lab Technician"

        u = repos.users.create_local(
            tx,
            username="tech1",
            display_name="Tech One",
            email="tech1@example.test",
            role_id="lab_tech",
            phc=_TEST_PHC,
            must_change_password=True,
        )
        assert repos.credentials.get_password_phc(tx, u.id)[1] == _TEST_PHC
        new_pw_id = repos.credentials.set_password(tx, u.id, _TEST_PHC_2, history_keep=5, clear_must_change=True)
        assert new_pw_id.startswith("cr_")
        hist = repos.credentials.get_password_history(tx, u.id, limit=5)
        assert hist == [_TEST_PHC_2, _TEST_PHC]

        tid, _ = repos.credentials.begin_pending_totp(tx, u.id, _TEST_SEED, name="Phone")
        assert repos.credentials.get_pending_totp(tx, u.id) == (tid, _TEST_SEED)
        with pytest.raises(TypeError):
            repos.credentials.get_pending_totp(tx, u.id, tid)  # type: ignore[misc]
        assert repos.credentials.get_pending_totp(tx, u.id, credential_id=tid) == (tid, _TEST_SEED)
        assert repos.credentials.get_pending_totp(tx, u.id, credential_id="cr_nonexistent0000") is None
        updated_seed = "enc:v2:dXBkYXRlZHNlZWQxMjM0"
        repos.credentials.update_pending_totp_seed(tx, tid, updated_seed)
        assert repos.credentials.get_pending_totp(tx, u.id, credential_id=tid) == (tid, updated_seed)
        meta, rec_id = repos.credentials.confirm_pending_totp(tx, u.id, tid, 42, _TEST_REC_HASHES)
        assert repos.credentials.get_pending_totp(tx, u.id) is None
        assert meta.state == "active"
        assert rec_id.startswith("cr_")
        got_totp = repos.credentials.get_totp_for_update(tx, u.id)
        assert got_totp == (tid, updated_seed, 42)
        repos.credentials.update_totp_step(tx, tid, 43)
        matched_rec = repos.credentials.consume_recovery_code(tx, u.id, lambda h: h == _TEST_REC_HASHES[0])
        assert matched_rec == rec_id
        assert repos.credentials.consume_recovery_code(tx, u.id, lambda h: h == _TEST_REC_HASHES[0]) is None

        exp = repos.credentials.issue_enrol_code(tx, u.id, "$s1$s$codehash", "admin")
        assert exp > datetime.now(timezone.utc)
        assert repos.credentials.consume_enrol_code(tx, u.id) == "$s1$s$codehash"
        assert repos.credentials.consume_enrol_code(tx, u.id) is None

        aid, cnt = repos.credentials.helper_attempt_reserve(tx, u.id, 60, 2)
        assert aid is not None and cnt == 1
        repos.credentials.helper_attempt_refund(tx, aid)

        assert repos.credentials.clear_second_factors(tx, u.id) == 2

        # LDAP issuer claim
        ldap_u = repos.users.create_external(
            tx,
            source="ldap",
            issuer="ldaps://old.example",
            subject="uid=1",
            username="ldap1",
            display_name="LDAP 1",
            email="",
            role_id="viewer",
        )
        claimed = repos.users.claim_ldap_issuer(tx, "ldaps://old.example", "ldaps://new.example")
        assert claimed == [ldap_u.id]

        # Service accounts
        sa_tok = _sha256("fka_secret_token_1")
        sa = repos.service_accounts.create_account(
            tx,
            name="ci-bot",
            token_hash=sa_tok,
            role_id="viewer",
            owner_id=u.id,
            created_by="cli",
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            allowed_cidrs=("10.0.0.0/8",),
        )
        assert sa.id.startswith("sa_")
        assert sa.allowed_cidrs == ("10.0.0.0/8",)

        # SCIM token hash
        scim_h = _sha256("scim-bearer")
        repos.federation.scim_token_set_hash(tx, scim_h)
        # stored as sha256 of the presented hash: the presented one matches, the stored one (from a dump) never does
        assert repos.federation.scim_token_get_hash(tx) == hashlib.sha256(scim_h).digest()
        assert repos.federation.scim_token_matches(tx, scim_h) is True
        assert repos.federation.scim_token_matches(tx, repos.federation.scim_token_get_hash(tx)) is False
        repos.federation.scim_token_set_hash(tx, None)
        assert repos.federation.scim_token_get_hash(tx) is None

        # Code grant
        grant_exp = repos.sessions.code_grant_issue(
            tx, ref_hash=_sha256("grant-1"), client="127.0.0.1", admin_level=True, ttl_s=60
        )
        assert grant_exp > datetime.now(timezone.utc)

        # Proof upsert + single-use take
        pref = _sha256("proof-ref-1")
        repos.signin.proof_upsert(
            tx, ref_hash=pref, user_id=u.id, satisfied=("password",), amr=("pwd",), credential_ids=(new_pw_id,)
        )
        taken_proof = repos.signin.proof_take(tx, pref)
        assert taken_proof is not None and taken_proof.user_id == u.id
        assert repos.signin.proof_take(tx, pref) is None

    # Service-side pending, lockout, federation, SA use/disable, revocations, notes, cleanup
    now = datetime.now(timezone.utc)
    with svc.write.task("signin") as tx:
        p_hash = _sha256("pending-1")
        repos.signin.pending_put(
            tx,
            ref_hash=p_hash,
            user_id=None,
            client_kind="browser",
            client_type="hub",
            client_ip="127.0.0.1",
            network="",
            pkce_challenge="",
            redirect_uri="",
            first_method=None,
            amr=(),
            phishing_resistant=False,
            satisfied=(),
        )
        assert repos.signin.pending_get(tx, p_hash) is not None
        assert repos.signin.pending_add_satisfied(
            tx, p_hash, user_id=u.id, provider_id="password", first_method="local", amr=("pwd",), phishing_resistant=False
        ) is True
        assert repos.signin.pending_fail(tx, p_hash) == 1
        taken = repos.signin.pending_take(tx, p_hash)
        assert taken is not None and taken.satisfied == ("password",) and taken.fails == 1
        assert repos.signin.pending_take(tx, p_hash) is None

        # Lockout + markers
        r1 = repos.lockout.attempt_reserve(tx, "u:tech1", 60, 2)
        assert r1.reservation is not None and r1.recent == 1
        r2 = repos.lockout.attempt_reserve(tx, "u:tech1", 60, 2)
        assert r2.reservation is not None and r2.recent == 2
        r3 = repos.lockout.attempt_reserve(tx, "u:tech1", 60, 2)
        assert r3.reservation is None and r3.recent == 2
        # no session of an account behind the key was minted just now: the refund returns r2 alone, never r1
        repos.lockout.attempt_refund(tx, r2.reservation, clear_key=True)
        r4 = repos.lockout.attempt_reserve(tx, "u:tech1", 60, 2)
        assert r4.reservation is not None and r4.recent == 2

        repos.lockout.marker_set(tx, "dev:abc", now + timedelta(minutes=10))
        assert repos.lockout.marker_live(tx, "dev:abc") is not None
    # a prefix delete is the helper's maintenance (or the built-in administrator's), never the service's tasks
    with pytest.raises(PermissionDenied):
        with svc.write.task("maintenance") as tx:
            repos.lockout.marker_delete_prefix(tx, "dev:")
    with helper.write.helper() as tx:
        assert repos.lockout.marker_delete_prefix(tx, "dev:") == 1
    with svc.write.task("signin") as tx:
        assert repos.lockout.marker_live(tx, "dev:abc") is None

        # SAML & OIDC flows/claims
        repos.federation.saml_request_put(tx, "saml_req_id_1234567890", "127.0.0.1", "")
        sreq = repos.federation.saml_request_take(tx, "saml_req_id_1234567890")
        assert sreq is not None and sreq.client == "127.0.0.1"
        assert repos.federation.saml_request_take(tx, "saml_req_id_1234567890") is None
        assert repos.federation.saml_assertion_claim(tx, "assert-1", now + timedelta(minutes=5)) is True
        assert repos.federation.saml_assertion_claim(tx, "assert-1", now + timedelta(minutes=5)) is False

        st_hash = _sha256("oidc-state-1")
        repos.federation.oidc_flow_put(
            tx,
            state_hash=st_hash,
            nonce="nonce-1",
            code_verifier="cv-1",
            redirect_uri="https://hub/cb",
            client="127.0.0.1",
            network="",
            pending_ref=None,
        )
        oflow = repos.federation.oidc_flow_take(tx, st_hash)
        assert oflow is not None and oflow.nonce == "nonce-1"
        assert repos.federation.oidc_flow_take(tx, st_hash) is None
        jti_h = _sha256("logout-jti-1")
        assert repos.federation.oidc_jti_claim(tx, jti_h, now + timedelta(minutes=5)) is True
        assert repos.federation.oidc_jti_claim(tx, jti_h, now + timedelta(minutes=5)) is False

        # Service account use note
        repos.service_accounts.note_use(tx, sa.id, "10.0.0.42")

        # Ops note
        repos.ops.note_set(tx, "forwarded_loopback", "127.0.0.1")

    # disabling a key is the helper's maintenance, never the service's
    with pytest.raises(PermissionDenied):
        with svc.write.task("maintenance") as tx:
            repos.service_accounts.disable(tx, sa.id, "owner_removed")
    with helper.write.helper() as tx:
        repos.service_accounts.disable_as_helper(tx, sa.id, "owner_removed")
    with svc.write.task("maintenance") as tx:
        rev_at = repos.sessions.revocation_note(tx, u.id)
        assert repos.sessions.revoked_at(tx, u.id) == rev_at
        cleaned = repos.ops.cleanup_expired_flows(tx, limit=100)
        assert cleaned >= 0

    with helper.read.helper() as tx:
        note = repos.ops.note_get(tx, "forwarded_loopback")
        assert note is not None and note[1] == "127.0.0.1"
        accts = repos.service_accounts.list_accounts(tx, include_inactive=True)
        found_sa = next(a for a in accts if a.id == sa.id)
        assert found_sa.active is False
        assert found_sa.disabled_reason == "owner_removed"
        assert found_sa.last_used_at is not None

    with helper.write.helper() as tx:
        assert repos.lockout.clear_all_counters(tx) >= 1
        assert repos.sessions.revoke_all(tx) >= 0
        assert repos.service_accounts.revoke_account(tx, sa.id) is True
        assert repos.users.delete_user(tx, u.id) is True
        assert repos.roles.delete_role(tx, "lab_tech") is True


def test_ops_new_id_collision_retry_helper(pg_store: Any) -> None:
    """_with_id_retry retries SQLSTATE 23505 on PK constraints and raises ConstraintViolation on non-PK duplicates."""
    helper = pg_store["helper"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        u1 = repos.users.create_local(
            tx,
            username="dup_target",
            display_name="Dup",
            email="",
            role_id="viewer",
            phc=_TEST_PHC,
        )
        attempts = {"n": 0}

        def _colliding_once() -> str:
            attempts["n"] += 1
            if attempts["n"] == 1:
                tx.cur.execute(
                    "INSERT INTO identity.app_user (id, username, source, role_id) "
                    "VALUES (%s, 'temp_retry_user', 'local', 'viewer')",
                    (u1.id,),
                )
            tx.cur.execute(
                "INSERT INTO identity.app_user (username, source, role_id) "
                "VALUES ('temp_retry_user', 'local', 'viewer') RETURNING id"
            )
            return str(tx.cur.fetchone()[0])

        new_id = repos._with_id_retry(
            tx,
            _colliding_once,
            pk_constraints=("app_user_pkey", "app_user_id_pk"),
        )
        assert attempts["n"] == 2
        assert new_id != u1.id and new_id.startswith("usr_")

        # Non-PK duplicate (same username) raises ConstraintViolation without retry loop exhausting.
        with pytest.raises(ConstraintViolation):
            repos.users.create_local(
                tx,
                username="dup_target",
                display_name="Dup2",
                email="",
                role_id="viewer",
                phc=_TEST_PHC,
            )


def test_helper_delete_user_sessions_and_pending_totp(pg_store: Any) -> None:
    """delete_user_sessions spares except_session_id and records session_revocation when deleting all."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        u = repos.users.create_local(
            tx,
            username="del_sess_user",
            display_name="Del Sess",
            email="",
            role_id="viewer",
            phc=_TEST_PHC,
        )
        now = datetime.now(timezone.utc)
        sid1, _ = repos.sessions.mint_local(
            tx,
            user_id=u.id,
            token_hash=_sha256("del-sess-1"),
            kind="browser",
            client_type="hub",
            amr=("pwd",),
            aal=1,
            phishing_resistant=False,
            auth_time=now,
            client_ip="127.0.0.1",
            user_agent="pytest",
        )
        sid2, _ = repos.sessions.mint_local(
            tx,
            user_id=u.id,
            token_hash=_sha256("del-sess-2"),
            kind="browser",
            client_type="hub",
            amr=("pwd",),
            aal=1,
            phishing_resistant=False,
            auth_time=now,
            client_ip="127.0.0.1",
            user_agent="pytest",
        )

        # Sparing sid1 deletes only sid2 and does NOT write a revocation watermark.
        removed_partial = repos.sessions.delete_user_sessions(tx, u.id, except_session_id=sid1)
        assert removed_partial == 1
        remaining = repos.sessions.list_sessions(tx, user_id=u.id)
        assert [s.id for s in remaining] == [sid1]

    with svc.write.task("maintenance") as tx:
        assert repos.sessions.revoked_at(tx, u.id) is None

    # Deleting all sessions removes sid1 and records auth.session_revocation for u.id.
    with helper.write.helper() as tx:
        removed_all = repos.sessions.delete_user_sessions(tx, u.id)
        assert removed_all == 1
        assert repos.sessions.list_sessions(tx, user_id=u.id) == []

    with svc.write.task("maintenance") as tx:
        assert repos.sessions.revoked_at(tx, u.id) is not None

    # Expired pending TOTP returns None from get_pending_totp.
    with helper.write.helper() as tx:
        tid, _ = repos.credentials.begin_pending_totp(tx, u.id, _TEST_SEED, ttl_s=60)
        assert repos.credentials.get_pending_totp(tx, u.id, credential_id=tid) == (tid, _TEST_SEED)
        tx.cur.execute(
            "UPDATE identity.credential SET expires_at = now() - interval '10 seconds' WHERE id = %s",
            (tid,),
        )
        assert repos.credentials.get_pending_totp(tx, u.id) is None
        assert repos.credentials.get_pending_totp(tx, u.id, credential_id=tid) is None



@pytest.mark.parametrize("skew", [-10, 10], ids=["hub-clock-behind", "hub-clock-ahead"])
def test_a_good_sign_in_clears_the_tries_whatever_the_hubs_clock_says(pg_store: Any, skew: int) -> None:
    """D926: the database stamps the try and the session; the Hub's `auth_time` decides nothing."""
    helper, svc = pg_store["helper"], pg_store["service"]
    _seed_policy(helper)
    with helper.write.helper() as tx:
        user = repos.users.create_local(tx, username="alice", display_name="Alice", email="alice@example.test",
                                        role_id="administrator", phc=_TEST_PHC)

    def sign_in(token: str) -> None:
        with helper.write.helper() as tx:
            repos.sessions.mint_local(
                tx, user_id=user.id, token_hash=_sha256(token), kind="browser", client_type="hub", amr=("pwd",),
                aal=1, phishing_resistant=False, client_ip="127.0.0.1", user_agent="pytest",
                auth_time=datetime.now(timezone.utc) + timedelta(minutes=skew))

    def two_tries_then_release_one() -> int:
        """Two tries, the second given back as a success: how many stay counted."""
        with svc.write.task("signin") as tx:
            repos.lockout.attempt_reserve(tx, user.id, 900, 10)
            second = repos.lockout.attempt_reserve(tx, user.id, 900, 10).reservation
        between[0]()
        with svc.write.task("signin") as tx:
            repos.lockout.attempt_refund(tx, second, clear_key=True)
            return repos.lockout.attempt_count(tx, user.id, 900)

    between = [lambda: None]    # what happens between the tries and the release
    # a session from before the tries is no success of theirs: the first try stays (the lock-out does not end early)
    sign_in("earlier")
    assert two_tries_then_release_one() == 1
    # a sign-in after the tries clears them (the lock-out does not outlast it)
    between[0] = lambda: sign_in("later")
    assert two_tries_then_release_one() == 0


@pytest.mark.parametrize("skew", [-10, 10], ids=["hub-clock-behind", "hub-clock-ahead"])
def test_an_administrators_delay_lasts_as_long_as_set_whatever_the_hubs_clock_says(pg_store: Any, monkeypatch,
                                                                                  skew: int) -> None:
    from spoolwarden.enterprise.auth.signin import lockout

    class SkewedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=skew)

    monkeypatch.setattr(lockout, "datetime", SkewedClock)
    with pg_store["service"].write.task("signin") as tx:
        lockout._record_admin_delay(tx, "adm_delay:usr_x:10.0.0.1|", 60)
        until = repos.lockout.marker_live(tx, "adm_delay:usr_x:10.0.0.1|")
        tx.cur.execute("SELECT statement_timestamp()")
        left = None if until is None else (until - tx.cur.fetchone()[0]).total_seconds()
    assert left is not None and 30 < left <= 60, left
