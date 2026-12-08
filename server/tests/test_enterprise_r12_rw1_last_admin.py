"""The last-administrator rule: no operation leaves zero active built-in administrators who can sign in (SCIM
deactivation and delete, the helper's user op, the kit's user update, LDAP sync, a same-host restore without
--disaster). One sign-in predicate decides it (`policy.admin_login_path_exists`, the built-in role only). Also: a
password step-up never moves `auth_time`; connector approval keeps its `admin_min_aal` floor, answered by the Hub;
the helper's `admins_local_only` check counts the built-in administrator only.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import contextlib
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.testclient import TestClient
from test_enterprise_pg_backup_restore import _conninfo, _dump_as_backup, _release, _seed_local_user, _seed_policy

from test_backup import native_inventory
from spoolwarden import api, config, event_sink, pairing, setup_code, helper as setup_helper
from spoolwarden.helper import _auth_scim, ops_enterprise_policy
from spoolwarden.enterprise import policy, rbac, scheduler, scim, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.enterprise.store.repos import sessions as sessions_repo
from spoolwarden.enterprise.store.repos import users as users_repo
from spoolwarden.enterprise.store.types import UserRow
from spoolwarden.spoolman import Spoolman

ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"
CODE = "13572468"
IDP = "https://idp.example/metadata"
SCIM_TOKEN = "scim-token-last-admin"
LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test",
            "base_dn": "dc=example,dc=test"}


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    setup_code.write(CODE)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    try:
        yield pg_store
    finally:
        helper_client.set_transport(None)
        sessions.clear_rate_limits()


@pytest.fixture
def emitted(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = event_sink.emit

    def _rec(kind, subject, data=None, **kw):
        seen.append((kind, dict(data or {})))
        return real(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", _rec)
    return seen


def _call(op: str, tok: str = "", **fields) -> dict:
    return setup_helper.handle({"op": op, "client": "loopback", **({"enterprise_session": tok} if tok else {}),
                                **fields})


def _policy(**toggles) -> None:
    pol = policy.load_policy()
    pol["toggles"].update(toggles)
    pol["saml"]["idp_entity_id"] = IDP
    pol["ldap"].update(LDAP_CFG)
    policy.save_policy(pol)


def _stored(kind: str) -> list:
    with get_store("helper").read.helper() as tx:
        return list(events_repo.read(tx, kinds=(kind,), limit=1000))


def _saml_admin(name: str) -> dict:
    u = users.upsert_external_user("saml", f"{IDP}|nid-{name}", name)
    users.update_user(u["id"], role="administrator")
    return u


def _ldap_admin(name: str) -> dict:
    u = users.upsert_external_user("ldap", f"uid={name},dc=example,dc=test", name, "viewer")
    users.update_user(u["id"], role="administrator")
    return u


def _local_boss_who_cannot_sign_in(make_admin) -> tuple[dict, dict]:
    """A local built-in administrator and a federated one; then local accounts off, so only the federated one can
    sign in (multi-user login stays off: no alarm condition at all)."""
    _policy(admins_local_only=False, saml_sso=True, ldap_sso=True)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    fed = make_admin("fed")
    _policy(local_accounts=False)
    return boss, fed


# ---------------------------------------------------------------- the one predicate


def test_the_predicate_counts_built_in_administrators_who_can_sign_in():
    local = {"id": "u1", "role": "administrator", "active": True, "source": "local"}
    ldap = {"id": "u2", "role": "administrator", "active": True, "source": "ldap"}
    custom = {"id": "u3", "role": "allsys", "admin_class": True, "active": True, "source": "local"}
    everyone = [local, ldap, custom]
    off = {"local_accounts": False, "ldap_sso": True}
    assert policy.leaves_no_admin_who_signs_in(off, everyone, "u2") is True        # the local one cannot sign in
    assert policy.leaves_no_admin_who_signs_in({**off, "local_accounts": True}, everyone, "u2") is False
    assert policy.leaves_no_admin_who_signs_in(off, everyone, "u1") is False       # the LDAP one still can
    assert policy.leaves_no_admin_who_signs_in(off, everyone, "u3") is False       # not an administrator
    # none can sign in before (the only built-in administrator is LDAP, LDAP is off): taking it away is not blocked
    assert policy.leaves_no_admin_who_signs_in({"local_accounts": False}, [ldap], "u2") is False
    assert policy.takes_admin_sign_in_to_zero({"local_accounts": True}, [local], {"local_accounts": False}, [local])
    assert not policy.takes_admin_sign_in_to_zero({"local_accounts": False}, [local], {}, [])


# ---------------------------------------------------------------- SCIM


def test_scim_deactivation_of_the_last_admin_who_can_sign_in_is_refused(env, emitted):
    """Before: the deactivation went through (a deprovision was never refused)."""
    _boss, adm = _local_boss_who_cannot_sign_in(_saml_admin)
    tok, _ = enterprise_seal.mint_test_session(users.get_user(adm["id"]), kind="client", auth_method="saml")
    patch = {"schemas": [scim.SCIM_PATCH_SCHEMA], "Operations": [{"op": "replace", "path": "active", "value": False}]}
    with pytest.raises(scim.ScimError, match="who can sign in"):
        scim.patch_user_from_scim(adm["id"], patch, client_ip="192.0.2.9")
    assert users.get_user(adm["id"])["active"] is True
    assert sessions.validate_session(tok, touch=False) is not None
    refused = [e for e in _stored("enterprise.user_changed") if e.values.get("action") == "scim_admin_refused"]
    assert len(refused) == 1 and refused[0].values.get("target") == "fed"
    assert refused[0].values.get("ip") == "192.0.2.9" and refused[0].actor_id == "scim"
    assert not [e for e in _stored("enterprise.user_changed") if e.values.get("action") == "scim_updated"]
    assert not [k for k, _ in emitted if k == "enterprise.admin_login_lost"]


def test_scim_put_with_active_false_of_the_last_admin_who_can_sign_in_is_refused(env):
    """Before: a PUT carrying active false deactivated the last administrator who could sign in."""
    _boss, adm = _local_boss_who_cannot_sign_in(_saml_admin)
    put = {"schemas": [scim.SCIM_USER_SCHEMA], "userName": "fed", "active": False}
    with pytest.raises(scim.ScimError, match="who can sign in"):
        scim.patch_user_from_scim(adm["id"], put)
    assert users.get_user(adm["id"])["active"] is True


def test_scim_delete_of_the_last_admin_who_can_sign_in_is_a_scim_error_and_changes_nothing(env):
    """Before: the helper's SCIM delete answered ok and the account was gone."""
    _boss, adm = _local_boss_who_cannot_sign_in(_saml_admin)
    _policy(scim_enabled=True)
    with get_store("helper").write.helper() as tx:
        from spoolwarden.enterprise.store.repos import federation as fed_repos
        fed_repos.scim_token_set_hash(tx, hashlib.sha256(SCIM_TOKEN.encode("utf-8")).digest())
    r = setup_helper.handle({"op": "enterprise_scim_op", "auth": f"Bearer {SCIM_TOKEN}", "action": "delete",
                             "user_id": adm["id"], "client": "192.0.2.9"})
    assert r["ok"] is False and r["status"] == 400 and "who can sign in" in r["error"], r
    assert users.get_user(adm["id"]) is not None
    assert [e for e in _stored("enterprise.user_changed") if e.values.get("action") == "scim_admin_refused"]
    assert not [e for e in _stored("enterprise.user_changed") if e.values.get("action") == "scim_deleted"]


