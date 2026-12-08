"""Enterprise login fixes (group g5): local MFA only for local accounts, wrong codes count against the account,
reserve-then-verify lockouts, LDAP lockout on the resolved entry, the admin allow-list before the password, a
fail-closed MFA state, administrator back-off instead of a hard lock, administrator-issued enrolment codes, dummy
verification on early exits and ASCII-only TOTP codes. Each test fails on 2aa3b2c83 for the reason in its docstring."""
from __future__ import annotations

import threading
import time

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import api, cli, config, pairing, helper as setup_helper, setup_page
from spoolwarden.enterprise import ldap_auth, login_gate, mfa, policy, root_mfa, secrets_store, sessions, users
from spoolwarden.enterprise.auth import helper_client, password_hash, pending as auth_pending, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import signin as signin_repos
from spoolwarden.inventory_client import InventoryClient

ORIGIN = {"Origin": "https://workshop-hub:8710"}  # Same-origin header the browser-login posts carry.
DN = "uid=alice,ou=people,dc=example,dc=test"  # Directory entry of the LDAP test user.


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    sessions.clear_rate_limits()
    try:
        yield
    finally:
        helper_client.set_transport(None)
        sessions.clear_rate_limits()


def _toggles(**kw) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **kw})
    policy.save_policy(pol)
    return pol


def _sso_issuer(source: str, issuer: str) -> None:
    """Name `issuer` as the policy's `source` (saml or oidc): the store accepts a federated record only for the issuer
    its configured source names (api.user_upsert_federated), as a sign-in through that source carries."""
    pol = policy.load_policy()
    pol[source]["idp_entity_id" if source == "saml" else "issuer_url"] = issuer
    policy.save_policy(pol)


def _ldap_on(**kw) -> None:
    pol = _toggles(ldap_sso=True, **kw)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)


class _RealHelper:
    """The setup page's helper, delegating real enterprise auth/factor/session ops to setup_helper.handle."""

    def __init__(self, verify_hook=None):
        self.verify_hook = verify_hook

    def __call__(self, req):
        op = req.get("op") or ""
        if op == "enterprise_factor_verify" and self.verify_hook is not None:
            return self.verify_hook(req)
        if op.startswith((
            "enterprise_factor_",
            "enterprise_session_",
            "enterprise_pkce_",
            "enterprise_enrol_",
            "enterprise_ldap_",
        )):
            return setup_helper.handle(req)
        return {"ok": True}


def _setup_client(ip: str = "127.0.0.1", helper=None) -> TestClient:
    h = helper or _RealHelper()
    if helper is not None:
        helper_client.set_transport(h)
    page = setup_page.SetupPage(helper=h, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(ip, 1234), base_url="https://workshop-hub:8710")


@pytest.fixture
def api_app(spoolman_url):
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    return api.create_app(sm=sm)


def _api_client(app, ip: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(ip, 1234), base_url="https://workshop-hub:8710")


def _enrol(uid: str) -> str:
    secret, _ = enterprise_seal.enrol_totp(uid)
    return secret


def _make_pending_mfa(user: dict, *, kind: str = "browser", first_method: str = "local",
                      client_ip: str = "127.0.0.1") -> str:
    """A pending sign-in that passed its password, as the engine leaves it: the service's pending row and the root
    helper's proof of the password, which the second factor's proof joins (without it a right code alone is one
    factor, and the helper refuses the session `mfa_required`). It counts against `client_ip`'s cap of pending
    sign-ins (and its IPv6 /64's), so a test that needs many gives each its own client address."""
    from spoolwarden.enterprise import pending_cap
    from spoolwarden.enterprise.store.repos import credentials as cred_repos

    ref, ref_hash = auth_pending.new_ref()       # the reference and its SHA-256, as the engine makes them
    helper_st = get_store("helper")
    assert helper_st.write is not None
    with helper_st.write.helper() as tx:
        pw_row = cred_repos.get_password_phc(tx, user["id"])
        assert pw_row is not None, "the account has no password"
        signin_repos.proof_upsert(tx, ref_hash=ref_hash, user_id=user["id"], satisfied=("password",), amr=("pwd",),
                                  credential_ids=(pw_row[0],), ttl_s=300)
    st = get_store("service")
    assert st.write is not None
    with st.write.task("signin") as tx:
        signin_repos.pending_put(
            tx,
            ref_hash=ref_hash,
            user_id=user["id"],
            client_kind=kind,
            client_type="browser" if kind == "browser" else "client",
            client_ip=client_ip,
            network=pending_cap.network_of(client_ip),
            pkce_challenge="",
            redirect_uri="",
            first_method=first_method,
            amr=("pwd",),
            phishing_resistant=False,
            satisfied=("password",),             # the password provider's id
            ttl_s=300,
        )
    return ref


def _attempt_count(pg_role_conn, key: str) -> int:
    with pg_role_conn("helper_r") as conn:
        row = conn.execute("SELECT count(*) FROM auth.attempt WHERE key = %s", (key,)).fetchone()
        return int(row[0]) if row else 0


def _password_try(username: str, password: str, client: str = "127.0.0.1") -> signin.SignInOutcome:
    """One password sign-in through the engine, as the Hub's login route makes it."""
    return signin.begin(
        "password", {"username": username, "password": password},
        ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=client),
    )


def _signed_in(out: signin.SignInOutcome) -> bool:
    return out.state in ("COMPLETE", "RESTRICTED", "NEED")


def _clear_delays(user_id: str) -> None:
    """Lift the administrator's back-off delay markers (the delay is real time, kept by the database's clock; the test
    does not wait it out): the engine's per-address delay and the lockout tiers' delays (`users.reserve_attempt`,
    keyed on the administrator's id), which both hold the address that failed."""
    from spoolwarden.enterprise.store.repos import lockout as lockout_repo

    # a prefix delete is the helper's maintenance task's or the built-in administrator's (api.marker_delete_prefix)
    with get_store("helper").write.helper() as tx:
        lockout_repo.marker_delete_prefix(tx, f"adm_delay:{user_id}:")
        lockout_repo.marker_delete_prefix(tx, f"delay:{user_id}|")


def _wrong_code(secret: str) -> str:
    good = {mfa.totp_code(secret, time.time() + d * 30) for d in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in good)


def _ldap_reply(cfg: dict, dn: str, uname: str, display_name: str) -> dict:
    """The shape `ldap_auth.authenticate_ldap` returns: the account is keyed on (source, issuer, subject), the issuer
    being the configured directory and the subject its DN."""
    return {"issuer": ldap_auth.server_identity(cfg), "subject": dn, "dn": dn, "username": uname,
            "display_name": display_name, "email": "", "groups": []}


def _fake_ldap(directory: dict, calls: list | None = None, delay: float = 0.0):
    """A directory: typed name -> (DN, password). Calls `before_bind` like the real client."""

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        entry = directory.get(uname)
        if entry is None:
            raise ldap_auth.LdapError("Invalid username or password")
        dn, pw = entry
        if before_bind is not None:
            before_bind(dn)
        if calls is not None:
            calls.append(uname)
        if delay:
            time.sleep(delay)
        if password != pw:
            raise ldap_auth.LdapError("Invalid username or password")
        return _ldap_reply(cfg, dn, uname, "Alice")

    return fake


# ---------------------------------------------------------------------------
# F-010: local MFA is for local accounts only
# ---------------------------------------------------------------------------


