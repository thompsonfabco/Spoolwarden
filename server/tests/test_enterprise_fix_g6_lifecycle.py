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
import time
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import audit_read, cli, config, event_sink, events, pairing, helper as setup_helper, setup_page
from spoolwarden.helper import _access_subset, _auth_users, ops_enterprise_policy, ops_enterprise_secrets
from spoolwarden.enterprise import (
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
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.repos import federation as fed_repos

ORIGIN = {"Origin": "https://workshop-hub:8710"}
ADMIN_PW = "Tq7-zebra-lantern-91"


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
    try:
        yield
    finally:
        helper_client.set_transport(None)


def _set_scim_token(raw: str | None) -> None:
    st = get_store("helper")
    assert st.write is not None
    digest = hashlib.sha256(raw.encode("utf-8")).digest() if raw is not None else None
    with st.write.helper() as tx:
        fed_repos.scim_token_set_hash(tx, digest)


@pytest.fixture
def emitted(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = event_sink.emit

    def _rec(kind, subject, data=None, **kw):
        seen.append((kind, dict(data or {})))
        return real(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", _rec)
    return seen


def _stored_events() -> list[tuple[str, dict]]:
    """The events in the database. With Enterprise on the root helper and the root command line write their own
    there (`api.event_append`, storage design 8.6), not through the kit's event_sink or the helper's reply."""
    evs = events.read(since=0, limit=events.LIMIT_MAX, audit=audit_read.decide({"role": "administrator"}))["events"]
    return [(e["kind"], dict(e.get("data") or {})) for e in evs]


def _helper_call(req: dict) -> dict:
    """Run the real setup-helper op behind the page (the access check is the page's business here)."""
    ops = {
        "enterprise_user_op": _auth_users._enterprise_user_op,
        "enterprise_policy_set": ops_enterprise_policy._enterprise_policy_set,
        "enterprise_service_account_op": ops_enterprise_secrets._enterprise_service_account_op,
        "enterprise_role_op": ops_enterprise_policy._enterprise_role_op,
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


def _federated_admins_allowed() -> None:
    """For a test about a directory or SSO administrator: admins_local_only off, as a new policy has it on."""
    pol = policy.load_policy()
    pol["toggles"]["admins_local_only"] = False
    policy.save_policy(pol)


def _signed_in(client: TestClient, user: dict, **kw) -> TestClient:
    tok, _ = enterprise_seal.mint_test_session(
        users.get_user(user["id"]), kind="browser", auth_method=kw.pop("auth_method", "local"), **kw
    )
    client.cookies.set(sessions.SESSION_COOKIE, tok)
    return client


def _federated_user(source: str, external_id: str, username: str, role: str = "viewer") -> dict:
    """A federated account as a sign-in provisions it, then given `role` on the Hub. `api.user_upsert_federated`
    takes only the issuer the current policy names and computes the first role from the policy's mapping
    (storage design 4.3), so the policy is pointed at the account's issuer first."""
    issuer = external_id.split("|", 1)[0] if "|" in external_id else ""
    pol = policy.load_policy()
    if source == "ldap":
        if not users.configured_issuer("ldap", pol):
            pol["ldap"]["url"] = "ldaps://dir.example.test"
            policy.save_policy(pol)
    else:
        key = "idp_entity_id" if source == "saml" else "issuer_url"
        want = issuer or pol[source].get(key) or "https://idp.example"
        if pol[source].get(key) != want:
            pol[source][key] = want
            policy.save_policy(pol)
    u = users.upsert_external_user(source, external_id, username)
    if u["role"] != role:
        users.update_user(u["id"], role=role)
        u = {**u, "role": role}
    return u


# ---------------------------------------------------------------------------
# F-020: SCIM deprovisions an SSO user whatever role they hold
# ---------------------------------------------------------------------------


def _patch_inactive() -> dict:
    return {"schemas": [scim.SCIM_PATCH_SCHEMA], "Operations": [{"op": "replace", "value": {"active": False}}]}


def test_scim_deactivates_admin_sso_user_and_ends_sessions():
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = _federated_user("saml", "nameid-carol", "carol", "operator")
    users.update_user(u["id"], role="administrator")          # promoted by an admin in the console
    tok, _ = enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="saml")
    out = scim.patch_user_from_scim(u["id"], _patch_inactive())
    assert out["active"] is False
    assert users.get_user(u["id"])["active"] is False
    assert sessions.validate_session(tok) is None


def test_scim_deletes_sso_user_with_deleted_custom_role_and_ends_sessions():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    rbac.create_role("temp_role", "Temp", {"spools": rbac.RO}, {})
    u = _federated_user("oidc", "https://idp.example|sub-dan", "dan", "temp_role")
    # a role an account holds cannot be deleted (storage design 3.1: `app_user.role_id` ON DELETE RESTRICT), so the
    # account keeps it; SCIM still deletes the account and ends its sessions
    with pytest.raises(rbac.RoleError):
        rbac.delete_role("temp_role")
    tok, _ = enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="oidc")
    assert scim.delete_user_from_scim(u["id"]) is True
    assert users.get_user(u["id"]) is None
    assert sessions.validate_session(tok) is None


def test_scim_still_refuses_assigning_an_admin_role():
    u = _federated_user("saml", "nameid-erin", "erin", "viewer")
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
    # the pass maps the directory's groups as sign-in does (users.federated_role_for_groups); a mapping that reaches
    # an administrator-class role cannot be saved, so the pass is handed one directly
    monkeypatch.setattr(ldap_auth, "sync_user_status", lambda name, cfg, bind_pw="", ca_pem="", **kw: {
        "active": True, "groups": ["cn=it,dc=example,dc=test"]})
    pol = policy.load_policy()
    pol["ldap"]["group_map"] = {"cn=it,dc=example,dc=test": "administrator"}
    assert scheduler._sync_ldap_users(pol) == 1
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
    _federated_user("saml", "https://idp.example|nid-first", "first", "viewer")
    second = _federated_user("saml", "https://idp.example|nid-second", "second", "viewer")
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
    _set_scim_token("valid-scim-token")
    _federated_user("oidc", "https://idp.example|s1", "first", "viewer")
    second = _federated_user("oidc", "https://idp.example|s2", "second", "viewer")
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
    rbac.create_role(
        "allrw",
        "All RW",
        {sec: rbac.RW for sec in rbac.SECTIONS},
        {fn: rbac.RW for fn in rbac.SECTIONS["production"]},
    )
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
    msg = _access_subset._enterprise_subset_violation(
        "enterprise_user_op", {"action": "create", "role": "administrator"}, role)
    assert msg and "administrator" in msg
    u = users.create_user("op", "operator", password=ADMIN_PW)
    msg = _access_subset._enterprise_subset_violation(
        "enterprise_user_op", {"action": "update", "user_id": u["id"], "role": "administrator"}, role)
    assert msg and "administrator" in msg
    assert _access_subset._enterprise_subset_violation(
        "enterprise_user_op", {"action": "create", "role": "administrator"}, "administrator") is None


# ---------------------------------------------------------------------------
# F-038: an SSO login never demotes the last active administrator
# ---------------------------------------------------------------------------


def test_sso_login_keeps_last_admin_role():
    _federated_admins_allowed()
    u = _federated_user("oidc", "https://idp.example|sub-ann", "ann", "operator")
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
    u = _federated_user("saml", "https://idp.example|nid-fay", "fay", "viewer")
    verifier, challenge = _pkce_pair()
    code = enterprise_seal.create_test_pkce_code(
        u, "android", challenge, "http://127.0.0.1:5000/cb",
        auth_method="saml", saml_name_id="nid-fay", saml_session_index="idx-1",
    )
    raw, sess = enterprise_seal.exchange_test_pkce_code(code, verifier, "http://127.0.0.1:5000/cb")
    assert sess["saml_name_id"] == "nid-fay"
    assert sessions.validate_session(raw, touch=False) is not None
    assert sessions.revoke_sessions_by_saml("nid-fay", "idx-1") == 1
    assert sessions.validate_session(raw) is None


def test_client_login_route_carries_saml_name_id_from_browser_session():
    _multiuser_on()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = _federated_user("saml", "https://idp.example|nid-gus", "gus", "viewer")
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
    raw, _ = enterprise_seal.exchange_test_pkce_code(code, verifier, "http://127.0.0.1:5000/cb")
    c.cookies.clear()
    assert sessions.revoke_sessions_by_saml("nid-gus") == 2          # browser session and the client token
    assert sessions.validate_session(raw) is None


def test_sso_client_tokens_take_the_sso_lifetime():
    pol = policy.load_policy()
    pol["sessions"]["sso_client_sliding_s"] = 1800
    pol["sessions"]["sso_client_abs_s"] = 3600
    policy.save_policy(pol)
    assert policy.load_policy()["sessions"]["sso_client_abs_s"] == 3600
    ext = _federated_user("oidc", "https://idp.example|sub-hal", "hal", "viewer")
    _, s_sso = enterprise_seal.mint_test_session(ext, kind="client", auth_method="oidc")
    assert abs(s_sso["abs_expires_at"] - s_sso["created_at"] - 3600) < 5
    assert abs(s_sso["expires_at"] - s_sso["created_at"] - 1800) < 5
    verifier, challenge = _pkce_pair()
    code = enterprise_seal.create_test_pkce_code(ext, "android", challenge, "http://127.0.0.1:5000/cb", auth_method="oidc")
    _, s_pkce = enterprise_seal.exchange_test_pkce_code(code, verifier, "http://127.0.0.1:5000/cb")
    assert abs(s_pkce["abs_expires_at"] - s_pkce["created_at"] - 3600) < 5
    local = users.create_user("ivy", "viewer", password=ADMIN_PW)
    _, s_local = enterprise_seal.mint_test_session(local, kind="client", auth_method="local")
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

        def search(self, search_base, search_filter, attributes=None, search_scope=None):
            if search_scope == "BASE":      # a read of one DN: the directory says noSuchObject (32) if it is gone
                norm = ldap_auth._normalize_dn
                self.entries = [e for e in entries if norm(e.entry_dn) == norm(search_base)]
                self.result = {"result": 0 if self.entries else 32}
                return bool(self.entries)
            self.entries = list(entries)
            self.result = {"result": 0}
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
    tok, _ = enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="ldap")
    _fake_ldap3(monkeypatch, [_Entry("uid=kim,ou=new,dc=example,dc=test", {"memberOf": []})])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is False
    assert sessions.validate_session(tok) is None


@pytest.mark.parametrize("attrs", [{"nsAccountLock": ["TRUE"]}, {"pwdAccountLockedTime": ["000001010000Z"]},
                                   {"pwdAccountLockedTime": ["29991129010000Z"]}, {"userAccountControl": ["514"]}])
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
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "setup_code_fallback": False,
                           "saml_sso": True})
    pol["saml"]["idp_entity_id"] = "https://idp.example/metadata"
    with pytest.raises(policy.PolicyError, match="no active administrator can sign in"):
        policy.validate_policy_change(pol, users.list_users())
    # an SSO administrator on an enabled method is a sign-in path
    sso_admin = _federated_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(sso_admin["id"], role="administrator")
    policy.validate_policy_change(pol, users.list_users())


