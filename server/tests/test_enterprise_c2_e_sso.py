"""Enterprise cycle 2, group e: LDAP, OIDC, SAML and SCIM. A failed directory search is never "user removed" (F-070),
re-targeting LDAP needs the bind password again (F-071), LDAP accounts keyed on the directory plus the DN (F-120),
OpenID Connect back-channel logout (F-042, ruling I18), the consent page names only known clients (F-080), SCIM never
shows local accounts (F-085), the pending-login cap keys on the address before the /64 (F-086), one qualification of
federated subjects with the issuer (F-087). Class tests: every LDAP search result is checked (P5) and every place that
builds or compares a federated external id goes through the one function (P3)."""
from __future__ import annotations

import ast
import base64
import hashlib
import html
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import config, event_sink, pairing, setup_helper, setup_page
from filament_kit.enterprise import (
    ldap_auth,
    oidc_auth,
    policy,
    saml_auth,
    scheduler,
    scim,
    sessions,
    users,
)
from filament_kit.setup_console import enterprise_tab

BASE = "https://workshop-hub:8710"
ORIGIN = {"Origin": BASE}
ADMIN_PW = "Tq7-zebra-lantern-91"
PKG = Path(__file__).resolve().parents[1] / "filament_kit"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    monkeypatch.setattr(sessions, "_RATE_LIMIT_BUCKETS", {})
    enterprise_tab._SAML_PKCE_STATE.clear()
    enterprise_tab._OIDC_STATE.clear()
    enterprise_tab._CONSENT.clear()
    yield
    enterprise_tab._CONSENT.clear()
    enterprise_tab._SAML_PKCE_STATE.clear()
    enterprise_tab._OIDC_STATE.clear()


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
    """The real setup-helper ops behind the page (the access check is the page's business here)."""
    ops = {
        "enterprise_policy_set": setup_helper._enterprise_policy_set,
        "enterprise_secret_set": setup_helper._enterprise_secret_set,
    }
    fn = ops.get(req.get("op"))
    if fn is None:
        return {"ok": True}
    try:
        return {"ok": True, **fn(dict(req))}
    except setup_helper.Refused as e:
        return {"ok": False, "status": e.status, "error": e.message}


def _client(peer: str = "127.0.0.1", helper=None) -> TestClient:
    page = setup_page.SetupPage(helper=helper or setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(peer, 1234), base_url=BASE)


def _toggles(**toggles) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **toggles})
    policy.save_policy(pol)
    return pol


def _signed_in(c: TestClient, user: dict, **kw) -> TestClient:
    tok, _ = sessions.create_session(users.get_user(user["id"]), kind="browser",
                                     auth_method=kw.pop("auth_method", "local"), **kw)
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    return c


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# ---------------------------------------------------------------------------
# A stand-in for ldap3 that answers like a directory: result codes, base reads of one DN, noSuchObject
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


def _fake_dir(monkeypatch, entries, *, name_code: int = 0, base_code: int | None = None, nested_code: int = 0):
    """`entries` live in the directory. A name search answers `name_code` (with no entries unless 0); a base read
    of one DN answers `base_code` when given, else the entry or noSuchObject (32); a nested-group search answers
    `nested_code`."""
    log: list[dict] = []

    class Conn:
        def __init__(self, server, **kw):
            self.entries = []
            self.result = None

        def open(self):
            return True

        def start_tls(self):
            return True

        def bind(self):
            return True

        def unbind(self):
            return True

        def search(self, search_base, search_filter, attributes=None, search_scope=None):
            log.append({"base": search_base, "filter": search_filter, "scope": search_scope})
            norm = ldap_auth._normalize_dn
            if "1.2.840.113556.1.4.1941" in search_filter:
                code = nested_code
                self.entries = []
            elif search_scope == "BASE":
                found = [e for e in entries if norm(e.entry_dn) == norm(search_base)]
                code = base_code if base_code is not None else (0 if found else 32)
                self.entries = found if code == 0 else []
            else:
                m = re.search(r"\(uid=([^)]*)\)", search_filter)
                uid = m.group(1) if m else ""
                found = [e for e in entries if uid and uid in str(e.entry_dn)]
                code = name_code
                self.entries = found if code == 0 else []
            self.result = {"result": code, "description": "busy" if code == 51 else ""}
            return code == 0 and bool(self.entries)      # ldap3: False on a failure, and on success with no entries

    fake = SimpleNamespace(Tls=lambda **kw: SimpleNamespace(**kw),
                           Server=lambda url, **kw: SimpleNamespace(url=url, **kw), Connection=Conn, NONE=0)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake, _LdapExc))
    return log


LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test",
            "base_dn": "dc=example,dc=test"}
KIM_DN = "uid=kim,ou=people,dc=example,dc=test"


def _ldap_on(**ldap) -> dict:
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update({**LDAP_CFG, **ldap})
    policy.save_policy(pol)
    return policy.load_policy()


def _ldap_user(dn: str = KIM_DN, username: str = "kim", cfg: dict | None = None) -> tuple[dict, str]:
    """A directory account as sign-in stores it: keyed on the directory plus the DN (F-120). On a tree from before
    that fix (no server_identity) the DN alone, as sign-in stored it then, so the F-070 tests fail there for F-070."""
    ident = getattr(ldap_auth, "server_identity", None)
    ext = users.federated_external_id(ident(cfg or LDAP_CFG), dn) if ident else dn
    u = users.upsert_external_user("ldap", ext, username, "viewer")
    tok, _ = sessions.create_session(users.get_user(u["id"]), kind="client", auth_method="ldap")
    return u, tok