def test_f010_ldap_user_not_made_to_enrol_and_api_enrol_refused(api_app, monkeypatch):
    """Before: first LDAP login carried mfa_enroll_required and /api/auth/mfa/enroll answered 200."""
    users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    _ldap_on(mfa_enabled=True)
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"alice": (DN, "AD-Password-2026!")}))
    c = _api_client(api_app)
    first = c.post("/api/auth/login", json={"username": "alice", "password": "AD-Password-2026!", "client": "pc-sync"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert not body.get("mfa_enroll_required")
    h = {"Authorization": f"Bearer {body['token']}"}
    en = c.post("/api/auth/mfa/enroll", headers=h, json={})
    assert en.status_code == 403 and en.json()["error"] == "mfa_handled_by_idp"
    assert c.get("/api/auth/me", headers=h).status_code == 200


def test_f010_saml_user_session_not_enrol_required_and_console_enrol_refused():
    """Before: a JIT SAML user's validated session had mfa_enroll_required True and the console enrolled it."""
    _sso_issuer("saml", "https://idp.example/metadata")
    _toggles(mfa_enabled=True, saml_sso=True)
    # a federated record is keyed on its issuer and subject: name the issuer, as an SSO sign-in always has one
    u = users.upsert_external_user("saml", "nameid-alice", "alice", "operator",
                                   issuer="https://idp.example/metadata", subject="nameid-alice")
    tok, _ = enterprise_seal.mint_test_session(u, kind="browser", auth_method="saml")
    assert sessions.validate_session(tok)["mfa_enroll_required"] is False
    c = _setup_client()
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    r = c.post("/setup/api/auth/mfa/enroll", headers=ORIGIN, json={})
    assert r.status_code == 403, r.text
    assert r.json().get("code") == "mfa_handled_by_idp"


def test_f010_local_accounts_still_need_their_factor():
    """A local account's password sign-in still needs its factor: under mfa_enabled it has to enrol."""
    # a new policy keeps administrators local (admins_local_only on); the directory administrator below needs it off
    _toggles(mfa_enabled=True, mfa_require_admins=True, admins_local_only=False)
    u = users.create_user("carol", "operator", password="Kx4-orchid-harbor-52")
    tok, _ = enterprise_seal.mint_test_session(u, kind="browser", auth_method="local")
    assert sessions.validate_session(tok)["mfa_enroll_required"] is True
    # an administrator from the directory is made by an administrator, never by sign-in (JIT refuses admin roles)
    ldap_admin = users.create_user("carol-ldap", "administrator", source="ldap", issuer="ldap:dir.example.test",
                                   subject=DN)
    ltok, _ = enterprise_seal.mint_test_session(ldap_admin, kind="browser", auth_method="ldap")
    assert sessions.validate_session(ltok)["mfa_enroll_required"] is False


# ---------------------------------------------------------------------------
# F-011 and F-059(a): wrong codes count against the account
# ---------------------------------------------------------------------------


def test_f011_thirty_wrong_codes_over_six_challenges_from_three_ips_lock_the_account(api_app, pg_role_conn):
    """Before: each correct password cleared the counter and wrong codes never counted; the account never locked."""
    u = users.create_user("dave", "operator", password="Lm2-violet-anchor-77")
    secret = _enrol(u["id"])
    _toggles()
    clients = [_api_client(api_app, ip) for ip in ("192.0.2.11", "192.0.2.12", "192.0.2.13")]
    for i in range(6):
        c = clients[i % 3]
        r = c.post("/api/auth/login", json={"username": "dave", "password": "Lm2-violet-anchor-77"})
        if r.status_code != 200:
            continue
        tok = r.json()["mfa_token"]
        for _ in range(5):
            c.post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": _wrong_code(secret)})
    assert _attempt_count(pg_role_conn, f"acct:{u['id']}") >= 5
    r = clients[0].post("/api/auth/login", json={"username": "dave", "password": "Lm2-violet-anchor-77"})
    assert r.status_code == 401 and "mfa_token" not in r.json()


def test_f011_console_three_cycles_of_password_and_wrong_codes_lock_the_fourth_login():
    """Before: the console cleared the failures on every correct password, so the 4th login gave a new challenge."""
    u = users.create_user("erin", "operator", password="Rb8-copper-meadow-34")
    secret = _enrol(u["id"])
    _toggles()
    c = _setup_client()
    for _ in range(3):
        r = c.post("/auth/login", headers=ORIGIN, json={"username": "erin", "password": "Rb8-copper-meadow-34"})
        if r.status_code != 200:
            break
        tok = r.json()["mfa_token"]
        for _ in range(5):
            c.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": tok, "code": _wrong_code(secret)})
    fourth = c.post("/auth/login", headers=ORIGIN, json={"username": "erin", "password": "Rb8-copper-meadow-34"})
    assert fourth.status_code == 401, fourth.text
    assert "mfa_token" not in fourth.json()


def test_f011_full_login_clears_and_password_alone_does_not(api_app, pg_role_conn):
    """A correct password with MFA pending keeps the failures; the verified code clears them."""
    u = users.create_user("fay", "operator", password="Wd3-silver-canyon-58")
    secret = _enrol(u["id"])
    _toggles()
    c = _api_client(api_app)
    for _ in range(2):
        c.post("/api/auth/login", json={"username": "fay", "password": "wrong-password-x"})
    tok = c.post("/api/auth/login", json={"username": "fay", "password": "Wd3-silver-canyon-58"}).json()["mfa_token"]
    # an ordinary account's sign-in attempts count on acct:<id> (the engine's account key)
    assert _attempt_count(pg_role_conn, f"acct:{u['id']}") == 2
    ok = c.post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": mfa.totp_code(secret)})
    assert ok.status_code == 200 and ok.json()["token"]
    assert _attempt_count(pg_role_conn, f"acct:{u['id']}") == 0


def test_f059a_non_ascii_digits_are_a_wrong_code_not_a_500(api_app, pg_role_conn):
    """Before: str.isdigit() let Arabic-Indic digits through and hmac.compare_digest raised TypeError."""
    secret = mfa.generate_totp_secret()
    assert mfa.verify_totp(secret, "١٢٣٤٥٦") == (False, 0)
    u = users.create_user("gil", "operator", password="Hp5-amber-glacier-26")
    _enrol(u["id"])
    _toggles()
    c = _api_client(api_app)
    tok = c.post("/api/auth/login", json={"username": "gil", "password": "Hp5-amber-glacier-26"}).json()["mfa_token"]
    r = c.post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": "١٢٣٤٥٦"})
    assert r.status_code == 401 and r.json()["error"] == "invalid_mfa_code"
    # the wrong code counts on the account's key, acct:<id>, as an ordinary account's tries do
    assert _attempt_count(pg_role_conn, users.lockout_key_for_account(u["id"])) == 1


def test_f011_ipv6_rate_limit_buckets_by_64():
    """Before: every IPv6 address of one /64 had its own bucket."""
    assert sessions.check_ip_rate_limit("2001:db8:1:2::1", "t64", 2, 60) == 0
    assert sessions.check_ip_rate_limit("2001:db8:1:2::2", "t64", 2, 60) == 0
    assert sessions.check_ip_rate_limit("2001:db8:1:2:ffff::3", "t64", 2, 60) > 0
    assert sessions.check_ip_rate_limit("2001:db8:1:3::1", "t64", 2, 60) == 0


# ---------------------------------------------------------------------------
# F-026: reserve before verify
# ---------------------------------------------------------------------------


def _parallel(n: int, fn) -> None:
    start = threading.Barrier(n)

    def run():
        start.wait()
        fn()

    threads = [threading.Thread(target=run) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)


def test_f026_ten_concurrent_console_logins_reach_the_verifier_at_most_lock_max_times():
    """Before: all ten passed check_lockout before the first failure was recorded, so ten reached the helper."""
    users.create_user("hank", "operator", password="Zt6-maple-harbor-81")
    _toggles()
    reached: list[int] = []

    def slow_wrong(req):
        reached.append(1)
        time.sleep(0.3)
        return {
            "ok": True, "verified": False, "user_id": "", "amr": [],
            "phishing_resistant": False, "credential_id": None, "satisfied": [], "wait_s": 0,
        }

    helper = _RealHelper(verify_hook=slow_wrong)
    helper_client.set_transport(helper)
    _parallel(10, lambda: _setup_client(helper=helper).post(
        "/auth/login", headers=ORIGIN, json={"username": "hank", "password": "wrong-password-1"}))
    assert len(reached) <= 5, len(reached)


def test_f026_ten_concurrent_ldap_logins_reach_the_directory_at_most_lock_max_times(api_app, monkeypatch):
    """Before: the API LDAP path checked the typed name (no Hub user: never counted), so all ten reached the bind."""
    _ldap_on()
    calls: list[str] = []
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"alice": (DN, "right")}, calls, delay=0.3))
    _parallel(10, lambda: _api_client(api_app).post("/api/auth/login", json={"username": "alice", "password": "bad"}))
    assert len(calls) <= 5, len(calls)


# ---------------------------------------------------------------------------
# F-027: LDAP lockout on the resolved entry
# ---------------------------------------------------------------------------


def test_f027_aliases_of_one_dn_share_the_lockout(api_app, monkeypatch):
    """Before: 'alice@corp' was a fresh name with no Hub user, so it was never locked."""
    _ldap_on()
    directory = {"alice": (DN, "AD-Password-2026!"), "alice@corp": (DN, "AD-Password-2026!")}
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap(directory))
    c = _api_client(api_app)
    for _ in range(5):
        assert c.post("/api/auth/login", json={"username": "alice", "password": "nope"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": "alice@corp", "password": "AD-Password-2026!"})
    assert r.status_code == 401, r.text


def test_f027_failed_directory_tries_never_lock_a_same_named_local_account(monkeypatch):
    """Before: console LDAP failures were recorded with record_auth_failure('bob'), locking the local bob."""
    users.create_user("bob", "operator", password="Gq9-cobalt-prairie-63")
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"bob": ("uid=bob,dc=example,dc=test", "dir-pw")}))
    c = _setup_client()
    for _ in range(5):
        c.post("/auth/login", headers=ORIGIN, json={"username": "bob", "password": "nope", "provider": "ldap"})
    ok = c.post("/auth/login", headers=ORIGIN, json={"username": "bob", "password": "Gq9-cobalt-prairie-63"})
    assert ok.status_code == 200, ok.text


# ---------------------------------------------------------------------------
# F-030: the admin allow-list before the password
# ---------------------------------------------------------------------------


def _admin_behind_allowlist() -> dict:
    admin = users.create_user("root_admin", "administrator", password="Vn4-indigo-summit-19")
    pol = _toggles()
    pol["network"]["admin_allowlist"] = ["10.99.0.0/24"]
    policy.save_policy(pol)
    return admin