def test_cli_enable_local_accounts_break_glass(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False})
    policy.save_policy(pol)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cli.main(["enterprise", "enable-local-accounts", "-y"]) == 0
    assert policy.load_policy()["toggles"]["local_accounts"] is True
    assert ("enterprise.policy_changed", {"setting": "local_accounts", "state": "on"}) in _stored_events()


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
    """The signature step is not under test: the signature check is a pass-through. lxml and signxml are the real ones (the enterprise
    extra: missing, the test fails, never a stand-in, F-083)."""
    import lxml.etree  # noqa: F401
    import signxml  # noqa: F401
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
    assert info["issuer"] == "https://idp.example/metadata" and info["subject"] == "nid-x"
    assert info["name_id"] == "nid-x"


# ---------------------------------------------------------------------------
# F-050: federated accounts keyed on issuer|sub
# ---------------------------------------------------------------------------


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _oidc_login(cfg: dict, priv, jwk: dict, sub: str, username: str) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    pol = policy.load_policy()
    if pol["oidc"].get("issuer_url") != cfg["issuer_url"]:        # the provider signed in through is the policy's
        pol["oidc"]["issuer_url"] = cfg["issuer_url"]
        policy.save_policy(pol)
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
    # the provider names the account by issuer and subject; the role comes from the policy's group rules
    return users.upsert_external_user("oidc", "", ext["username"], issuer=ext["issuer"], subject=ext["subject"],
                                      groups=ext["groups"])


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
    """A federated account first seen as a bare subject. Every federated row carries its issuer (storage design 3.1,
    `identity.app_user`; `user_upsert_federated` takes only the issuer the policy names), so a bare subject is
    recorded under the issuer configured when it arrives, which is the claim; a later issuer change leaves it there."""
    return _federated_user(source, subject, username, role)


