"""Live end-to-end tests for Enterprise LDAP against the testbox-linux OpenLDAP server."""
from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import secrets
import socket
import ssl

import enterprise_seal
import pytest
from starlette.applications import Starlette

from spoolwarden import config, pairing, setup_code, helper as setup_helper, setup_page
from spoolwarden.enterprise import ldap_auth, mfa, policy, scheduler, sessions, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.types import ClientContext
from test_hub_enterprise_lock import PRELUDE, _WithCookie
from test_hub_page_audit import _serve
from test_hub_presets_ui import AsHttps, _drive

CA_CERT_PATH = Path("/etc/ldap/certs/ca.crt")  # OpenLDAP CA certificate path on testbox-linux
LDAPS_URL = "ldaps://ldap.spoolwarden.test:636"  # Primary OpenLDAP LDAPS endpoint
LDAPS_ALT_URL = "ldaps://ldap2.spoolwarden.test:636"  # Secondary hostname for host-rename claim test
STARTTLS_URL = "ldap://ldap.spoolwarden.test:389"  # OpenLDAP StartTLS endpoint
BASE_DN = "dc=spoolwarden,dc=test"  # Directory base DN
ADMIN_DN = "cn=admin,dc=spoolwarden,dc=test"  # OpenLDAP admin bind DN for ephemeral fixture management
ADMIN_PW = "SwLdapAdmin!2026"  # OpenLDAP admin password
BIND_DN = "uid=svc-spoolwarden,ou=service,dc=spoolwarden,dc=test"  # Service account bind DN
BIND_PW = "SwBindPass!2026"  # Service account bind password
PEOPLE_OU = "ou=people,dc=spoolwarden,dc=test"  # Organizational unit containing directory users
GROUPS_OU = "ou=groups,dc=spoolwarden,dc=test"  # Organizational unit containing directory groups
USER_FILTER = "(&(objectClass=person)(uid={username}))"  # Standard OpenLDAP person search filter
ALICE_PW = "AlicePass!2026"  # Password for directory user alice
BOB_PW = "BobPass!2026"  # Password for directory user bob
CAROL_PW = "CarolPass!2026"  # Password for directory user carol
DAVE_PW = "DavePass!2026"  # Password for locked directory user dave
LOCAL_ADMIN_PW = "Tq7-zebra-lantern-91"  # Local Hub admin password for browser session setup
ENT_CODE = "13572468"  # Enterprise setup code used to unlock privileged Hub actions

# Default group-to-role mapping rules used across live sign-in and sync tests.
GROUP_RULES = [
    {"group": f"cn=operators,{GROUPS_OU}", "role": "operator", "priority": 10},
    {"group": f"cn=viewers,{GROUPS_OU}", "role": "viewer", "priority": 20},
    {"group": f"cn=admins,{GROUPS_OU}", "role": "administrator", "priority": 30},
]


def _ldap_live_available() -> bool:
    """Return True only when the live OpenLDAP CA cert exists and the host resolves to a non-loopback IP."""
    if not CA_CERT_PATH.is_file():
        return False
    try:
        ip = socket.gethostbyname("ldap.spoolwarden.test")
        return not ipaddress.ip_address(ip).is_loopback
    except OSError:
        return False