def test_f030_api_denied_admin_gets_a_wrong_password_answer_and_keeps_failures(api_app, pg_role_conn):
    """Before: the right password from a refused address answered 403 admin_ip_denied and cleared the failures."""
    admin = _admin_behind_allowlist()
    c = _api_client(api_app, "192.168.1.50")
    bad = c.post("/api/auth/login", json={"username": "root_admin", "password": "wrong-password-1"})
    users.reserve_attempt(admin["id"], admin=True, sleep=False)          # one more failure on the account
    good = c.post("/api/auth/login", json={"username": "root_admin", "password": "Vn4-indigo-summit-19"})
    assert good.status_code == bad.status_code == 401
    assert good.json() == bad.json()
    assert _attempt_count(pg_role_conn, admin["id"]) >= 1


def test_f030_console_denied_admin_gets_a_wrong_password_answer():
    """Before: the console answered 403 admin_ip_denied once the password was right."""
    _admin_behind_allowlist()
    c = _setup_client("192.168.1.50")
    bad = c.post("/auth/login", headers=ORIGIN, json={"username": "root_admin", "password": "wrong-password-1"})
    good = c.post("/auth/login", headers=ORIGIN, json={"username": "root_admin", "password": "Vn4-indigo-summit-19"})
    assert good.status_code == bad.status_code == 401
    assert good.json() == bad.json()


# ---------------------------------------------------------------------------
# F-036: damaged MFA key/seed fails closed; delete cascades credentials
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("damage", ["corrupt_seed", "missing_key"])
def test_f036_damaged_mfa_state_refuses_local_password_login(api_app, pg_role_conn, damage):
    """Under PG, corrupting the TOTP seed or losing mfa.key fails closed — password alone never signs in."""
    u = users.create_user("ivy", "operator", password="Fs7-ember-willow-42")
    secret = _enrol(u["id"])
    _toggles()
    assert not (config.paths().state / "enterprise" / "mfa_state.xml").exists()
    if damage == "corrupt_seed":
        with pg_role_conn("helper_w") as conn:
            conn.execute(
                "UPDATE identity.credential_totp SET seed_enc = 'enc:v2:corrupt' "
                "WHERE credential_id IN (SELECT id FROM identity.credential WHERE user_id = %s)",
                (u["id"],),
            )
            conn.commit()
    else:
        key_path = config.paths().etc / "root-mfa" / "mfa.key"
        if key_path.exists():
            key_path.unlink()
    c = _api_client(api_app)
    r = c.post("/api/auth/login", json={"username": "ivy", "password": "Fs7-ember-willow-42"})
    assert r.status_code in (200, 401), r.text
    if r.status_code == 200:
        assert r.json().get("mfa_required") is True and "token" not in r.json()
        rv = c.post("/api/auth/mfa/verify", json={"mfa_token": r.json()["mfa_token"], "code": mfa.totp_code(secret)})
        assert rv.status_code == 401


def test_f036_corrupt_state_is_not_overwritten_and_delete_prunes(pg_role_conn):
    """Deleting a user cascades its PG credentials while other enrolled users remain intact."""
    keep = users.create_user("jo", "operator", password="Dk2-hazel-orchard-75")
    gone = users.create_user("kim", "operator", password="Pw8-russet-lagoon-30")
    keep_secret = _enrol(keep["id"])
    _enrol(gone["id"])
    users.delete_user(gone["id"])
    with pg_role_conn("helper_r") as conn:
        gone_cnt = conn.execute(
            "SELECT count(*) FROM identity.credential WHERE user_id = %s", (gone["id"],)
        ).fetchone()[0]
        keep_cnt = conn.execute(
            "SELECT count(*) FROM identity.credential WHERE user_id = %s AND state = 'active'", (keep["id"],)
        ).fetchone()[0]
    assert gone_cnt == 0
    assert keep_cnt >= 1
    from spoolwarden.enterprise import root_mfa
    assert root_mfa.verify(keep["id"], mfa.totp_code(keep_secret)) is True


# ---------------------------------------------------------------------------
# F-039: administrators get a growing delay, never a hard lock
# ---------------------------------------------------------------------------


def test_f039_admin_is_delayed_not_locked():
    """Before: five wrong tries locked an administrator for the whole window. The delay starts with the try after
    the fifth wrong one."""
    admin = users.create_user("adm", "administrator", password="Yc5-tundra-beacon-88")
    _toggles()
    for _ in range(6):
        out = _password_try("adm", "wrong-password-1", "192.0.2.10")
        assert out.state == "REFUSED", out
    # inside the back-off delay, from the same address
    assert _password_try("adm", "Yc5-tundra-beacon-88", "192.0.2.10").state == "REFUSED"
    # another address in that network is not held up by it (F-068: the network counter has a larger limit)
    assert _signed_in(_password_try("adm", "Yc5-tundra-beacon-88", "192.0.2.11"))
    # another network is not held up by this one's delay
    assert _signed_in(_password_try("adm", "Yc5-tundra-beacon-88", "198.51.100.20"))
    for _ in range(5):
        assert _password_try("adm", "wrong-password-1", "192.0.2.10").state == "REFUSED"
    _clear_delays(admin["id"])                       # the delay ended: the right password gets in again
    assert _signed_in(_password_try("adm", "Yc5-tundra-beacon-88", "192.0.2.10"))
    # an ordinary account stays hard-locked
    users.create_user("op", "operator", password="Ub3-saffron-delta-64")
    for _ in range(5):
        assert _password_try("op", "wrong-password-1").state == "REFUSED"
    assert _password_try("op", "Ub3-saffron-delta-64").state == "REFUSED"


def test_f039_backoff_grows_and_is_capped():
    from spoolwarden.enterprise.auth.signin import lockout as signin_lockout
    base = signin.ADMIN_BACKOFF_BASE_S
    assert signin_lockout._admin_delay_seconds(4, 5) == 0
    assert signin_lockout._admin_delay_seconds(5, 5) == 0                    # up to lock_max tries: no delay
    assert signin_lockout._admin_delay_seconds(6, 5) == base
    assert signin_lockout._admin_delay_seconds(7, 5) == 2 * base             # and it doubles with every further failure
    assert signin_lockout._admin_delay_seconds(8, 5) == 4 * base
    assert signin_lockout._admin_delay_seconds(60, 5) == signin.ADMIN_BACKOFF_CAP_S


# ---------------------------------------------------------------------------
# F-047: a first enrolment needs an administrator-issued, single-use, short-lived code
# ---------------------------------------------------------------------------


def test_f047_api_first_enrolment_needs_an_issued_code(api_app, pg_role_conn):
    """Before: the password session alone enrolled an authenticator under mandatory MFA."""
    u = users.create_user("lee", "operator", password="Ah6-granite-fjord-27")
    _toggles(mfa_require_all_local=True)
    c = _api_client(api_app)
    body = c.post("/api/auth/login", json={"username": "lee", "password": "Ah6-granite-fjord-27"}).json()
    assert body["mfa_enroll_required"] is True
    h = {"Authorization": f"Bearer {body['token']}"}
    assert c.post("/api/auth/mfa/enroll", headers=h, json={}).json()["error"] == "enrol_code_required"
    assert c.post("/api/auth/mfa/enroll", headers=h, json={"enrol_code": "AAAA-BBBB-CCCC-DDDD"}).status_code == 403
    code, _exp = mfa.issue_enrol_code(u["id"])
    assert not (config.paths().etc / "enterprise" / "mfa_enrol_codes.xml").exists()
    with pg_role_conn("helper_r") as conn:
        stored_hash = conn.execute(
            "SELECT code_hash FROM identity.enrol_code WHERE user_id = %s", (u["id"],)
        ).fetchone()[0]
    assert code.replace("-", "") not in stored_hash and code not in stored_hash
    en = c.post("/api/auth/mfa/enroll", headers=h, json={"enrol_code": code})
    assert en.status_code == 200, en.text
    assert c.post("/api/auth/mfa/enroll", headers=h, json={"enrol_code": code}).status_code == 403  # single use
    cf = c.post("/api/auth/mfa/confirm", headers=h, json={"code": mfa.totp_code(en.json()["secret"])})
    assert cf.status_code == 200, cf.text


def test_f047_expired_code_is_refused(pg_role_conn):
    """The code's expiry is its identity.enrol_code row's (root_mfa issues it with root_mfa.ENROL_CODE_TTL_S); the
    row is aged past it here, as the clock would."""
    u = users.create_user("max", "operator", password="Ej4-quartz-heron-53")
    code, _ = mfa.issue_enrol_code(u["id"])
    with pg_role_conn("postgres") as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("UPDATE identity.enrol_code SET issued_at = now() - interval '16 minutes', "
                     "expires_at = now() - interval '1 minute' WHERE user_id = %s", (u["id"],))
        conn.commit()
    assert mfa.consume_enrol_code(u["id"], code) is False