def _set_issuer(source: str, issuer: str):
    pol = policy.load_policy()
    if source == "oidc":
        pol["oidc"]["issuer_url"] = issuer
    else:
        pol["saml"]["idp_entity_id"] = issuer
    policy.save_policy(pol)


def test_oidc_bare_record_is_claimed_by_the_configured_issuer(pg_role_conn):
    priv, jwk = _rsa_jwk()
    _set_issuer("oidc", "https://idp-a.example.com")
    legacy = _bare_federated_record("oidc", "sub-old", "olga")
    got = _oidc_login(_oidc_cfg("https://idp-a.example.com"), priv, jwk, "sub-old", "olga")
    assert got["id"] == legacy["id"]
    assert users.get_user(legacy["id"])["external_id"] == "https://idp-a.example.com|sub-old"


@pytest.mark.parametrize("source", ["oidc", "saml"])
def test_issuer_switch_never_hands_a_bare_admin_record_to_the_new_idp(pg_role_conn, source):
    _federated_admins_allowed()
    old_iss, new_iss = "https://idp-a.example.com", "https://idp-b.example.com"
    _set_issuer(source, old_iss)
    boss = _bare_federated_record(source, "sub-1", "boss", role="administrator")    # the only administrator
    # an administrator switches the IdP through the helper (the path every policy change takes)
    ops_enterprise_policy._enterprise_policy_set(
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


def test_owner_gone_without_store_write_still_refuses_token(pg_role_conn):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("ray", "operator", password=ADMIN_PW)
    tok, _ = service_accounts.create_service_account("ci", "viewer", owner_id=owner["id"])
    # deleting the owner row directly in PG leaves the service account token invalid
    with pg_role_conn("helper_w") as conn:
        conn.execute("DELETE FROM identity.app_user WHERE id = %s", (owner["id"],))
        conn.commit()
    assert users.get_user(owner["id"]) is None
    assert service_accounts.verify_token(tok) is None


def test_service_account_create_route_records_owner():
    """Through the real helper: the owner is the caller the helper resolved from its seal, not a request field
    (F-090; the page-only helper this test used before passed the page's owner_id straight through)."""
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    c = _setup_client(helper=setup_helper.handle)
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    r = c.post("/setup/api/enterprise/service-accounts", headers=ORIGIN, json={"name": "ci", "role": "viewer"})
    assert r.status_code == 200, r.text
    sa = service_accounts.list_service_accounts()[0]
    assert sa["owner_id"] == boss["id"]


# ---------------------------------------------------------------------------
# Rework 02
# ---------------------------------------------------------------------------


def test_scim_cannot_reactivate_an_admin_disabled_on_the_hub():
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = _federated_user("saml", "https://idp.example|nid-carol", "carol", "operator")
    users.update_user(u["id"], role="administrator")
    users.update_user(u["id"], active=False)                    # a Hub administrator turned her off
    with pytest.raises(scim.ScimError):
        scim.patch_user_from_scim(u["id"], {"active": True})
    assert users.get_user(u["id"])["active"] is False


def test_scim_cannot_reactivate_a_hub_disabled_user_but_can_undo_its_own():
    a = _federated_user("saml", "https://idp.example|nid-a", "amy", "viewer")
    users.update_user(a["id"], active=False)
    with pytest.raises(scim.ScimError, match="disabled on the Hub"):
        scim.patch_user_from_scim(a["id"], {"active": True})
    b = _federated_user("saml", "https://idp.example|nid-b", "bea", "viewer")
    scim.patch_user_from_scim(b["id"], _patch_inactive())
    assert scim.patch_user_from_scim(b["id"], {"active": True})["active"] is True


def test_scim_deprovision_with_role_still_checks_the_role():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    u = _federated_user("oidc", "https://idp.example|s-cy", "cy", "viewer")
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
        msg = _access_subset._enterprise_subset_violation(
            "enterprise_user_op", {"action": action, "user_id": boss["id"]}, role)
        assert msg and "holding the administrator role" in msg, action
    msg = _access_subset._enterprise_subset_violation("enterprise_mfa_reset", {"user_id": boss["id"]}, role)
    assert msg and "holding the administrator role" in msg


def test_all_rw_role_can_turn_a_role_into_an_admin_class_role():
    _, c = _mgr_client()
    rbac.create_role("helpers", "Helpers", {"spools": rbac.RO}, {})
    users.create_user("hal", "helpers", password=ADMIN_PW)
    r = c.post("/setup/api/enterprise/roles", headers=ORIGIN,
               json={"id": "helpers", "name": "Helpers", "sections": {"enterprise": "RW"}})
    assert r.status_code == 200, r.text
    assert rbac.is_admin_role("helpers")
    r = c.post("/setup/api/enterprise/roles", headers=ORIGIN,
               json={"id": "newadm", "name": "New admins", "sections": {"system": "RW"}})
    assert r.status_code == 200, r.text
    assert rbac.is_admin_role("newadm")


def _sso_only_policy():
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "setup_code_fallback": False,
                           "saml_sso": True})
    pol["saml"]["idp_entity_id"] = "https://idp.example/metadata"
    return pol