def test_scim_deactivation_goes_through_while_another_admin_can_sign_in(env):
    _policy(admins_local_only=False, saml_sso=True)
    users.create_user("boss", "administrator", password=ADMIN_PW)                # local accounts on: can sign in
    adm = _saml_admin("fed")
    out = scim.patch_user_from_scim(adm["id"], {"schemas": [scim.SCIM_PATCH_SCHEMA],
                                                 "Operations": [{"op": "replace", "value": {"active": False}}]})
    assert out["active"] is False


# ---------------------------------------------------------------- the helper's user op, the kit's update, LDAP sync


@pytest.mark.parametrize("action", ["update", "delete"])
def test_the_helper_user_op_keeps_the_last_admin_who_can_sign_in(env, action):
    """Before: two active built-in administrators counted, so disabling (or deleting) the LDAP one was allowed
    although the local one cannot sign in with local accounts off."""
    _boss, lea = _local_boss_who_cannot_sign_in(_ldap_admin)
    fields = {"active": False} if action == "update" else {}
    r = _call("enterprise_user_op", action=action, user_id=lea["id"], code=CODE, **fields)
    assert r.get("ok") is False and r["status"] == 400 and "who can sign in" in r.get("error", ""), r
    assert users.get_user(lea["id"])["active"] is True