# ---------------------------------------------------------------------------
# F-070: a failed directory search keeps the account; only noSuchObject at the stored DN removes it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [51, 52, 3, 4, 50, 10])
def test_f070_failed_search_keeps_the_account_and_is_an_event(monkeypatch, emitted, code):
    """Reviewer B's proof: the directory answers busy (and the other failures); before, one pass disabled the user."""
    pol = _ldap_on()
    assert pol["ldap"]["sync_interval_s"] > 0                   # on by default (I10)
    u, tok = _ldap_user()
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": []})], name_code=code)
    scheduler._sync_ldap_users(policy.load_policy())
    after = users.get_user(u["id"])
    assert after["active"] is True and after.get("disabled_by", "") == ""
    assert sessions.validate_session(tok) is not None
    assert ("enterprise.user_changed", {"target": "kim", "action": "ldap_sync_failed", "role": ""}) in emitted


def test_f070_failed_base_read_keeps_the_account(monkeypatch, emitted):
    _ldap_on()
    u, tok = _ldap_user()
    _fake_dir(monkeypatch, [], base_code=52)
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is True and sessions.validate_session(tok) is not None
    assert any(k == "enterprise.user_changed" and d.get("action") == "ldap_sync_failed" for k, d in emitted)


def test_f070_no_such_object_at_the_stored_dn_removes_the_account(monkeypatch):
    _ldap_on()
    u, tok = _ldap_user()
    log = _fake_dir(monkeypatch, [])
    scheduler._sync_ldap_users(policy.load_policy())
    after = users.get_user(u["id"])
    assert after["active"] is False and after["disabled_by"] == "ldap_sync"
    assert sessions.validate_session(tok) is None
    assert {"base": KIM_DN, "filter": "(objectClass=*)", "scope": "BASE"} in log


def test_f070_name_finds_nothing_but_the_entry_is_still_there(monkeypatch):
    """The entry still exists under its DN (its uid changed, it left the filter): the account follows its entry.
    Before, the empty name search alone disabled it."""
    _ldap_on()
    renamed = "cn=Kim Lee,ou=people,dc=example,dc=test"     # the name search for uid=kim finds nothing now
    u, tok = _ldap_user(dn=renamed)
    log = _fake_dir(monkeypatch, [_Entry(renamed, {"memberOf": []})])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is True and sessions.validate_session(tok) is not None
    assert {"base": renamed, "filter": "(objectClass=*)", "scope": "BASE"} in log


def test_f070_directory_disabled_flag_still_disables(monkeypatch):
    _ldap_on()
    u, tok = _ldap_user()
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": [], "nsAccountLock": ["TRUE"]})])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is False and sessions.validate_session(tok) is None


def test_f070_no_stored_dn_and_no_entry_keeps_the_account(monkeypatch):
    """A SCIM-provisioned directory account holds no DN: an empty search proves nothing about it."""
    _ldap_on()
    u = users.create_user("lee", "viewer", source="ldap", external_id="ldap:dir.example.test|emp-0042")
    _fake_dir(monkeypatch, [])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is True
    with pytest.raises(ldap_auth.LdapError):
        ldap_auth.sync_user_status("lee", LDAP_CFG)


def test_f070_sign_in_search_failure_is_a_directory_error(monkeypatch):
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": []})], name_code=51)
    with pytest.raises(ldap_auth.LdapError, match="search failed"):
        ldap_auth.authenticate_ldap("kim", "pw", LDAP_CFG)


def test_f070_failed_nested_group_search_changes_no_role(monkeypatch):
    _ldap_on(nested_groups=True)
    u, _ = _ldap_user()
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": []})], nested_code=3)
    with pytest.raises(ldap_auth.LdapError, match="search failed"):
        ldap_auth.sync_user_status("kim", {**LDAP_CFG, "nested_groups": True}, user_dn=KIM_DN)
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is True and users.get_user(u["id"])["role"] == "viewer"


def test_f070_real_ldap3_says_no_such_object_for_a_gone_dn(monkeypatch):
    """The real library over its in-memory directory: a gone DN reads as noSuchObject, a live one as its entry."""
    import ldap3
    dit = {
        "cn=svc,dc=example,dc=test": {"objectClass": ["person"], "cn": "svc", "userPassword": "svc-pw"},
        KIM_DN: {"objectClass": ["person"], "uid": "kim", "cn": "Kim", "userPassword": "kim-pw"},
    }
    real = ldap3.Connection

    def connection(server, **kw):
        conn = real(server, client_strategy=ldap3.MOCK_SYNC, **kw)
        for dn, attrs in dit.items():
            conn.strategy.add_entry(dn, attrs)
        return conn
    monkeypatch.setattr(ldap3, "Connection", connection)
    live = ldap_auth.sync_user_status("kim", LDAP_CFG, bind_pw="svc-pw", user_dn=KIM_DN)
    assert live is not None and live["active"] is True
    gone = ldap_auth.sync_user_status("kim", LDAP_CFG, bind_pw="svc-pw", user_dn="uid=kim,ou=old,dc=example,dc=test")
    assert gone is None
    with pytest.raises(ldap_auth.LdapError, match="no stored DN"):
        ldap_auth.sync_user_status("nobody", LDAP_CFG, bind_pw="svc-pw")