def test_accepted_sso_only_policy_keeps_its_sso_admin_after_sign_in():
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)       # local bootstrap admin
    adm = _federated_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(adm["id"], role="administrator")
    pol = _sso_only_policy()
    policy.validate_policy_change(pol, users.list_users())
    policy.save_policy(pol)
    again = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    assert again["role"] == "administrator"
    assert policy.admin_login_path_exists(policy.load_policy()["toggles"], users.list_users())


def test_user_changes_may_not_remove_the_last_admin_login_path():
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    adm = _federated_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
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
    _federated_admins_allowed()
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



def test_scim_deprovision_disables_owned_service_accounts_with_etc_read_only(emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = _federated_user("saml", "https://idp.example|nid-ops", "ops", "operator")
    tok, sa = service_accounts.create_service_account("ci", "viewer", created_by="ops", owner_id=owner["id"])
    assert not (config.paths().etc / "enterprise" / "service_accounts.xml").exists()
    scim.patch_user_from_scim(owner["id"], _patch_inactive())
    assert service_accounts.verify_token(tok) is None
    assert ("enterprise.service_account_changed",
            {"target": sa["id"], "action": "disabled_owner_removed", "role": "viewer"}) in emitted
    # re-activating the owner does not silently bring the token back
    users.update_user(owner["id"], active=True)
    assert users.get_user(owner["id"])["active"] is True
    assert service_accounts.verify_token(tok) is None
    assert next(a for a in service_accounts.list_service_accounts() if a["id"] == sa["id"])["active"] is False


def test_account_made_before_owner_links_is_disabled_by_creator_name():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("lin", "operator", password=ADMIN_PW)
    tok, _ = service_accounts.create_service_account("old-ci", "viewer", created_by="lin")     # no owner_id
    users.delete_user(owner["id"])
    assert service_accounts.verify_token(tok) is None


def test_unreadable_disable_list_fails_closed(monkeypatch):
    from spoolwarden.enterprise import store as ent_store

    users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, _ = service_accounts.create_service_account("ci", "viewer")
    assert service_accounts.verify_token(tok) is not None
    assert not (config.paths().state / "enterprise" / "sa_disabled.xml").exists()

    def _down(*_a, **_kw):
        raise StoreUnavailable("enterprise store unavailable")

    monkeypatch.setattr(ent_store, "get", _down)
    try:
        res = service_accounts.verify_token(tok)
    except StoreUnavailable:
        res = None
    assert res is None


def test_helper_refuses_non_administrator_making_or_changing_admin_class_roles():
    """Admin-class roles within the caller's own permissions are a delegated administrator's; the
    `administrator` role stays the built-in administrator's."""
    role = _all_rw_role()
    rbac.create_role("helpers", "Helpers", {"spools": rbac.RO}, {})
    rbac.create_role("sysadm", "Sys admins", {"system": rbac.RW}, {})
    users.create_user("hal", "helpers", password=ADMIN_PW)
    subset_cases = [
        {"action": "update", "id": "helpers", "sections": {"enterprise": "RW"}},      # role held by another user
        {"action": "create", "id": "newadm", "name": "New", "sections": {"system": "RW"}},
        {"action": "update", "id": "sysadm", "sections": {"spools": "RO"}},           # already admin-class
        {"action": "delete", "id": "sysadm"},
    ]
    for req in subset_cases:
        assert _access_subset._enterprise_subset_violation("enterprise_role_op", req, role) is None, req
    builtin_cases = [
        {"action": "update", "id": "administrator", "sections": {"spools": "RO"}},
        {"action": "delete", "id": "administrator"},
    ]
    for req in builtin_cases:
        msg = _access_subset._enterprise_subset_violation("enterprise_role_op", req, role)
        assert msg and "administrator" in msg, req
    for req in subset_cases + builtin_cases:
        assert _access_subset._enterprise_subset_violation("enterprise_role_op", req, "administrator") is None
    ok = {"action": "update", "id": "helpers", "sections": {"spools": "RW"}}
    assert _access_subset._enterprise_subset_violation("enterprise_role_op", ok, role) is None



# ---------------------------------------------------------------------------
# Rework 03
# ---------------------------------------------------------------------------


def test_scim_deprovision_of_the_last_sso_admin_who_can_sign_in_is_refused(emitted):
    """Before: the deactivation went through and raised enterprise.admin_login_lost. Now the last-administrator rule
    refuses it (boss cannot sign in: local accounts are off): nothing changed, no alarm."""
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    adm = _federated_user("saml", "https://idp.example/metadata|nid-adm", "adm", "viewer")
    users.update_user(adm["id"], role="administrator")
    policy.save_policy(_sso_only_policy())
    tok, _ = enterprise_seal.mint_test_session(users.get_user(adm["id"]), kind="client", auth_method="saml")
    with pytest.raises(scim.ScimError, match="who can sign in"):
        scim.patch_user_from_scim(adm["id"], _patch_inactive())
    assert users.get_user(adm["id"])["active"] is True
    assert sessions.validate_session(tok) is not None
    assert not [k for k, _ in emitted if k == "enterprise.admin_login_lost"]


def test_scim_delete_of_the_last_admin_goes_through():
    """No administrator can sign in before (OIDC sign-in is off): the delete takes none away, so it goes through."""
    _federated_admins_allowed()
    adm = _federated_user("oidc", "https://idp.example|s-only", "only", "viewer")
    users.update_user(adm["id"], role="administrator")
    tok, _ = enterprise_seal.mint_test_session(users.get_user(adm["id"]), kind="client", auth_method="oidc")
    assert scim.delete_user_from_scim(adm["id"]) is True
    assert users.get_user(adm["id"]) is None and sessions.validate_session(tok) is None


def test_ldap_sync_removal_of_the_last_ldap_admin_who_can_sign_in_is_refused(monkeypatch, emitted):
    """Before: the sync deactivated lea and raised enterprise.admin_login_lost. Now the deactivation is refused whole
    (boss cannot sign in: local accounts are off): lea and its sessions stay, the pass records the refusal and raises
    the admin-login-lost condition so a person acts."""
    _federated_admins_allowed()
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "setup_code_fallback": False,
                           "ldap_sso": True})
    pol["ldap"].update(_LDAP_CFG)
    policy.save_policy(pol)
    u = users.upsert_external_user("ldap", "uid=lea,dc=example,dc=test", "lea", "viewer")
    users.update_user(u["id"], role="administrator")
    tok, _ = enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="ldap")
    monkeypatch.setattr(ldap_auth, "sync_user_status", lambda name, cfg, bind_pw="", ca_pem="", **kw: None)
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is True
    assert sessions.validate_session(tok, touch=False) is not None
    assert ("enterprise.user_changed", {"target": "lea", "action": "ldap_disable_refused", "role": "administrator",
                                        "reason": "last_admin", "directory": "gone"}) in emitted
    assert not [d for k, d in emitted if d.get("action") == "ldap_sync_disable_failed"]
    assert [k for k, _ in _stored_events() if k == "enterprise.admin_login_lost"] == ["enterprise.admin_login_lost"]