def test_the_helper_user_op_still_disables_one_of_two_who_can_sign_in(env):
    _policy(admins_local_only=False, ldap_sso=True)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    lea = _ldap_admin("lea")
    r = _call("enterprise_user_op", action="update", user_id=lea["id"], active=False, code=CODE)
    assert r.get("ok") is True, r


def test_the_kit_user_update_keeps_the_last_admin_who_can_sign_in(env):
    """Before: with multi-user login off the sign-in check never ran; a second active administrator was enough."""
    _boss, lea = _local_boss_who_cannot_sign_in(_ldap_admin)
    with pytest.raises(users.LastBuiltinAdministrator, match="who can sign in"):
        users.update_user(lea["id"], role="viewer")
    assert users.get_user(lea["id"])["role"] == "administrator"


def test_an_ldap_sync_keeps_the_last_admin_who_can_sign_in(env):
    """Before: the locked count saw two built-in administrators and deactivated lea."""
    _boss, lea = _local_boss_who_cannot_sign_in(_ldap_admin)
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "deactivate": True}])
    assert got[lea["id"]]["result"] == "admin_refused", got
    assert users.get_user(lea["id"])["active"] is True


# ---------------------------------------------------------------- a password step-up never moves auth_time


def test_a_password_step_up_on_an_aal1_session_leaves_auth_time(env):
    """Before: an aal-1 session stepping up with its password got auth_time = now (moved by about 7,200 s)."""
    _policy(multiuser_login=True)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    tok, _ = enterprise_seal.mint_test_session(boss, aal=1, auth_time=old)
    r = _call("enterprise_factor_step_up", tok, provider="password", proof={"password": ADMIN_PW})
    assert r.get("ok") is True, r
    assert abs(r["auth_time"] - old.timestamp()) < 1, r
    with get_store("helper").read.helper() as tx:
        row = sessions_repo.validate(tx, hashlib.sha256(tok.encode("utf-8")).digest())
    assert abs(row.auth_time.timestamp() - old.timestamp()) < 1


# ---------------------------------------------------------------- the helper's admins_local_only check


def test_the_helper_admins_local_only_check_counts_the_built_in_administrator_only(env):
    """Before: a local account holding a custom admin-class role satisfied the helper's check, while
    `policy.validate_policy_change` refused the same policy."""
    funcs = {fn: rbac.RW for fns in rbac.SECTIONS.values() for fn in fns if fn.startswith("system.")}
    rbac.create_role("allsys", "allsys", sections={}, functions=funcs)
    users.create_user("ops", "allsys", password=OPS_PW)
    new_pol = {"toggles": {"admins_local_only": True, "local_accounts": True}}
    with get_store("helper").read.helper() as tx:
        recs = users_repo.list_users(tx)
    with pytest.raises(policy.PolicyError) as helper_err:
        ops_enterprise_policy._validate_admins_local_only_policy(new_pol, recs)
    with pytest.raises(policy.PolicyError) as policy_err:
        policy.validate_policy_change(new_pol, users.list_users())
    assert str(helper_err.value) == str(policy_err.value)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    with get_store("helper").read.helper() as tx:
        ops_enterprise_policy._validate_admins_local_only_policy(new_pol, users_repo.list_users(tx))