def test_p5_every_ldap_search_result_is_checked():
    """Class test (P5): every directory search in the server goes through ldap_auth._search or _entry_at_dn, which
    read the result code; the one exception is lookup_only, a timing filler whose outcome is never used."""
    allowed = {("enterprise/ldap_auth.py", "_search"), ("enterprise/ldap_auth.py", "_entry_at_dn"),
               ("enterprise/ldap_auth.py", "lookup_only")}
    found = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        src = path.read_text(encoding="utf-8")
        if ".search(" not in src:
            continue
        tree = ast.parse(src)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "search"):
                    continue
                # in ldap_auth every .search( is a directory search; elsewhere one that names a base or filter
                if rel == "enterprise/ldap_auth.py" or any(
                        k.arg in ("search_base", "search_filter", None) for k in node.keywords):
                    found.add((rel, fn.name))
    assert found == allowed, found ^ allowed
    # and every caller that searches users reads entries only from the checked helpers
    src = (PKG / "enterprise" / "ldap_auth.py").read_text(encoding="utf-8")
    assert "conn.entries" not in src.replace("list(conn.entries)", "")


# ---------------------------------------------------------------------------
# F-120: LDAP accounts keyed on the directory plus the DN
# ---------------------------------------------------------------------------


def test_f120_sign_in_id_names_the_directory(monkeypatch):
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": []})])
    info = ldap_auth.authenticate_ldap("kim", "pw", LDAP_CFG)
    assert info["external_id"] == f"ldap:dir.example.test|{KIM_DN}" and info["dn"] == KIM_DN


def test_f120_hub_given_admin_role_does_not_follow_the_dn_to_another_directory():
    _ldap_on()
    old, _ = _ldap_user()
    users.update_user(old["id"], role="administrator")
    other = {**LDAP_CFG, "url": "ldaps://new-dir.example.test"}
    new_ext = users.federated_external_id(ldap_auth.server_identity(other), KIM_DN)
    with pytest.raises(users.UserError):            # same name, other directory: refused, never the admin account
        users.upsert_external_user("ldap", new_ext, "kim", "viewer")
    newcomer = users.upsert_external_user("ldap", new_ext, "kim2", "viewer")
    assert newcomer["id"] != old["id"] and newcomer["role"] == "viewer"
    assert users.get_user(old["id"])["role"] == "administrator"


def test_f120_bare_dn_record_is_claimed_by_the_configured_directory():
    _ldap_on()
    legacy = users.create_user("ola", "viewer", source="ldap", external_id="uid=ola,dc=example,dc=test")
    assert users.migrate_federated_ids() == 1
    assert users.get_user(legacy["id"])["external_id"] == "ldap:dir.example.test|uid=ola,dc=example,dc=test"


def test_f120_sync_leaves_accounts_of_another_directory_alone(monkeypatch):
    _ldap_on()
    u, tok = _ldap_user(cfg={"url": "ldaps://old-dir.example.test"})
    log = _fake_dir(monkeypatch, [])                 # this directory has no such entry at all
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is True and sessions.validate_session(tok) is not None
    assert log == []


# ---------------------------------------------------------------------------
# F-071: re-targeting LDAP needs the bind password again
# ---------------------------------------------------------------------------