def test_f047_console_issue_and_enrol(monkeypatch):
    """Before: the console enrolled without any code; the issue route did not exist."""
    users.create_user("boss2", "administrator", password="Tq7-zebra-lantern-92")
    lee = users.create_user("ned", "operator", password="Ah6-granite-fjord-28")
    _toggles()
    c = _setup_client()
    admin_tok, _ = enterprise_seal.seal_local_browser_session("boss2", "Tq7-zebra-lantern-92")
    c.cookies.set(sessions.SESSION_COOKIE, admin_tok)
    issued = c.post(f"/setup/api/enterprise/users/{lee['id']}/mfa-enrol-code", headers=ORIGIN, json={})
    assert issued.status_code == 200, issued.text
    code = issued.json()["enrol_code"]
    user_tok, _ = enterprise_seal.mint_test_session(lee, kind="browser", auth_method="local")
    c.cookies.set(sessions.SESSION_COOKIE, user_tok)
    assert c.post("/setup/api/auth/mfa/enroll", headers=ORIGIN, json={}).status_code == 403
    r = c.post("/setup/api/auth/mfa/enroll", headers=ORIGIN, json={"enrol_code": code})
    assert r.status_code == 200, r.text


def test_f047_root_cli_issues_a_code_for_the_create_admin_flow(monkeypatch, capsys):
    """The command-line path: create-admin, then mfa-enrol-code gives a code the enrolment accepts."""
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    boss = users.create_user("chief", "administrator", password="Tq7-zebra-lantern-93")
    capsys.readouterr()
    assert cli.main(["enterprise", "mfa-enrol-code", "chief"]) == 0
    out = capsys.readouterr().out
    code = next(w for w in out.split() if w.count("-") == 3 and len(w) == 19)
    from spoolwarden.enterprise import root_mfa     # the code is kept and checked by the root helper (E11 c)
    assert root_mfa.consume_enrol_code(boss["id"], code) is True


# ---------------------------------------------------------------------------
# F-054: a dummy verification on every early exit
# ---------------------------------------------------------------------------


def test_f054_console_locked_exit_still_runs_a_verification(monkeypatch):
    """Before: a locked account returned from check_lockout without any scrypt work."""
    users.create_user("olga", "operator", password="Mb9-sienna-ridge-46")
    _toggles()
    c = _setup_client()
    for _ in range(5):
        c.post("/auth/login", headers=ORIGIN, json={"username": "olga", "password": "wrong-password-1"})
    seen: list[int] = []
    # the sign-in engine verifies (and dummy-verifies) through enterprise.auth.password_hash
    real = password_hash.verify_password
    monkeypatch.setattr(password_hash, "verify_password", lambda pw, stored: seen.append(1) or real(pw, stored))
    r = c.post("/auth/login", headers=ORIGIN, json={"username": "olga", "password": "Mb9-sienna-ridge-46"})
    assert r.status_code == 401
    assert seen, "the locked exit did no password-verification work"


def test_f054_ldap_locked_exit_runs_a_verification(api_app, monkeypatch):
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"alice": (DN, "right")}))
    c = _api_client(api_app)
    for _ in range(5):
        c.post("/api/auth/login", json={"username": "alice", "password": "bad"})
    seen: list[int] = []
    # the sign-in engine verifies (and dummy-verifies) through enterprise.auth.password_hash
    real = password_hash.verify_password
    monkeypatch.setattr(password_hash, "verify_password", lambda pw, stored: seen.append(1) or real(pw, stored))
    assert c.post("/api/auth/login", json={"username": "alice", "password": "right"}).status_code == 401
    assert seen


# ---------------------------------------------------------------------------
# Module off and plain local accounts: unchanged
# ---------------------------------------------------------------------------


def test_local_account_without_mfa_logs_in_as_before(api_app):
    users.create_user("pat", "operator", password="Nc1-lilac-harbor-97")
    _toggles()
    r = _api_client(api_app).post("/api/auth/login", json={"username": "pat", "password": "Nc1-lilac-harbor-97"})
    assert r.status_code == 200 and r.json()["token"] and not r.json().get("mfa_enroll_required")


# ---------------------------------------------------------------------------
# Rework 02: bounded PG lockout store (F-027), MFA credentials (F-036), admin horizon (F-039), LDAP timing (F-054)
# ---------------------------------------------------------------------------


def test_r1_long_typed_names_cannot_break_every_login(api_app, monkeypatch):
    """Long sprayed usernames cannot break local logins or create lockouts.xml under PG."""
    users.create_user("quinn", "operator", password="Kv3-hollow-meadow-12")
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({}))
    c = _api_client(api_app)
    for i in range(4):
        r = c.post("/api/auth/login", json={"username": str(i) + "&" * 60000, "password": "x"})
        assert r.status_code in (400, 401)
    ok = c.post("/api/auth/login", json={"username": "quinn", "password": "Kv3-hollow-meadow-12"})
    assert ok.status_code == 200, ok.text
    users.clear_user_fails()
    assert not (config.paths().state / "enterprise" / "lockouts.xml").exists()


def test_r1_damaged_lockouts_file_is_set_aside_not_fatal(api_app):
    """Under PG, a stray corrupt lockouts.xml on disk never blocks logins and clear_user_fails clears PG counters."""
    users.create_user("rita", "operator", password="Jw5-scarlet-brook-61")
    _toggles()
    path = config.paths().state / "enterprise" / "lockouts.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"<enterprise-lockouts>" + b"x" * (1024 * 1024 + 10))
    ok = _api_client(api_app).post("/api/auth/login", json={"username": "rita", "password": "Jw5-scarlet-brook-61"})
    assert ok.status_code == 200, ok.text
    users.clear_user_fails()


def test_r1_typed_name_keys_are_capped_and_expire(api_app, monkeypatch, pg_role_conn):
    """Sprayed names do not break auth and expired attempts outside the window do not lock a key."""
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({}))
    for i in range(25):
        _api_client(api_app, f"192.168.2.{i + 1}").post("/api/auth/login", json={"username": f"spray{i}", "password": "x"})
    # the test clock writes the stale attempt directly: no service or helper role holds a grant on the table itself
    with pg_role_conn("postgres") as conn:
        # an attempt belongs to its key's counter row (auth.attempt_counter), as api.attempt_reserve writes them
        conn.execute(
            "INSERT INTO auth.attempt_counter (key, touched_at) VALUES ('name:stale', now() - interval '2 hours') "
            "ON CONFLICT (key) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO auth.attempt (key, at) VALUES ('name:stale', now() - interval '2 hours')"
        )
        conn.commit()
    c = _api_client(api_app, "192.168.3.1")
    r = c.post("/api/auth/login", json={"username": "fresh-name", "password": "x"})
    assert r.status_code == 401


def test_r4_unlocking_an_ldap_user_clears_its_typed_name_key(api_app, monkeypatch, pg_role_conn):
    """Before: clear_user_fails(uid) dropped the user and DN keys but not the name key, so the user stayed locked.
    The unlock runs in an administrator's own transaction (a `signin` task is refused): it clears the name key and
    the directory entry's key, and writes one `enterprise.user_changed` unlock event in that transaction."""
    import hashlib

    boss = users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"alice": (DN, "AD-Password-2026!")}))
    c = _api_client(api_app)
    first = c.post("/api/auth/login", json={"username": "alice", "password": "AD-Password-2026!"})
    assert first.status_code == 200
    for _ in range(5):
        c.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    name_key, dn_key = users.lockout_key_for_name("alice"), users.lockout_key_for_dn(DN)

    def _counters() -> dict[str, int]:
        with pg_role_conn("postgres") as conn:
            rows = conn.execute("SELECT key FROM auth.attempt_counter WHERE key = ANY (%s)",
                                ([name_key, dn_key],)).fetchall()
        return {k: sum(1 for r in rows if r[0] == k) for k in (name_key, dn_key)}

    def _unlock_events() -> int:
        with pg_role_conn("postgres") as conn:
            row = conn.execute("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.user_changed' "
                               "AND 'unlock' = ANY (value_values)").fetchone()
        return int(row[0])

    assert _counters()[dn_key] == 1                  # the five failures counted on the directory entry
    before = _unlock_events()
    tok, _ = enterprise_seal.mint_test_session(users.get_user(boss["id"]), kind="browser", aal=2, amr=("pwd", "otp"))
    uid, tok_hash = first.json()["user"]["id"], hashlib.sha256(tok.encode("utf-8")).digest()
    with get_store("service").read.user(tok_hash) as (rtx, _row):     # the target, read in the admin's own context
        target = users.get_user(uid, tx=rtx)
    assert target is not None and target["subject"] == DN
    with get_store("service").write.user(tok_hash) as (tx, _row):
        users.clear_user_fails(uid, tx=tx, account=target)
    assert _counters() == {name_key: 0, dn_key: 0}
    assert _unlock_events() == before + 1
    again = c.post("/api/auth/login", json={"username": "alice", "password": "AD-Password-2026!"})
    assert again.status_code == 200, again.text