# ---------------------------------------------------------------- connector approval at admin_min_aal


def _pairer() -> dict:
    web_role = policy.load_policy()["devices"]["web_role"]
    fns = {fn: lvl for fn, lvl in rbac.effective_permissions(web_role).items() if lvl}
    fns["devices.paired"] = rbac.RW
    rbac.create_role("pairer", "Pairer", sections={}, functions=fns)
    return users.create_user("pw1", "pairer", password=OPS_PW)


def _admin_min_aal(n: int) -> None:
    pol = policy.load_policy()
    pol["sessions"]["admin_min_aal"] = n
    policy.save_policy(pol)


def test_the_hub_holds_the_approval_session_to_admin_min_aal(env):
    """Before: the helper's approver check never saw the approval session; an aal-1 one was an approver."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pairer = _pairer()
    _admin_min_aal(2)
    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    check = _auth_scim._enterprise_approver_check
    assert check({"user_id": pairer["id"], "recheck": True, "approved_at": 1.0,          # a grant's later re-check
                  "approval": _auth_scim._approval_stamp(pairer["id"], 1.0)}) == {"approver": True}
    assert check({"user_id": pairer["id"], "token": tok1}) == {"approver": False}
    assert check({"user_id": pairer["id"], "token": tok2}) == {"approver": True}


def test_the_kit_route_passes_the_approval_session_to_the_helper(env, spoolman_url):
    """Before: the route asked the helper about the account alone."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pairer = _pairer()
    _admin_min_aal(2)
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    client = TestClient(api.create_app(sm=sm), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    web = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)

    def ask(**extra) -> object:
        r = client.post("/api/auth/approver", headers={"Authorization": f"Bearer {web}"},
                        json={"user_id": pairer["id"], "approved_at": time.time(), **extra})
        assert r.status_code == 200, r.text
        return r.json().get("approver")

    tok1, _ = enterprise_seal.mint_test_session(pairer, aal=1)
    tok2, _ = enterprise_seal.mint_test_session(pairer, aal=2, amr=("pwd", "otp"))
    assert ask(token=tok1) is False
    assert ask(token=tok2) is True
    at = time.time()
    assert ask(recheck=True, approved_at=at, approval=_auth_scim._approval_stamp(pairer["id"], at)) is True
    assert ask() is False                                                     # no approval session: no approval
    assert ask(aal=2, auth_method="local") is False                           # an assurance level is never taken


def test_the_web_unit_sends_the_approval_session_to_the_hub(monkeypatch):
    """Before: the web unit read the floor itself through a repository module (which its unit may not import)."""
    pytest.importorskip("mcp")
    from spoolwarden.enterprise import store as ent_store
    from spoolwarden.web import app as web_app, slots

    raw = "sess-tok-approval"
    now = datetime.now(timezone.utc)
    row = UserRow(session_id="ses_1", user_id="usr_pair01", username="pw1", source="local", role_id="administrator",
                  role_admin_class=True, kind="browser", client_type="browser", auth_method="local", amr=("pwd",),
                  aal=1, phishing_resistant=False, auth_time=now, expires_at=now + timedelta(hours=1),
                  abs_expires_at=now + timedelta(hours=8), has_second_factor=False, sealed=False, restrictions=(),
                  policy_version=1)

    class _Read:
        @contextlib.contextmanager
        def user(self, token_hash: bytes, *, consistency: str = "fresh"):
            yield SimpleNamespace(cur=None), (row if token_hash == hashlib.sha256(raw.encode()).digest() else None)

    monkeypatch.setattr(ent_store, "get", lambda proc="service": SimpleNamespace(read=_Read(), write=None))
    sent: dict = {}

    def fake_http(req, timeout, ctx):
        path = req.full_url.split("8710", 1)[1]
        if path == "/api/auth/login":
            return {"token": raw}
        if path == "/api/auth/me":
            return {"user": {"id": "usr_pair01", "username": "pw1"}, "role": "administrator"}
        if path == "/api/auth/approver":
            sent.update(json.loads(req.data.decode("utf-8")))
            return {"approver": False}
        if path == "/api/auth/logout":
            return {}
        raise AssertionError(path)

    monkeypatch.setattr(slots, "_http_json", fake_http)
    kit = SimpleNamespace(base="https://127.0.0.1:8710", _token=lambda: "webtok", _ctx=lambda: None)
    assert web_app.hub_admin_approval(lambda: kit, "pw1", "pw", "", "192.168.1.20") == "signin_admin_not_admin"
    assert (sent.get("user_id"), sent.get("token")) == ("usr_pair01", raw)
    assert "aal" not in sent and "auth_method" not in sent and "recheck" not in sent


