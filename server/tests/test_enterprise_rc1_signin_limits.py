"""Enterprise sign-in limits (rework cycle 1). A first factor on a pending sign-in begun with no name waits in its
account's gate and counts as a login guess (RF-004); nothing about an account is learned before its proof: no
`admins_local_only` 403, no early answer for a disabled directory account, one lock answer on both paths, one path
for known and unknown names (RF-031, RF-032, RF-033); a success lifts only its own network's administrator delay
(RF-075); another account's revoke never counts on that account (RF-076); the helper's generic factor path does the
provider's own work for an account it cannot verify (RF-040); an unlock runs only in an administrator's or root's own
context and finds a directory account's entry key, which counts every alias of an administrator's entry on the
administrator's tiers (RF-034); LDAP accounts are keyed on the entry's stable id (RF-014);
a new policy has `admins_local_only` on (RF-077). Each test fails on 04543c54a for the reason in its docstring."""
from __future__ import annotations

import copy
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.testclient import TestClient

from spoolwarden import api, config, pairing, helper as setup_helper
from spoolwarden.helper import _auth_factors
from spoolwarden.enterprise import ldap_auth, policy, sessions, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd, lockout as signin_lockout
from spoolwarden.enterprise.auth.types import Assurance, ClientContext, Principal
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.errors import PermissionDenied
from spoolwarden.enterprise.store.repos import lockout as lockout_repo, signin as signin_repo
from spoolwarden.inventory_client import InventoryClient

ADMIN_PW = "Tq7-zebra-lantern-91"
DN = "uid=alice,ou=people,dc=example,dc=test"
ISSUER = "ldap:dir.example.test"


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


@pytest.fixture
def api_app(spoolman_url):
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    return api.create_app(sm=sm)


def _toggles(**kw) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **kw})
    policy.save_policy(pol)
    return pol


def _ldap_on(**kw) -> dict:
    pol = _toggles(ldap_sso=True, **kw)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    return policy.load_policy()


def _ctx(ip: str = "127.0.0.1") -> ClientContext:
    return ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=ip)


def _fake_ldap(directory: dict, calls: list | None = None):
    """A directory: typed name -> (DN, password). Calls `before_bind` like the real client (DN-keyed subject)."""

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        entry = directory.get(uname)
        if calls is not None:
            calls.append(uname)
        if entry is None:
            raise ldap_auth.LdapError("Invalid username or password")
        dn, pw = entry
        if before_bind is not None:
            before_bind(dn)
        if password != pw:
            raise ldap_auth.LdapError("Invalid username or password")
        return {"issuer": ldap_auth.server_identity(cfg), "subject": dn, "dn": dn, "username": uname,
                "display_name": uname, "email": "", "groups": []}

    return fake


def _pg_one(pg_role_conn, query: str, args: tuple = ()):
    with pg_role_conn("postgres") as conn:
        return conn.execute(query, args).fetchone()


def _admin_tx(admin: dict):
    """An administrator's own write transaction (its session, aal 2)."""
    tok, _ = enterprise_seal.mint_test_session(users.get_user(admin["id"]), kind="browser", aal=2, amr=("pwd", "otp"))
    return get_store("service").write.user(hashlib.sha256(tok.encode("utf-8")).digest())


# ---------------------------------------------------------------------------
# RF-034: an unlock runs in the caller's own context; the entry's account by its subject
# ---------------------------------------------------------------------------


def test_unlock_without_a_transaction_or_in_a_service_task_is_refused():
    """Before: clear_user_fails(uid) with no tx opened task('signin') itself and unlocked the account unaudited."""
    u = users.create_user("ursula", "operator", password="Hb4-amber-quarry-18")
    with pytest.raises(PermissionDenied):
        users.clear_user_fails(u["id"])
    for task in ("signin", "maintenance"):
        with pytest.raises(PermissionDenied):
            with get_store("service").write.task(task) as tx:
                users.clear_user_fails(u["id"], tx=tx)