pytestmark = pytest.mark.skipif(  # Skip live OpenLDAP tests on Windows/CI when directory is absent
    not _ldap_live_available(),
    reason="Linux OpenLDAP fixture requires ldap.spoolwarden.test and /etc/ldap/certs/ca.crt",
)


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Set up isolated FK_* directories, PG store, fast scrypt, helper transport, and setup code."""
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
    monkeypatch.setattr(sessions, "_RATE_LIMIT_BUCKETS", {})
    helper_client.set_transport(setup_helper.handle)
    setup_code.write(ENT_CODE)
    sessions.clear_rate_limits()
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)
        sessions.clear_rate_limits()


def _ca_pem() -> str:
    return CA_CERT_PATH.read_text(encoding="utf-8")


def _ctx(ip: str = "10.50.0.1") -> ClientContext:
    return ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=ip)


def _configure_ldap(
    *,
    url: str = LDAPS_URL,
    starttls: bool = False,
    jit_enabled: bool = True,
) -> dict:
    """Save LDAP policy, toggles, bind password, and CA bundle for live directory tests."""
    users.set_secret("ldap_bind_pw", BIND_PW)
    users.set_secret("ca_bundle", _ca_pem())
    pol = policy.load_policy()
    pol["toggles"].update(
        {
            "multiuser_login": True,
            "rbac": True,
            "local_accounts": True,
            "ldap_sso": True,
            "admins_local_only": False,
        }
    )
    pol["ldap"].update(
        {
            "url": url,
            "starttls": starttls,
            "verify_tls": True,
            "bind_dn": BIND_DN,
            "base_dn": BASE_DN,
            "user_filter": USER_FILTER,
            "group_attr": "memberOf",
            "id_attribute": "auto",
            "default_role": "viewer",
            "jit_provision": jit_enabled,
            "group_rules": list(GROUP_RULES),
        }
    )
    policy.save_policy(pol)
    return policy.load_policy()


def _signin_ldap(username: str, password: str, ip: str = "10.50.0.1"):
    """Perform a two-step browser LDAP sign-in via signin.begin + signin.continue_step."""
    ch = signin.begin("ldap", {}, _ctx(ip))
    return signin.continue_step(ch.pending_ref, "ldap", {"username": username, "password": password}, _ctx(ip))


@contextmanager
def _admin_ldap_conn():
    """Open an authenticated LDAPS connection as the OpenLDAP directory administrator."""
    import ldap3

    tls = ldap3.Tls(ca_certs_file=str(CA_CERT_PATH), validate=ssl.CERT_REQUIRED)
    server = ldap3.Server(LDAPS_URL, use_ssl=True, tls=tls)
    conn = ldap3.Connection(server, user=ADMIN_DN, password=ADMIN_PW, auto_bind=True)
    try:
        yield conn
    finally:
        conn.unbind()


@contextmanager
def _ephemeral_ldap_user(password: str = "EphemPass!2026", group_cn: str | None = None):
    """Create a temporary inetOrgPerson in OpenLDAP and delete it (and group membership) on exit."""
    tag = secrets.token_hex(4)
    uid = f"ephem_{tag}"
    dn = f"uid={uid},{PEOPLE_OU}"
    groups_to_clean: list[str] = []
    with _admin_ldap_conn() as conn:
        ok = conn.add(
            dn,
            object_class=["inetOrgPerson", "organizationalPerson", "person", "top"],
            attributes={
                "uid": uid,
                "cn": f"Ephemeral {tag}",
                "sn": tag,
                "displayName": f"Ephemeral {tag}",
                "mail": f"{uid}@spoolwarden.test",
                "userPassword": password,
            },
        )
        assert ok, f"Failed to add temp LDAP user {dn}: {conn.result}"
    current_dns = [dn]
    try:
        if group_cn:
            from ldap3 import MODIFY_ADD
            grp_dn = f"cn={group_cn},{GROUPS_OU}"
            with _admin_ldap_conn() as conn:
                assert conn.modify(grp_dn, {"member": [(MODIFY_ADD, [dn])]}), conn.result
            groups_to_clean.append(grp_dn)
        yield uid, dn, current_dns, groups_to_clean
    finally:
        with _admin_ldap_conn() as conn:
            for grp_dn in set(groups_to_clean):
                for target_dn in set(current_dns):
                    conn.modify(grp_dn, {"member": [(1, [target_dn])]})  # 1 == MODIFY_DELETE
            for target_dn in set(current_dns):
                conn.delete(target_dn)


def test_live_ldap_test_connection_ldaps_and_starttls_and_security():
    """Verify LDAPS, StartTLS, CA enforcement, plaintext rejection, loopback rejection, and bad bind_pw."""
    ca = _ca_pem()
    ldaps_cfg = {
        "url": LDAPS_URL,
        "starttls": False,
        "verify_tls": True,
        "bind_dn": BIND_DN,
        "base_dn": BASE_DN,
        "user_filter": USER_FILTER,
    }
    res_ldaps = ldap_auth.test_connection(ldaps_cfg, bind_pw=BIND_PW, sample_user="alice", ca_pem=ca)
    assert res_ldaps["ok"] is True
    assert "uid=alice" in res_ldaps["sample_dn"]

    starttls_cfg = {**ldaps_cfg, "url": STARTTLS_URL, "starttls": True}
    res_tls = ldap_auth.test_connection(starttls_cfg, bind_pw=BIND_PW, sample_user="alice", ca_pem=ca)
    assert res_tls["ok"] is True
    assert "uid=alice" in res_tls["sample_dn"]

    # Negative: verify_tls=True without ca_pem must fail closed
    with pytest.raises(ldap_auth.LdapError):
        ldap_auth.test_connection(ldaps_cfg, bind_pw=BIND_PW, ca_pem="")

    # Negative: plaintext ldap:// without starttls=True must fail closed
    with pytest.raises(ldap_auth.LdapError):
        ldap_auth.test_connection({**ldaps_cfg, "url": STARTTLS_URL, "starttls": False}, bind_pw=BIND_PW, ca_pem=ca)

    # Negative: loopback hosts must be rejected
    for loopback_url in ("ldaps://localhost:636", "ldaps://127.0.0.1:636"):
        with pytest.raises(ldap_auth.LdapError):
            ldap_auth.test_connection({**ldaps_cfg, "url": loopback_url}, bind_pw=BIND_PW, ca_pem=ca)

    # Negative: wrong bind password must raise LdapError
    with pytest.raises(ldap_auth.LdapError):
        ldap_auth.test_connection(ldaps_cfg, bind_pw="WrongBindPassword!", ca_pem=ca)


def test_live_ldap_signin_jit_roles_and_invariants():
    """Verify JIT sign-in, StartTLS sign-in, admin escalation guard, injection, locked user, and jit_disabled."""
    users.create_user("boss", "administrator", password=LOCAL_ADMIN_PW)
    _configure_ldap(url=LDAPS_URL, starttls=False, jit_enabled=True)

    # Alice: operator via LDAPS + full profile attributes + entryUUID subject
    out_alice = _signin_ldap("alice", ALICE_PW, ip="10.50.0.10")
    assert out_alice.state == "COMPLETE", out_alice
    alice = users.get_user(out_alice.principal.id)
    assert alice["source"] == "ldap"
    assert alice["issuer"] == "ldap:ldap.spoolwarden.test"
    assert alice["subject"].startswith("entryUUID:")
    assert alice["role"] == "operator"
    assert alice["display_name"] == "Alice Operator"
    assert alice["email"] == "alice@spoolwarden.test"

    # Bob: viewer over StartTLS
    _configure_ldap(url=STARTTLS_URL, starttls=True, jit_enabled=True)
    out_bob = _signin_ldap("bob", BOB_PW, ip="10.50.0.11")
    assert out_bob.state == "COMPLETE", out_bob
    bob = users.get_user(out_bob.principal.id)
    assert bob["role"] == "viewer"

    # An identity mapped only to the administrator role cannot be provisioned by JIT.
    _configure_ldap(url=LDAPS_URL, starttls=False, jit_enabled=True)
    with _ephemeral_ldap_user(password=CAROL_PW, group_cn="admins") as (uid, *_):
        refused = _signin_ldap(uid, CAROL_PW, ip="10.50.0.12")
        assert (refused.state, refused.http_status, refused.error_code) == ("REFUSED", 403, "jit_disabled")
        assert not any(u["username"] == uid for u in users.list_users())

    # Wrong password for alice -> 401 invalid_credentials
    out_bad = _signin_ldap("alice", "WrongAlicePassword!", ip="10.50.0.13")
    assert (out_bad.state, out_bad.http_status, out_bad.error_code) == ("REFUSED", 401, "invalid_credentials")

    # RFC 4515 filter injection attempt -> 401
    out_inj = _signin_ldap("alice)(|(uid=*", ALICE_PW, ip="10.50.0.14")
    assert out_inj.state == "REFUSED" and out_inj.http_status == 401

    # Locked user dave -> 401
    out_dave = _signin_ldap("dave", DAVE_PW, ip="10.50.0.15")
    assert out_dave.state == "REFUSED" and out_dave.http_status == 401

    # jit_enabled=False with unprovisioned temporary user -> 403 jit_disabled
    _configure_ldap(url=LDAPS_URL, starttls=False, jit_enabled=False)
    with _ephemeral_ldap_user("TempJitPass!2026") as (uid, _dn, _dns, _grps):
        out_nojit = _signin_ldap(uid, "TempJitPass!2026", ip="10.50.0.16")
        assert (out_nojit.state, out_nojit.http_status, out_nojit.error_code) == ("REFUSED", 403, "jit_disabled")


def test_live_ldap_sync_group_change_dn_rename_lock_unlock_and_delete(monkeypatch):
    """Verify ldap_sync_pass handles group role change, DN rename (entryUUID), lock, unlock, and delete."""
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    users.create_user("boss", "administrator", password=LOCAL_ADMIN_PW)
    pol = _configure_ldap(url=LDAPS_URL, starttls=False, jit_enabled=True)

    with _ephemeral_ldap_user("EphemSync!2026", group_cn="viewers") as (uid, dn, current_dns, groups_to_clean):
        out = _signin_ldap(uid, "EphemSync!2026", ip="10.50.0.20")
        assert out.state == "COMPLETE", out
        user_id = out.principal.id
        assert users.get_user(user_id)["role"] == "viewer"
        assert users.get_user(user_id)["active"] is True

        # 1. Group change: viewers -> operators
        with _admin_ldap_conn() as conn:
            conn.modify(f"cn=viewers,{GROUPS_OU}", {"member": [(1, [dn])]})
            conn.modify(f"cn=operators,{GROUPS_OU}", {"member": [(0, [dn])]})
            groups_to_clean.append(f"cn=operators,{GROUPS_OU}")
        scheduler.ldap_sync_pass(pol)
        assert users.get_user(user_id)["role"] == "operator"

        # 2. DN rename -> same user_id stays active via entryUUID stability
        ren_uid = f"ephem_ren_{uid.split('_', 1)[1]}"
        ren_dn = f"uid={ren_uid},{PEOPLE_OU}"
        with _admin_ldap_conn() as conn:
            assert conn.modify_dn(dn, f"uid={ren_uid}"), conn.result
            current_dns.append(ren_dn)
            conn.modify(f"cn=operators,{GROUPS_OU}", {"member": [(1, [dn]), (0, [ren_dn])]})
        scheduler.ldap_sync_pass(pol)
        assert users.get_user(user_id)["active"] is True

        # 3. Lock user in OpenLDAP -> account becomes inactive
        with _admin_ldap_conn() as conn:
            assert conn.modify(ren_dn, {"pwdAccountLockedTime": [(0, ["000001010000Z"])]}), conn.result
        scheduler.ldap_sync_pass(pol)
        assert users.get_user(user_id)["active"] is False

        # 4. Unlock user in OpenLDAP -> account becomes active again
        with _admin_ldap_conn() as conn:
            assert conn.modify(ren_dn, {"pwdAccountLockedTime": [(1, [])]}), conn.result
        scheduler.ldap_sync_pass(pol)
        assert users.get_user(user_id)["active"] is True

        # 5. Delete entry from OpenLDAP -> account is deactivated (pass 2 confirms ID_NOT_FOUND)
        with _admin_ldap_conn() as conn:
            conn.modify(f"cn=operators,{GROUPS_OU}", {"member": [(1, [ren_dn])]})
            assert conn.delete(ren_dn), conn.result
        res1 = scheduler.ldap_sync_pass(pol)
        if users.get_user(user_id)["active"] is not False:
            scheduler.ldap_sync_pass(pol, confirm=bool(res1.get("stopped")))
        assert users.get_user(user_id)["active"] is False


def _mint_admin_session(boss: dict) -> str:
    """Enrol TOTP for a local admin user and mint a sealed browser session token."""
    totp_secret, _ = enterprise_seal.enrol_totp(boss["id"])
    ref = secrets.token_urlsafe(24)
    assert setup_helper.handle(
        {"op": "enterprise_factor_verify", "pending_ref": ref, "provider": "password",
         "username": boss["username"], "proof": {"password": LOCAL_ADMIN_PW}}
    ).get("ok") is True
    assert setup_helper.handle(
        {"op": "enterprise_factor_verify", "pending_ref": ref, "provider": "totp",
         "user_id": boss["id"], "proof": {"code": mfa.totp_code(totp_secret)}}
    ).get("ok") is True
    sess = setup_helper.handle(
        {"op": "enterprise_session_create_local", "pending_ref": ref, "kind": "browser",
         "client_type": "hub", "client_ip": "127.0.0.1", "user_agent": "pytest"}
    )
    assert sess.get("ok") is True
    return str(sess["token"])


def test_live_ldap_claim_after_host_rename():
    """Verify enterprise_ldap_claim updates issuer so alice signs into the same user_id on ldap2."""
    boss = users.create_user("boss", "administrator", password=LOCAL_ADMIN_PW)
    _configure_ldap(url=LDAPS_URL, starttls=False, jit_enabled=True)

    out1 = _signin_ldap("alice", ALICE_PW, ip="10.50.0.30")
    assert out1.state == "COMPLETE", out1
    alice_id = out1.principal.id

    pol = policy.load_policy()
    pol["ldap"]["url"] = LDAPS_ALT_URL
    policy.save_policy(pol)

    tok = _mint_admin_session(boss)
    claim_res = helper_client.call(
        "enterprise_ldap_claim",
        {"old_host": "ldap.spoolwarden.test", "code": ENT_CODE},
        client="127.0.0.1",
        enterprise_session=tok,
    )
    assert alice_id in claim_res["claimed_ids"]
    assert users.get_user(alice_id)["issuer"] == "ldap:ldap2.spoolwarden.test"

    out2 = _signin_ldap("alice", ALICE_PW, ip="10.50.0.31")
    assert out2.state == "COMPLETE", out2
    assert out2.principal.id == alice_id


def _make_setup_app(cookie_token: str | None = None):
    """Build a SetupPage ASGI app with optional admin session cookie injection."""
    port = [0]

    def _helper(req: dict) -> dict:
        return setup_helper.handle(req)

    def _open_file(req: dict):
        r = setup_helper.handle(req)
        fd = r.pop("fd", None)
        return r, (os.fdopen(fd, "rb") if fd is not None else None)

    _helper.open_file = _open_file
    page = setup_page.SetupPage(
        helper=_helper,
        hosts=lambda: {"localhost", f"localhost:{port[0]}", "127.0.0.1", f"127.0.0.1:{port[0]}"},
    )
    app = Starlette(routes=page.routes())
    if cookie_token:
        app = _WithCookie(app, sessions.SESSION_COOKIE, cookie_token)
    return _serve(AsHttps(app), port), port


def test_live_ldap_hub_browser_e2e(tmp_path):
    """Verify configuring, testing, and signing in via LDAP in the Hub UI with headless Chromium."""
    users.set_secret("ca_bundle", _ca_pem())
    boss = users.create_user("boss", "administrator", password=LOCAL_ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "mfa_require_admins": False})
    policy.save_policy(pol)

    tok = _mint_admin_session(boss)

    # Phase 1: Configure LDAP in #enterprise/sso, Save, Test connection, and Sign out
    running1, port1 = _make_setup_app(tok)
    try:
        origin1 = f"http://localhost:{port1[0]}"
        script1 = (
            PRELUDE
            + """
