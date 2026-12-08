"""Concurrency, cap, single-use race, and foreign-context leak tests."""
from __future__ import annotations

import base64
import hashlib
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import pytest

from spoolwarden.enterprise.store import repos

_TEST_PHC = "$scrypt$ln=17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
_TEST_SEED = "enc:v2:dGVzdHNlZWQxMjM0NTY="
_TEST_REC_HASHES = [f"$s1$salt{i:02d}$hashvalue{i:02d}" for i in range(1, 5)]


def _sha256(raw: str) -> bytes:
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _pkce_s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")


def _seed_policy(helper_store: Any, *, max_sessions: int = 5) -> None:
    doc = "<enterprise-policy version=\"1\"/>"
    with helper_store.write.helper() as tx:
        repos.policy.append_version(
            tx,
            document=doc,
            document_sha256=_sha256(doc),
            typed_cols={
                "toggles_on": ["multiuser_login", "local_accounts", "oidc_login", "saml_login"],
                "admins_local_only": False,
                "password_max_age_days": 0,
                "browser_idle_s": 1800,
                "browser_abs_s": 28800,
                "client_sliding_s": 2592000,
                "client_abs_s": 7776000,
                "sso_client_sliding_s": 86400,
                "sso_client_abs_s": 604800,
                "max_sessions_per_user": max_sessions,
                "manager_min_aal": 1,
                "admin_min_aal": 1,
                "audit_keep_days": 400,
            },
            source_settings=[
                {"source": "oidc", "issuer": "https://idp.example.test", "jit": True, "default_role": "viewer"},
                {"source": "saml", "issuer": "https://saml.example.test", "jit": True, "default_role": "viewer"},
            ],
            group_rules=[],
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
            reason="concurrency-seed",
        )