def test_unlock_by_an_administrator_and_by_root_is_recorded_once_each(pg_role_conn):
    """Before: no unlock wrote an `enterprise.user_changed` unlock event of its own."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    u = users.create_user("victor", "operator", password="Wd8-cedar-lagoon-27")
    query = ("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.user_changed' AND 'unlock' = ANY (value_values) "
             "AND %s = ANY (value_values)")
    with _admin_tx(boss) as (tx, _row):
        users.clear_user_fails(u["id"], tx=tx)
    assert int(_pg_one(pg_role_conn, query, (u["id"],))[0]) == 1
    with get_store("helper").write.helper() as tx:
        users.clear_user_fails(u["id"], tx=tx)
    assert int(_pg_one(pg_role_conn, query, (u["id"],))[0]) == 2


def test_an_alias_name_whose_entry_is_an_administrators_counts_on_the_administrators_tiers(monkeypatch):
    """Before: `_reserve_dn` took the account the typed name found (its subject is never read in a `signin` task, so
    the DN check always passed): an alias that is another account's name counted on that non-administrator account."""
    _ldap_on(admins_local_only=False)
    boss = users.create_user("lboss", "administrator", source="ldap", issuer=ISSUER, subject=DN)
    users.create_user("alice-alias", "viewer", source="ldap", issuer=ISSUER,
                      subject="uid=someone-else,ou=people,dc=example,dc=test")
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"alice-alias": (DN, "right")}))
    seen: list[tuple[str, bool, str | None]] = []
    real = users.reserve_attempt

    def spy(key, **kw):
        if key.startswith("dn:"):
            seen.append((key, bool(kw.get("admin")), kw.get("acct")))
        return real(key, **kw)

    monkeypatch.setattr(users, "reserve_attempt", spy)
    out = signin.begin("ldap", {"username": "alice-alias", "password": "wrong"}, _ctx("10.20.0.7"))
    assert out.state == "REFUSED" and out.http_status == 401
    assert seen == [(users.lockout_key_for_dn(DN), True, boss["id"])], seen


def test_the_subject_lookup_never_answers_the_subject():
    """Before: api.signin_account_by_subject did not exist."""
    _ldap_on(admins_local_only=False)
    u = users.create_user("dora", "viewer", source="ldap", issuer=ISSUER, subject=DN)
    with get_store("service").write.task("signin") as tx:
        tx.cur.execute("SELECT * FROM api.signin_account_by_subject(%s, %s, %s)", ("ldap", ISSUER, DN))
        cols = [d.name for d in tx.cur.description]
        row = tx.cur.fetchone()
        found = signin_repo.lookup_account_by_subject(tx, "ldap", ISSUER, DN)
        missing = signin_repo.lookup_account_by_subject(tx, "ldap", ISSUER, DN + ",o=other")
    assert cols == ["id", "source", "active", "role_id", "admin_class", "credential_types"]
    assert DN not in [str(v) for v in row] and ISSUER not in [str(v) for v in row]
    assert found is not None and found["id"] == u["id"] and "subject" not in found and missing is None
    with pytest.raises(PermissionDenied):
        with get_store("service").write.task("maintenance") as tx:
            signin_repo.lookup_account_by_subject(tx, "ldap", ISSUER, DN)


# ---------------------------------------------------------------------------
# RF-004: a first factor on a pending sign-in begun with no name
# ---------------------------------------------------------------------------