const setField = (sel, val) => {
  const el = $(sel);
  el.value = val;
  el.dispatchEvent(new Event("input", { bubbles: true }));
};
const unlock = async () => {
  const codeIn = await until(() => $('dialog[open] input[name="code"]'), "setup code dialog");
  codeIn.value = "__ENT_CODE__";
  codeIn.dispatchEvent(new Event("input", { bubbles: true }));
  $('dialog[open] button[type="submit"]').click();
};

location.hash = "#enterprise/sso";
await until(() => $('input[name="url"]'), "LDAP url input");
setField('input[name="url"]', "__LDAPS_URL__");
setField('input[name="bind_dn"]', "__BIND_DN__");
setField('input[name="bind_password"]', "__BIND_PW__");
setField('input[name="base_dn"]', "__BASE_DN__");
setField('input[name="user_filter"]', "__USER_FILTER__");

const ldapCard = $('input[name="url"]').closest("section.card");
const saveBtn = Array.from(ldapCard.querySelectorAll("button")).find((b) => /^save/i.test(text(b)));
saveBtn.click();
await unlock();
await until(
  () => $('input[name="url"]')?.closest("section.card")?.querySelector('.result[data-state="ok"]'),
  "LDAP settings saved"
);

const liveCard = $('input[name="url"]')?.closest("section.card");
const testBtn = Array.from(liveCard.querySelectorAll("button")).find((b) => /test connection/i.test(text(b)));
testBtn.click();
const testOk = await until(
  () => {
    const r = $('input[name="url"]')?.closest("section.card")?.querySelector('.result[data-state="ok"]');
    return r && /Directory connection succeeded/i.test(text(r)) ? r : null;
  },
  "Directory connection succeeded"
);

