"""Identity lifecycle and admin-grant fixes: SCIM deprovisioning and filter, LDAP sync, SSO role guards, PKCE NameID,
SSO token lifetime, LDAP DN matching and lock attributes, admin login paths, SAML Issuer, issuer-keyed federated ids,
LDAP referrals and hostname, service account owners (F-020 F-021 F-022 F-028 F-037 F-038 F-042 F-043 F-045 F-049
F-050 F-059b F-061)."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import json
import re
import secrets
import ssl
import sys
import time
import types
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import cli, config, event_sink, pairing, setup_helper, setup_page
from filament_kit.enterprise import (
    ldap_auth,
    oidc_auth,
    policy,
    rbac,
    saml_auth,
    scheduler,
    scim,
    service_accounts,
    sessions,
    users,
)

ORIGIN = {"Origin": "https://workshop-hub:8710"}
ADMIN_PW = "Tq7-zebra-lantern-91"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})


@pytest.fixture
def emitted(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = event_sink.emit

    def _rec(kind, subject, data=None, **kw):
        seen.append((kind, dict(data or {})))
        return real(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", _rec)
    return seen


def _helper_call(req: dict) -> dict:
    """Run the real setup-helper op behind the page (the access check is the page's business here)."""
    ops = {
        "enterprise_user_op": setup_helper._enterprise_user_op,
        "enterprise_policy_set": setup_helper._enterprise_policy_set,
        "enterprise_service_account_op": setup_helper._enterprise_service_account_op,
        "enterprise_role_op": setup_helper._enterprise_role_op,
    }
    fn = ops.get(req.get("op"))
    if fn is None:
        return {"ok": True}
    try:
        return {"ok": True, **fn(dict(req))}
    except setup_helper.Refused as e:
        return {"ok": False, "status": e.status, "error": e.message}


def _setup_client(helper=None) -> TestClient:
    page = setup_page.SetupPage(helper=helper or _helper_call, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")


def _multiuser_on():
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True})
    policy.save_policy(pol)


def _signed_in(client: TestClient, user: dict, **kw) -> TestClient:
    tok, _ = sessions.create_session(users.get_user(user["id"]), kind="browser", auth_method=kw.pop("auth_method", "local"), **kw)
    client.cookies.set(sessions.SESSION_COOKIE, tok)
    return client


# ---------------------------------------------------------------------------
# F-020: SCIM deprovisions an SSO user whatever role they hold
# ---------------------------------------------------------------------------


def _patch_inactive() -> dict:
    return {"schemas": [scim.SCIM_PATCH_SCHEMA], "Operations": [{"op": "replace", "value": {"active": False}}]}


def test_scim_deactivates_admin_sso_user_and_ends_sessions():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = users.upsert_external_user("saml", "nameid-carol", "carol", "operator")
    users.update_user(u["id"], role="administrator")          # promoted by an admin in the console
    tok, _ = sessions.create_session(users.get_user(u["id"]), kind="client", auth_method="saml")
    out = scim.patch_user_from_scim(u["id"], _patch_inactive())
    assert out["active"] is False
    assert users.get_user(u["id"])["active"] is False
    assert sessions.validate_session(tok) is None


def test_scim_deletes_sso_user_with_deleted_custom_role_and_ends_sessions():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    rbac.create_role("temp_role", "Temp", {"spools": rbac.RO}, {})
    u = users.upsert_external_user("oidc", "https://idp.example|sub-dan", "dan", "temp_role")
    rbac.delete_role("temp_role")
    tok, _ = sessions.create_session(users.get_user(u["id"]), kind="client", auth_method="oidc")
    assert scim.delete_user_from_scim(u["id"]) is True
    assert users.get_user(u["id"]) is None
    assert sessions.validate_session(tok) is None


def test_scim_still_refuses_assigning_an_admin_role():
    u = users.upsert_external_user("saml", "nameid-erin", "erin", "viewer")
    with pytest.raises(scim.ScimError, match="administrator"):
        scim.patch_user_from_scim(u["id"], {"roles": [{"value": "administrator"}]})
    assert users.get_user(u["id"])["role"] == "viewer"


# ---------------------------------------------------------------------------
# F-021: LDAP sync and SSO mappings never grant an admin-class role
# ---------------------------------------------------------------------------