def test_rf004_a_nameless_pending_waits_in_the_gate_of_the_name_its_proof_gives():
    """Before: gate_place answered an empty place for a pending sign-in with no user: no gate, no slow-down."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _toggles()
    ch = signin.begin("password", {}, _ctx())
    assert ch.state == "CHALLENGE" and ch.pending_ref
    place = signin.gate_place(_ctx(), username="boss", pending_ref=ch.pending_ref)
    assert place.name == boss["username"].lower()
    assert signin.gate_place(_ctx(), pending_ref=ch.pending_ref) == signin.GatePlace()


def test_rf004_the_kit_api_verify_route_names_the_proofs_account(api_app, monkeypatch):
    """Before: /api/auth/factor/verify placed the try by pending_ref only, so the gate never saw the typed name."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _toggles()
    c = TestClient(api_app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    begun = c.post("/api/auth/factor/begin", json={"provider": "password"})
    assert begun.status_code == 200, begun.text
    ref = begun.json().get("pending_ref") or begun.json().get("mfa_token")
    asked: list[str] = []
    real = signin.gate_place
    monkeypatch.setattr(signin, "gate_place", lambda ctx, **kw: asked.append(kw.get("username", "")) or real(ctx, **kw))
    c.post("/api/auth/factor/verify", json={"pending_ref": ref, "provider": "password", "username": "boss",
                                            "password": "not-the-password"})
    assert asked == ["boss"]


def test_rf004_a_first_factor_verify_counts_in_the_login_bucket():
    """Before: continue_step counted a first factor in `factor_verify`, beside the 20 `login` tries of the address."""
    _toggles()
    ch = signin.begin("password", {}, _ctx("10.30.0.9"))         # one `login` try
    assert ch.state == "CHALLENGE"
    for _ in range(19):                                           # nineteen more: the address's 20
        signin.begin("password", {"password": "x"}, _ctx("10.30.0.9"))
    out = signin.continue_step(ch.pending_ref, "password", {"username": "nobody", "password": "x"}, _ctx("10.30.0.9"))
    assert out.http_status == 429 and out.error_code == "rate_limited", out


# ---------------------------------------------------------------------------
# RF-031, RF-032, RF-033: nothing about an account before its proof
# ---------------------------------------------------------------------------


def test_rf031_a_directory_administrators_name_answers_as_any_wrong_password(monkeypatch):
    """Before: with admins_local_only on, a directory administrator's name answered 403 `admins_local_only` before
    its password was tried, on `begin` and on `continue_step`."""
    _ldap_on(admins_local_only=False)
    users.create_user("lchief", "administrator", source="ldap", issuer=ISSUER, subject=DN)
    calls: list[str] = []
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"lchief": (DN, "right")}, calls))
    on = copy.deepcopy(policy.load_policy())
    on["toggles"]["admins_local_only"] = True
    monkeypatch.setattr(signin_fd, "_load_policy", lambda: copy.deepcopy(on))
    out = signin.begin("ldap", {"username": "lchief", "password": "wrong"}, _ctx("10.40.0.1"))
    assert (out.http_status, out.error_code) == (401, "invalid_credentials"), out
    ch = signin.begin("ldap", {}, _ctx("10.40.0.2"))
    step = signin.continue_step(ch.pending_ref, "ldap", {"username": "lchief", "password": "wrong"}, _ctx("10.40.0.2"))
    assert (step.http_status, step.error_code) == (401, "invalid_credentials"), step
    assert calls == ["lchief", "lchief"]          # the proof was tried both times, as for any name


def test_rf031_a_disabled_directory_account_costs_the_directory_round_trip(monkeypatch):
    """Before: a disabled directory account answered at once, without the LDAP round trip an unknown name costs."""
    _ldap_on()
    u = users.create_user("dina", "viewer", source="ldap", issuer=ISSUER, subject=DN)
    users.update_user(u["id"], active=False)
    calls: list[str] = []
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", _fake_ldap({"dina": (DN, "right")}, calls))
    out = signin.begin("ldap", {"username": "dina", "password": "wrong"}, _ctx())
    assert (out.http_status, out.error_code) == (401, "invalid_credentials")
    assert calls == ["dina"]


def test_rf032_a_locked_first_factor_on_continue_step_answers_as_begin_does():
    """Before: continue_step answered a locked account 429 `account_locked` with Retry-After; begin answers 401."""
    users.create_user("olga", "operator", password="Mb9-sienna-ridge-46")
    _toggles()
    for _ in range(5):
        signin.begin("password", {"username": "olga", "password": "wrong-password-1"}, _ctx("10.50.0.1"))
    locked = signin.begin("password", {"username": "olga", "password": "Mb9-sienna-ridge-46"}, _ctx("10.50.0.2"))
    ch = signin.begin("password", {}, _ctx("10.50.0.3"))
    step = signin.continue_step(ch.pending_ref, "password", {"username": "olga", "password": "Mb9-sienna-ridge-46"},
                                _ctx("10.50.0.3"))
    assert (locked.http_status, locked.error_code) == (401, "invalid_credentials")
    assert (step.http_status, step.error_code, step.retry_after_s) == (401, "invalid_credentials", 0), step