def _ldap_page():
    _toggles()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["ldap"].update({"url": "ldaps://dir.example.test", "bind_dn": "cn=svc,dc=example,dc=test",
                        "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    users.set_secret("ldap_bind_pw", "stored-bind-secret")
    return _signed_in(_client(helper=_helper_call), boss)


@pytest.mark.parametrize("change", [
    {"url": "ldaps://attacker.example", "verify_tls": False},   # reviewer A's request
    {"url": "ldaps://attacker.example"},
    {"verify_tls": False},
    {"starttls": True},
    {"bind_dn": "cn=other,dc=example,dc=test"},
])
def test_f071_ldap_save_retarget_without_password_is_refused(change):
    c = _ldap_page()
    before = policy.load_policy()["ldap"]
    r = c.post("/setup/api/enterprise/ldap", headers=ORIGIN, json=change)
    assert r.status_code == 400, r.text
    assert "bind_password" in r.text
    after = policy.load_policy()["ldap"]
    assert {k: after.get(k) for k in ("url", "verify_tls", "starttls", "bind_dn")} == \
        {k: before.get(k) for k in ("url", "verify_tls", "starttls", "bind_dn")}
    assert users.get_secret("ldap_bind_pw") == "stored-bind-secret"


def test_f071_ldap_save_retarget_with_a_fresh_password_and_other_edits_go_through():
    c = _ldap_page()
    r = c.post("/setup/api/enterprise/ldap", headers=ORIGIN, json={"base_dn": "ou=people,dc=example,dc=test"})
    assert r.status_code == 200, r.text
    r = c.post("/setup/api/enterprise/ldap", headers=ORIGIN,
               json={"url": "ldaps://dir.example.test", "bind_dn": "cn=svc,dc=example,dc=test"})   # unchanged
    assert r.status_code == 200, r.text
    r = c.post("/setup/api/enterprise/ldap", headers=ORIGIN,
               json={"url": "ldaps://dir2.example.test", "bind_password": "typed-now"})
    assert r.status_code == 200, r.text
    assert policy.load_policy()["ldap"]["url"] == "ldaps://dir2.example.test"
    assert users.get_secret("ldap_bind_pw") == "typed-now"


def test_f071_save_and_test_share_one_rule():
    src = (PKG / "setup_console" / "enterprise_tab.py").read_text(encoding="utf-8")
    assert src.count("_ldap_retargeted(") == 3          # the definition, ldap_save, ldap_test
    assert "return ldap_auth.retargets(saved, changes)" in src
    helper = (PKG / "setup_helper.py").read_text(encoding="utf-8")
    assert "ldap_auth.retargets(" in helper              # the root helper keeps the same rule (DECISIONS E7)


def _helper_ldap_configured():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["ldap"].update({"url": "ldaps://dir.example.test", "bind_dn": "cn=svc,dc=example,dc=test",
                        "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    users.set_secret("ldap_bind_pw", "stored-bind-secret")


@pytest.mark.parametrize("change", [
    {"url": "ldaps://attacker.example", "verify_tls": False},   # reviewer A's request, sent to the helper directly
    {"verify_tls": False},
    {"starttls": True},
    {"bind_dn": "cn=other,dc=example,dc=test"},
    {"verify_tls": "false"},                                    # a wrong type counts as a change
])
def test_f071_root_helper_refuses_a_retarget_without_a_fresh_password(change, monkeypatch):
    """X-e-01 / DECISIONS E7: the rule holds at the root boundary, whoever sends enterprise_policy_set."""
    _helper_ldap_configured()
    emitted = []
    monkeypatch.setattr(setup_helper, "_emit_enterprise_event", lambda kind, **data: emitted.append((kind, data)))
    before = policy.load_policy()["ldap"]
    with pytest.raises(setup_helper.Refused) as exc:
        setup_helper._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": dict(change)})
    assert exc.value.status == 400 and "ldap_bind_password" in exc.value.message
    assert policy.load_policy()["ldap"] == before
    assert users.get_secret("ldap_bind_pw") == "stored-bind-secret"
    assert ("enterprise.policy_changed", {"setting": "ldap", "state": "refused",
                                          "changes": "LDAP re-target without a fresh bind password"}) in emitted


def test_f071_root_helper_takes_a_retarget_with_a_fresh_password_and_other_edits():
    _helper_ldap_configured()
    setup_helper._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": {"base_dn": "ou=p,dc=example,dc=test"}})
    setup_helper._enterprise_policy_set({"op": "enterprise_policy_set",
                                         "ldap": {"url": "ldaps://dir.example.test"}})        # unchanged target
    setup_helper._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": {"url": "ldaps://dir2.example.test"},
                                         "ldap_bind_password": "typed-now"})
    assert policy.load_policy()["ldap"]["url"] == "ldaps://dir2.example.test"
    assert users.get_secret("ldap_bind_pw") == "typed-now"
    users.delete_secret("ldap_bind_pw")                 # nothing stored: nothing to send elsewhere
    setup_helper._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": {"url": "ldaps://dir3.example.test"}})
    assert policy.load_policy()["ldap"]["url"] == "ldaps://dir3.example.test"


# ---------------------------------------------------------------------------
# F-087: one qualification of federated subjects; a subject with "|" too
# ---------------------------------------------------------------------------


def _rsa_jwk():
    from cryptography.hazmat.primitives.asymmetric import rsa
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = priv.public_key().public_numbers()
    as_b64 = lambda v: _b64u(v.to_bytes(max(1, (v.bit_length() + 7) // 8), "big"))  # noqa: E731
    return priv, {"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": as_b64(nums.n), "e": as_b64(nums.e)}


def _jwt(priv, header: dict, claims: dict) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    signing = f"{_b64u(json.dumps(header).encode())}.{_b64u(json.dumps(claims).encode())}"
    return f"{signing}.{_b64u(priv.sign(signing.encode('ascii'), padding.PKCS1v15(), hashes.SHA256()))}"


ISS = "https://idp.example.com"


def _oidc_cfg() -> dict:
    return {"issuer_url": ISS, "client_id": "client-1", "authorization_endpoint": f"{ISS}/auth",
            "token_endpoint": f"{ISS}/token", "jwks_uri": f"{ISS}/jwks",
            "redirect_uri": f"{BASE}/auth/oidc/callback", "default_role": "viewer"}


def _oidc_sign_in(priv, jwk, sub: str, username: str, sid: str = "") -> dict:
    cfg = _oidc_cfg()
    _, meta = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"])
    now = int(time.time())
    claims = {"iss": ISS, "sub": sub, "aud": "client-1", "exp": now + 300, "iat": now - 5, "nonce": meta["nonce"],
              "preferred_username": username, **({"sid": sid} if sid else {})}
    id_token = _jwt(priv, {"alg": "RS256", "typ": "JWT", "kid": "k1"}, claims)

    class _Resp:
        def __init__(self, payload):
            self._raw = json.dumps(payload).encode()

        def read(self, *a):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    opener = SimpleNamespace(open=lambda req, timeout=10.0: _Resp({"id_token": id_token}))
    return oidc_auth.exchange_and_verify("code-1", meta["state"], cfg, opener=opener, jwks_override={"keys": [jwk]})


def _set_oidc_issuer(issuer: str) -> None:
    pol = policy.load_policy()
    pol["oidc"]["issuer_url"] = issuer
    policy.save_policy(pol)


def test_f087_scim_and_sign_in_agree_on_a_subject_with_a_bar():
    """Reviewer B's case: SCIM creates externalId auth0|x; the OIDC sign-in with that sub finds the same account."""
    priv, jwk = _rsa_jwk()
    _set_oidc_issuer(ISS)
    created = scim.create_user_from_scim({"userName": "ann", "externalId": "auth0|x", "source": "oidc"})
    assert users.get_user(created["id"])["external_id"] == f"{ISS}|auth0|x"
    ext = _oidc_sign_in(priv, jwk, "auth0|x", "ann")
    got = users.upsert_external_user("oidc", ext["external_id"], ext["username"], ext["role"])
    assert got["id"] == created["id"]
    assert created["externalId"] == "auth0|x"
    res = scim.list_users_response(filter_expr='externalId eq "auth0|x"')
    assert [r["id"] for r in res["Resources"]] == [created["id"]]


def test_f087_scim_record_made_before_the_issuer_is_claimed_later():
    priv, jwk = _rsa_jwk()
    created = scim.create_user_from_scim({"userName": "bo", "externalId": "auth0|y", "source": "oidc"})
    assert users.get_user(created["id"])["external_id"] == "|auth0|y"       # held for whichever issuer comes
    assert scim.get_user_response(created["id"])["externalId"] == "auth0|y"
    _set_oidc_issuer(ISS)
    assert users.migrate_federated_ids() == 1
    assert users.get_user(created["id"])["external_id"] == f"{ISS}|auth0|y"
    ext = _oidc_sign_in(priv, jwk, "auth0|y", "bo")
    assert users.upsert_external_user("oidc", ext["external_id"], ext["username"], ext["role"])["id"] == created["id"]


def test_f087_a_scim_client_cannot_pick_the_issuer():
    _set_oidc_issuer(ISS)
    created = scim.create_user_from_scim({"userName": "cy", "externalId": "https://evil.example|sub-1",
                                          "source": "oidc"})
    assert users.get_user(created["id"])["external_id"] == f"{ISS}|https://evil.example|sub-1"


def _module_trees():
    names = ["enterprise/users.py", "enterprise/scim.py", "enterprise/oidc_auth.py", "enterprise/saml_auth.py",
             "enterprise/ldap_auth.py", "enterprise/scheduler.py", "enterprise/sessions.py",
             "enterprise/service_accounts.py", "enterprise/policy.py", "setup_console/enterprise_tab.py", "api.py",
             "setup_helper.py", "cli.py", "backup.py"]
    for name in names:
        src = (PKG / name).read_text(encoding="utf-8")
        tree = ast.parse(src)
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        yield name, src, tree, parents


def _enclosing(node, parents) -> str:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return "<module>"


# The one place external ids are built, split and compared (users.py), and the strings with "|" that are no
# external id: each with its reason. A new entry fails until it goes through the one function or is listed here.
_P3_HOME = {"federated_external_id", "external_id_matches", "claimed_external_id", "_external_id_is_bare",
            "federated_subject", "ldap_dn"}
_P3_NOT_AN_ID = {
    ("enterprise/users.py", "_net_key"): "lockout key: account|net:<hash>",
    ("enterprise/users.py", "_known_key"): "known-network key",
    ("enterprise/users.py", "remember_network"): "known-network key",
    ("enterprise/oidc_auth.py", "_remember_logout_jti"): "replay-store key of a logout token (hashed)",
    ("setup_helper.py", "_pw_stamp"): "password stamp of a root-held account",
}


def test_p3_every_federated_external_id_goes_through_the_one_function():
    """Class test (P3): building (an f-string with "|"), splitting (partition/split/startswith on "|", `"|" in`)
    and comparing (a comparison that names an external id) a federated id happens only in users.py's
    federated_external_id family; sign-in, SCIM, migration, the LDAP sync and logout call it."""
    stray = []
    callers: dict[str, set[str]] = {}
    for name, src, tree, parents in _module_trees():
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Compare, ast.Call, ast.Name, ast.JoinedStr)):
                continue
            where = (name, _enclosing(node, parents))
            home = name == "enterprise/users.py" and where[1] in _P3_HOME
            seg = (ast.get_source_segment(src, node) or "") if isinstance(node, (ast.Compare, ast.JoinedStr)) else ""
            if isinstance(node, ast.Compare):
                names_id = bool(re.search(r"external_id|externalId|(?<![A-Za-z])ext_id", seg))
                bar = any(isinstance(o, ast.Constant) and o.value == "|" for o in [node.left, *node.comparators])
                if (names_id or bar) and not home:
                    stray.append(f"{name}:{node.lineno} compare {seg[:80]}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (node.func.attr in ("partition", "rpartition", "split", "rsplit", "startswith", "endswith")
                        and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "|"
                        and not home):
                    stray.append(f"{name}:{node.lineno} split {(ast.get_source_segment(src, node) or '')[:80]}")
                if node.func.attr in ("federated_external_id", "external_id_matches"):
                    callers.setdefault(node.func.attr, set()).add(f"{name}:{where[1]}")
            elif isinstance(node, ast.Name) and node.id in ("federated_external_id", "external_id_matches") \
                    and isinstance(parents.get(node), ast.Call):
                callers.setdefault(node.id, set()).add(f"{name}:{where[1]}")
            elif isinstance(node, ast.JoinedStr):
                consts = "".join(v.value for v in node.values if isinstance(v, ast.Constant))
                if "|" in consts and not home and where not in _P3_NOT_AN_ID:
                    stray.append(f"{name}:{node.lineno} builds {seg[:80]}")
    assert not stray, "\n".join(stray)
    builders = callers.get("federated_external_id", set())
    for needed in ("enterprise/oidc_auth.py:exchange_and_verify", "enterprise/saml_auth.py:process_acs_response",
                   "enterprise/ldap_auth.py:authenticate_ldap", "enterprise/scim.py:_qualified",
                   "enterprise/users.py:migrate_federated_ids",
                   "setup_console/enterprise_tab.py:oidc_backchannel_logout"):
        assert needed in builders, (needed, builders)
    matchers = callers.get("external_id_matches", set())
    for needed in ("enterprise/users.py:_match_ext", "enterprise/users.py:find_external_user",
                   "setup_console/enterprise_tab.py:_external_user_login", "api.py:_do_login"):
        assert needed in matchers, (needed, matchers)
    for key in _P3_NOT_AN_ID:                       # the list stays exact
        name, fn = key
        tree = ast.parse((PKG / name).read_text(encoding="utf-8"))
        assert any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn for n in ast.walk(tree)), key


# ---------------------------------------------------------------------------
# F-085: SCIM never shows local accounts
# ---------------------------------------------------------------------------


def _scim_on() -> dict:
    pol = policy.load_policy()
    pol["toggles"]["scim_enabled"] = True
    policy.save_policy(pol)
    users.set_secret("scim_token", "scim-secret-xyz")
    return {"Authorization": "Bearer scim-secret-xyz"}


def test_f085_scim_answers_404_for_a_local_account_and_groups_omit_it():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW, email="boss@example.test")
    sso = users.upsert_external_user("saml", "https://idp.example|nid-1", "sam", "viewer")
    auth = _scim_on()
    c = _client()
    assert c.get(f"/scim/v2/Users/{boss['id']}", headers=auth).status_code == 404
    assert c.get(f"/scim/v2/Users/{sso['id']}", headers=auth).status_code == 200
    unknown = c.patch("/scim/v2/Users/usr_0000000000000000", headers=auth, json={"active": False})
    local = c.patch(f"/scim/v2/Users/{boss['id']}", headers=auth, json={"active": False})
    assert unknown.status_code == local.status_code == 404           # no oracle between unknown and local
    assert c.delete(f"/scim/v2/Users/{boss['id']}", headers=auth).status_code == 404
    assert users.get_user(boss["id"])["active"] is True
    groups = c.get("/scim/v2/Groups", headers=auth).json()
    members = {m["value"] for g in groups["Resources"] for m in g["members"]}
    assert boss["id"] not in members and sso["id"] in members
    assert "boss" not in json.dumps(groups)


# ---------------------------------------------------------------------------
# F-086: the pending-login cap keys on the address first, the /64 second
# ---------------------------------------------------------------------------


def _ipv6_lan_saml():
    _toggles(saml_sso=True)
    pol = policy.load_policy()
    pol["saml"].update({"sp_base_url": BASE, "idp_entity_id": "https://idp.example.com/entity",
                        "idp_sso_url": "https://idp.example.com/sso"})
    pol["password"]["ip_rate_max"] = 1000
    policy.save_policy(pol)
    cfg = config.load()
    cfg.setdefault("web", {})["lan"] = ["192.168.0.0/16", "fd00:1::/64"]
    config.save(cfg)


def test_f086_twenty_starts_from_one_ipv6_address_keep_a_neighbours_login():
    """Reviewer B's case: before, the whole /64 was one client and the neighbour's pending login was evicted."""
    _ipv6_lan_saml()
    victim = _client("fd00:1::1")
    assert victim.get("/auth/saml/login", follow_redirects=False).status_code == 302
    victim_id = victim.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    attacker = _client("fd00:1::2")
    for _ in range(saml_auth.MAX_PENDING_PER_CLIENT + 5):
        assert attacker.get("/auth/saml/login", follow_redirects=False).status_code == 302
    assert saml_auth._consume_request_id(victim_id, time.time()) is True


def test_f086_the_pkce_and_oidc_stores_key_on_the_address_too(monkeypatch):
    _ipv6_lan_saml()
    victim = _client("fd00:1::1")
    r = victim.get("/auth/saml/login", params={"redirect_uri": "http://127.0.0.1:9999/cb",
                                                "code_challenge": _s256("v" * 43)}, follow_redirects=False)
    assert r.status_code == 302
    victim_id = victim.cookies.get(enterprise_tab._SSO_NONCE_COOKIE)
    attacker = _client("fd00:1::2")
    for _ in range(saml_auth.MAX_PENDING_PER_CLIENT + 5):
        attacker.get("/auth/saml/login", params={"redirect_uri": "http://127.0.0.1:9998/cb",
                                                  "code_challenge": _s256("x" * 43)}, follow_redirects=False)
    assert enterprise_tab._pop_saml_pkce(victim_id) is not None
    now = time.time()
    oidc_auth._store_flow("victim", "n", "v", "r", now, "fd00:1::1")
    for n in range(oidc_auth.MAX_PENDING_PER_CLIENT + 5):
        oidc_auth._store_flow(f"a{n}", "n", "v", "r", now + n * 1e-3, "fd00:1::2")
    assert oidc_auth._pop_flow("victim", now) is not None


def test_f086_the_64_is_a_second_larger_cap():
    from filament_kit.enterprise import pending_cap      # new with this fix
    assert pending_cap.MAX_PENDING_PER_NETWORK > pending_cap.MAX_PENDING_PER_CLIENT
    aged = [(float(i), f"k{i}", f"fd00:1::{i % 10 + 1:x}") for i in range(pending_cap.MAX_PENDING_PER_NETWORK)]
    drops = pending_cap.drops_for(aged, "fd00:1::99", 1000)
    assert len(drops) == 1 and drops[0] == "k0"                  # the biggest holder in the /64 pays, oldest first
    assert pending_cap.drops_for(aged, "192.168.1.5", 1000) == []  # another network is not touched
    assert pending_cap.network_of("192.168.1.5") == "" and pending_cap.network_of("fd00:1::7") == "fd00:1::/64"


# ---------------------------------------------------------------------------
# F-080: the consent page names the client from the server's own list
# ---------------------------------------------------------------------------


def _consent_text(c: TestClient, params: dict) -> str:
    r = c.get("/auth/client-login", params=params, follow_redirects=False)
    assert r.status_code == 302, r.text
    page = c.get(r.headers["location"], follow_redirects=False)
    assert page.status_code == 200, page.text
    return html.unescape(page.text)


def test_f080_a_client_name_the_caller_chose_is_never_shown():
    _toggles()
    c = _client()
    _signed_in(c, users.create_user("pc_user", "operator", password="correct-horse-battery-1"))
    text = _consent_text(c, {"redirect_uri": "http://127.0.0.1:9999/cb", "code_challenge": _s256("v" * 43),
                             "client_type": "Your bank's security check"})
    assert "Your bank" not in text and "an unknown client" in text
    assert "127.0.0.1" in text and "9999" in text


def test_f080_known_clients_are_named_only_on_their_own_kind_of_redirect():
    _toggles()
    c = _client()
    _signed_in(c, users.create_user("pc_user", "operator", password="correct-horse-battery-1"))
    text = _consent_text(c, {"redirect_uri": "http://127.0.0.1:9999/cb", "code_challenge": _s256("v" * 43),
                             "client_type": "pc-sync"})
    assert "PC sync" in text
    text = _consent_text(c, {"redirect_uri": "spoolwarden://auth/callback", "code_challenge": _s256("v" * 43),
                             "code_challenge_method": "S256", "client_type": "android"})
    assert "Android app" in text and "spoolwarden://auth" in text
    text = _consent_text(c, {"redirect_uri": "spoolwarden://auth/callback", "code_challenge": _s256("v" * 43),
                             "code_challenge_method": "S256", "client_type": "pc-sync"})
    assert "an unknown client" in text and "PC sync" not in text


def test_f080_the_real_clients_send_their_known_type():
    root = PKG.parents[1]
    assert '"client_type": "pc-sync"' in (root / "pc-sync" / "fksync" / "__main__.py").read_text(encoding="utf-8")
    kt = root / "android/app/src/main/java/com/thompsonfabco/filamentkit/ui/auth/EnterpriseLoginViewModel.kt"
    assert '.appendQueryParameter("client_type", "android")' in kt.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# F-042 / I18: OpenID Connect Back-Channel Logout 1.0
# ---------------------------------------------------------------------------


EVENT = {"http://schemas.openid.net/event/backchannel-logout": {}}    # Back-Channel Logout 1.0, section 2.4


@pytest.fixture
def idp(monkeypatch):
    """An OIDC provider with a key made here; its JWKS is what the Hub fetches from jwks_uri."""
    priv, jwk = _rsa_jwk()
    _toggles(oidc_sso=True)
    pol = policy.load_policy()
    pol["oidc"].update(_oidc_cfg())
    policy.save_policy(pol)
    fetched = []

    def fetch(url, **kw):
        fetched.append(url)
        if url == f"{ISS}/jwks":
            return {"keys": [jwk]}
        raise oidc_auth.OidcError(f"unexpected fetch {url}")
    monkeypatch.setattr(oidc_auth, "_fetch_json", fetch)
    # the policy keeps only the issuer: the keys' address comes from discovery, as against a real provider
    monkeypatch.setattr(oidc_auth, "discover", lambda issuer_url, ca_pem="", **kw: {
        "issuer": ISS, "authorization_endpoint": f"{ISS}/auth", "token_endpoint": f"{ISS}/token",
        "jwks_uri": f"{ISS}/jwks"})
    return SimpleNamespace(priv=priv, jwk=jwk, fetched=fetched)


def _logout_token(idp, **over) -> str:
    now = int(time.time())
    claims = {"iss": ISS, "aud": "client-1", "iat": now, "jti": f"jti-{time.time_ns()}", "events": EVENT,
              "sub": "sub-ann", "sid": "sid-1"}
    header = {"alg": "RS256", "typ": "logout+jwt", "kid": "k1"}
    header.update(over.pop("_header", {}))
    for k, v in over.items():
        if v is None:
            claims.pop(k, None)
        else:
            claims[k] = v
    return _jwt(idp.priv, header, claims)


def _post_logout(c: TestClient, token: str):
    return c.post("/auth/oidc/backchannel-logout", content=urlencode({"logout_token": token}),
                  headers={"Content-Type": "application/x-www-form-urlencoded"})


def _oidc_sessions():
    ann = users.upsert_external_user("oidc", users.federated_external_id(ISS, "sub-ann"), "ann", "viewer")
    b1, _ = sessions.create_session(users.get_user(ann["id"]), kind="browser", auth_method="oidc", oidc_sid="sid-1")
    c1, _ = sessions.create_session(users.get_user(ann["id"]), kind="client", auth_method="oidc", oidc_sid="sid-1")
    b2, _ = sessions.create_session(users.get_user(ann["id"]), kind="browser", auth_method="oidc", oidc_sid="sid-2")
    return ann, b1, c1, b2


def test_f042_a_logout_token_for_sub_revokes_the_users_sessions(idp):
    """The test reviewer A named: a back-channel logout token for `sub` ends that user's sessions and client tokens.
    Before, no endpoint took it and the tokens lived until expiry."""
    ann = users.upsert_external_user("oidc", users.federated_external_id(ISS, "sub-ann"), "ann", "viewer")
    browser, _ = sessions.create_session(users.get_user(ann["id"]), kind="browser", auth_method="oidc")
    client, _ = sessions.create_session(users.get_user(ann["id"]), kind="client", auth_method="oidc")
    r = _post_logout(_client(), _logout_token(idp, sid=None))
    assert r.status_code == 200, r.text
    assert sessions.validate_session(browser) is None and sessions.validate_session(client) is None


def test_f042_logout_token_for_sub_and_sid_ends_that_provider_session(idp, emitted):
    ann, b1, c1, b2 = _oidc_sessions()
    r = _post_logout(_client(), _logout_token(idp))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert idp.fetched == [f"{ISS}/jwks"]
    assert sessions.validate_session(b1) is None and sessions.validate_session(c1) is None
    assert sessions.validate_session(b2) is not None                # another provider session of the same user
    assert ("enterprise.session_revoked",
            {"target": "ann", "session_id": "sid-1", "reason": "oidc_backchannel_logout"}) in emitted


def test_f042_logout_token_for_sub_alone_ends_every_session_of_the_user(idp):
    ann, b1, c1, b2 = _oidc_sessions()
    assert _post_logout(_client(), _logout_token(idp, sid=None)).status_code == 200
    assert all(sessions.validate_session(t) is None for t in (b1, c1, b2))


def test_f042_logout_token_for_sid_alone(idp):
    ann, b1, c1, b2 = _oidc_sessions()
    assert _post_logout(_client(), _logout_token(idp, sub=None)).status_code == 200
    assert sessions.validate_session(b1) is None and sessions.validate_session(b2) is not None


def test_f042_a_subject_of_another_account_ends_nothing(idp):
    ann, b1, c1, b2 = _oidc_sessions()
    assert _post_logout(_client(), _logout_token(idp, sub="sub-other")).status_code == 200
    assert all(sessions.validate_session(t) is not None for t in (b1, c1, b2))


def test_f042_client_token_from_pkce_carries_the_sid():
    ann = users.upsert_external_user("oidc", users.federated_external_id(ISS, "sub-ann"), "ann", "viewer")
    verifier = "v" * 43
    code = sessions.create_pkce_code(ann, "pc-sync", _s256(verifier), "http://127.0.0.1:9999/cb",
                                     auth_method="oidc", oidc_sid="sid-9")
    tok, sess = sessions.exchange_pkce_code(code, verifier)
    assert sess["oidc_sid"] == "sid-9"
    assert sessions.revoke_sessions_by_oidc(ann["id"], "sid-9") == 1
    assert sessions.validate_session(tok) is None


def test_f042_exchange_returns_the_id_token_sid():
    priv, jwk = _rsa_jwk()
    assert _oidc_sign_in(priv, jwk, "sub-ann", "ann", sid="sid-7")["sid"] == "sid-7"
    assert _oidc_sign_in(priv, jwk, "sub-ann", "ann")["sid"] == ""


def test_f042_id_token_sid_reaches_the_browser_session(idp, monkeypatch):
    ext = {"external_id": users.federated_external_id(ISS, "sub-ann"), "username": "ann", "role": "viewer",
           "email": "", "display_name": "", "groups": [], "sid": "sid-7"}
    monkeypatch.setattr(oidc_auth, "build_auth_url", lambda cfg, redirect_uri, **kw: (
        f"{ISS}/auth?state=st-1", {"state": "st-1", "nonce": "n"}))
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", lambda *a, **k: dict(ext))
    c = _client("192.168.1.20")
    assert c.get("/auth/oidc/login", follow_redirects=False).status_code == 302
    r = c.get("/auth/oidc/callback", params={"code": "c", "state": "st-1"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    sess = sessions.validate_session(c.cookies.get(sessions.SESSION_COOKIE))
    assert sess is not None and sess["oidc_sid"] == "sid-7"
    assert _post_logout(_client(), _logout_token(idp, sid="sid-7")).status_code == 200
    assert sessions.validate_session(c.cookies.get(sessions.SESSION_COOKIE)) is None


@pytest.mark.parametrize("bad", [
    {"iss": "https://evil.example"},
    {"aud": "other-client"},
    {"events": None},
    {"events": {"http://schemas.openid.net/event/other": {}}},
    {"nonce": "n-1"},
    {"sub": None, "sid": None},
    {"jti": None},
    {"iat": None},
    {"iat": int(time.time()) + 3600},
    {"iat": int(time.time()) - 7200},
    {"exp": int(time.time()) - 600},
    {"_header": {"alg": "HS256"}},
    {"_header": {"alg": "none"}},
    {"_header": {"typ": "at+jwt"}},
])
def test_f042_a_bad_logout_token_is_refused_and_ends_nothing(idp, emitted, bad):
    ann, b1, c1, b2 = _oidc_sessions()
    r = _post_logout(_client(), _logout_token(idp, **dict(bad)))
    assert r.status_code == 400 and r.json()["error"] == "invalid_request", r.text
    assert all(sessions.validate_session(t) is not None for t in (b1, c1, b2))
    assert any(k == "auth.denied" and d.get("required") == "logout_token" for k, d in emitted)


def test_f042_a_token_signed_by_another_key_is_refused(idp):
    ann, b1, c1, b2 = _oidc_sessions()
    other, _ = _rsa_jwk()
    forged = _logout_token(SimpleNamespace(priv=other))
    assert _post_logout(_client(), forged).status_code == 400
    assert sessions.validate_session(b1) is not None


def test_f042_a_replayed_token_is_refused(idp):
    _oidc_sessions()
    token = _logout_token(idp)
    assert _post_logout(_client(), token).status_code == 200
    assert _post_logout(_client(), token).status_code == 400


def test_f042_the_replay_store_is_bounded_and_fails_closed(idp, monkeypatch):
    monkeypatch.setattr(oidc_auth, "MAX_LOGOUT_JTI", 2)
    _oidc_sessions()
    assert _post_logout(_client(), _logout_token(idp, jti="a")).status_code == 200
    assert _post_logout(_client(), _logout_token(idp, jti="b")).status_code == 200
    assert _post_logout(_client(), _logout_token(idp, jti="c")).status_code == 400   # full of live ids: refused
    raw = oidc_auth._logout_jti_path().read_text(encoding="utf-8")
    assert raw.startswith("<?xml") and raw.count("<jti ") == 2
    oidc_auth._logout_jti_path().write_text("<oidc-logout-jti><jti key=", encoding="utf-8")   # damaged
    assert _post_logout(_client(), _logout_token(idp, jti="d")).status_code == 400


def test_f042_the_endpoint_is_off_with_oidc_off(idp):
    pol = policy.load_policy()
    pol["toggles"]["oidc_sso"] = False
    policy.save_policy(pol)
    assert _post_logout(_client(), _logout_token(idp)).status_code == 403


def test_f042_short_sso_client_lifetime_stays():
    assert policy.DEFAULTS["sessions"]["sso_client_abs_s"] <= policy.DEFAULTS["sessions"]["client_abs_s"]