def test_all_rw_role_cannot_create_an_admin_service_account():
    _, c = _mgr_client()
    r = c.post("/setup/api/enterprise/service-accounts", headers=ORIGIN, json={"name": "ci", "role": "administrator"})
    assert r.status_code == 403, r.text
    assert service_accounts.list_service_accounts() == []
    msg = _access_subset._enterprise_subset_violation(
        "enterprise_service_account_op", {"action": "create", "role": "administrator"}, "allrw")
    assert msg and "administrator" in msg
    assert _access_subset._enterprise_subset_violation(
        "enterprise_service_account_op", {"action": "create", "role": "viewer"}, "allrw") is None


def test_helper_context_disable_is_durable_with_state_read_only(emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("lou", "operator", password=ADMIN_PW)
    tok, sa = service_accounts.create_service_account("ci", "viewer", created_by="lou", owner_id=owner["id"])
    users.update_user(owner["id"], active=False)
    assert service_accounts.verify_token(tok) is None
    assert ("enterprise.service_account_changed",
            {"target": sa["id"], "action": "disabled_owner_removed", "role": "viewer"}) in emitted
    users.update_user(owner["id"], active=True)
    assert service_accounts.verify_token(tok) is None


def test_kit_context_disable_is_durable_with_etc_read_only(emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = _federated_user("oidc", "https://idp.example|s-kit", "kit", "operator")
    tok, sa = service_accounts.create_service_account("ci", "viewer", owner_id=owner["id"])
    users.update_user(owner["id"], active=False, disabled_by="scim")
    assert service_accounts.verify_token(tok) is None
    users.update_user(owner["id"], active=True)
    assert service_accounts.verify_token(tok) is None


def test_service_account_disable_with_no_writable_store_is_reported(monkeypatch, emitted):
    from spoolwarden.enterprise.store.repos import service_accounts as sa_repos

    users.create_user("boss", "administrator", password=ADMIN_PW)
    owner = users.create_user("nia", "operator", password=ADMIN_PW)
    _, sa = service_accounts.create_service_account("ci", "viewer", owner_id=owner["id"])

    def _never(*_a, **_kw):
        raise StoreUnavailable("database unavailable")

    monkeypatch.setattr(sa_repos, "disable", _never)                # the kit server's write
    monkeypatch.setattr(sa_repos, "disable_as_helper", _never)      # root's (the helper, the command line)
    assert service_accounts.disable_owned_by(owner["id"], "nia") == []
    assert ("enterprise.service_account_changed",
            {"target": sa["id"], "action": "disable_failed", "role": "viewer"}) in emitted


def test_issuer_change_on_the_page_claims_bare_records_in_the_kit(pg_role_conn):
    """Changing the OIDC issuer through the console claims bare records under the previous issuer first."""
    _multiuser_on()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _set_issuer("oidc", "https://idp-a.example.com")
    bare = _bare_federated_record("oidc", "sub-9", "nine")
    c = _signed_in(_setup_client(_helper_call), boss)
    r = c.post("/setup/api/enterprise/oidc", headers=ORIGIN, json={"issuer_url": "https://idp-b.example.com"})
    assert r.status_code == 200, r.text
    assert policy.load_policy()["oidc"]["issuer_url"] == "https://idp-b.example.com"
    assert users.get_user(bare["id"])["external_id"] == "https://idp-a.example.com|sub-9"