def test_rf033_known_and_unknown_local_names_take_the_same_helper_round_trip(pg_role_conn):
    """Before: an unknown name stopped in the kit (no helper call); a known one went to the helper."""
    users.create_user("pat", "operator", password="Nc1-lilac-harbor-97")
    _toggles()
    seen: list[str] = []

    def spy(req):
        if req.get("op") == "enterprise_factor_verify":
            seen.append(str(req.get("username") or ""))
        return setup_helper.handle(req)

    helper_client.set_transport(spy)
    known = signin.begin("password", {"username": "pat", "password": "wrong-password-1"}, _ctx("10.60.0.1"))
    unknown = signin.begin("password", {"username": "nobody-here", "password": "wrong-password-1"}, _ctx("10.60.0.2"))
    assert (known.http_status, known.error_code) == (unknown.http_status, unknown.error_code) == (401, "invalid_credentials")
    assert seen == ["pat", "nobody-here"]
    row = _pg_one(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'auth.login_failed' "
                                "AND 'nobody-here' = ANY (value_values) AND 'not_found' = ANY (value_values)")
    assert int(row[0]) == 1                        # the reason stays in the event


# ---------------------------------------------------------------------------
# RF-075, RF-076: delay and try counting
# ---------------------------------------------------------------------------


def test_rf075_a_success_lifts_only_its_own_networks_administrator_delay():
    """Before: a success deleted every `adm_delay:<id>:` marker, so a guesser's delay elsewhere reset."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _toggles()
    other = f"adm_delay:{boss['id']}:10.9.9.9|"
    with get_store("service").write.task("signin") as tx:
        lockout_repo.marker_set(tx, other, datetime.now(timezone.utc) + timedelta(hours=1))
    out = signin.begin("password", {"username": "boss", "password": ADMIN_PW}, _ctx("10.70.0.5"))
    assert out.state == "COMPLETE", out
    with get_store("service").write.task("signin") as tx:
        assert lockout_repo.marker_live(tx, other) is not None


def test_rf076_another_accounts_revoke_never_reserves_a_try_on_it(monkeypatch):
    """Before: an administrator's revoke of another account's factor, sent with a proof key, reserved a try on the
    target account (the helper never checks that proof), so refused revokes counted on the target."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    target = users.create_user("tina", "operator", password="Rx5-maple-tundra-33")
    enterprise_seal.enrol_totp(target["id"])
    _toggles()
    tok, _ = enterprise_seal.mint_test_session(users.get_user(boss["id"]), kind="browser", aal=2, amr=("pwd", "otp"))
    creds = users.list_credentials(target["id"], session_token=tok)
    cred_id = next(str(c["id"] if isinstance(c, dict) else c.id) for c in creds
                   if (c["type"] if isinstance(c, dict) else c.type) == "totp")
    reserved: list[str] = []

    def spy(tx, *, account, username, client, pol):
        reserved.append(account.id)
        return False, None, 60, ""

    monkeypatch.setattr(signin_lockout, "_reserve_attempt", spy)
    admin = Principal(type="user", id=boss["id"], username="boss", role_id="administrator", admin_class=True,
                      assurance=Assurance(amr=("pwd", "otp"), aal=2, phishing_resistant=False,
                                          auth_time=datetime.now(timezone.utc)),
                      session_id="s", permissions={"enterprise.users": 2})
    try:
        signin.revoke_credential(admin, target["id"], cred_id, {"enterprise_session": tok, "code": "123456"}, _ctx())
    except Exception:  # noqa: BLE001 - the revoke's own outcome is not what is checked here
        pass
    assert reserved == []


# ---------------------------------------------------------------------------
# RF-040: the helper's generic factor path
# ---------------------------------------------------------------------------