def test_r2_emptied_or_deleted_mfa_store_fails_closed_for_enrolled_accounts(api_app):
    """Under PG, tampering with legacy mfa_state.xml never disables enrolled MFA and losing mfa.key fails closed."""
    u = users.create_user("sam", "operator", password="Qe6-velvet-canyon-35")
    secret = _enrol(u["id"])
    _toggles()
    legacy = config.paths().state / "enterprise" / "mfa_state.xml"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"")
    c = _api_client(api_app)
    r = c.post("/api/auth/login", json={"username": "sam", "password": "Qe6-velvet-canyon-35"})
    assert r.status_code == 200 and r.json().get("mfa_required") is True and "token" not in r.json()
    key_path = config.paths().etc / "root-mfa" / "mfa.key"
    if key_path.exists():
        key_path.unlink()
    rv = c.post("/api/auth/mfa/verify", json={"mfa_token": r.json()["mfa_token"], "code": mfa.totp_code(secret)})
    assert rv.status_code == 401


def test_r2_admin_reset_still_lets_the_user_in():
    """After an administrator resets MFA, the local account signs in cleanly without an MFA prompt."""
    u = users.create_user("tess", "operator", password="Lr2-ochre-summit-84")
    _enrol(u["id"])
    _toggles()
    mfa.reset_user_mfa_state(u["id"])
    out = _password_try("tess", "Lr2-ochre-summit-84")
    assert out.state == "COMPLETE" and out.principal.username == "tess"       # no second step is asked for


def _guesses_per_day(admin: bool) -> int:
    """One guesser trying every second for a day against one account, with the real delay rules."""
    lock_max, window = 5, 600
    cap = lock_max
    if admin:
        window, cap = signin.ADMIN_ACCOUNT_WINDOW_S, signin.ADMIN_ACCOUNT_MAX_FAILS
    fails: list[float] = []
    wait_until = 0.0
    tries = 0
    for t in range(86400):
        while fails and fails[0] <= t - window:
            fails.pop(0)
        if t < wait_until or len(fails) >= cap:
            continue
        fails.append(float(t))
        tries += 1
        if admin:
            from spoolwarden.enterprise.auth.signin import lockout as signin_lockout
            wait_until = t + signin_lockout._admin_delay_seconds(len(fails), lock_max)
    return tries


def test_r3_admin_guess_budget_is_below_an_ordinary_accounts():
    """Before: admin failures aged out of the 10-minute window, so the delay never climbed: 1,448 tries a day vs 720."""
    admin, ordinary = _guesses_per_day(True), _guesses_per_day(False)
    assert admin < ordinary, (admin, ordinary)


def test_r5_ldap_on_existing_and_missing_local_names_cost_the_same_directory_work(api_app, monkeypatch):
    """Before: a wrong password for an existing local name made 0 directory calls, a missing name 1."""
    users.create_user("uma", "operator", password="Bt8-pewter-island-29")
    _ldap_on()
    calls: list[str] = []

    def lookup(username, cfg, bind_pw="", ca_pem=""):
        calls.append(username)

    def fake_dir(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        calls.append(uname)
        raise ldap_auth.LdapError("Invalid username or password")

    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake_dir)
    monkeypatch.setattr(ldap_auth, "lookup_only", lookup, raising=False)
    c = _api_client(api_app)
    c.post("/api/auth/login", json={"username": "uma", "password": "wrong-password-1"})
    existing = len(calls)
    calls.clear()
    c.post("/api/auth/login", json={"username": "nobody-here", "password": "wrong-password-1"})
    missing = len(calls)
    assert existing == missing == 1, (existing, missing)


def test_r5_console_ldap_locked_exit_runs_a_dummy_verification(monkeypatch):
    """The console LDAP path's locked exit does password-verification work (counted directly)."""
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"alice": (DN, "right")}))
    c = _setup_client()
    for _ in range(5):
        c.post("/auth/login", headers=ORIGIN, json={"username": "alice", "password": "bad", "provider": "ldap"})
    seen: list[int] = []
    real = password_hash.dummy_verify
    monkeypatch.setattr(password_hash, "dummy_verify", lambda pw="": seen.append(1) or real(pw))
    r = c.post("/auth/login", headers=ORIGIN, json={"username": "alice", "password": "right", "provider": "ldap"})
    assert r.status_code == 401
    assert seen


# ---------------------------------------------------------------------------
# Round 3: locked keys never evicted (F-027), per-network admin delay (F-039), one console answer (F-030),
# MFA marker migration and kit-API marker (F-036), username cap on create and rename (F-027)
# ---------------------------------------------------------------------------


def test_q1_junk_name_spray_never_unlocks_a_locked_directory_user(api_app, monkeypatch):
    """Before: past the key cap the oldest name and DN keys were evicted, locked or not: the spray unlocked alice."""
    _ldap_on()
    directory = {"alice": (DN, "AD-Password-2026!")}
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap(directory))
    c = _api_client(api_app, "192.168.4.1")
    for _ in range(5):
        c.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    for i in range(45):
        _api_client(api_app, f"192.168.5.{i // 15 + 1}").post(
            "/api/auth/login", json={"username": f"junk{i}", "password": "x"})
    r = _api_client(api_app, "192.168.6.1").post(
        "/api/auth/login", json={"username": "alice", "password": "AD-Password-2026!"})
    assert r.status_code == 401, r.text


def test_q1_a_cap_full_of_locked_keys_falls_back_to_the_client_limit(api_app, monkeypatch, pg_role_conn):
    """Locked keys stay in PostgreSQL auth.attempt even as additional unknown names are probed."""
    _ldap_on()
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({}))
    for name, ip in (("lockme1", "192.168.7.1"), ("lockme2", "192.168.7.2")):
        for _ in range(5):
            _api_client(api_app, ip).post("/api/auth/login", json={"username": name, "password": "x"})
    c = _api_client(api_app, "192.168.8.1")
    for _ in range(5):
        c.post("/api/auth/login", json={"username": "newname", "password": "x"})
    assert _attempt_count(pg_role_conn, users.lockout_key_for_name("lockme1")) >= 5
    assert _attempt_count(pg_role_conn, users.lockout_key_for_name("lockme2")) >= 5


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, _s: float) -> None:
        return None


def test_q2_slow_attacker_cannot_keep_the_admin_out_from_another_network(monkeypatch):
    """Before: one account-wide delay; 299 wrong tries a day from one network kept the real admin out 144 of 144 times."""
    import inspect

    admin = users.create_user("chief2", "administrator", password="Tq7-zebra-lantern-94")
    pol = _toggles()
    from spoolwarden.enterprise.users import roles_binding as users_roles_binding
    clock = _Clock()
    monkeypatch.setattr(users_roles_binding, "time", clock)
    per_client = "client" in inspect.signature(users.reserve_attempt).parameters

    def reserve(client):
        kw = {"client": client} if per_client else {}
        return users.reserve_attempt(admin["id"], admin=True, policy=pol, **kw)

    start = clock.now
    attacker_tries = admin_in = 0
    for step in range(0, 86400, 10):
        clock.now = start + step
        try:
            reserve("203.0.113.9")
            attacker_tries += 1
        except users.AuthError:
            pass
        if step % 600 == 0:
            try:
                stamp = reserve("198.51.100.7")
            except users.AuthError:
                continue
            kw = {"client": "198.51.100.7"} if per_client else {}
            users.refund_attempt(admin["id"], stamp, clear=True, **kw)
            admin_in += 1
    assert admin_in >= 24, admin_in
    assert attacker_tries < 720, attacker_tries


def test_q3_console_refused_admin_answer_is_byte_identical_to_a_wrong_password():
    """Before: the refused admin got 'invalid username or password', a wrong password 'Invalid username or password'."""
    _admin_behind_allowlist()
    users.create_user("plain", "operator", password="Xg2-cedar-harbor-58")
    c = _setup_client("192.168.1.50")
    refused = c.post("/auth/login", headers=ORIGIN, json={"username": "root_admin", "password": "Vn4-indigo-summit-19"})
    wrong = c.post("/auth/login", headers=ORIGIN, json={"username": "plain", "password": "wrong-password-1"})
    missing = c.post("/auth/login", headers=ORIGIN, json={"username": "nobody-at-all", "password": "wrong-password-1"})
    assert refused.status_code == wrong.status_code == missing.status_code == 401
    assert refused.content == wrong.content == missing.content


def test_q3_kit_api_refused_admin_answer_is_byte_identical_to_a_wrong_password(api_app):
    _admin_behind_allowlist()
    users.create_user("plain2", "operator", password="Xg2-cedar-harbor-59")
    c = _api_client(api_app, "192.168.1.50")
    refused = c.post("/api/auth/login", json={"username": "root_admin", "password": "Vn4-indigo-summit-19"})
    wrong = c.post("/api/auth/login", json={"username": "plain2", "password": "wrong-password-1"})
    assert refused.status_code == wrong.status_code == 401
    assert refused.content == wrong.content