# ---------------------------------------------------------------- a same-host restore


def _users(pg_role_conn) -> list[str]:
    conn = pg_role_conn("sw_owner")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT username FROM identity.app_user ORDER BY username")
            return [r[0] for r in cur.fetchall()]
    finally:
        _release(conn)


def _newboss_live_oldboss_in_dump(pg_role_conn, tmp_path):
    """The dump holds only oldboss; live has newboss (administrator) and has deleted oldboss."""
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner, user_id="usr_oldboss000001", username="oldboss", role_id="administrator")
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    _seed_local_user(owner, user_id="usr_newboss000001", username="newboss", role_id="administrator")
    with owner.cursor() as cur:
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_oldboss000001'")
    owner.commit()
    _release(owner)
    return dump


def test_a_same_host_restore_that_would_leave_no_admin_is_refused_with_nothing_changed(
    pg_cluster, pg_db, pg_role_conn, tmp_path
):
    """Before: never-wider deleted oldboss (not live) and newboss was not in the dump: zero administrators."""
    dump = _newboss_live_oldboss_in_dump(pg_role_conn, tmp_path)
    ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    marker, wdir = tmp_path / "restore-pending.xml", tmp_path / "work"
    with pytest.raises(StoreError, match="--disaster") as err:
        restore.run(dump, target_conninfo=ci, live_conninfo=ci, marker_path=marker, work_dir=wdir)
    assert "nothing was changed" in str(err.value)
    assert not marker.exists() and not wdir.exists()
    assert not restore._has_restore_pending_row(ci)
    assert _users(pg_role_conn) == ["newboss"]

    res = restore.run(dump, disaster=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker,
                      work_dir=tmp_path / "work-disaster")
    assert res.ok is True and res.mode == "disaster"
    assert _users(pg_role_conn) == ["oldboss"]


def test_step_4_checks_the_rows_it_wrote_and_rolls_back(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    """The check before step 2 is a forecast; step 4 makes it again (here it disagrees) and refuses."""
    from spoolwarden.enterprise.store.restore import never_wider as restore_never_wider
    dump = _newboss_live_oldboss_in_dump(pg_role_conn, tmp_path)
    ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    marker = tmp_path / "restore-pending.xml"
    real, calls = restore_never_wider._accounts_after_never_wider, []

    def forecast(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return [{"id": "usr_x", "source": "local", "active": True, "role": "administrator"}]
        return real(*a, **k)
    monkeypatch.setattr(restore_never_wider, "_accounts_after_never_wider", forecast)
    with pytest.raises(StoreError, match="step 4 was rolled back"):
        restore.run(dump, target_conninfo=ci, live_conninfo=ci, marker_path=marker, work_dir=tmp_path / "work")
    assert marker.exists() and restore._has_restore_pending_row(ci)
    res = restore.run(None, abandon=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    assert res.ok is True and res.mode == "abandoned"
    assert _users(pg_role_conn) == ["newboss"]


# ---------------------------------------------------------------- one reading: from one or more to zero


def test_a_removal_on_a_hub_with_none_who_can_sign_in_is_not_blocked(env):
    """Before (first rework): taking away an administrator when none could sign in was refused too."""
    _policy(admins_local_only=False, ldap_sso=False)
    lea = _ldap_admin("lea")                                     # LDAP sign-in off: nobody can sign in
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "deactivate": True}])
    assert got[lea["id"]]["result"] == "deactivated", got