def test_ldap_sync_refuses_administrator_and_keeps_role(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test", "sync_interval_s": 300})
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=dave,dc=example,dc=test", "dave", "viewer")
    monkeypatch.setattr(ldap_auth, "sync_user_status",
                        lambda name, cfg, bind_pw="", ca_pem="", **kw: {"active": True, "role": "administrator"})
    assert scheduler._sync_ldap_users(policy.load_policy()) == 1
    assert users.get_user(u["id"])["role"] == "viewer"
    assert ("enterprise.user_changed", {"target": "dave", "action": "ldap_sync_admin_refused", "role": "administrator"}) in emitted


@pytest.mark.parametrize("section,patch", [
    ("ldap", {"group_map": {"cn=it,dc=example,dc=test": "administrator"}}),
    ("saml", {"default_role": "administrator"}),
    ("oidc", {"group_rules": [{"group": "hub-admins", "role": "administrator"}]}),
])
def test_policy_refuses_admin_role_in_sso_mappings(section, patch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol[section].update(patch)
    with pytest.raises(policy.PolicyError, match="administrator-class"):
        policy.validate_policy_change(pol, users.list_users())


def test_ldap_save_route_refuses_admin_group_map():
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    c = _signed_in(_setup_client(), boss)
    r = c.post("/setup/api/enterprise/ldap", headers=ORIGIN,
               json={"url": "ldaps://dir.example.test", "group_map": {"cn=it": "administrator"}})
    assert r.status_code == 400, r.text
    assert policy.load_policy()["ldap"]["group_map"] == {}


# ---------------------------------------------------------------------------
# F-022: "Test connection" sends the stored bind password only to the stored server
# ---------------------------------------------------------------------------


def _ldap_configured():
    pol = policy.load_policy()
    pol["ldap"].update({"url": "ldaps://dir.example.test", "bind_dn": "cn=svc,dc=example,dc=test",
                        "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    users.set_secret("ldap_bind_pw", "stored-bind-secret")


def test_ldap_test_needs_fresh_password_for_other_server(monkeypatch, emitted):
    _multiuser_on()
    _ldap_configured()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    calls = []
    monkeypatch.setattr(ldap_auth, "test_connection",
                        lambda cfg, bind_pw="", sample_user="", ca_pem="": calls.append((cfg["url"], bind_pw)) or {"ok": True})
    c = _signed_in(_setup_client(), boss)
    for override in ({"url": "ldaps://evil.example.test"}, {"verify_tls": False}, {"starttls": True},
                     {"bind_dn": "cn=other,dc=example,dc=test"}):
        r = c.post("/setup/api/enterprise/ldap/test", headers=ORIGIN, json=override)
        assert r.status_code == 400, (override, r.text)
    assert calls == []
    # the stored server with the stored settings may use the stored password
    r = c.post("/setup/api/enterprise/ldap/test", headers=ORIGIN,
               json={"url": "ldaps://dir.example.test", "bind_dn": "cn=svc,dc=example,dc=test"})
    assert r.status_code == 200, r.text
    # another server with a typed password
    r = c.post("/setup/api/enterprise/ldap/test", headers=ORIGIN,
               json={"url": "ldaps://other.example.test", "bind_password": "typed-now"})
    assert r.status_code == 200, r.text
    assert calls == [("ldaps://dir.example.test", "stored-bind-secret"), ("ldaps://other.example.test", "typed-now")]
    actions = [d.get("action") for k, d in emitted if k == "enterprise.sso_changed"]
    assert actions.count("test_failed") == 4 and actions.count("tested") == 2


# ---------------------------------------------------------------------------
# F-028: SCIM GET /Users filter
# ---------------------------------------------------------------------------


def test_scim_filter_username_and_external_id_and_only_scim_users():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.upsert_external_user("saml", "https://idp.example|nid-first", "first", "viewer")
    second = users.upsert_external_user("saml", "https://idp.example|nid-second", "second", "viewer")
    res = scim.list_users_response(filter_expr='userName eq "second"')
    assert res["totalResults"] == 1 and res["Resources"][0]["id"] == second["id"]
    res = scim.list_users_response(filter_expr='externalId eq "nid-second"')
    assert res["totalResults"] == 1 and res["Resources"][0]["id"] == second["id"]
    all_res = scim.list_users_response()
    assert {r["userName"] for r in all_res["Resources"]} == {"first", "second"}
    with pytest.raises(scim.ScimError, match="invalidFilter"):
        scim.list_users_response(filter_expr='displayName co "x"')


def test_scim_route_filter_and_invalid_filter():
    pol = policy.load_policy()
    pol["toggles"]["scim_enabled"] = True
    policy.save_policy(pol)
    users.set_secret("scim_token", "valid-scim-token")
    users.upsert_external_user("oidc", "https://idp.example|s1", "first", "viewer")
    second = users.upsert_external_user("oidc", "https://idp.example|s2", "second", "viewer")
    c = _setup_client()
    auth = {"Authorization": "Bearer valid-scim-token"}
    r = c.get("/scim/v2/Users", params={"filter": 'userName eq "second"'}, headers=auth)
    assert r.status_code == 200 and r.json()["totalResults"] == 1 and r.json()["Resources"][0]["id"] == second["id"]
    r = c.get("/scim/v2/Users", params={"filter": "userName sw x"}, headers=auth)
    assert r.status_code == 400 and r.json()["scimType"] == "invalidFilter"


# ---------------------------------------------------------------------------
# F-037: only an administrator assigns an admin-class role
# ---------------------------------------------------------------------------


def _all_rw_role() -> str:
    rbac.create_role("allrw", "All RW", {sec: rbac.RW for sec in rbac.SECTIONS}, {})
    assert rbac.is_subset_of("administrator", "allrw")
    return "allrw"


def test_all_rw_custom_role_cannot_create_or_promote_an_administrator():
    _multiuser_on()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    mgr = users.create_user("mgr", _all_rw_role(), password=ADMIN_PW)
    target = users.create_user("op", "operator", password=ADMIN_PW)
    c = _signed_in(_setup_client(), mgr)
    r = c.post("/setup/api/enterprise/users", headers=ORIGIN,
               json={"username": "newboss", "role": "administrator", "password": ADMIN_PW})
    assert r.status_code == 403, r.text
    assert users.get_by_username("newboss") is None
    r = c.post(f"/setup/api/enterprise/users/{target['id']}", headers=ORIGIN, json={"role": "administrator"})
    assert r.status_code == 403, r.text
    assert users.get_user(target["id"])["role"] == "operator"


def test_helper_subset_check_refuses_admin_role_for_non_administrator():
    role = _all_rw_role()
    msg = setup_helper._enterprise_subset_violation(
        "enterprise_user_op", {"action": "create", "role": "administrator"}, role, rbac, users)
    assert msg and "administrator" in msg
    u = users.create_user("op", "operator", password=ADMIN_PW)
    msg = setup_helper._enterprise_subset_violation(
        "enterprise_user_op", {"action": "update", "user_id": u["id"], "role": "administrator"}, role, rbac, users)
    assert msg and "administrator" in msg
    assert setup_helper._enterprise_subset_violation(
        "enterprise_user_op", {"action": "create", "role": "administrator"}, "administrator", rbac, users) is None


# ---------------------------------------------------------------------------
# F-038: an SSO login never demotes the last active administrator
# ---------------------------------------------------------------------------


def test_sso_login_keeps_last_admin_role():
    u = users.upsert_external_user("oidc", "https://idp.example|sub-ann", "ann", "operator")
    users.update_user(u["id"], role="administrator")
    again = users.upsert_external_user("oidc", "https://idp.example|sub-ann", "ann", "operator")
    assert again["role"] == "administrator"
    assert users.get_user(u["id"])["role"] == "administrator"
    # with another administrator present the Hub-given admin role is still kept (only the Hub demotes)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    assert users.upsert_external_user("oidc", "https://idp.example|sub-ann", "ann", "operator")["role"] == "administrator"


# ---------------------------------------------------------------------------
# F-042: SAML NameID in PKCE sessions, SSO client lifetime, LDAP sync on by default
# ---------------------------------------------------------------------------


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def test_pkce_session_carries_saml_name_id_and_slo_ends_it():
    u = users.upsert_external_user("saml", "https://idp.example|nid-fay", "fay", "viewer")
    verifier, challenge = _pkce_pair()
    code = sessions.create_pkce_code(u, "android", challenge, "http://127.0.0.1:5000/cb",
                                     auth_method="saml", saml_name_id="nid-fay", saml_session_index="idx-1")
    raw, sess = sessions.exchange_pkce_code(code, verifier)
    assert sess["saml_name_id"] == "nid-fay"
    assert sessions.validate_session(raw, touch=False) is not None
    assert sessions.revoke_sessions_by_saml("nid-fay", "idx-1") == 1
    assert sessions.validate_session(raw) is None


def test_client_login_route_carries_saml_name_id_from_browser_session():
    _multiuser_on()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = users.upsert_external_user("saml", "https://idp.example|nid-gus", "gus", "viewer")
    c = _signed_in(_setup_client(), u, auth_method="saml", saml_name_id="nid-gus", saml_session_index="idx-9")
    verifier, challenge = _pkce_pair()
    r = c.get("/auth/client-login", params={"redirect_uri": "http://127.0.0.1:5000/cb", "code_challenge": challenge,
                                             "client_type": "android"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert "code=" not in loc and loc.startswith("/auth/client-login/consent?"), loc
    page = c.get(loc, follow_redirects=False)
    assert page.status_code == 200, page.text
    fields = {html.unescape(m.group(1)): html.unescape(m.group(2))
              for m in re.finditer(r"<input type='hidden' name='([^']*)' value='([^']*)'>", page.text)}
    r = c.post("/auth/client-login/consent", data=fields, headers={"Origin": "https://workshop-hub:8710"},
               follow_redirects=False)
    assert r.status_code == 302, r.text
    code = r.headers["location"].split("code=", 1)[1].split("&", 1)[0]
    raw, _ = sessions.exchange_pkce_code(code, verifier)
    c.cookies.clear()
    assert sessions.revoke_sessions_by_saml("nid-gus") == 2          # browser session and the client token
    assert sessions.validate_session(raw) is None


def test_sso_client_tokens_take_the_sso_lifetime():
    pol = policy.load_policy()
    pol["sessions"]["sso_client_sliding_s"] = 1800
    pol["sessions"]["sso_client_abs_s"] = 3600
    policy.save_policy(pol)
    assert policy.load_policy()["sessions"]["sso_client_abs_s"] == 3600
    ext = users.upsert_external_user("oidc", "https://idp.example|sub-hal", "hal", "viewer")
    _, s_sso = sessions.create_session(ext, kind="client", auth_method="oidc")
    assert abs(s_sso["abs_expires_at"] - s_sso["created_at"] - 3600) < 5
    assert abs(s_sso["expires_at"] - s_sso["created_at"] - 1800) < 5
    verifier, challenge = _pkce_pair()
    code = sessions.create_pkce_code(ext, "android", challenge, "http://127.0.0.1:5000/cb", auth_method="oidc")
    _, s_pkce = sessions.exchange_pkce_code(code, verifier)
    assert abs(s_pkce["abs_expires_at"] - s_pkce["created_at"] - 3600) < 5
    local = users.create_user("ivy", "viewer", password=ADMIN_PW)
    _, s_local = sessions.create_session(local, kind="client", auth_method="local")
    assert abs(s_local["abs_expires_at"] - s_local["created_at"] - policy.DEFAULTS["sessions"]["client_abs_s"]) < 5
    # the default equals today's client lifetime
    assert policy.DEFAULTS["sessions"]["sso_client_abs_s"] == policy.DEFAULTS["sessions"]["client_abs_s"]
    assert policy.DEFAULTS["sessions"]["sso_client_sliding_s"] == policy.DEFAULTS["sessions"]["client_sliding_s"]


def test_ldap_sync_on_by_default_when_ldap_configured(monkeypatch):
    assert policy.DEFAULT_LDAP_SYNC_INTERVAL_S > 0
    assert policy.DEFAULTS["ldap"]["sync_interval_s"] == policy.DEFAULT_LDAP_SYNC_INTERVAL_S
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=jo,dc=example,dc=test", "jo", "viewer")
    monkeypatch.setattr(ldap_auth, "sync_user_status", lambda name, cfg, bind_pw="", ca_pem="", **kw: None)
    assert scheduler._sync_ldap_users(policy.load_policy()) == 1
    assert users.get_user(u["id"])["active"] is False


# ---------------------------------------------------------------------------
# F-043 / F-061: LDAP sync by stored DN, lock attributes, no referrals, explicit hostname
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


class _LdapExc(Exception):
    pass


def _fake_ldap3(monkeypatch, entries):
    rec = {"tls": [], "conn": []}

    class Conn:
        def __init__(self, server, **kw):
            rec["conn"].append(kw)
            self.entries = []

        def open(self):
            return True

        def start_tls(self):
            return True

        def bind(self):
            return True

        def unbind(self):
            return True

        def search(self, search_base, search_filter, attributes=None):
            self.entries = list(entries)
            return True

    def tls(**kw):
        rec["tls"].append(kw)
        return SimpleNamespace(**kw)

    fake = SimpleNamespace(Tls=tls, Server=lambda url, **kw: SimpleNamespace(url=url, **kw), Connection=Conn, NONE=0)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake, _LdapExc))
    return rec


_LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test", "base_dn": "dc=example,dc=test"}


def test_ldap_sync_requires_stored_dn(monkeypatch):
    _fake_ldap3(monkeypatch, [_Entry("uid=kim,ou=new,dc=example,dc=test", {"memberOf": []})])
    assert ldap_auth.sync_user_status("kim", _LDAP_CFG, user_dn="uid=kim,ou=old,dc=example,dc=test") is None
    same = ldap_auth.sync_user_status("kim", _LDAP_CFG, user_dn="UID=kim, ou=new,dc=example,dc=test")
    assert same is not None and same["active"] is True


def test_scheduler_treats_reused_username_as_removed(monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=kim,ou=old,dc=example,dc=test", "kim", "viewer")
    tok, _ = sessions.create_session(users.get_user(u["id"]), kind="client", auth_method="ldap")
    _fake_ldap3(monkeypatch, [_Entry("uid=kim,ou=new,dc=example,dc=test", {"memberOf": []})])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is False
    assert sessions.validate_session(tok) is None


@pytest.mark.parametrize("attrs", [{"nsAccountLock": ["TRUE"]}, {"pwdAccountLockedTime": ["20261129010000Z"]},
                                   {"userAccountControl": ["514"]}])
def test_ldap_sync_sees_disabled_accounts_on_non_ad_directories(monkeypatch, attrs):
    _fake_ldap3(monkeypatch, [_Entry("uid=lee,dc=example,dc=test", {"memberOf": [], **attrs})])
    res = ldap_auth.sync_user_status("lee", _LDAP_CFG)
    assert res is not None and res["active"] is False


def test_ldap_connection_refuses_referrals_and_checks_hostname(monkeypatch):
    rec = _fake_ldap3(monkeypatch, [_Entry("uid=mo,dc=example,dc=test", {"memberOf": []})])
    ldap_auth.sync_user_status("mo", _LDAP_CFG)
    assert rec["tls"][0]["validate"] == ssl.CERT_REQUIRED
    assert rec["tls"][0]["valid_names"] == ["dir.example.test"]
    assert rec["conn"] and all(kw.get("auto_referrals") is False for kw in rec["conn"])


# ---------------------------------------------------------------------------
# F-045: no policy without an admin-capable sign-in; break-glass command
# ---------------------------------------------------------------------------


def test_policy_without_admin_login_path_is_refused():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "setup_code_fallback": False,
                           "saml_sso": True})
    pol["saml"]["idp_entity_id"] = "https://idp.example/metadata"
    with pytest.raises(policy.PolicyError, match="no active administrator can sign in"):
        policy.validate_policy_change(pol, users.list_users())
    # an SSO administrator on an enabled method is a sign-in path
    sso_admin = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(sso_admin["id"], role="administrator")
    policy.validate_policy_change(pol, users.list_users())


def test_cli_enable_local_accounts_break_glass(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False})
    policy.save_policy(pol)
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    assert cli.main(["enterprise", "enable-local-accounts", "-y"]) == 0
    assert policy.load_policy()["toggles"]["local_accounts"] is True
    assert ("enterprise.policy_changed", {"setting": "local_accounts", "state": "on"}) in emitted


# ---------------------------------------------------------------------------
# F-049: SAML needs an IdP entity ID; the Issuer is always checked
# ---------------------------------------------------------------------------


def test_policy_refuses_saml_without_idp_entity_id():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["saml_sso"] = True
    pol["saml"].update({"idp_sso_url": "https://idp.example/sso", "idp_entity_id": ""})
    with pytest.raises(policy.PolicyError, match="idp_entity_id"):
        policy.validate_policy_change(pol, users.list_users())


def test_saml_save_route_refuses_enable_without_idp_entity_id():
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    c = _signed_in(_setup_client(), boss)
    r = c.post("/setup/api/enterprise/saml", headers=ORIGIN,
               json={"enabled": True, "sp_base_url": "https://workshop-hub:8710", "idp_sso_url": "https://idp.example/sso"})
    assert r.status_code == 400, r.text
    assert policy.load_policy()["toggles"]["saml_sso"] is False


def _unsigned_assertion_b64(issuer: str, in_response_to: str) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    nb, nooa = (now - dt.timedelta(seconds=60)).strftime(fmt), (now + dt.timedelta(seconds=300)).strftime(fmt)
    xml = (
        f'<saml:Assertion xmlns:saml="{saml_auth.SAML_NS}" ID="a_{secrets.token_hex(4)}" Version="2.0" IssueInstant="{now.strftime(fmt)}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f"<saml:Subject><saml:NameID>nid-x</saml:NameID>"
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData NotOnOrAfter="{nooa}" Recipient="https://hub.example.com/auth/saml/acs" InResponseTo="{in_response_to}"/>'
        f"</saml:SubjectConfirmation></saml:Subject>"
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{nooa}"><saml:AudienceRestriction>'
        f"<saml:Audience>https://hub.example.com/auth/saml/metadata.xml</saml:Audience></saml:AudienceRestriction></saml:Conditions>"
        f"</saml:Assertion>"
    )
    return base64.b64encode(xml.encode("utf-8")).decode("ascii")


def _saml_signature_faked(monkeypatch):
    """The signature step is not under test: signxml is replaced by a pass-through, and where lxml is not installed
    the standard library parser stands in for it (the checks after the signature use only find/attrib/text)."""
    try:
        import lxml.etree  # noqa: F401
    except ImportError:
        import xml.etree.ElementTree as ET

        fake_lxml = types.ModuleType("lxml")
        fake_etree = types.ModuleType("lxml.etree")
        fake_etree.XMLParser = lambda **kw: None
        fake_etree.fromstring = lambda raw, parser=None: ET.fromstring(raw)
        fake_lxml.etree = fake_etree
        monkeypatch.setitem(sys.modules, "lxml", fake_lxml)
        monkeypatch.setitem(sys.modules, "lxml.etree", fake_etree)
    if "signxml" not in sys.modules:
        fake = types.ModuleType("signxml")
        fake.XMLVerifier = object
        monkeypatch.setitem(sys.modules, "signxml", fake)
    monkeypatch.setattr(saml_auth, "_verify_xml_signature", lambda root, certs, verifier: SimpleNamespace(signed_xml=root))


@pytest.mark.parametrize("idp_entity_id", ["", "https://idp.example/metadata"])
def test_saml_foreign_issuer_is_refused(monkeypatch, idp_entity_id):
    _saml_signature_faked(monkeypatch)
    cfg = {"sp_base_url": "https://hub.example.com", "idp_sso_url": "https://idp.example/sso",
           "idp_cert_pem": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----", "idp_entity_id": idp_entity_id}
    _, req_id = saml_auth.build_authn_request(cfg)
    with pytest.raises(saml_auth.SamlError):
        saml_auth.process_acs_response(_unsigned_assertion_b64("https://other-tenant.example/metadata", req_id), cfg)


def test_saml_matching_issuer_keys_account_on_entity_id(monkeypatch):
    _saml_signature_faked(monkeypatch)
    cfg = {"sp_base_url": "https://hub.example.com", "idp_sso_url": "https://idp.example/sso",
           "idp_cert_pem": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
           "idp_entity_id": "https://idp.example/metadata"}
    _, req_id = saml_auth.build_authn_request(cfg)
    info = saml_auth.process_acs_response(_unsigned_assertion_b64("https://idp.example/metadata", req_id), cfg)
    assert info["external_id"] == "https://idp.example/metadata|nid-x"
    assert info["name_id"] == "nid-x"


# ---------------------------------------------------------------------------
# F-050: federated accounts keyed on issuer|sub
# ---------------------------------------------------------------------------


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _oidc_login(cfg: dict, priv, jwk: dict, sub: str, username: str) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    _, meta = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"])
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT", "kid": jwk["kid"]}
    claims = {"iss": cfg["issuer_url"], "sub": sub, "aud": cfg["client_id"], "exp": now + 300, "iat": now - 5,
              "nonce": meta["nonce"], "preferred_username": username}
    signing = f"{_b64u(json.dumps(header).encode())}.{_b64u(json.dumps(claims).encode())}"
    sig = priv.sign(signing.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    id_token = f"{signing}.{_b64u(sig)}"

    class _Resp:
        def __init__(self, payload):
            self._raw = json.dumps(payload).encode()

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    opener = SimpleNamespace(open=lambda req, timeout=10.0: _Resp({"id_token": id_token}))
    ext = oidc_auth.exchange_and_verify("code-1", meta["state"], cfg, opener=opener, jwks_override={"keys": [jwk]})
    # an older sign-in path also offered a bare-subject match; pass it on where the provider still returns it
    extra = {"legacy_external_id": ext["legacy_external_id"]} if "legacy_external_id" in ext else {}
    return users.upsert_external_user("oidc", ext["external_id"], ext["username"], ext["role"], **extra)


def _rsa_jwk():
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = priv.public_key().public_numbers()
    as_b64 = lambda v: _b64u(v.to_bytes(max(1, (v.bit_length() + 7) // 8), "big"))  # noqa: E731
    return priv, {"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": as_b64(nums.n), "e": as_b64(nums.e)}


def _oidc_cfg(issuer: str) -> dict:
    return {"issuer_url": issuer, "client_id": "client-1", "authorization_endpoint": f"{issuer}/auth",
            "token_endpoint": f"{issuer}/token", "jwks_uri": f"{issuer}/jwks",
            "redirect_uri": "https://workshop-hub:8710/auth/oidc/callback", "default_role": "viewer"}


def test_oidc_issuer_change_with_same_sub_gives_a_new_account():
    priv, jwk = _rsa_jwk()
    first = _oidc_login(_oidc_cfg("https://idp-a.example.com"), priv, jwk, "sub-1", "alice")
    assert users.get_user(first["id"])["external_id"] == "https://idp-a.example.com|sub-1"
    again = _oidc_login(_oidc_cfg("https://idp-a.example.com"), priv, jwk, "sub-1", "alice")
    assert again["id"] == first["id"]
    other = _oidc_login(_oidc_cfg("https://idp-b.example.com"), priv, jwk, "sub-1", "alice-b")
    assert other["id"] != first["id"]
    with pytest.raises(users.UserError):          # same name, other issuer: refused, never the old account
        _oidc_login(_oidc_cfg("https://idp-b.example.com"), priv, jwk, "sub-1", "alice")


def _bare_federated_record(source: str, subject: str, username: str, role: str = "viewer") -> dict:
    """A record as stored before accounts were keyed on the issuer (bare subject)."""
    path = users._ext_users_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"id": f"usr_{secrets.token_hex(8)}", "username": username, "role": role, "source": source,
           "external_id": subject, "active": True}
    existing = users._read_users_file(path) if path.exists() else []
    path.write_bytes(users._render_users_xml(existing + [rec]))
    return rec


def _set_issuer(source: str, issuer: str):
    pol = policy.load_policy()
    if source == "oidc":
        pol["oidc"]["issuer_url"] = issuer
    else:
        pol["saml"]["idp_entity_id"] = issuer
    policy.save_policy(pol)


def test_oidc_bare_record_is_claimed_by_the_configured_issuer():
    priv, jwk = _rsa_jwk()
    _set_issuer("oidc", "https://idp-a.example.com")
    legacy = _bare_federated_record("oidc", "sub-old", "olga")
    got = _oidc_login(_oidc_cfg("https://idp-a.example.com"), priv, jwk, "sub-old", "olga")
    assert got["id"] == legacy["id"]
    assert users.get_user(legacy["id"])["external_id"] == "https://idp-a.example.com|sub-old"
    log = (users._federated_ids_log_path()).read_text(encoding="utf-8")
    assert legacy["id"] in log and "https://idp-a.example.com" in log


@pytest.mark.parametrize("source", ["oidc", "saml"])
def test_issuer_switch_never_hands_a_bare_admin_record_to_the_new_idp(source):
    old_iss, new_iss = "https://idp-a.example.com", "https://idp-b.example.com"
    _set_issuer(source, old_iss)
    boss = _bare_federated_record(source, "sub-1", "boss", role="administrator")    # the only administrator
    # an administrator switches the IdP through the helper (the path every policy change takes)
    setup_helper._enterprise_policy_set(
        {"oidc": {"issuer_url": new_iss}} if source == "oidc" else {"saml": {"idp_entity_id": new_iss}})
    pol = policy.load_policy()
    assert (pol["oidc"]["issuer_url"] if source == "oidc" else pol["saml"]["idp_entity_id"]) == new_iss
    if source == "oidc":
        priv, jwk = _rsa_jwk()
        newcomer = _oidc_login(_oidc_cfg(new_iss), priv, jwk, "sub-1", "mallory")
    else:
        newcomer = users.upsert_external_user("saml", users.federated_external_id(new_iss, "sub-1"), "mallory", "viewer")
    assert newcomer["id"] != boss["id"] and newcomer["role"] == "viewer"
    old = users.get_user(boss["id"])
    assert old["external_id"] == f"{old_iss}|sub-1" and old["role"] == "administrator" and old["username"] == "boss"


def test_scim_created_federated_record_is_stored_under_the_configured_issuer():
    _set_issuer("saml", "https://idp.example/metadata")
    created = scim.create_user_from_scim({"userName": "sam", "externalId": "nid-sam", "source": "saml"})
    assert users.get_user(created["id"])["external_id"] == "https://idp.example/metadata|nid-sam"
    assert created["externalId"] == "nid-sam"


# ---------------------------------------------------------------------------
# F-059(b): service accounts follow their owner
# ---------------------------------------------------------------------------


def test_service_accounts_disabled_with_their_owner(emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("pat", "operator", password=ADMIN_PW)
    other = users.create_user("quinn", "operator", password=ADMIN_PW)
    tok_a, sa_a = service_accounts.create_service_account("ci-a", "viewer", created_by="pat", owner_id=owner["id"])
    tok_b, _ = service_accounts.create_service_account("ci-b", "viewer", created_by="quinn", owner_id=other["id"])
    assert service_accounts.verify_token(tok_a) is not None
    users.update_user(owner["id"], active=False)
    assert service_accounts.verify_token(tok_a) is None
    assert next(a for a in service_accounts.list_service_accounts() if a["id"] == sa_a["id"])["active"] is False
    assert ("enterprise.service_account_changed",
            {"target": sa_a["id"], "action": "disabled_owner_removed", "role": "viewer"}) in emitted
    users.delete_user(other["id"])
    assert service_accounts.verify_token(tok_b) is None


def test_owner_gone_without_store_write_still_refuses_token():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("ray", "operator", password=ADMIN_PW)
    tok, _ = service_accounts.create_service_account("ci", "viewer", owner_id=owner["id"])
    # the owner record leaves the store without delete_user (e.g. an older file restored); the token stops working
    users_path = users._users_path()
    raw = users_path.read_bytes()
    users_path.write_bytes(re.sub(rb'\s*<user id="' + owner["id"].encode() + rb'"[^>]*/>', b"", raw))
    assert users.get_user(owner["id"]) is None
    assert service_accounts.verify_token(tok) is None


def test_service_account_create_route_records_owner():
    """Through the real helper: the owner is the caller the helper resolved from its seal, not a request field
    (F-090; the page-only helper this test used before passed the page's owner_id straight through)."""
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    assert setup_helper.handle({"op": "enterprise_auth_local", "username": "boss", "password": ADMIN_PW,
                                "client": "loopback"}).get("ok")
    enterprise_seal.second_step(boss["id"])          # I15: and the second factor root holds
    c = _setup_client(helper=setup_helper.handle)
    tok, _ = sessions.create_session(users.get_user(boss["id"]), kind="browser", auth_method="local")
    setup_helper.handle({"op": "session_seal", "token": tok})
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    r = c.post("/setup/api/enterprise/service-accounts", headers=ORIGIN, json={"name": "ci", "role": "viewer"})
    assert r.status_code == 200, r.text
    sa = service_accounts.list_service_accounts()[0]
    assert sa["owner_id"] == boss["id"]


# ---------------------------------------------------------------------------
# Rework 02
# ---------------------------------------------------------------------------


def test_scim_cannot_reactivate_an_admin_disabled_on_the_hub():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = users.upsert_external_user("saml", "https://idp.example|nid-carol", "carol", "operator")
    users.update_user(u["id"], role="administrator")
    users.update_user(u["id"], active=False)                    # a Hub administrator turned her off
    with pytest.raises(scim.ScimError):
        scim.patch_user_from_scim(u["id"], {"active": True})
    assert users.get_user(u["id"])["active"] is False


def test_scim_cannot_reactivate_a_hub_disabled_user_but_can_undo_its_own():
    a = users.upsert_external_user("saml", "https://idp.example|nid-a", "amy", "viewer")
    users.update_user(a["id"], active=False)
    with pytest.raises(scim.ScimError, match="disabled on the Hub"):
        scim.patch_user_from_scim(a["id"], {"active": True})
    b = users.upsert_external_user("saml", "https://idp.example|nid-b", "bea", "viewer")
    scim.patch_user_from_scim(b["id"], _patch_inactive())
    assert scim.patch_user_from_scim(b["id"], {"active": True})["active"] is True


def test_scim_deprovision_with_role_still_checks_the_role():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = users.upsert_external_user("oidc", "https://idp.example|s-cy", "cy", "viewer")
    with pytest.raises(scim.ScimError):
        scim.patch_user_from_scim(u["id"], {"active": False, "roles": [{"value": "administrator"}]})
    assert users.get_user(u["id"])["role"] == "viewer"


def _mgr_client():
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    mgr = users.create_user("mgr", _all_rw_role(), password=ADMIN_PW)
    return boss, _signed_in(_setup_client(), mgr)


def test_all_rw_role_cannot_reset_admin_password_or_mfa_or_delete_admin():
    boss, c = _mgr_client()
    r = c.post(f"/setup/api/enterprise/users/{boss['id']}/password", headers=ORIGIN, json={"password": "Other-pass-long-99x"})
    assert r.status_code == 403, r.text
    r = c.post(f"/setup/api/enterprise/users/{boss['id']}/reset-mfa", headers=ORIGIN, json={})
    assert r.status_code == 403, r.text
    r = c.post(f"/setup/api/enterprise/users/{boss['id']}/delete", headers=ORIGIN, json={})
    assert r.status_code == 403, r.text
    assert users.verify_local_password(boss["id"], ADMIN_PW)
    assert users.get_user(boss["id"]) is not None


def test_helper_refuses_non_administrator_acting_on_admin_account():
    role = _all_rw_role()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    for action in ("set_password", "delete", "update"):
        msg = setup_helper._enterprise_subset_violation(
            "enterprise_user_op", {"action": action, "user_id": boss["id"]}, role, rbac, users)
        assert msg and "administrator-class account" in msg, action
    msg = setup_helper._enterprise_subset_violation("enterprise_mfa_reset", {"user_id": boss["id"]}, role, rbac, users)
    assert msg and "administrator-class account" in msg


def test_all_rw_role_cannot_turn_a_role_into_an_admin_class_role():
    _, c = _mgr_client()
    rbac.create_role("helpers", "Helpers", {"spools": rbac.RO}, {})
    users.create_user("hal", "helpers", password=ADMIN_PW)
    r = c.post("/setup/api/enterprise/roles", headers=ORIGIN,
               json={"id": "helpers", "name": "Helpers", "sections": {"enterprise": "RW"}})
    assert r.status_code == 403, r.text
    assert not rbac.is_admin_role("helpers")
    r = c.post("/setup/api/enterprise/roles", headers=ORIGIN,
               json={"id": "newadm", "name": "New admins", "sections": {"system": "RW"}})
    assert r.status_code == 403, r.text
    assert rbac.get_role("newadm") is None


def _sso_only_policy():
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "setup_code_fallback": False,
                           "saml_sso": True})
    pol["saml"]["idp_entity_id"] = "https://idp.example/metadata"
    return pol


def test_accepted_sso_only_policy_keeps_its_sso_admin_after_sign_in():
    users.create_user("boss", "administrator", password=ADMIN_PW)       # local bootstrap admin
    adm = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(adm["id"], role="administrator")
    pol = _sso_only_policy()
    policy.validate_policy_change(pol, users.list_users())
    policy.save_policy(pol)
    again = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    assert again["role"] == "administrator"
    assert policy.admin_login_path_exists(policy.load_policy()["toggles"], users.list_users())


def test_user_changes_may_not_remove_the_last_admin_login_path():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    adm = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(adm["id"], role="administrator")
    policy.save_policy(_sso_only_policy())
    for change in (lambda: users.update_user(adm["id"], active=False),
                   lambda: users.update_user(adm["id"], role="viewer"),
                   lambda: users.delete_user(adm["id"])):
        with pytest.raises(users.UserError, match="can sign in"):
            change()
    assert users.get_user(adm["id"])["role"] == "administrator" and users.get_user(adm["id"])["active"] is True
    users.update_user(users.get_by_username("boss")["id"], active=False)     # the local admin cannot sign in anyway


def test_ldap_sync_keeps_a_hub_given_admin_role(monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=ola,dc=example,dc=test", "ola", "viewer")
    users.update_user(u["id"], role="administrator")
    monkeypatch.setattr(ldap_auth, "sync_user_status",
                        lambda name, cfg, bind_pw="", ca_pem="", **kw: {"active": True, "role": "viewer"})
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["role"] == "administrator"



def _etc_read_only(monkeypatch):
    """The kit service's view: /etc/filament-kit is read-only (ProtectSystem=strict), the state folder is not."""
    import errno
    from pathlib import Path

    real = service_accounts._write_atomic
    etc_root = config.paths().etc.resolve()

    def _write(dest, data, mode=0o600):
        if etc_root in Path(dest).resolve().parents:
            raise OSError(errno.EROFS, "Read-only file system", str(dest))
        return real(dest, data, mode)

    monkeypatch.setattr(service_accounts, "_write_atomic", _write)


def test_scim_deprovision_disables_owned_service_accounts_with_etc_read_only(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.upsert_external_user("saml", "https://idp.example|nid-ops", "ops", "operator")
    tok, sa = service_accounts.create_service_account("ci", "viewer", created_by="ops", owner_id=owner["id"])
    _etc_read_only(monkeypatch)
    scim.patch_user_from_scim(owner["id"], _patch_inactive())
    assert service_accounts.verify_token(tok) is None
    assert ("enterprise.service_account_changed",
            {"target": sa["id"], "action": "disabled_owner_removed", "role": "viewer"}) in emitted
    # re-activating the owner does not silently bring the token back
    users.update_user(owner["id"], active=True)
    assert users.get_user(owner["id"])["active"] is True
    assert service_accounts.verify_token(tok) is None
    assert next(a for a in service_accounts.list_service_accounts() if a["id"] == sa["id"])["active"] is False


def test_account_made_before_owner_links_is_disabled_by_creator_name(monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("lin", "operator", password=ADMIN_PW)
    tok, _ = service_accounts.create_service_account("old-ci", "viewer", created_by="lin")     # no owner_id
    _etc_read_only(monkeypatch)
    users.delete_user(owner["id"])
    assert service_accounts.verify_token(tok) is None


def test_unreadable_disable_list_fails_closed():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, _ = service_accounts.create_service_account("ci", "viewer")
    assert service_accounts.verify_token(tok) is not None
    path = service_accounts._disabled_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"<not-xml")
    assert service_accounts.verify_token(tok) is None


def test_helper_refuses_non_administrator_making_or_changing_admin_class_roles():
    role = _all_rw_role()
    rbac.create_role("helpers", "Helpers", {"spools": rbac.RO}, {})
    rbac.create_role("sysadm", "Sys admins", {"system": rbac.RW}, {})
    users.create_user("hal", "helpers", password=ADMIN_PW)
    cases = [
        {"action": "update", "id": "helpers", "sections": {"enterprise": "RW"}},      # role held by another user
        {"action": "create", "id": "newadm", "name": "New", "sections": {"system": "RW"}},
        {"action": "update", "id": "sysadm", "sections": {"spools": "RO"}},           # already admin-class
        {"action": "delete", "id": "sysadm"},
    ]
    for req in cases:
        msg = setup_helper._enterprise_subset_violation("enterprise_role_op", req, role, rbac, users)
        assert msg and "administrator" in msg, req
    for req in cases:
        assert setup_helper._enterprise_subset_violation("enterprise_role_op", req, "administrator", rbac, users) is None
    ok = {"action": "update", "id": "helpers", "sections": {"spools": "RW"}}
    assert setup_helper._enterprise_subset_violation("enterprise_role_op", ok, role, rbac, users) is None



# ---------------------------------------------------------------------------
# Rework 03
# ---------------------------------------------------------------------------


def _read_only_under(monkeypatch, module, root):
    """Make `module._write_atomic` refuse paths under `root`, as a systemd ProtectSystem sandbox does."""
    import errno
    from pathlib import Path

    real = module._write_atomic
    root = Path(root).resolve()

    def _write(dest, data, mode=0o600):
        if root in Path(dest).resolve().parents:
            raise OSError(errno.EROFS, "Read-only file system", str(dest))
        return real(dest, data, mode)

    monkeypatch.setattr(module, "_write_atomic", _write)


def test_scim_deprovision_of_the_last_sso_admin_goes_through_and_raises_the_alarm(emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    adm = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(adm["id"], role="administrator")
    policy.save_policy(_sso_only_policy())
    tok, _ = sessions.create_session(users.get_user(adm["id"]), kind="client", auth_method="saml")
    scim.patch_user_from_scim(adm["id"], _patch_inactive())
    assert users.get_user(adm["id"])["active"] is False
    assert sessions.validate_session(tok) is None
    assert ("enterprise.admin_login_lost", {"target": "adm", "reason": "scim"}) in emitted


def test_scim_delete_of_the_last_admin_goes_through():
    adm = users.upsert_external_user("oidc", "https://idp.example|s-only", "only", "viewer")
    users.update_user(adm["id"], role="administrator")
    tok, _ = sessions.create_session(users.get_user(adm["id"]), kind="client", auth_method="oidc")
    assert scim.delete_user_from_scim(adm["id"]) is True
    assert users.get_user(adm["id"]) is None and sessions.validate_session(tok) is None


def test_ldap_sync_removal_of_the_last_ldap_admin_goes_through(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "setup_code_fallback": False,
                           "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=lea,dc=example,dc=test", "lea", "viewer")
    users.update_user(u["id"], role="administrator")
    tok, _ = sessions.create_session(users.get_user(u["id"]), kind="client", auth_method="ldap")
    monkeypatch.setattr(ldap_auth, "sync_user_status", lambda name, cfg, bind_pw="", ca_pem="", **kw: None)
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is False
    assert sessions.validate_session(tok) is None
    assert ("enterprise.admin_login_lost", {"target": "lea", "reason": "ldap_sync"}) in emitted


def test_all_rw_role_cannot_create_an_admin_service_account():
    _, c = _mgr_client()
    r = c.post("/setup/api/enterprise/service-accounts", headers=ORIGIN, json={"name": "ci", "role": "administrator"})
    assert r.status_code == 403, r.text
    assert service_accounts.list_service_accounts() == []
    msg = setup_helper._enterprise_subset_violation(
        "enterprise_service_account_op", {"action": "create", "role": "administrator"}, "allrw", rbac, users)
    assert msg and "administrator" in msg
    assert setup_helper._enterprise_subset_violation(
        "enterprise_service_account_op", {"action": "create", "role": "viewer"}, "allrw", rbac, users) is None


def test_helper_context_disable_is_durable_with_state_read_only(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("lou", "operator", password=ADMIN_PW)
    tok, sa = service_accounts.create_service_account("ci", "viewer", created_by="lou", owner_id=owner["id"])
    _read_only_under(monkeypatch, service_accounts, config.paths().state)      # the root helper's sandbox
    users.update_user(owner["id"], active=False)
    assert service_accounts.verify_token(tok) is None
    assert ("enterprise.service_account_changed",
            {"target": sa["id"], "action": "disabled_owner_removed", "role": "viewer"}) in emitted
    users.update_user(owner["id"], active=True)
    assert service_accounts.verify_token(tok) is None


def test_kit_context_disable_is_durable_with_etc_read_only(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.upsert_external_user("oidc", "https://idp.example|s-kit", "kit", "operator")
    tok, sa = service_accounts.create_service_account("ci", "viewer", owner_id=owner["id"])
    _read_only_under(monkeypatch, service_accounts, config.paths().etc)        # the kit service's sandbox
    users.update_user(owner["id"], active=False, disabled_by="scim")
    assert service_accounts.verify_token(tok) is None
    users.update_user(owner["id"], active=True)
    assert service_accounts.verify_token(tok) is None


def test_service_account_disable_with_no_writable_store_is_reported(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("nia", "operator", password=ADMIN_PW)
    _, sa = service_accounts.create_service_account("ci", "viewer", owner_id=owner["id"])
    import errno

    def _never(dest, data, mode=0o600):
        raise OSError(errno.EROFS, "Read-only file system", str(dest))

    monkeypatch.setattr(service_accounts, "_write_atomic", _never)
    assert service_accounts.disable_owned_by(owner["id"], "nia") == []
    assert ("enterprise.service_account_changed",
            {"target": sa["id"], "action": "disable_failed", "role": "viewer"}) in emitted


def test_issuer_change_on_the_page_claims_bare_records_in_the_kit(monkeypatch):
    """The root helper cannot write the state folder, so the kit claims bare ids before sending the change."""
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _set_issuer("oidc", "https://idp-a.example.com")
    bare = _bare_federated_record("oidc", "sub-9", "nine")
    in_helper = [False]
    import errno
    from pathlib import Path

    real = users._write_atomic
    state_root = config.paths().state.resolve()

    def _write(dest, data, mode=0o600):
        if in_helper[0] and state_root in Path(dest).resolve().parents:
            raise OSError(errno.EROFS, "Read-only file system", str(dest))
        return real(dest, data, mode)

    monkeypatch.setattr(users, "_write_atomic", _write)

    def _helper(req):
        in_helper[0] = True
        try:
            return _helper_call(req)
        finally:
            in_helper[0] = False

    c = _signed_in(_setup_client(_helper), boss)
    r = c.post("/setup/api/enterprise/oidc", headers=ORIGIN, json={"issuer_url": "https://idp-b.example.com"})
    assert r.status_code == 200, r.text
    assert policy.load_policy()["oidc"]["issuer_url"] == "https://idp-b.example.com"
    assert users.get_user(bare["id"])["external_id"] == "https://idp-a.example.com|sub-9"