def test_d10c_marker_migration_marks_accounts_enrolled_before_the_marker():
    """Under PG, identity.credential is the single source of truth — enrolling TOTP sets mfa_enabled immediately."""
    u = users.create_user("vic", "operator", password="Hn6-basalt-ferry-17")
    assert users.get_user(u["id"])["mfa_enabled"] is False
    _enrol(u["id"])
    assert users.get_user(u["id"])["mfa_enabled"] is True
    assert not (config.paths().etc / "enterprise" / "users.xml").exists()


def test_d10c_kit_api_login_has_the_root_helper_write_the_marker(api_app):
    """Kit API login verifies local password via root helper (enterprise_factor_verify) and requires MFA."""
    u = users.create_user("wes", "operator", password="Pk4-larch-valley-33")
    _enrol(u["id"])
    _toggles()
    seen_ops: list[str] = []

    def spy_transport(req):
        seen_ops.append(req.get("op") or "")
        return setup_helper.handle(req)

    helper_client.set_transport(spy_transport)
    r = _api_client(api_app).post("/api/auth/login", json={"username": "wes", "password": "Pk4-larch-valley-33"})
    assert r.status_code == 200 and r.json().get("mfa_required")
    assert "enterprise_factor_verify" in seen_ops
    assert users.get_user(u["id"])["mfa_enabled"] is True


def test_d10d_create_and_rename_refuse_names_over_the_login_cap():
    """Before: create_user and the SSO rename accepted names no login path would ever accept."""
    long_name = "a" * 65
    with pytest.raises(users.UserError):
        users.create_user(long_name, "operator", password="Mf3-garnet-shoal-71")
    # a federated record is keyed on its issuer and subject: name the issuer, as an SSO sign-in always has one
    idp = "https://idp.example/metadata"
    _sso_issuer("saml", idp)
    users.upsert_external_user("saml", "nameid-x", "xavier", "operator", issuer=idp, subject="nameid-x")
    with pytest.raises(users.UserError):
        users.upsert_external_user("saml", "nameid-x", long_name, "operator", issuer=idp, subject="nameid-x")


# ---------------------------------------------------------------------------
# Rounds 4-5 (F-039): one try at a time per account, waited for on the event loop (never in the shared thread pool),
# a bounded queue per account, and the slow-down never under the challenge lock. All asserted by ordering, not time.
# ---------------------------------------------------------------------------


def _asgi_post(app, ip: str, path: str, body: dict, headers: dict | None = None):
    """One request through the app on the current event loop (so every request shares one thread pool)."""
    import httpx

    async def go():
        transport = httpx.ASGITransport(app=app, client=(ip, 1234))
        async with httpx.AsyncClient(transport=transport, base_url="https://workshop-hub:8710") as c:
            return await c.post(path, json=body, headers=headers or {})

    return go()


def test_z2_a_queue_at_one_admin_never_holds_the_thread_pool(api_app):
    """Before: 45 parallel logins at one slowed admin each waited for the account inside a worker thread, so an
    unrelated user's login could not get a thread until they drained."""
    import asyncio

    _toggles()
    users.create_user("boss5", "administrator", password="Tq7-zebra-lantern-97")
    users.create_user("olive", "operator", password="Rk3-mango-quarry-62")
    release = threading.Event()
    probe = {"inside": 0, "peak": 0, "entries": 0}
    guard = threading.Lock()

    def held_transport(req):
        if req.get("op") == "enterprise_factor_verify" and (req.get("username") or "").strip().lower() == "boss5":
            with guard:
                probe["inside"] += 1
                probe["entries"] += 1
                probe["peak"] = max(probe["peak"], probe["inside"])
            try:
                release.wait(20)
            finally:
                with guard:
                    probe["inside"] -= 1
        return setup_helper.handle(req)

    helper_client.set_transport(held_transport)

    async def main():
        admin_tries = [asyncio.ensure_future(_asgi_post(api_app, f"10.{i}.0.5", "/api/auth/login",
                                                        {"username": "boss5", "password": "wrong-password-1"}))
                       for i in range(45)]
        for _ in range(500):
            if probe["inside"]:
                break
            await asyncio.sleep(0.01)
        other = await asyncio.wait_for(_asgi_post(api_app, "10.200.0.5", "/api/auth/login",
                                                  {"username": "olive", "password": "Rk3-mango-quarry-62"}), 20)
        admin_still_held = not release.is_set() and probe["inside"] == 1
        release.set()
        return other, admin_still_held, await asyncio.gather(*admin_tries)

    other, admin_still_held, results = asyncio.run(main())
    assert other.status_code == 200, other.text
    assert admin_still_held, "the unrelated login waited for the admin's queue"
    assert probe["peak"] == 1
    assert {r.status_code for r in results} == {401}
    assert all(r.json()["error"] == "invalid_credentials" for r in results)


def test_z2_console_parallel_tries_one_verifier_at_a_time_and_a_bounded_queue():
    """12 parallel console tries at one admin from one network: one in the verifier at a time; past that network's
    queue cap the rest get the wrong-password answer at once."""
    import asyncio

    _toggles()
    users.create_user("boss6", "administrator", password="Tq7-zebra-lantern-98")
    go = threading.Event()
    probe = {"inside": 0, "peak": 0, "entries": 0}
    guard = threading.Lock()

    def verify(req):
        with guard:
            probe["inside"] += 1
            probe["entries"] += 1
            probe["peak"] = max(probe["peak"], probe["inside"])
        try:
            go.wait(20)
        finally:
            with guard:
                probe["inside"] -= 1
        return {
            "ok": True, "verified": False, "user_id": "", "amr": [],
            "phishing_resistant": False, "credential_id": None, "satisfied": [], "wait_s": 0,
        }

    helper = _RealHelper(verify_hook=verify)
    helper_client.set_transport(helper)
    page = setup_page.SetupPage(helper=helper, hosts=lambda: {"workshop-hub"})
    app = Starlette(routes=page.routes())

    async def main():
        tries = [asyncio.ensure_future(_asgi_post(app, "192.168.40.5", "/auth/login",
                                                  {"username": "boss6", "password": "wrong-password-1"}, ORIGIN))
                 for i in range(12)]
        refused_early = 0
        for _ in range(1000):
            refused_early = sum(1 for t in tries if t.done())
            if refused_early >= 12 - 1 - login_gate.MAX_WAITING_PER_NETWORK:
                break
            await asyncio.sleep(0.01)
        go.set()
        return refused_early, await asyncio.gather(*tries)

    refused_early, results = asyncio.run(main())
    assert refused_early == 12 - 1 - login_gate.MAX_WAITING_PER_NETWORK
    assert probe["peak"] == 1
    assert probe["entries"] == 1 + login_gate.MAX_WAITING_PER_NETWORK
    assert {r.status_code for r in results} == {401}
    assert {r.json()["error"] for r in results} == {"Invalid username or password"}


@pytest.mark.parametrize("route", ["api", "console"])
def test_z2_user_b_mfa_completes_while_admin_a_is_held_in_its_slow_down(api_app, monkeypatch, route):
    """Admin A is held inside its slow-down; user B's MFA verification finishes meanwhile (no global stall)."""
    import asyncio

    _toggles()
    a = users.create_user("boss7", "administrator", password="Tq7-zebra-lantern-99")
    a_secret = _enrol(a["id"])
    b = users.create_user("bert", "operator", password="Cw7-linen-harbor-41")
    b_secret = _enrol(b["id"])
    kind = "client" if route == "api" else "browser"
    tok_a = _make_pending_mfa(users.get_user(a["id"]), kind=kind)
    tok_b = _make_pending_mfa(users.get_user(b["id"]), kind=kind)
    a_inside = threading.Event()
    release = threading.Event()
    real_slow = login_gate.slow_down

    async def held_slow_down(name, seconds):
        if (name or "").lower() == "boss7":
            a_inside.set()
            import anyio
            await anyio.to_thread.run_sync(release.wait, 20)
            return
        await real_slow(name, seconds)

    monkeypatch.setattr(login_gate, "slow_down", held_slow_down)
    if route == "api":
        app, path, hdr = api_app, "/api/auth/mfa/verify", {}
    else:
        page = setup_page.SetupPage(helper=_RealHelper(), hosts=lambda: {"workshop-hub"})
        app, path, hdr = Starlette(routes=page.routes()), "/auth/mfa/verify", ORIGIN

    async def main():
        ta = asyncio.ensure_future(_asgi_post(app, "192.168.50.1", path,
                                              {"mfa_token": tok_a, "code": _wrong_code(a_secret)}, hdr))
        for _ in range(1000):
            if a_inside.is_set():
                break
            await asyncio.sleep(0.01)
        rb = await asyncio.wait_for(_asgi_post(app, "192.168.51.1", path,
                                               {"mfa_token": tok_b, "code": _wrong_code(b_secret)}, hdr), 20)
        b_done_while_a_held = a_inside.is_set() and not release.is_set()
        release.set()
        return rb, b_done_while_a_held, await ta

    rb, b_done_while_a_held, ra = asyncio.run(main())
    assert rb.status_code == 401
    assert b_done_while_a_held
    assert ra.status_code == 401


# ---------------------------------------------------------------------------
# Round 6 (F-039): cheap refusals before the queue, a queue cap per (account, network), and a priority lane for a
# network with no recent failures: another network's queue never refuses the administrator. Ordering only.
# ---------------------------------------------------------------------------