# ---------------------------------------------------------------- the policy save


@pytest.mark.parametrize("probe", ["saml_sso_off", "local_accounts_off"])
def test_a_policy_save_that_takes_admin_sign_in_to_zero_is_refused(env, probe):
    """Before: with multi-user login off nothing checked it, and the save went through (no administrator could sign
    in afterwards)."""
    if probe == "saml_sso_off":
        _policy(admins_local_only=False, saml_sso=True)
        _saml_admin("fed")
        _policy(local_accounts=False)
        change = {"saml_sso": False}
    else:
        _policy(admins_local_only=False)
        users.create_user("boss", "administrator", password=ADMIN_PW)
        change = {"local_accounts": False}
    r = _call("enterprise_policy_set", code=CODE, toggles=change)
    assert r.get("ok") is False and r["status"] == 400, r
    assert r["error"] == policy.LAST_ADMIN_POLICY_REFUSAL
    (key,) = change
    assert policy.load_policy()["toggles"][key] is True


def test_a_policy_save_on_a_hub_with_no_administrator_is_not_blocked(env):
    _policy(admins_local_only=False)
    r = _call("enterprise_policy_set", code=CODE, toggles={"local_accounts": False})
    assert r.get("ok") is True, r


def _wait_for_lock_wait(pg_role_conn, deadline_s: float = 20.0) -> None:
    conn = pg_role_conn("postgres", autocommit=True)
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        n = conn.execute("SELECT count(*) FROM pg_catalog.pg_stat_activity "
                         " WHERE datname = current_database() AND wait_event_type = 'Lock'").fetchone()[0]
        if n:
            return
        time.sleep(0.05)
    raise AssertionError("the policy save never waited on a lock")


def test_a_policy_save_and_a_concurrent_admin_removal_cannot_both_pass(env, pg_role_conn):
    """Before: the save read the accounts in one transaction and wrote in another without the administrators' row
    locks, so a removal of the SAML administrator and "local accounts off" both passed."""
    import threading

    _policy(admins_local_only=False, saml_sso=True)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    fed = _saml_admin("fed")
    result: dict = {}
    started = threading.Event()

    def _save() -> None:
        started.set()
        result.update(_call("enterprise_policy_set", code=CODE, toggles={"local_accounts": False}))

    worker = threading.Thread(target=_save, daemon=True)
    # another request's removal on its own connection: the administrators' row locks, then fed deactivated
    other = pg_role_conn("postgres")
    try:
        other.execute("SET session_replication_role = replica")
        locked = other.execute("SELECT id FROM identity.app_user WHERE active AND role_id = 'administrator' "
                               "ORDER BY id FOR UPDATE").fetchall()
        assert len(locked) == 2
        other.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (fed["id"],))
        worker.start()
        assert started.wait(10)
        _wait_for_lock_wait(pg_role_conn)
        other.commit()
    finally:
        other.close()
    worker.join(30)
    assert not worker.is_alive()
    assert result.get("ok") is False and result.get("error") == policy.LAST_ADMIN_POLICY_REFUSAL, result
    assert policy.load_policy()["toggles"]["local_accounts"] is True
    assert users.get_user(boss["id"])["active"] is True


# ---------------------------------------------------------------- a resumed restore refused before step 2


