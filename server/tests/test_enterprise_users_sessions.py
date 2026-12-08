"""Tests for enterprise users, sessions, PKCE, API auth/RBAC, and setup auth routes."""
from __future__ import annotations

import base64
import hashlib
import html
import re
from urllib.parse import parse_qs, urlparse

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import newnames
from spoolwarden import config, pairing, helper as setup_helper, setup_page
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, sessions, users
from spoolwarden.enterprise.auth import helper_client, password_hash, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos
from spoolwarden.enterprise.users import AuthError, UserError
from spoolwarden.inventory_client import InventoryClient


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Isolate config/state/opt dirs, attach PG store, speed up scrypt, and enable enterprise."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


@pytest.fixture
def sm(spoolman_url):
    s = InventoryClient(spoolman_url)
    s.ensure_fields()
    return s


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _auth(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


# ---------------------------------------------------------------------------
# 1. Users, salted PHC scrypt hashing, lockout, last-active-admin guard
# ---------------------------------------------------------------------------


def test_create_user_and_salted_scrypt_hashing(enterprise_env):
    u1 = users.create_user("alice", "operator", password="correct-horse-battery", display_name="Alice")
    u2 = users.create_user("bob", "viewer", password="correct-horse-battery")

    assert u1["id"].startswith("usr_")
    assert u1["username"] == "alice"
    assert u1["role"] == "operator"
    assert u1["active"] is True
    assert "password_hash" not in u1
    assert "fails" not in u1
    assert not (enterprise_env / "etc" / "enterprise" / "users.xml").exists()

    st = get_store("helper")
    with st.read.helper() as tx:
        p1 = cred_repos.get_password_phc(tx, u1["id"])
        p2 = cred_repos.get_password_phc(tx, u2["id"])
    assert p1 is not None and p2 is not None
    phc1, phc2 = p1[1], p2[1]
    assert phc1.startswith("$scrypt$")
    assert "correct-horse-battery" not in phc1
    assert phc1 != phc2  # distinct random salts
    assert password_hash.verify_password("correct-horse-battery", phc1)
    assert not password_hash.verify_password("wrong-password-123", phc1)


def test_authenticate_local_success_and_lockout_after_5_failures():
    users.create_user("carol", "operator", password="strong-password-123")
    ctx = ClientContext(kind="browser", surface="hub", client_type="hub", client_ip="198.51.100.1")

    # 4 failures then success resets failure counter
    for _ in range(4):
        out = signin.begin("password", {"username": "carol", "password": "wrong-password"}, ctx)
        assert out.state == "REFUSED" and out.http_status == 401

    ok = signin.begin("password", {"username": "CAROL", "password": "strong-password-123"}, ctx)
    assert ok.state == "COMPLETE" and ok.session is not None
    assert ok.session["username"] == "carol"

    # 5 consecutive failures trigger lockout on the 6th attempt even with right password
    for _ in range(5):
        out = signin.begin("password", {"username": "carol", "password": "wrong-password"}, ctx)
        assert out.state == "REFUSED"

    locked = signin.begin("password", {"username": "carol", "password": "strong-password-123"}, ctx)
    assert locked.state == "REFUSED" and locked.http_status in (401, 429)


def test_last_active_admin_guard_on_update_and_delete():
    admin1 = users.create_user("admin1", "administrator", password="admin-password-1")
    viewer = users.create_user("viewer1", "viewer", password="viewer-password-1")

    with pytest.raises(UserError, match="last active administrator"):
        users.delete_user(admin1["id"])

    with pytest.raises(UserError, match="last active administrator"):
        users.update_user(admin1["id"], role="operator")

    with pytest.raises(UserError, match="last active administrator"):
        users.update_user(admin1["id"], active=False)

    # Non-admin can be deleted freely
    users.delete_user(viewer["id"])
    assert users.get_user(viewer["id"]) is None

    # Adding a second active admin allows demoting/deleting the first
    admin2 = users.create_user("admin2", "administrator", password="admin-password-2")
    demoted = users.update_user(admin1["id"], role="operator")
    assert demoted["role"] == "operator"

    # Now admin2 is the last active admin
    with pytest.raises(UserError, match="last active administrator"):
        users.delete_user(admin2["id"])


# ---------------------------------------------------------------------------
# 2. Sessions (browser 8h idle / 24h abs, client 30d sliding) & revocation
# ---------------------------------------------------------------------------


def _age_session(pg_role_conn, statement: str, params: tuple) -> None:
    """Move a session's absolute expiry for a test. The session guard trigger keeps abs_expires_at immutable for
    every database role (that is what it is for), so the test clock runs as the superuser with triggers off for
    this one transaction."""
    with pg_role_conn("postgres") as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(statement, params)
        conn.commit()


def test_browser_session_idle_and_absolute_expiry(pg_role_conn):
    """A browser session's expires_at is its absolute end; idleness is `last_seen_at + idle_s`, decided by
    ctx.begin_user (storage design 5.2.1), with idle_s (browser_idle_s) shorter than the absolute lifetime."""
    u = users.create_user("dana", "operator", password="strong-secret-123!")
    tok, sess = enterprise_seal.mint_test_session(u, kind="browser", auth_method="local")
    assert sess["kind"] == "browser"
    assert sess["abs_expires_at"] >= sess["expires_at"]
    with pg_role_conn("sw_owner") as conn:
        idle_s, life_s = conn.execute(
            "SELECT idle_s, extract(epoch FROM abs_expires_at - created_at) FROM auth.session WHERE id = %s",
            (sess["id"],),
        ).fetchone()
    assert 0 < idle_s < float(life_s)

    # Used within its idle time -> still valid
    _age_session(pg_role_conn, "UPDATE auth.session SET last_seen_at = now() - make_interval(secs => idle_s - 60) "
                 "WHERE id = %s", (sess["id"],))
    assert sessions.validate_session(tok, touch=False) is not None

    # Past its idle time, before its absolute end -> refused by ctx.begin_user
    _age_session(pg_role_conn, "UPDATE auth.session SET last_seen_at = now() - make_interval(secs => idle_s + 1) "
                 "WHERE id = %s", (sess["id"],))
    assert sessions.validate_session(tok) is None


def test_browser_session_absolute_cap(pg_role_conn):
    u = users.create_user("eli", "operator", password="strong-secret-123!")
    tok, sess = enterprise_seal.mint_test_session(u, kind="browser", auth_method="local")

    # Even if the session was just used (its idle time far away), passing abs_expires_at expires it; expires_at can
    # never be later than abs_expires_at (CHECK in auth.session), so both move
    _age_session(
        pg_role_conn,
        "UPDATE auth.session SET last_seen_at = now(), abs_expires_at = now() - interval '1 second', "
        "expires_at = now() - interval '1 second' WHERE id = %s",
        (sess["id"],),
    )
    assert sessions.validate_session(tok) is None


def test_client_session_30d_sliding_and_revocation(pg_role_conn):
    u1 = users.create_user("fay", "operator", password="strong-secret-123!")
    u2 = users.create_user("gus", "viewer", password="strong-secret-123!")

    tok1, s1 = enterprise_seal.mint_test_session(u1, kind="client", auth_method="local")
    tok1b, _ = enterprise_seal.mint_test_session(u1, kind="client", auth_method="local")
    tok2, s2 = enterprise_seal.mint_test_session(u2, kind="client", auth_method="local")

    assert s1["kind"] == "client"
    assert s1["expires_at"] <= s1["abs_expires_at"] + 1.0

    # Backdate expires_at; touching slides expires_at forward again
    with pg_role_conn("sw_owner") as conn:
        conn.execute(
            "UPDATE auth.session SET expires_at = now() + interval '5 days' WHERE id = %s",
            (s1["id"],),
        )
        conn.commit()
    renewed = sessions.validate_session(tok1, touch=True)
    assert renewed is not None
    assert renewed["expires_at"] > s1["expires_at"] - 25 * 86400

    # Revoke single session
    assert sessions.revoke_session(s2["id"]) is True
    assert sessions.revoke_session(s2["id"]) is False
    assert sessions.validate_session(tok2) is None

    # Revoke all sessions for u1
    removed = sessions.revoke_user_sessions(u1["id"])
    assert removed == 2
    assert sessions.validate_session(tok1) is None
    assert sessions.validate_session(tok1b) is None


# ---------------------------------------------------------------------------
# 3. PKCE S256 verification, wrong verifier, single-use replay, 120s expiry
# ---------------------------------------------------------------------------


def test_pkce_s256_exchange_replay_wrong_verifier_and_expiry(pg_role_conn):
    u = users.create_user("hana", "operator", password="strong-secret-123!")
    verifier = "verifier-secret-string-for-pkce-s256-012345"
    challenge = _s256(verifier)
    ctx = ClientContext(kind="client", surface="pkce", client_type="android", client_ip="127.0.0.1")

    # Valid S256 exchange issues a client session recording real first-factor method ("local", D-08)
    code = enterprise_seal.create_test_pkce_code(u, "android", challenge, "spoolwarden://callback")
    out = signin.exchange_pkce(code, verifier, "spoolwarden://callback", ctx)
    assert out.state == "COMPLETE" and out.session is not None
    assert out.session["kind"] == "client"
    assert out.session["auth_method"] == "local"
    assert sessions.validate_session(out.session_token) is not None

    # Single-use replay rejection
    replay = signin.exchange_pkce(code, verifier, "spoolwarden://callback", ctx)
    assert replay.state == "REFUSED" and replay.http_status == 401

    # Wrong verifier rejection (and code is consumed on attempt)
    code2 = enterprise_seal.create_test_pkce_code(u, "android", challenge, "spoolwarden://callback")
    # a well-formed wrong verifier (RFC 7636: 43-128 characters); a malformed one is refused before any lookup
    bad = signin.exchange_pkce(code2, "wrong-verifier-" + "x" * 40, "spoolwarden://callback", ctx)
    assert bad.state == "REFUSED" and bad.http_status == 401
    after_bad = signin.exchange_pkce(code2, verifier, "spoolwarden://callback", ctx)
    assert after_bad.state == "REFUSED" and after_bad.http_status == 401

    # Expired PKCE row rejected
    code3 = enterprise_seal.create_test_pkce_code(u, "android", challenge, "spoolwarden://callback")
    code3_hash = hashlib.sha256(hashlib.sha256(code3.encode("utf-8")).digest()).digest()   # as stored
    with pg_role_conn("sw_owner") as conn:
        conn.execute(
            "UPDATE auth.pkce_code SET expires_at = now() - interval '10 seconds' WHERE code_hash = %s",
            (code3_hash,),
        )
        conn.commit()
    expired = signin.exchange_pkce(code3, verifier, "spoolwarden://callback", ctx)
    assert expired.state == "REFUSED" and expired.http_status == 401


# ---------------------------------------------------------------------------
# 4. Starlette TestClient tests on create_app + setup_page/enterprise_tab
# ---------------------------------------------------------------------------


def test_api_info_enterprise_block_on_and_off(sm):
    c = TestClient(create_app(sm=sm))
    r = c.get("/api/info")
    assert r.status_code == 200
    # the admins_local_only setting (revision 5 §5.6) is published with Enterprise on, so a client can tell an
    # administrator to sign in with a local account; the block with Enterprise off is unchanged
    assert r.json()["enterprise"] == {
        "enabled": True,
        "login_required": False,
        "admins_local_only": True,          # on for a new policy
        "methods": ["local"],
    }

    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    policy.save_policy(pol)
    assert c.get("/api/info").json()["enterprise"]["login_required"] is True

    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    c_off = TestClient(create_app(sm=sm))
    assert c_off.get("/api/info").json()["enterprise"] == {
        "enabled": False,
        "login_required": False,
        "methods": [],
    }


def _sign_in_methods(providers: list[dict]) -> list[str]:
    from spoolwarden.enterprise.auth import registry

    names: list[str] = []
    for p in providers:
        name = registry.sign_in_method(registry.get(p["id"]))
        if name not in names:
            names.append(name)
    return names


def test_anonymous_factor_list_is_the_public_first_factor_list_on_both_surfaces(sm):
    users.create_user("known_u", "viewer", password="known-password-123")
    kit = TestClient(create_app(sm=sm))
    info_methods = kit.get("/api/info").json()["enterprise"]["methods"]
    assert info_methods

    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    hub = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")

    bodies = []
    for client, path in ((kit, "/api/auth/factors/available"), (hub, "/auth/factors/available")):
        r = client.get(path)
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        provs = r.json()["providers"]
        # an anonymous list equals the /api/info methods, holds first factors only and no session-only field
        assert _sign_in_methods(provs) == info_methods
        assert provs and all("first" in p["roles"] for p in provs)
        assert all("enrolled" not in p for p in provs)
        # role=second from an anonymous caller still answers the first factors only
        assert client.get(path, params={"role": "second"}).content == r.content
        # a known and an unknown username give byte-identical answers
        known = client.get(path, params={"username": "known_u", "role": "all"})
        unknown = client.get(path, params={"username": "no_such_user_here", "role": "all"})
        assert known.status_code == unknown.status_code == 200
        assert known.content == unknown.content == r.content
        bodies.append(r.json())
    # the same shape on both routes
    assert bodies[0] == bodies[1]

    # a signed-in caller gets its own account's list, with the session-only `enrolled` field
    login = kit.post("/api/auth/login", json={"username": "known_u", "password": "known-password-123"})
    assert login.status_code == 200, login.text
    own = kit.get("/api/auth/factors/available", params={"role": "all"}, headers=_auth(login.json()["token"]))
    assert own.status_code == 200, own.text
    assert own.headers["cache-control"] == "no-store"
    own_provs = own.json()["providers"]
    assert own_provs and all("enrolled" in p for p in own_provs)
    assert {"first", "second"} <= {r for p in own_provs for r in p["roles"]}


def test_api_auth_login_exchange_me_logout_rbac_and_pairing(sm):
    viewer = users.create_user("view_u", "viewer", password="viewer-password-123")
    op = users.create_user("op_u", "operator", password="operator-password-123")

    pol = policy.load_policy()
    pol["toggles"]["rbac"] = True
    policy.save_policy(pol)

    c = TestClient(create_app(sm=sm))

    # /api/auth/login success & failure
    bad = c.post("/api/auth/login", json={"username": "view_u", "password": "wrong"})
    assert bad.status_code == 401

    login = c.post("/api/auth/login", json={"username": "view_u", "password": "viewer-password-123", "client": "pc-sync"})
    assert login.status_code == 200
    body = login.json()
    tok = body["token"]
    assert body["user"]["id"] == viewer["id"]
    assert body["role"] == "viewer"
    assert body["client"] == "pc-sync"

    # /api/auth/me with Bearer token
    me = c.get("/api/auth/me", headers=_auth(tok))
    assert me.status_code == 200
    assert me.json()["user"]["username"] == "view_u"
    assert me.json()["role"] == "viewer"

    # RBAC 403 (never 401) when viewer lacks RW permission on PATCH /api/spools/1
    denied = c.patch("/api/spools/1", headers=_auth(tok), json={"remaining_weight": 500})
    assert denied.status_code == 403
    assert denied.json()["error"] == "forbidden"

    # /api/auth/logout revokes the session
    out = c.post("/api/auth/logout", headers=_auth(tok))
    assert out.status_code == 200
    assert out.json() == {"logged_out": True}
    assert c.get("/api/auth/me", headers=_auth(tok)).status_code == 401

    # Expired/revoked fks_ user token returns 401 session_expired
    expired = c.get("/api/auth/me", headers=_auth("fks_expired_or_revoked_token"))
    assert expired.status_code == 401
    assert expired.json()["error"] == "session_expired"
    assert expired.json()["code"] == "session_expired"

    # /api/auth/exchange with PKCE S256
    verifier = "client-pkce-verifier-1234567890-0123456789a"
    code = enterprise_seal.create_test_pkce_code(op, "android", _s256(verifier), "spoolwarden://cb")
    ex = c.post("/api/auth/exchange", json={"code": code, "code_verifier": verifier,
                                            "redirect_uri": "spoolwarden://cb"})
    assert ex.status_code == 200, ex.text
    ex_tok = ex.json()["token"]
    assert ex.json()["role"] == "operator"
    assert c.get("/api/auth/me", headers=_auth(ex_tok)).status_code == 200

    # Replay /api/auth/exchange fails with 401
    assert c.post("/api/auth/exchange", json={"code": code, "code_verifier": verifier,
                                              "redirect_uri": "spoolwarden://cb"}).status_code == 401

    # Existing pairing.issue() device tokens still work alongside enterprise, held to their role while RBAC is on
    dev_tok = pairing.redeem_code(pairing.issue().code)
    dev_me = c.get("/api/auth/me", headers=_auth(dev_tok))
    assert dev_me.status_code == 200
    assert dev_me.json()["device"] is not None
    assert c.get("/api/spools", headers=_auth(dev_tok)).status_code == 200
    dev_unpair = c.delete("/api/pair", headers=_auth(dev_tok))
    assert dev_unpair.status_code == 403 and dev_unpair.json()["error"] == "forbidden"


def test_setup_page_and_enterprise_tab_auth_routes():
    users.create_user("web_admin", "administrator", password="web-admin-password-123")

    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Login sets __Host-fk_session cookie
    r = c.post("/auth/login", headers=origin_hdr, json={"username": "web_admin", "password": "web-admin-password-123"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert newnames.SESSION_COOKIE in c.cookies

    # /auth/me reflects authenticated user
    me = c.get("/auth/me")
    assert me.status_code == 200
    assert me.json()["authenticated"] is True
    assert me.json()["user"]["username"] == "web_admin"

    # /auth/client-login asks first (F-031): its consent page's same-origin POST redirects with the PKCE code
    verifier = "setup-pkce-verifier-1234567890-0123456789ab"
    ask = c.get(
        "/auth/client-login",
        params={"redirect_uri": "http://127.0.0.1:9999/cb", "code_challenge": _s256(verifier), "state": "xyz"},
    )
    assert ask.status_code == 200
    form = {html.unescape(k): html.unescape(v)
            for k, v in re.findall(r"<input type='hidden' name='([^']*)' value='([^']*)'>", ask.text)}
    redir = c.post("/auth/client-login/consent", data=form, headers=origin_hdr, follow_redirects=False)
    assert redir.status_code == 302
    loc = urlparse(redir.headers["location"])
    qs = parse_qs(loc.query)
    assert qs["state"] == ["xyz"]
    ex_out = signin.exchange_pkce(
        qs["code"][0],
        verifier,
        "http://127.0.0.1:9999/cb",
        ClientContext(kind="client", surface="pkce", client_type="client", client_ip="127.0.0.1"),
    )
    assert ex_out.state == "COMPLETE"
    assert sessions.validate_session(ex_out.session_token) is not None

    # /auth/logout clears cookie and revokes session
    out = c.post("/auth/logout", headers=origin_hdr)
    assert out.status_code == 200
    assert c.get("/auth/me").json()["authenticated"] is False


def test_password_history_and_common_password_denylist():
    pol = policy.load_policy()
    pol["password"]["history_count"] = 2
    pol["password"]["check_common"] = True
    policy.save_policy(pol)

    # Common password rejected when check_common=True
    with pytest.raises(UserError, match="common"):
        users.create_user("histuser", "operator", password="password123456")

    # Allowed when check_common=False
    pol["password"]["check_common"] = False
    policy.save_policy(pol)
    u = users.create_user("histuser", "operator", password="first-unique-password-1")

    pol["password"]["check_common"] = True
    policy.save_policy(pol)

    # Cannot reuse current password
    with pytest.raises(UserError, match="used recently"):
        users.set_password(u["id"], "first-unique-password-1")

    # Rotate once -> first-unique-password-1 is in history[0], still blocked
    users.set_password(u["id"], "second-unique-password-2")
    with pytest.raises(UserError, match="used recently"):
        users.set_password(u["id"], "first-unique-password-1")

    # Rotate again -> history_count=2 retains [third, second], so first-unique-password-1 has aged out
    users.set_password(u["id"], "third-unique-password-3")
    users.set_password(u["id"], "first-unique-password-1")

    # Password containing username or repeated characters is rejected (L1)
    with pytest.raises(UserError, match="username"):
        users.create_user("alice", "operator", password="alice-secret-123")
    with pytest.raises(UserError, match="distinct characters"):
        users.create_user("alice", "operator", password="aaaaaaaaaaaa")


def test_set_password_revokes_other_sessions():
    u = users.create_user("pwrev", "operator", password="initial-password-123")
    tok1, s1 = enterprise_seal.mint_test_session(u, kind="browser")
    tok2, _ = enterprise_seal.mint_test_session(u, kind="browser")

    users.set_password(u["id"], "rotated-password-123", keep_session_id=s1["id"])
    assert sessions.validate_session(tok1) is not None
    assert sessions.validate_session(tok2) is None

    users.set_password(u["id"], "rotated-password-456")
    assert sessions.validate_session(tok1) is None


def test_client_abs_s_cap_max_sessions_and_revoke_all(pg_role_conn):
    pol = policy.load_policy()
    pol["sessions"]["client_sliding_s"] = 1000
    pol["sessions"]["client_abs_s"] = 1500
    pol["sessions"]["max_sessions_per_user"] = 2
    policy.save_policy(pol)

    u = users.create_user("capuser", "operator", password="cap-password-1234")
    tok1, s1 = enterprise_seal.mint_test_session(u, kind="client")
    assert s1["abs_expires_at"] >= s1["expires_at"]

    # Touching caps sliding extension at abs_expires_at
    _age_session(
        pg_role_conn,
        "UPDATE auth.session SET expires_at = now() + interval '100 seconds', "
        "abs_expires_at = now() + interval '500 seconds' WHERE id = %s",
        (s1["id"],),
    )
    v1 = sessions.validate_session(tok1, touch=True)
    assert v1 is not None
    assert v1["expires_at"] <= v1["abs_expires_at"] + 1.0

    # Past abs_expires_at -> expired (expires_at never later than abs_expires_at: CHECK in auth.session)
    _age_session(
        pg_role_conn,
        "UPDATE auth.session SET abs_expires_at = now() - interval '1 second', "
        "expires_at = now() - interval '1 second' WHERE id = %s",
        (s1["id"],),
    )
    assert sessions.validate_session(tok1) is None

    # max_sessions_per_user = 2 evicts oldest in auth.session_mint
    t_a, _ = enterprise_seal.mint_test_session(u, kind="browser")
    t_b, _ = enterprise_seal.mint_test_session(u, kind="browser")
    t_c, _ = enterprise_seal.mint_test_session(u, kind="browser")
    assert sessions.validate_session(t_a) is None
    assert sessions.validate_session(t_b) is not None
    assert sessions.validate_session(t_c) is not None

    # revoke_all_sessions clears all remaining sessions
    u2 = users.create_user("otheruser", "viewer", password="other-password-123")
    t_d, _ = enterprise_seal.mint_test_session(u2, kind="browser")
    revoked_count = sessions.revoke_all_sessions()
    assert revoked_count >= 3
    assert sessions.validate_session(t_b) is None
    assert sessions.validate_session(t_c) is None
    assert sessions.validate_session(t_d) is None


def test_must_change_password_and_ip_rate_limit():
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    pol["toggles"]["local_accounts"] = True
    pol["password"]["ip_rate_max"] = 3
    pol["password"]["ip_rate_window_s"] = 60
    policy.save_policy(pol)
    sessions.clear_rate_limits()

    users.create_user(
        "forcechg",
        "operator",
        password="initial-password-123",
        must_change_password=True,
    )

    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Login succeeds with must_change_password=True (restricted session)
    r = c.post("/auth/login", headers=origin_hdr, json={"username": "forcechg", "password": "initial-password-123"})
    assert r.status_code == 200, r.text
    assert r.json()["must_change_password"] is True

    # /auth/change-password updates password and clears must_change_password
    chg = c.post(
        "/auth/change-password",
        headers=origin_hdr,
        json={"current_password": "initial-password-123", "new_password": "brand-new-password-456"},
    )
    assert chg.status_code == 200, chg.text
    assert chg.json()["ok"] is True

    updated_u = users.get_by_username("forcechg")
    assert updated_u is not None
    assert updated_u["must_change_password"] is False
    assert users.verify_local_password(updated_u["id"], "brand-new-password-456") is True

    # check_ip_rate_limit direct + /auth/login 429 enforcement (ip_rate_max=3; 1 hit used above)
    r2 = c.post("/auth/login", headers=origin_hdr, json={"username": "forcechg", "password": "wrong"})
    assert r2.status_code == 401
    r3 = c.post("/auth/login", headers=origin_hdr, json={"username": "forcechg", "password": "wrong"})
    assert r3.status_code == 401
    r4 = c.post("/auth/login", headers=origin_hdr, json={"username": "forcechg", "password": "wrong"})
    assert r4.status_code == 429
    assert int(r4.headers["Retry-After"]) >= 1