def test_rf040_the_generic_helper_path_does_the_providers_work_for_an_unknown_account(monkeypatch):
    """Before: the generic path refused an unknown account at once, with no work, unlike the built-in password path."""
    _toggles()
    ran: list[object] = []

    def verify(pending, account, proof, pol, client):
        ran.append(account)
        raise ValueError("no such credential")

    prov = SimpleNamespace(id="otherfactor", verifier="helper", phishing_resistant=False, verify=verify,
                           applicable=lambda *a: True)
    monkeypatch.setattr(_auth_factors, "_helper_provider", lambda provider_id: prov)
    with pytest.raises(setup_helper.Refused) as exc:
        _auth_factors._enterprise_factor_verify({"pending_ref": "ref-1", "provider": "otherfactor",
                                                "proof": {"assertion": "x"}, "username": "nobody-here"})
    assert exc.value.status == 401
    assert ran == [None]


# ---------------------------------------------------------------------------
# RF-014: LDAP accounts keyed on the entry's stable id
# ---------------------------------------------------------------------------


class _Attr:
    def __init__(self, values):
        self.values = list(values)
        self.value = self.values[0] if self.values else None


class _Entry:
    def __init__(self, dn: str, attrs: dict):
        self.entry_dn = dn
        self._attrs = {k: _Attr(v) for k, v in attrs.items()}

    def __getitem__(self, name):
        return self._attrs[name]


def _directory(monkeypatch, holder: dict):
    """A stand-in for ldap3: every search for a name answers `holder["entries"]`; every bind succeeds."""

    class Conn:
        def __init__(self, server, **kw):
            self.entries, self.result = [], None

        def open(self):
            return True

        def start_tls(self):
            return True

        def bind(self):
            return True

        def unbind(self):
            return True

        def search(self, search_base, search_filter, attributes=None, search_scope=None):
            self.entries = list(holder["entries"])
            self.result = {"result": 0}
            return bool(self.entries)

    fake = SimpleNamespace(Tls=lambda **kw: SimpleNamespace(**kw),
                           Server=lambda url, **kw: SimpleNamespace(url=url, **kw), Connection=Conn, NONE=0)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake, Exception))


def _ldap_sign_in(name: str):
    return signin.begin("ldap", {"username": name, "password": "pw"}, _ctx())


def test_rf014_a_reused_dn_with_another_entry_id_is_another_account(monkeypatch):
    """Before: the account was keyed on the DN, so a new hire given a leaver's DN signed in as the leaver."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on()
    holder = {"entries": [_Entry(DN, {"memberOf": [], "entryUUID": ["11111111-1111-4111-8111-111111111111"]})]}
    _directory(monkeypatch, holder)
    first = _ldap_sign_in("alice")
    assert first.state == "COMPLETE", first
    holder["entries"] = [_Entry(DN, {"memberOf": [], "entryUUID": ["22222222-2222-4222-8222-222222222222"]})]
    second = _ldap_sign_in("alice2")
    assert second.state == "COMPLETE", second
    assert second.principal.id != first.principal.id


def test_rf014_a_renamed_dn_keeps_its_account(monkeypatch):
    """Before: a renamed DN made a second account while the old one stayed."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on()
    holder = {"entries": [_Entry(DN, {"memberOf": [], "entryUUID": ["33333333-3333-4333-8333-333333333333"]})]}
    _directory(monkeypatch, holder)
    first = _ldap_sign_in("alice")
    holder["entries"] = [_Entry("uid=alice,ou=moved,dc=example,dc=test",
                                {"memberOf": [], "entryUUID": ["33333333-3333-4333-8333-333333333333"]})]
    again = _ldap_sign_in("alice")
    assert first.state == again.state == "COMPLETE"
    assert again.principal.id == first.principal.id
    assert users.get_user(first.principal.id)["subject"] == "entryUUID:33333333-3333-4333-8333-333333333333"