def test_a_resumed_restore_refused_by_the_rule_names_abandon_not_disaster(pg_cluster, pg_db, pg_role_conn, tmp_path,
                                                                          monkeypatch):
    """Before: the refusal said "nothing was changed" and suggested --disaster, which cannot follow --resume."""
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner, user_id="usr_oldboss000001", username="oldboss", role_id="administrator")
    dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, dump)
    _release(owner)
    ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    marker = tmp_path / "restore-pending.xml"

    def crash(step_num: int, _rid: str) -> None:
        if step_num == 1:
            raise RuntimeError("crash after step 1")

    monkeypatch.setattr(restore, "_after_step_hook", crash)
    with pytest.raises(RuntimeError):
        restore.run(dump, target_conninfo=ci, live_conninfo=ci, marker_path=marker, work_dir=tmp_path / "work")
    monkeypatch.setattr(restore, "_after_step_hook", None)
    owner = pg_role_conn("sw_owner")                            # meanwhile: newboss replaces oldboss
    _seed_local_user(owner, user_id="usr_newboss000001", username="newboss", role_id="administrator")
    with owner.cursor() as cur:
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_oldboss000001'")
    owner.commit()
    _release(owner)
    with pytest.raises(StoreError) as err:
        restore.run(None, resume=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    text = str(err.value)
    assert "--abandon" in text and "--disaster" not in text and "nothing was changed" not in text, text
    assert marker.exists()
    res = restore.run(None, abandon=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    assert res.ok is True and res.mode == "abandoned"
    assert _users(pg_role_conn) == ["newboss"]


# ---------------------------------------------------------------- a zip restore decides before it swaps any file


ZIP_PASSWORD = "a-long-backup-password"


@pytest.fixture
def kit(tmp_path, monkeypatch, pg_store):
    import os
    import sqlite3
    from pathlib import Path

    from spoolwarden import backup
    db_xml = (Path(os.environ["FK_ETC"]) / "enterprise" / "database.xml").read_bytes()
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    (tmp_path / "etc" / "enterprise").mkdir()
    (tmp_path / "etc" / "enterprise" / "database.xml").write_bytes(db_xml)
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_CREDSTORE", str(tmp_path / "credstore"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for var in ("CREDENTIALS_DIRECTORY", "SPOOLWARDEN_SECRETS_KEY", "SPOOLWARDEN_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    enterprise_seal.fast_scrypt(monkeypatch)
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    backup.write_password(ZIP_PASSWORD)
    (tmp_path / "state" / "devices.json").write_text("[{\"id\": \"d1\"}]\n")
    native_inventory(tmp_path, monkeypatch)
    return tmp_path


def test_a_zip_restore_refused_by_the_rule_leaves_files_and_units_as_before(kit, pg_role_conn):
    """Before: the files were swapped in and the units stopped and applied, then the database step refused."""
    from spoolwarden import backup

    owner = pg_role_conn("sw_owner")
    _seed_local_user(owner, user_id="usr_oldboss000001", username="oldboss", role_id="administrator")
    _release(owner)
    z = backup.create()
    owner = pg_role_conn("sw_owner")
    _seed_local_user(owner, user_id="usr_newboss000001", username="newboss", role_id="administrator")
    with owner.cursor() as cur:
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_oldboss000001'")
    owner.commit()
    _release(owner)
    (kit / "state" / "devices.json").write_text("[{\"id\": \"d2\"}]\n")
    backups_before = sorted(p.name for p in (kit / "backups").iterdir())
    ran: list[list[str]] = []
    said: list[str] = []

    def run(cmd: list[str]) -> int:
        ran.append(cmd)
        return 0

    assert backup.restore(z, yes=True, run=run, out=said.append) == 1
    assert any("would leave no active built-in administrator" in s and "Nothing was changed" in s for s in said), said
    assert ran == []                                            # no unit stopped, applied or started
    assert (kit / "state" / "devices.json").read_text() == "[{\"id\": \"d2\"}]\n"
    assert sorted(p.name for p in (kit / "backups").iterdir()) == backups_before
    assert _users(pg_role_conn) == ["newboss"]