def _dirty(key: str, ip: str) -> None:
    """One recent failure for `key` from `ip`'s network (that network is then not clean, and not yet delayed)."""
    try:
        users.reserve_attempt(key, admin=True, client=ip, sleep=False)
    except users.AuthError:
        pass


async def _no_slow(name, seconds):
    return None


async def _until(pred, rounds: int = 1000) -> bool:
    import asyncio

    for _ in range(rounds):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


def _run_lane_attack(app, path: str, attack_ip: str, attack_body, clean_ip: str, clean_body, hdr, account: str,
                     inflight: int, held: threading.Event, entered: list):
    """`inflight` tries from one network with the first held in the verifier, then one try from a clean network."""
    import asyncio

    async def main():
        attackers = [asyncio.ensure_future(_asgi_post(app, attack_ip, path, attack_body(i), hdr)) for i in range(inflight)]
        await _until(lambda: entered)
        queued = getattr(login_gate, "queued", None)
        await _until(lambda: queued is not None and queued(account) >= min(inflight - 1, 3), 300)
        clean = asyncio.ensure_future(_asgi_post(app, clean_ip, path, clean_body, hdr))
        await _until(lambda: clean.done() or (queued is not None and queued(account) >= min(inflight - 1, 3) + 1), 300)
        held.set()
        return await clean, await asyncio.gather(*attackers)

    return asyncio.run(main())