def test_rf014_an_entry_without_a_stable_id_is_refused_and_dn_is_the_off_switch(monkeypatch):
    """Before: every entry was keyed on its DN; there was no stable id to require and no switch."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on()
    _directory(monkeypatch, {"entries": [_Entry(DN, {"memberOf": []})]})
    refused = _ldap_sign_in("alice")
    assert refused.state == "REFUSED" and refused.error_code == "invalid_credentials", refused
    pol = policy.load_policy()
    assert pol["ldap"]["id_attribute"] == "auto"
    pol["ldap"]["id_attribute"] = "dn"
    policy.save_policy(pol)
    assert policy.load_policy()["ldap"]["id_attribute"] == "dn"
    ok = _ldap_sign_in("alice")
    assert ok.state == "COMPLETE", ok
    assert users.get_user(ok.principal.id)["subject"] == DN


# ---------------------------------------------------------------------------
# RF-077: admins_local_only on for new policies
# ---------------------------------------------------------------------------


def test_rf077_a_new_installs_policy_has_admins_local_only_on(pg_role_conn):
    """Before: the default was off, in policy.DEFAULTS, the installer's first version and the column default."""
    assert policy.load_policy()["toggles"]["admins_local_only"] is True
    first = _pg_one(pg_role_conn, "SELECT admins_local_only FROM policy.document ORDER BY version LIMIT 1")
    assert first[0] is True
    col = _pg_one(pg_role_conn, "SELECT column_default FROM information_schema.columns WHERE table_schema = 'policy' "
                                "AND table_name = 'document' AND column_name = 'admins_local_only'")
    assert col[0] == "true"
    off = _toggles(admins_local_only=False)                        # the off switch stays
    assert off["toggles"]["admins_local_only"] is False and policy.load_policy()["toggles"]["admins_local_only"] is False


# ---------------------------------------------------------------------------
# A manager's transaction unlocks a non-administrator account it manages
# ---------------------------------------------------------------------------


def test_a_managers_transaction_unlocks_a_non_administrator_it_manages_and_nothing_wider(pg_role_conn):
    """Before: api.attempt_clear needed an administrator's context, so a manager's unlock raised PermissionDenied and
    the account stayed locked. Now a manager's own transaction unlocks a non-administrator account it manages (that
    account's keys only, one unlock event); an administrator, its own account and a viewer's transaction are refused."""
    from spoolwarden.enterprise import rbac
    from spoolwarden.enterprise.store.repos import roles as roles_repo

    with get_store("helper").write.helper() as tx:
        # an account write needs enterprise.users RW and a role covering the target's (ctx.may_manage)
        roles_repo.create_role(tx, role_id="usermgr", name="User manager",
                               sections=dict(rbac.BUILTIN_ROLES["operator"]["sections"]),
                               functions={**rbac.BUILTIN_ROLES["operator"]["functions"], "enterprise.users": rbac.RW})
    mgr = users.create_user("mona", "usermgr", password="Mn5-willow-garnet-34")
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    vic = users.create_user("victor", "operator", password="Wd8-cedar-lagoon-27")
    vera = users.create_user("vera", "viewer", password="Vr2-maple-cobalt-56")
    own = [users.lockout_key_for_account(vic["id"]), users.lockout_key_for_name("victor"), f"adm_fail:{vic['id']}:x"]
    foreign = users.lockout_key_for_account(vera["id"])
    with pg_role_conn("postgres") as conn:
        for key in (*own, foreign, users.lockout_key_for_account(boss["id"]), users.lockout_key_for_account(mgr["id"])):
            conn.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s)", (key,))
        conn.execute("INSERT INTO auth.network_marker (key, until) VALUES (%s, now() + interval '1 hour')",
                     (f"delay:{vic['id']}|203.0.113.7",))
        conn.commit()

    def _token(user: dict) -> bytes:
        tok, _ = enterprise_seal.mint_test_session(users.get_user(user["id"]), kind="browser", aal=2,
                                                   amr=("pwd", "otp"))
        return hashlib.sha256(tok.encode("utf-8")).digest()

    def _left(keys) -> set[str]:
        with pg_role_conn("postgres") as conn:
            rows = conn.execute("SELECT key FROM auth.attempt_counter WHERE key = ANY (%s) UNION ALL "
                                "SELECT key FROM auth.network_marker WHERE key = ANY (%s)",
                                (list(keys), list(keys))).fetchall()
        return {r[0] for r in rows}

    query = ("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.user_changed' AND 'unlock' = ANY (value_values) "
             "AND %s = ANY (value_values)")
    mgr_h = _token(mgr)
    with get_store("service").read.user(mgr_h) as (rtx, _row):
        target = users.get_user(vic["id"], tx=rtx)
    assert target is not None
    with get_store("service").write.user(mgr_h) as (tx, _row):
        users.clear_user_fails(vic["id"], tx=tx, account=target)
    assert _left([*own, f"delay:{vic['id']}|203.0.113.7"]) == set()
    assert int(_pg_one(pg_role_conn, query, (vic["id"],))[0]) == 1

    # another account's key named in the call is left alone: only the target's own keys go
    with get_store("service").write.user(mgr_h) as (tx, _row):
        lockout_repo.account_unlock(tx, vic["id"], [foreign])
    assert _left([foreign]) == {foreign}

    # an administrator target, the manager's own account, and a caller that manages nobody are refused
    for caller_h, target_id in ((mgr_h, boss["id"]), (mgr_h, mgr["id"]), (_token(vera), vic["id"])):
        with pytest.raises(PermissionDenied):
            with get_store("service").write.user(caller_h) as (tx, _row):
                users.clear_user_fails(target_id, tx=tx)
    assert _left([users.lockout_key_for_account(boss["id"]), users.lockout_key_for_account(mgr["id"])]) == {
        users.lockout_key_for_account(boss["id"]), users.lockout_key_for_account(mgr["id"])}