class _ConnTx:
    """Minimal Tx adapter over a dedicated per-thread psycopg cursor."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur


def _run_parallel_on_role(
    pg_role_conn: Callable[[str], Any],
    role: str,
    n_tasks: int,
    worker_fn: Callable[[Any, int], Any],
    *,
    max_conns: int = 4,
) -> list[Any]:
    """Run n_tasks concurrently across <= max_conns dedicated connections.

    Stays within the role's CONNECTION LIMIT of 8 alongside the store's own pool (service writes hold up to 4):
    the dedicated connections are closed on return, so calls one after another never add up."""
    pool_size = min(max_conns, n_tasks)
    conns: queue.Queue[Any] = queue.Queue()
    opened: list[Any] = []
    for _ in range(pool_size):
        opened.append(pg_role_conn(role))
        conns.put(opened[-1])

    barrier = threading.Barrier(pool_size)
    barrier_passed = threading.Event()
    barrier_lock = threading.Lock()
    entered = [0]

    def _run_one(idx: int) -> Any:
        conn = conns.get()
        try:
            with barrier_lock:
                should_wait = entered[0] < pool_size
                if should_wait:
                    entered[0] += 1
            if should_wait:
                barrier.wait(timeout=10.0)
                barrier_passed.set()
            return worker_fn(conn, idx)
        finally:
            conns.put(conn)

    try:
        with ThreadPoolExecutor(max_workers=pool_size) as ex:
            futures = [ex.submit(_run_one, i) for i in range(n_tasks)]
            return [f.result(timeout=30.0) for f in futures]
    finally:
        for conn in opened:
            conn.close()


def test_parallel_session_mint_never_exceeds_cap(pg_store: Any, pg_role_conn: Any) -> None:
    """20 parallel auth.session_mint calls for one account never exceed max_sessions_per_user."""
    helper = pg_store["helper"]
    max_sessions = 4
    _seed_policy(helper, max_sessions=max_sessions)

    with helper.write.helper() as tx:
        local_u = repos.users.create_local(
            tx,
            username="race_local",
            display_name="Race Local",
            email="",
            role_id="viewer",
            phc=_TEST_PHC,
        )
        fed_u = repos.users.create_external(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="race-sub",
            username="race_fed",
            display_name="Race Fed",
            email="",
            role_id="viewer",
        )

    now = datetime.now(timezone.utc)

    def _mint_local(conn: Any, idx: int) -> str:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('maintenance')")
                sid, _ = repos.sessions.mint_local(
                    _ConnTx(cur),
                    user_id=local_u.id,
                    token_hash=_sha256(f"local-race-tok-{idx}"),
                    kind="browser",
                    client_type="hub",
                    amr=("pwd",),
                    aal=1,
                    phishing_resistant=False,
                    auth_time=now,
                    client_ip="127.0.0.1",
                    user_agent="race",
                )
                return sid

    sids_local = _run_parallel_on_role(pg_role_conn, "sw_helper_w", 20, _mint_local)
    assert len(set(sids_local)) == 20

    with helper.read.helper() as tx:
        live_local = repos.sessions.list_sessions(tx, user_id=local_u.id)
        assert len(live_local) == max_sessions

    def _mint_fed(conn: Any, idx: int) -> str:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.sessions.mint_federated(
                    _ConnTx(cur),
                    token_hash=_sha256(f"fed-race-tok-{idx}"),
                    user_id=fed_u.id,
                    kind="browser",
                    client_type="hub",
                    auth_method="oidc",
                    amr=("fed",),
                    idp_acr="",
                    auth_time=now,
                    client_ip="127.0.0.1",
                    user_agent="race",
                )

    sids_fed = _run_parallel_on_role(pg_role_conn, "sw_service_w", 20, _mint_fed)
    assert len(set(sids_fed)) == 20

    with helper.read.helper() as tx:
        live_fed = repos.sessions.list_sessions(tx, user_id=fed_u.id)
        assert len(live_fed) == max_sessions


def test_50_way_attempt_reserve_exact_cap(pg_store: Any, pg_role_conn: Any) -> None:
    """50 concurrent api.attempt_reserve calls with max=10 grant exactly 10 reservations and refuse 40."""
    _seed_policy(pg_store["helper"])
    max_attempts = 10

    def _reserve(conn: Any, _idx: int) -> Any:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.lockout.attempt_reserve(_ConnTx(cur), "u:flood_target", 300, max_attempts)

    results = _run_parallel_on_role(pg_role_conn, "sw_service_w", 50, _reserve)
    granted = [r for r in results if r.reservation is not None]
    refused = [r for r in results if r.reservation is None]
    assert len(granted) == max_attempts
    assert len(refused) == 40
    assert all(r.recent == max_attempts for r in refused)

    # Verify exact row count in auth.attempt.
    with pg_store["helper"].read.helper() as tx:
        tx.cur.execute("SELECT count(*) FROM auth.attempt WHERE key = 'u:flood_target'")
        assert int(tx.cur.fetchone()[0]) == max_attempts


def test_single_use_races_pkce_pending_proof_saml_oidc_recovery(pg_store: Any, pg_role_conn: Any) -> None:
    """Concurrent consumers racing on single-use tokens/claims/codes yield exactly one winner."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        u_local = repos.users.create_local(
            tx, username="su_local", display_name="SU Local", email="", role_id="viewer", phc=_TEST_PHC
        )
        u_fed = repos.users.create_external(
            tx,
            source="oidc",
            issuer="https://idp.example.test",
            subject="su-sub",
            username="su_fed",
            display_name="SU Fed",
            email="",
            role_id="viewer",
        )
        tid, _ = repos.credentials.begin_pending_totp(tx, u_local.id, _TEST_SEED)
        repos.credentials.confirm_pending_totp(tx, u_local.id, tid, 1, _TEST_REC_HASHES)
        repos.credentials.issue_enrol_code(tx, u_local.id, "$s1$s$ec", "admin")

    now = datetime.now(timezone.utc)
    verifier = "x" * 64
    challenge = _pkce_s256(verifier)
    fed_code_h = _sha256("race-pkce-fed")
    loc_code_h = _sha256("race-pkce-loc")
    pending_h = _sha256("race-pending")
    proof_h = _sha256("race-proof")
    oidc_state_h = _sha256("race-oidc-state")
    jti_h = _sha256("race-jti")

    with svc.write.task("signin") as tx:
        repos.sessions.pkce_put_federated(
            tx,
            code_hash=fed_code_h,
            user_id=u_fed.id,
            client_type="android",
            code_challenge=challenge,
            redirect_uri="spoolwarden://auth/callback",
            auth_method="oidc",
            amr=("fed",),
            idp_acr="",
            auth_time=now,
        )
        repos.signin.pending_put(
            tx,
            ref_hash=pending_h,
            user_id=u_fed.id,
            client_kind="browser",
            client_type="hub",
            client_ip="127.0.0.1",
            network="",
            pkce_challenge="",
            redirect_uri="",
            first_method="oidc",
            amr=("fed",),
            phishing_resistant=False,
            satisfied=("oidc",),
        )
        repos.federation.saml_request_put(tx, "saml_race_req_12345678", "127.0.0.1", "")
        repos.federation.oidc_flow_put(
            tx,
            state_hash=oidc_state_h,
            nonce="n",
            code_verifier="v",
            redirect_uri="https://hub/cb",
            client="127.0.0.1",
            network="",
            pending_ref=None,
        )

    with helper.write.helper() as tx:
        repos.sessions.pkce_put_local(
            tx,
            code_hash=loc_code_h,
            user_id=u_local.id,
            client_type="pc-sync",
            code_challenge=challenge,
            redirect_uri="http://127.0.0.1:9999/cb",
            amr=("pwd",),
            aal=1,
            phishing_resistant=False,
            auth_time=now,
        )
        repos.signin.proof_upsert(
            tx, ref_hash=proof_h, user_id=u_local.id, satisfied=("password",), amr=("pwd",), credential_ids=()
        )

    # 1. Federated PKCE exchange race
    def _ex_fed(conn: Any, idx: int) -> str:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.sessions.pkce_exchange_federated(
                    _ConnTx(cur),
                    code_hash=fed_code_h,
                    verifier_s256=challenge,
                    redirect_uri="spoolwarden://auth/callback",      # the code's own: the exchange requires it
                    token_hash=_sha256(f"f-tok-{idx}"),
                    client_ip=None,
                    user_agent="",
                ).status

    fed_statuses = _run_parallel_on_role(pg_role_conn, "sw_service_w", 12, _ex_fed)
    assert fed_statuses.count("ok") == 1
    assert fed_statuses.count("invalid") == 11

    # 2. Local PKCE exchange race
    def _ex_loc(conn: Any, idx: int) -> str:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('maintenance')")
                return repos.sessions.pkce_exchange_local(
                    _ConnTx(cur),
                    code_hash=loc_code_h,
                    verifier_s256=challenge,
                    redirect_uri=None,
                    token_hash=_sha256(f"l-tok-{idx}"),
                    client_ip=None,
                    user_agent="",
                ).status

    loc_statuses = _run_parallel_on_role(pg_role_conn, "sw_helper_w", 12, _ex_loc)
    assert loc_statuses.count("ok") == 1
    assert loc_statuses.count("invalid") == 11

    # 3. Pending take race
    def _take_pending(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.signin.pending_take(_ConnTx(cur), pending_h) is not None

    assert _run_parallel_on_role(pg_role_conn, "sw_service_w", 12, _take_pending).count(True) == 1

    # 4. Proof take race
    def _take_proof(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('maintenance')")
                return repos.signin.proof_take(_ConnTx(cur), proof_h) is not None

    assert _run_parallel_on_role(pg_role_conn, "sw_helper_w", 12, _take_proof).count(True) == 1

    # 5. SAML request take & assertion claim races
    def _take_saml(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.federation.saml_request_take(_ConnTx(cur), "saml_race_req_12345678") is not None

    assert _run_parallel_on_role(pg_role_conn, "sw_service_w", 12, _take_saml).count(True) == 1

    def _claim_saml(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.federation.saml_assertion_claim(
                    _ConnTx(cur), "saml-assertion-race-1", now + timedelta(minutes=5)
                )

    assert _run_parallel_on_role(pg_role_conn, "sw_service_w", 12, _claim_saml).count(True) == 1

    # 6. OIDC flow take & JTI claim races
    def _take_oidc(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.federation.oidc_flow_take(_ConnTx(cur), oidc_state_h) is not None

    assert _run_parallel_on_role(pg_role_conn, "sw_service_w", 12, _take_oidc).count(True) == 1

    def _claim_jti(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('signin')")
                return repos.federation.oidc_jti_claim(_ConnTx(cur), jti_h, now + timedelta(minutes=5))

    assert _run_parallel_on_role(pg_role_conn, "sw_service_w", 12, _claim_jti).count(True) == 1

    # 7. Enrol code & recovery code races
    def _take_enrol(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('maintenance')")
                return repos.credentials.consume_enrol_code(_ConnTx(cur), u_local.id) is not None

    assert _run_parallel_on_role(pg_role_conn, "sw_helper_w", 12, _take_enrol).count(True) == 1

    def _take_rec(conn: Any, _idx: int) -> bool:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT ctx.begin_task('maintenance')")
                return repos.credentials.consume_recovery_code(
                    _ConnTx(cur), u_local.id, lambda h: h == _TEST_REC_HASHES[1]
                ) is not None

    assert _run_parallel_on_role(pg_role_conn, "sw_helper_w", 12, _take_rec).count(True) == 1


def test_pending_and_federation_per_client_caps_under_concurrency(pg_store: Any, pg_role_conn: Any) -> None:
    """Per-client cap of 20 holds strictly under concurrent inserts for pending, SAML, and OIDC flows."""
    _seed_policy(pg_store["helper"])

    def _put_pending(conn: Any, idx: int) -> bool:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT ctx.begin_task('signin')")
                    repos.signin.pending_put(
                        _ConnTx(cur),
                        ref_hash=_sha256(f"cap-pending-{idx}"),
                        user_id=None,
                        client_kind="browser",
                        client_type="hub",
                        client_ip="192.0.2.10",
                        network="",
                        pkce_challenge="",
                        redirect_uri="",
                        first_method=None,
                        amr=(),
                        phishing_resistant=False,
                        satisfied=(),
                    )
            return True
        except Exception:
            return False

    ok_pending = _run_parallel_on_role(pg_role_conn, "sw_service_w", 30, _put_pending)
    assert ok_pending.count(True) == 20
    assert ok_pending.count(False) == 10

    def _put_saml(conn: Any, idx: int) -> bool:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT ctx.begin_task('signin')")
                    repos.federation.saml_request_put(
                        _ConnTx(cur), f"saml_cap_req_{idx:08d}", "192.0.2.11", ""
                    )
            return True
        except Exception:
            return False

    ok_saml = _run_parallel_on_role(pg_role_conn, "sw_service_w", 28, _put_saml)
    assert ok_saml.count(True) == 20
    assert ok_saml.count(False) == 8

    def _put_oidc(conn: Any, idx: int) -> bool:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT ctx.begin_task('signin')")
                    repos.federation.oidc_flow_put(
                        _ConnTx(cur),
                        state_hash=_sha256(f"cap-oidc-{idx}"),
                        nonce="n",
                        code_verifier="v",
                        redirect_uri="https://hub/cb",
                        client="192.0.2.12",
                        network="",
                        pending_ref=None,
                    )
            return True
        except Exception:
            return False

    ok_oidc = _run_parallel_on_role(pg_role_conn, "sw_service_w", 28, _put_oidc)
    assert ok_oidc.count(True) == 20
    assert ok_oidc.count(False) == 8


def test_foreign_context_and_returning_leak_guards(pg_store: Any, pg_role_conn: Any) -> None:
    """Foreign, restricted, manager, and contextless callers cannot touch or leak other accounts' rows."""
    helper = pg_store["helper"]
    svc = pg_store["service"]
    _seed_policy(helper)

    with helper.write.helper() as tx:
        repos.roles.create_role(
            tx,
            role_id="user_mgr",
            name="User Manager",
            sections={},
            # level 1: the manager tier (ctx.at_least 'manager' asks ctx.has(fn, 1)); level 2 on an enterprise.*
            # function makes the role administrator-class (0001_base.sql role_admin_class_derive)
            functions={"enterprise.users": 1},
        )
        admin_u = repos.users.create_local(
            tx, username="leak_admin", display_name="Admin", email="", role_id="administrator", phc=_TEST_PHC
        )
        mgr_u = repos.users.create_local(
            tx, username="leak_mgr", display_name="Mgr", email="", role_id="user_mgr", phc=_TEST_PHC
        )
        member_a = repos.users.create_local(
            tx, username="leak_a", display_name="A", email="", role_id="viewer", phc=_TEST_PHC, must_change_password=True
        )
        member_b = repos.users.create_local(
            tx, username="leak_b", display_name="B", email="", role_id="viewer", phc=_TEST_PHC
        )

    now = datetime.now(timezone.utc)
    tok_admin = _sha256("leak-tok-admin")
    tok_mgr = _sha256("leak-tok-mgr")
    tok_a = _sha256("leak-tok-a")
    tok_b = _sha256("leak-tok-b")

    with helper.write.helper() as tx:
        sid_admin, _ = repos.sessions.mint_local(
            tx, user_id=admin_u.id, token_hash=tok_admin, kind="browser", client_type="hub",
            amr=("pwd",), aal=1, phishing_resistant=False, auth_time=now, client_ip=None, user_agent="",
        )
        sid_mgr, _ = repos.sessions.mint_local(
            tx, user_id=mgr_u.id, token_hash=tok_mgr, kind="browser", client_type="hub",
            amr=("pwd",), aal=1, phishing_resistant=False, auth_time=now, client_ip=None, user_agent="",
        )
        sid_a, _ = repos.sessions.mint_local(
            tx, user_id=member_a.id, token_hash=tok_a, kind="browser", client_type="hub",
            amr=("pwd",), aal=1, phishing_resistant=False, auth_time=now, client_ip=None, user_agent="",
        )
        sid_b, _ = repos.sessions.mint_local(
            tx, user_id=member_b.id, token_hash=tok_b, kind="browser", client_type="hub",
            amr=("pwd",), aal=1, phishing_resistant=False, auth_time=now, client_ip=None, user_agent="",
        )

    # Restricted member A cannot revoke B's session or set ops notes, but CAN revoke own session.
    with svc.write.user(tok_a) as (tx, urow):
        assert "change_password" in urow.restrictions
        assert repos.sessions.revoke(tx, sid_b) is False
        with pytest.raises(Exception):
            repos.ops.note_set(tx, "restricted_note", "nope")

    # Manager cannot revoke admin's session or record revocation_note for admin or '*'.
    with svc.write.user(tok_mgr) as (tx, _):
        assert repos.sessions.revoke(tx, sid_admin) is False
    with svc.write.user(tok_mgr) as (tx, _):
        with pytest.raises(Exception):                 # an account it may not manage: refused (ctx.may_manage)
            repos.sessions.revoke_user(tx, admin_u.id)
    # a refused statement aborts its transaction, so each refusal gets its own (in one, every later statement would
    # fail as "current transaction is aborted" and prove nothing)
    for subject in (admin_u.id, "*"):
        with svc.write.user(tok_mgr) as (tx, _):
            with pytest.raises(Exception):
                repos.sessions.revocation_note(tx, subject)
    # A manager with enterprise.users READ only cannot revoke member B's session: a revocation needs RW and a role
    # covering B's (ctx.may_manage).
    with svc.write.user(tok_mgr) as (tx, _):
        assert repos.sessions.revoke(tx, sid_b) is False

    # Contextless sw_service_w calls to api.* are refused with 42501.
    conn = pg_role_conn("sw_service_w")
    for call_sql, params in (
        ("SELECT api.session_touch(%s)", (sid_admin,)),
        ("SELECT api.session_revoke(%s)", (sid_admin,)),
        ("SELECT api.revoked_at(%s)", (admin_u.id,)),
        ("SELECT api.config_secret_get(%s)", ("ldap_bind_pw",)),
        ("SELECT api.note_set(%s, %s)", ("no_ctx", "val")),
        ("SELECT api.cleanup_expired_flows(10)", ()),
    ):
        with pytest.raises(Exception):
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(call_sql, params)

    # Admin session and manager session are still intact.
    with helper.read.helper() as tx:
        live_ids = {s.id for s in repos.sessions.list_sessions(tx)}
        assert sid_admin in live_ids
        assert sid_mgr in live_ids
        assert sid_a in live_ids
        assert sid_b in live_ids                       # the read-only manager's revoke was refused


# the internal helpers that take the array ctx._get() verified (0002_ctx_rls.sql): a caller that could run them
# would hand them a forged context
_CTX_P_HELPERS = (
    ("ctx._has_p(text[], text, smallint)", "SELECT ctx._has_p(%s::text[], 'enterprise.users', 1::smallint)"),
    ("ctx._is_admin_p(text[])", "SELECT ctx._is_admin_p(%s::text[])"),
    ("ctx._at_least_p(text[], text, text)", "SELECT ctx._at_least_p(%s::text[], 'admin', NULL)"),
    ("ctx._visible_users_p(text[], text)", "SELECT ctx._visible_users_p(%s::text[], 'enterprise.users')"),
    ("ctx._floor_ok_p(text[], text, boolean)", "SELECT ctx._floor_ok_p(%s::text[], 'admin', false)"),
    ("ctx._own_account_p(text[])", "SELECT ctx._own_account_p(%s::text[])"),
)
_LOGIN_ROLES = ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup")


def test_ctx_p_helpers_are_executable_by_no_login_role(pg_role_conn: Any) -> None:
    """No login role (and no definer role but their owner sw_ctx) may execute the ctx._*_p helpers, and a call with
    a forged administrator array is refused with 42501."""
    import psycopg

    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        for sig, _call in _CTX_P_HELPERS:
            cur.execute("SELECT pg_catalog.pg_get_userbyid(p.proowner), "
                        "       pg_catalog.has_function_privilege('public', p.oid, 'EXECUTE') "
                        "  FROM pg_catalog.pg_proc p WHERE p.oid = %s::regprocedure", (sig,))
            fn_owner, public_exec = cur.fetchone()
            assert fn_owner == "sw_ctx", sig
            assert public_exec is False, f"PUBLIC may execute {sig}"
            for role in (*_LOGIN_ROLES, "sw_views", "sw_api", "sw_mint"):
                cur.execute("SELECT pg_catalog.has_function_privilege(%s, %s::regprocedure, 'EXECUTE')", (role, sig))
                assert cur.fetchone()[0] is False, f"{role} may execute {sig}"
    # closed at once: sw_owner and sw_backup allow two connections each (bootstrap.sql)
    owner.close()

    forged = ["c1", "user", "usr_forged", "administrator", "2", "", "", "0", "0", "x", "0", "0", "00"]
    for role in _LOGIN_ROLES:
        conn = pg_role_conn(role)
        try:
            for sig, call in _CTX_P_HELPERS:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        with conn.cursor() as cur:
                            cur.execute(call, (forged,))
        finally:
            conn.close()