const signOutBtn = await until(
  () => Array.from(document.querySelectorAll("button")).find((b) => /^sign out$/i.test(text(b))),
  "Sign out button"
);
signOutBtn.click();
return { ok: true, msg: text(testOk) };
"""
        )
        res1 = _drive(
            f"{origin1}/setup#enterprise/sso",
            tmp_path,
            script=(
                script1.replace("__ENT_CODE__", ENT_CODE)
                .replace("__LDAPS_URL__", LDAPS_URL)
                .replace("__BIND_DN__", BIND_DN)
                .replace("__BIND_PW__", BIND_PW)
                .replace("__BASE_DN__", BASE_DN)
                .replace("__USER_FILTER__", USER_FILTER)
            ),
        )
        assert res1 and res1.get("ok") is True
    finally:
        running1.stop()

    # Enable ldap_sso and group rules, then sign in as alice on a clean Hub without injected cookie
    pol = policy.load_policy()
    pol["toggles"].update({"ldap_sso": True, "admins_local_only": False})
    pol["ldap"]["jit_provision"] = True
    pol["ldap"]["group_rules"] = list(GROUP_RULES)
    policy.save_policy(pol)

    running2, port2 = _make_setup_app(None)
    try:
        origin2 = f"http://localhost:{port2[0]}"
        script2 = (
            PRELUDE
            + """