def test_a_managers_unlock_never_clears_a_name_key_another_account_shares_by_case(pg_role_conn):
    """Administrator "Éva" and viewer "éva" are two accounts: the database lowers ASCII letters only. Before:
    Python's casefold() gave both the same `name:` key, so a manager's unlock of the viewer deleted the administrator's
    typed-name key. Now every name key and lookup uses the database's fold: the two keys differ, each name finds its
    own account, and the unlock clears only the viewer's key even when the administrator's is named too."""
    from spoolwarden.enterprise import rbac
    from spoolwarden.enterprise.store.repos import roles as roles_repo

    with get_store("helper").write.helper() as tx:
        # an account write needs enterprise.users RW and a role covering the target's (ctx.may_manage)
        roles_repo.create_role(tx, role_id="usermgr", name="User manager",
                               sections=dict(rbac.BUILTIN_ROLES["operator"]["sections"]),
                               functions={**rbac.BUILTIN_ROLES["operator"]["functions"], "enterprise.users": rbac.RW})
    mgr = users.create_user("mona", "usermgr", password="Mn5-willow-garnet-34")
    users.create_user("boss", "administrator", password=ADMIN_PW)
    eva_admin = users.create_user("Éva", "administrator", password="Qz3-falcon-ember-61")
    eva_viewer = users.create_user("éva", "viewer", password="Vr2-maple-cobalt-56")
    assert users.get_by_username("Éva")["id"] == eva_admin["id"]
    assert users.get_by_username("éva")["id"] == eva_viewer["id"]
    admin_key, viewer_key = users.lockout_key_for_name("Éva"), users.lockout_key_for_name("éva")
    assert admin_key != viewer_key
    with pg_role_conn("postgres") as conn:
        for key in (admin_key, viewer_key):
            conn.execute("INSERT INTO auth.attempt_counter (key) VALUES (%s)", (key,))
        conn.commit()

    tok, _ = enterprise_seal.mint_test_session(users.get_user(mgr["id"]), kind="browser", aal=2, amr=("pwd", "otp"))
    with get_store("service").write.user(hashlib.sha256(tok.encode("utf-8")).digest()) as (tx, _row):
        lockout_repo.account_unlock(tx, eva_viewer["id"], [admin_key, viewer_key])
    with pg_role_conn("postgres") as conn:
        left = {r[0] for r in conn.execute("SELECT key FROM auth.attempt_counter WHERE key = ANY (%s)",
                                           ([admin_key, viewer_key],)).fetchall()}
    assert left == {admin_key}