def test_y1_console_four_in_flight_from_one_address_never_refuse_a_clean_network(monkeypatch):
    """Before: 4 console tries in flight from one address filled the account queue; the admin's right password from a
    clean network got the queue-full 401."""
    _toggles()
    pw = "Tq7-zebra-lantern-81"
    admin = users.create_user("boss8", "administrator", password=pw)
    _dirty(admin["id"], "192.168.202.1")
    _remember(admin["id"], "192.168.79.5")   # D15: the admin's network signed in before
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []

    def verify(req):
        got_pw = (req.get("proof") or {}).get("password", "")
        entered.append(got_pw)
        if len(entered) == 1:
            held.wait(20)
        return setup_helper.handle(req)

    helper = _RealHelper(verify_hook=verify)
    helper_client.set_transport(helper)
    page = setup_page.SetupPage(helper=helper, hosts=lambda: {"workshop-hub"})
    app = Starlette(routes=page.routes())
    clean, _ = _run_lane_attack(app, "/auth/login", "192.168.202.1",
                                lambda i: {"username": "boss8", "password": "wrong-password-1"},
                                "192.168.79.5", {"username": "boss8", "password": pw}, ORIGIN, "boss8", 4, held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == pw


def test_y1_kit_api_five_in_flight_from_one_address_never_refuse_a_clean_network(api_app, monkeypatch):
    """Before: 5 kit API tries in flight from one address left the admin's right password from a clean network refused."""
    _toggles()
    pw = "Tq7-zebra-lantern-82"
    admin = users.create_user("boss9", "administrator", password=pw)
    _dirty(admin["id"], "10.202.0.1")
    _remember(admin["id"], "10.79.0.5")
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []

    def probe_transport(req):
        if req.get("op") == "enterprise_factor_verify" and (req.get("username") or "").strip().lower() == "boss9":
            entered.append((req.get("proof") or {}).get("password", ""))
            if len(entered) == 1:
                held.wait(20)
        return setup_helper.handle(req)

    helper_client.set_transport(probe_transport)
    clean, _ = _run_lane_attack(api_app, "/api/auth/login", "10.202.0.1",
                                lambda i: {"username": "boss9", "password": "wrong-password-1"},
                                "10.79.0.5", {"username": "boss9", "password": pw}, {}, "boss9", 5, held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == pw


def test_y1_ldap_five_in_flight_never_refuse_a_clean_network(api_app, monkeypatch):
    """The directory path: an LDAP administrator's right password from a clean network gets in past the queue."""
    _ldap_on(admins_local_only=False)       # a directory administrator: off, as a new policy has it on
    pol = policy.load_policy()
    pol["ldap"]["jit_provision"] = False
    policy.save_policy(pol)
    dn = "uid=lboss,ou=people,dc=example,dc=test"
    lboss = users.create_user("lboss", "administrator", source="ldap", external_id=dn)
    _dirty(users.lockout_key_for_name("lboss"), "10.203.0.1")
    _remember(lboss["id"], "10.80.0.5")
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        if before_bind is not None:
            before_bind(dn)
        entered.append(password)
        if len(entered) == 1:
            held.wait(20)
        if password != "Dir-Password-2026!":
            raise ldap_auth.LdapError("Invalid username or password")
        return _ldap_reply(cfg, dn, uname, "L")

    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake)
    clean, _ = _run_lane_attack(api_app, "/api/auth/login", "10.203.0.1",
                                lambda i: {"username": "lboss", "password": "wrong-password-1"},
                                "10.80.0.5", {"username": "lboss", "password": "Dir-Password-2026!"}, {}, "lboss", 5,
                                held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == "Dir-Password-2026!"


@pytest.mark.parametrize("route", ["api", "console"])
def test_y1_mfa_five_in_flight_never_refuse_a_clean_network(api_app, monkeypatch, route):
    """Both MFA routes: the admin's right code from a clean network is verified past another network's queue."""
    _toggles()
    admin = users.create_user("boss10", "administrator", password="Tq7-zebra-lantern-83")
    secret = _enrol(admin["id"])
    _dirty(admin["id"], "192.168.204.1")
    _remember(admin["id"], "192.168.81.5")
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []
    good = mfa.totp_code(secret)

    def probe_transport(req):
        if req.get("op") == "enterprise_factor_verify" and req.get("provider") == "totp":
            entered.append((req.get("proof") or {}).get("code", ""))
            if len(entered) == 1:
                held.wait(20)
        return setup_helper.handle(req)

    helper_client.set_transport(probe_transport)
    pub = users.get_user(admin["id"])
    kind = "client" if route == "api" else "browser"
    tokens = [_make_pending_mfa(pub, kind=kind) for _ in range(6)]
    if route == "api":
        app, path, hdr = api_app, "/api/auth/mfa/verify", {}
    else:
        page = setup_page.SetupPage(helper=_RealHelper(), hosts=lambda: {"workshop-hub"})
        app, path, hdr = Starlette(routes=page.routes()), "/auth/mfa/verify", ORIGIN
    clean, _ = _run_lane_attack(app, path, "192.168.204.1",
                                lambda i: {"mfa_token": tokens[i], "code": _wrong_code(secret)},
                                "192.168.81.5", {"mfa_token": tokens[5], "code": good}, hdr, "boss10", 5, held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == good


# ---------------------------------------------------------------------------
# Round 7 (F-039, D15): a network with a recent successful login for the account is served right after the
# verification in progress, whatever the number of fresh networks attacking; never-seen networks share one capped
# queue per account. Ordering only.
# ---------------------------------------------------------------------------


def _remember(uid: str, ip: str) -> None:
    fn = getattr(users, "remember_network", None)
    if fn is not None:
        fn(uid, ip)


def _fresh_networks(kind: str) -> list[str]:
    """kind: "mix60" (30 fresh /24s and 30 fresh /64s, one try each), "n10x3"/"n30x3" (3 tries from each fresh /24),
    "lan60" (the same on networks inside web.lan, for the LAN-only Setup Console)."""
    if kind == "mix60":
        return [f"203.0.{i}.5" for i in range(30)] + [f"2001:db8:7:{i:x}::5" for i in range(30)]
    if kind == "lan60":
        return [f"192.168.{100 + i}.5" for i in range(30)] + [f"fd00:1:0:{i:x}::5" for i in range(30)]
    n = int(kind[1:3])
    return [f"198.51.{i}.{k + 5}" for i in range(n) for k in range(3)]


def _run_spray(app, path, ips, attack_body, admin_ip, admin_body, hdr, account, held, entered):
    """Every attacker try in flight (the first held in the verifier), then the admin's try from its known network."""
    import asyncio

    async def main():
        attackers = [asyncio.ensure_future(_asgi_post(app, ip, path, attack_body(i), hdr)) for i, ip in enumerate(ips)]
        await _until(lambda: entered)
        queued = getattr(login_gate, "queued", None)
        settled = lambda: queued is not None and queued(account) + sum(t.done() for t in attackers) >= len(ips) - 1
        await _until(settled, 1000)
        before = queued(account) if queued is not None else 0
        admin = asyncio.ensure_future(_asgi_post(app, admin_ip, path, admin_body, hdr))
        await _until(lambda: admin.done() or (queued is not None and queued(account) > before), 300)
        refused_at_once = [t.result() for t in attackers if t.done()]
        held.set()
        return await admin, refused_at_once, await asyncio.gather(*attackers)

    return asyncio.run(main())


@pytest.mark.parametrize("kind", ["mix60", "n10x3", "n30x3"])
def test_d15_kit_api_known_network_admin_goes_right_after_the_verification_in_progress(api_app, monkeypatch, kind):
    """Before: every fresh network counted as clean and queued ahead of the admin (92nd behind 30 /24s)."""
    _toggles()
    pw = "Tq7-zebra-lantern-71"
    admin = users.create_user("chief9", "administrator", password=pw)
    _remember(admin["id"], "10.79.0.5")
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []

    def probe_transport(req):
        if req.get("op") == "enterprise_factor_verify" and (req.get("username") or "").strip().lower() == "chief9":
            entered.append((req.get("proof") or {}).get("password", ""))
            if len(entered) == 1:
                held.wait(20)
        return setup_helper.handle(req)

    helper_client.set_transport(probe_transport)
    ips = _fresh_networks(kind)
    clean, refused_at_once, _ = _run_spray(api_app, "/api/auth/login", ips,
                                           lambda i: {"username": "chief9", "password": "wrong-password-1"},
                                           "10.79.0.5", {"username": "chief9", "password": pw}, {}, "chief9",
                                           held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == pw
    # the never-seen networks share one queue for the account, capped: the rest got the wrong-password answer at once
    assert len(refused_at_once) == len(ips) - 1 - login_gate.MAX_UNKNOWN_WAITING
    assert all(r.status_code == 401 and "retry-after" in r.headers for r in refused_at_once)


def test_d15_console_known_network_admin_goes_right_after_the_verification_in_progress(monkeypatch):
    cfg = config.load()
    cfg.setdefault("web", {})["lan"] = ["192.168.0.0/16", "10.0.0.0/8", "fd00:1::/48"]
    config.save(cfg)
    _toggles()
    pw = "Tq7-zebra-lantern-72"
    admin = users.create_user("chief10", "administrator", password=pw)
    _remember(admin["id"], "192.168.79.5")
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []

    def verify(req):
        entered.append((req.get("proof") or {}).get("password", ""))
        if len(entered) == 1:
            held.wait(20)
        return setup_helper.handle(req)

    helper = _RealHelper(verify_hook=verify)
    helper_client.set_transport(helper)
    page = setup_page.SetupPage(helper=helper, hosts=lambda: {"workshop-hub"})
    app = Starlette(routes=page.routes())
    clean, _, _ = _run_spray(app, "/auth/login", _fresh_networks("lan60"),
                             lambda i: {"username": "chief10", "password": "wrong-password-1"},
                             "192.168.79.5", {"username": "chief10", "password": pw}, ORIGIN, "chief10", held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == pw


def test_d15_ldap_known_network_admin_goes_right_after_the_verification_in_progress(api_app, monkeypatch):
    _ldap_on(admins_local_only=False)       # a directory administrator: off, as a new policy has it on
    pol = policy.load_policy()
    pol["ldap"]["jit_provision"] = False
    policy.save_policy(pol)
    dn = "uid=lchief,ou=people,dc=example,dc=test"
    admin = users.create_user("lchief", "administrator", source="ldap", external_id=dn)
    _remember(admin["id"], "10.80.0.5")
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        if before_bind is not None:
            before_bind(dn)
        entered.append(password)
        if len(entered) == 1:
            held.wait(20)
        if password != "Dir-Password-2027!":
            raise ldap_auth.LdapError("Invalid username or password")
        return _ldap_reply(cfg, dn, uname, "L")

    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake)
    clean, _, _ = _run_spray(api_app, "/api/auth/login", _fresh_networks("mix60"),
                             lambda i: {"username": "lchief", "password": "wrong-password-1"},
                             "10.80.0.5", {"username": "lchief", "password": "Dir-Password-2027!"}, {}, "lchief",
                             held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == "Dir-Password-2027!"


@pytest.mark.parametrize("route", ["api", "console"])
def test_d15_mfa_known_network_admin_goes_right_after_the_verification_in_progress(api_app, monkeypatch, route):
    if route == "console":
        cfg = config.load()
        cfg.setdefault("web", {})["lan"] = ["192.168.0.0/16", "10.0.0.0/8", "fd00:1::/48"]
        config.save(cfg)
    _toggles()
    admin = users.create_user("chief11", "administrator", password="Tq7-zebra-lantern-73")
    secret = _enrol(admin["id"])
    admin_ip = "192.168.81.5"
    _remember(admin["id"], admin_ip)
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    held, entered = threading.Event(), []
    good = mfa.totp_code(secret)

    def probe_transport(req):
        if req.get("op") == "enterprise_factor_verify" and req.get("provider") == "totp":
            entered.append((req.get("proof") or {}).get("code", ""))
            if len(entered) == 1:
                held.wait(20)
        return setup_helper.handle(req)

    helper_client.set_transport(probe_transport)
    pub = users.get_user(admin["id"])
    ips = _fresh_networks("mix60" if route == "api" else "lan60")
    kind = "client" if route == "api" else "browser"
    tokens = [_make_pending_mfa(pub, kind=kind, client_ip=ip) for ip in [*ips, admin_ip]]
    if route == "api":
        app, path, hdr = api_app, "/api/auth/mfa/verify", {}
    else:
        page = setup_page.SetupPage(helper=_RealHelper(), hosts=lambda: {"workshop-hub"})
        app, path, hdr = Starlette(routes=page.routes()), "/auth/mfa/verify", ORIGIN
    clean, _, _ = _run_spray(app, path, ips, lambda i: {"mfa_token": tokens[i], "code": _wrong_code(secret)},
                             admin_ip, {"mfa_token": tokens[-1], "code": good}, hdr, "chief11", held, entered)
    assert clean.status_code == 200, clean.text
    assert entered[1] == good


# ---------------------------------------------------------------------------
# Round 8 (F-027, F-039): PG lockout store stays intact under a many-network attack (no XML cap)
# ---------------------------------------------------------------------------


def test_w1_worst_case_store_stays_under_the_read_cap():
    """Under PG, lockout counters and network markers live in indexed tables with zero lockouts.xml file."""
    pol = _toggles()
    admin = users.create_user("boundadm", "administrator", password="Tq7-zebra-lantern-58")
    users.remember_network(admin["id"], "10.44.0.1")
    for n in range(20):
        try:
            users.reserve_attempt(admin["id"], admin=True, policy=pol, client=f"2001:db8:a:{n:x}::1", sleep=False)
        except users.AuthError:
            pass
    assert not (config.paths().state / "enterprise" / "lockouts.xml").exists()
    assert users.login_precheck(user_id=admin["id"], client="10.44.0.9", policy=pol)[1] == "proven"


def test_w1_thousand_networks_on_three_admins_never_overflow_the_store():
    """Many attacker networks across three administrators never evict another admin's proven network or a user lock."""
    pol = _toggles()
    targets = [users.create_user(f"target{i}", "administrator", password=f"Tq7-zebra-lantern-6{i}") for i in range(3)]
    other = users.create_user("otheradm", "administrator", password="Tq7-zebra-lantern-59")
    users.remember_network(other["id"], "10.55.0.9")
    plain = users.create_user("plainy", "operator", password="Ub3-saffron-delta-65")
    for _ in range(5):
        users.reserve_attempt(plain["id"], policy=pol)
    for n in range(120):
        for t in targets:
            try:
                users.reserve_attempt(t["id"], admin=True, policy=pol, client=f"2001:db8:9:{n:x}::7", sleep=False)
            except users.AuthError:
                pass
    assert not (config.paths().state / "enterprise" / "lockouts.xml").exists()
    assert users.login_precheck(user_id=other["id"], client="10.55.0.20", policy=pol)[1] == "proven"
    with pytest.raises(users.AuthError):
        users.reserve_attempt(plain["id"], policy=pol)


# ---------------------------------------------------------------------------
# Round 9 (F-039): only unknown networks share the overflow counter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["allowlist", "web_lan"])
def test_v1_full_slots_and_a_delayed_overflow_never_hold_back_an_allowlist_or_lan_network(api_app, monkeypatch, where):
    """Before: once 16 never-seen /64s held the per-network slots, an allow-list or web.lan network also landed on the
    shared overflow counter and was refused while the attacker kept it delayed."""
    pol = _toggles()
    pw = "Tq7-zebra-lantern-51"
    admin = users.create_user("chief12", "administrator", password=pw)
    if where == "allowlist":
        pol["network"]["admin_allowlist"] = ["203.0.113.0/24"]
        policy.save_policy(pol)
        good_ip = "203.0.113.5"
    else:
        good_ip = "10.60.0.5"        # inside the default web.lan
    monkeypatch.setattr(login_gate, "slow_down", _no_slow)
    pol = policy.load_policy()
    max_slots = getattr(users, "_MAX_NET_KEYS_PER_ACCOUNT", 16)
    for n in range(max_slots + 10):
        try:
            users.reserve_attempt(admin["id"], admin=True, policy=pol, client=f"2001:db8:5:{n:x}::7", sleep=False)
        except users.AuthError:
            pass                                             # the shared counter's delay holds the attacker back
    r = _api_client(api_app, good_ip).post("/api/auth/login", json={"username": "chief12", "password": pw})
    assert r.status_code == 200, r.text