const userIn = await until(() => $('input[name="username"]'), "username input");
const pwIn = await until(() => $('input[name="password"]'), "password input");
const form = userIn.closest("form");
const ldapToggle = await until(() => form.querySelector('input[type="checkbox"]'), "LDAP SSO toggle");
if (!ldapToggle.checked) ldapToggle.click();

userIn.value = "alice";
userIn.dispatchEvent(new Event("input", { bubbles: true }));
pwIn.value = "__ALICE_PW__";
pwIn.dispatchEvent(new Event("input", { bubbles: true }));
form.querySelector('button[type="submit"]').click();

await until(() => $(".ent__user-name") && /Alice Operator|alice/i.test(text($(".ent__user-name"))), "authenticated Hub shows alice");
return { ok: true };
"""
        )
        res2 = _drive(
            f"{origin2}/setup",
            tmp_path,
            script=script2.replace("__ALICE_PW__", ALICE_PW),
        )
        assert res2 == {"ok": True}
        alice = next((u for u in users.list_users() if u.get("username") == "alice"), None)
        assert alice is not None
        assert alice["source"] == "ldap"
        assert alice["display_name"] == "Alice Operator"
        assert alice["email"] == "alice@spoolwarden.test"
        assert alice["role"] == "operator"
    finally:
        running2.stop()
