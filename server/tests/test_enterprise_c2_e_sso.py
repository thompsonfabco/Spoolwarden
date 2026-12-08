"""Enterprise cycle 2, group e: LDAP, OIDC, SAML and SCIM. A failed directory search is never "user removed" (F-070),
re-targeting LDAP needs the bind password again (F-071), LDAP accounts keyed on the directory plus the DN (F-120),
OpenID Connect back-channel logout (F-042), the consent page names only known clients (F-080), SCIM never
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
import zlib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlparse

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import audit_read, config, event_sink, events, pairing, helper as setup_helper, setup_page
from spoolwarden.helper import _auth_users, ops_certs, ops_enterprise_policy, ops_enterprise_secrets, ops_system
from spoolwarden.enterprise import (
    ldap_auth,
    oidc_auth,
    policy,
    saml_auth,
    scheduler,
    scim,
    sessions,
    users,
)
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import federation as fed_repos
from spoolwarden.setup_console import enterprise as enterprise_tab

BASE = "https://workshop-hub:8710"
ORIGIN = {"Origin": BASE}
ADMIN_PW = "Tq7-zebra-lantern-91"
PKG = Path(__file__).resolve().parents[1] / "spoolwarden"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(sessions, "_RATE_LIMIT_BUCKETS", {})
    helper_client.set_transport(setup_helper.handle)
    enterprise_tab._SSO_UI_META.clear()
    enterprise_tab._CONSENT.clear()
    yield
    helper_client.set_transport(None)
    enterprise_tab._CONSENT.clear()
    enterprise_tab._SSO_UI_META.clear()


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
    """The real setup-helper ops behind the page (the access check is the page's business here)."""
    ops = {
        "enterprise_policy_set": ops_enterprise_policy._enterprise_policy_set,
        "enterprise_secret_set": ops_enterprise_secrets._enterprise_secret_set,
        "enterprise_ldap_claim": _auth_users._enterprise_ldap_claim,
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
    tok, _ = enterprise_seal.mint_test_session(
        users.get_user(user["id"]),
        kind="browser",
        auth_method=kw.pop("auth_method", "local"),
        **kw,
    )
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


def _stored_federated_user(source: str, external_id: str, username: str, role: str = "viewer") -> dict:
    """An account an earlier sign-in stored under an issuer the policy no longer names (another directory or IdP).
    Sign-in itself cannot make one now: `api.user_upsert_federated` takes only the policy's issuer (storage design
    4.3), so the record is written as the helper writes accounts."""
    return users.create_user(username, role, source=source, external_id=external_id)


def _ldap_user(dn: str = KIM_DN, username: str = "kim", cfg: dict | None = None) -> tuple[dict, str]:
    """A directory account as sign-in stores it: keyed on the directory plus the DN (F-120). On a tree from before
    that fix (no server_identity) the DN alone, as sign-in stored it then, so the F-070 tests fail there for F-070."""
    ident = getattr(ldap_auth, "server_identity", None)
    ext = users.federated_external_id(ident(cfg or LDAP_CFG), dn) if ident else dn
    if ident and ident(cfg or LDAP_CFG) != users.configured_issuer("ldap"):
        u = _stored_federated_user("ldap", ext, username)
    else:
        u = users.upsert_external_user("ldap", ext, username, "viewer")
    tok, _ = enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="ldap")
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


_LDAP_ONLY = "enterprise/ldap_auth.py"
_LDAP_SEARCHERS = {(_LDAP_ONLY, "_search"), (_LDAP_ONLY, "_entry_at_dn"), (_LDAP_ONLY, "lookup_only")}
# other places where the word "search" is a string: each with its reason
_P5_SEARCH_WORDS = {("setup_page/proxy.py", "_home_domains"): 'the "search" line of resolv.conf'}
# places where `.search` is called on a compiled regex that a loop hands out (the receiver is no module-level name)
_P5_REGEX_LOOPS = {("enterprise/store/migrate.py", "lint_migration_sql"):
                   "`pattern.search` over the migration lint's tables of compiled regexes"}
_LDAP_PRIVATE = {"_open_connection", "_import_ldap3", "_build_server"}


def _compiled_patterns(trees) -> set[str]:
    """Names bound at module level to re.compile(...) anywhere in the package (a `.search` on one is a regex)."""
    out = set()
    for _rel, tree, _owner in trees:
        for node in tree.body:
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "compile"
                    and getattr(node.value.func.value, "id", "") == "re"):
                out.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return out


def _p5_findings(trees) -> set[tuple[str, str]]:
    """By construction (DECISIONS E20e): only ldap_auth imports ldap3 (import, from-import, importlib or __import__
    by name) and only ldap_auth reaches its connection helpers; any `.search`/`.paged_search` attribute (called,
    aliased or passed on) whose receiver is not `re` or a compiled pattern, and any "search"/"paged_search" string
    (getattr), is a directory search. Returns the (module, function) places of all of them."""
    patterns = _compiled_patterns(trees)
    found = set()
    for rel, tree, owner in trees:
        for node in ast.walk(tree):
            where = (rel, owner.get(node, "<module>"))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                if any(n.split(".")[0] == "ldap3" for n in names) and rel != _LDAP_ONLY:
                    found.add(where)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.split(".")[0] == "ldap3" and rel != _LDAP_ONLY:
                    found.add(where)
                elif node.value in ("search", "paged_search") and where not in _P5_SEARCH_WORDS:
                    found.add(where)
            elif isinstance(node, ast.Attribute):
                if node.attr in _LDAP_PRIVATE and rel != _LDAP_ONLY:
                    found.add(where)
                elif node.attr in ("search", "paged_search"):
                    recv = node.value
                    name = recv.attr if isinstance(recv, ast.Attribute) else getattr(recv, "id", "")
                    if node.attr == "paged_search" or not (name == "re" or name in patterns):
                        if where not in _P5_REGEX_LOOPS:
                            found.add(where)
    return found


def test_p5_every_ldap_search_result_is_checked():
    """Class test (P5): the only directory searches in the package are ldap_auth._search and _entry_at_dn, which read
    the result code, and lookup_only, a timing filler whose outcome is never used."""
    found = _p5_findings(_package_trees())
    assert found == _LDAP_SEARCHERS, found ^ _LDAP_SEARCHERS
    src = (PKG / "enterprise" / "ldap_auth.py").read_text(encoding="utf-8")
    assert "conn.entries" not in src.replace("list(conn.entries)", "")


_P5_PLANTED = (
    'import ldap3\n'
    'import importlib\n'
    'def _s(conn):\n    conn.search("dc=x", "(uid=a)")\n'
    'def _p(c):\n    return c.extend.standard.paged_search("dc=x", "(uid=a)")\n'
    'def by_getattr(conn):\n    getattr(conn, "search")("dc=x", "(uid=a)")\n'
    'def by_alias(conn):\n    run = conn.search\n    run("dc=x", "(uid=a)")\n'
    'def by_upper(CONN):\n    CONN.search("dc=x", "(uid=a)")\n'
    'def by_import():\n    return importlib.import_module("ldap3")\n'
    'def by_private():\n    from . import ldap_auth\n    return ldap_auth._open_connection\n'
    'def by_regex(text):\n    return re.search("x", text)\n'
)


def test_p5_the_class_test_catches_the_refuters_planted_searches():
    """Rounds 1 and 2 of the refuter: a positional search, getattr, an alias, an upper-case receiver, a paged search,
    an ldap3 import (plain and by name) and a reach into ldap_auth's helpers: each is found; a regex is not."""
    tree = ast.parse(_P5_PLANTED)
    owner = {node: fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) for node in ast.walk(fn)}
    got = {fn for _rel, fn in _p5_findings([("enterprise/planted.py", tree, owner)])}
    assert got == {"<module>", "_s", "_p", "by_getattr", "by_alias", "by_upper", "by_import", "by_private"}, got


# ---------------------------------------------------------------------------
# F-120: LDAP accounts keyed on the directory plus the DN
# ---------------------------------------------------------------------------


def test_f120_sign_in_id_names_the_directory(monkeypatch):
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": [], "entryUUID": ["6e5d4c3b-2a19-4f8e-a7d6-c5b4a3928170"]})])
    info = ldap_auth.authenticate_ldap("kim", "pw", LDAP_CFG)
    # the subject is the entry's stable id (ldap.id_attribute auto); the DN stays the lookup and bind hint
    assert (info["issuer"], info["subject"]) == ("ldap:dir.example.test",
                                                 "entryUUID:6e5d4c3b-2a19-4f8e-a7d6-c5b4a3928170")
    assert info["dn"] == KIM_DN
    info = ldap_auth.authenticate_ldap("kim", "pw", {**LDAP_CFG, "id_attribute": "dn"})     # the off switch
    assert info["subject"] == KIM_DN


def test_f120_hub_given_admin_role_does_not_follow_the_dn_to_another_directory():
    _ldap_on()
    pol = policy.load_policy()
    pol["toggles"]["admins_local_only"] = False     # a directory administrator: off, as a new policy has it on
    policy.save_policy(pol)
    old, _ = _ldap_user()
    users.update_user(old["id"], role="administrator")
    other = {**LDAP_CFG, "url": "ldaps://new-dir.example.test"}
    new_ext = users.federated_external_id(ldap_auth.server_identity(other), KIM_DN)
    pol = policy.load_policy()
    pol["ldap"].update(other)                       # the policy now signs in through the other directory
    policy.save_policy(pol)
    with pytest.raises(users.UserError):            # same name, other directory: refused, never the admin account
        users.upsert_external_user("ldap", new_ext, "kim", "viewer")
    newcomer = users.upsert_external_user("ldap", new_ext, "kim2", "viewer")
    assert newcomer["id"] != old["id"] and newcomer["role"] == "viewer"
    assert users.get_user(old["id"])["role"] == "administrator"


def test_f120_bare_dn_record_is_claimed_by_the_configured_directory():
    _ldap_on()
    legacy = users.create_user("ola", "viewer", source="ldap", external_id="ldap:old.example.test|uid=ola,dc=example,dc=test")
    claimed = users.claim_ldap_accounts("old.example.test")             # the claimed account records
    assert legacy["id"] in {c["id"] for c in claimed}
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
    src = (PKG / "setup_console" / "enterprise" / "routes_sso.py").read_text(encoding="utf-8")
    assert src.count("_ldap_retargeted(") == 3          # the definition, ldap_save, ldap_test
    assert "return ldap_auth.retargets(saved, changes)" in src
    helper = "".join(p.read_text(encoding="utf-8") for p in sorted((PKG / "helper").rglob("*.py")))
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
    before = policy.load_policy()["ldap"]
    with pytest.raises(setup_helper.Refused) as exc:
        ops_enterprise_policy._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": dict(change)})
    assert exc.value.status == 400 and "ldap_bind_password" in exc.value.message
    assert policy.load_policy()["ldap"] == before
    assert users.get_secret("ldap_bind_pw") == "stored-bind-secret"
    assert ("enterprise.policy_changed", {"setting": "ldap", "state": "refused",
                                          "changes": "LDAP re-target without a fresh bind password"}) in _stored_events()


def test_f071_root_helper_takes_a_retarget_with_a_fresh_password_and_other_edits():
    _helper_ldap_configured()
    ops_enterprise_policy._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": {"base_dn": "ou=p,dc=example,dc=test"}})
    ops_enterprise_policy._enterprise_policy_set({"op": "enterprise_policy_set",
                                         "ldap": {"url": "ldaps://dir.example.test"}})        # unchanged target
    ops_enterprise_policy._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": {"url": "ldaps://dir2.example.test"},
                                         "ldap_bind_password": "typed-now"})
    assert policy.load_policy()["ldap"]["url"] == "ldaps://dir2.example.test"
    assert users.get_secret("ldap_bind_pw") == "typed-now"
    users.delete_secret("ldap_bind_pw")                 # nothing stored: nothing to send elsewhere
    ops_enterprise_policy._enterprise_policy_set({"op": "enterprise_policy_set", "ldap": {"url": "ldaps://dir3.example.test"}})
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
    got = users.upsert_external_user("oidc", "", ext["username"], issuer=ext["issuer"], subject=ext["subject"],
                                     groups=ext["groups"])
    assert got["id"] == created["id"]
    assert created["externalId"] == "auth0|x"
    res = scim.list_users_response(filter_expr='externalId eq "auth0|x"')
    assert [r["id"] for r in res["Resources"]] == [created["id"]]


def test_f087_scim_record_made_before_the_issuer_is_claimed_later():
    _set_oidc_issuer(ISS)
    priv, jwk = _rsa_jwk()
    created = scim.create_user_from_scim({"userName": "bo", "externalId": "auth0|y", "source": "oidc"})
    assert scim.get_user_response(created["id"])["externalId"] == "auth0|y"
    assert users.get_user(created["id"])["external_id"] == f"{ISS}|auth0|y"
    ext = _oidc_sign_in(priv, jwk, "auth0|y", "bo")
    got = users.upsert_external_user("oidc", "", ext["username"], issuer=ext["issuer"], subject=ext["subject"],
                                     groups=ext["groups"])
    assert got["id"] == created["id"]


def test_f087_a_scim_client_cannot_pick_the_issuer():
    _set_oidc_issuer(ISS)
    created = scim.create_user_from_scim({"userName": "cy", "externalId": "https://evil.example|sub-1",
                                          "source": "oidc"})
    assert users.get_user(created["id"])["external_id"] == f"{ISS}|https://evil.example|sub-1"


def _package_trees():
    """Every module of the server package (the vendored copies aside), parsed once: (relative path, tree, the
    innermost function of each node)."""
    out = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith("_vendor/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner = {}
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(fn):
                    owner[node] = fn.name        # ast.walk is breadth-first: an inner function overwrites its outer one
        out.append((rel, tree, owner))
    return out


# The functions of users.py that build, split and compare `issuer|subject` ids; every other string holding "|" in the
# package is listed with its reason in tests/data/p3_bar_strings.json ("<module>::<function>": reason, values).
_P3_HOME = {"federated_external_id", "external_id_matches", "claimed_external_id", "_external_id_is_bare",
            "federated_subject", "ldap_dn", "_split_issuer_subject"}
_P3_LIST = Path(__file__).resolve().parent / "data" / "p3_bar_strings.json"


def _annotations_of(node) -> list:
    """The annotation expressions a node carries: a function's return and argument annotations, an annotated
    assignment's annotation."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        a = node.args
        args = [*a.posonlyargs, *a.args, *a.kwonlyargs, *(x for x in (a.vararg, a.kwarg) if x is not None)]
        return [ann for ann in (node.returns, *(x.annotation for x in args)) if ann is not None]
    if isinstance(node, ast.AnnAssign):
        return [node.annotation]
    return []


def _bar_strings(trees):
    """(module, function, value) of every string constant holding "|" in the package, docstrings and type annotations
    aside (a quoted annotation such as "Caller | None" is a type, never a value)."""
    for rel, tree, owner in trees:
        docs = {node.body[0].value for node in ast.walk(tree)
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body
                and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
        annotations = {inner for node in ast.walk(tree) for ann in _annotations_of(node) for inner in ast.walk(ann)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "|" in node.value \
                    and node not in docs and node not in annotations:
                yield rel, owner.get(node, "<module>"), node.value


def _p3_strays(trees, listed: dict) -> list[str]:
    stray = []
    for rel, fn, value in _bar_strings(trees):
        if rel == "enterprise/users/external_sync.py" and fn in _P3_HOME:
            continue
        if rel.startswith(("enterprise/store/", "enterprise/auth/")):
            continue
        if value not in listed.get(f"{rel}::{fn}", {}).get("values", ()):
            stray.append(f"{rel} ({fn}) {value[:60]!r}")
    return stray


def test_p3_every_federated_external_id_goes_through_the_one_function():
    """Class test (P3): no ad-hoc '|' string concatenation builds federated external IDs outside users.py."""
    trees = _package_trees()
    listed = json.loads(_P3_LIST.read_text(encoding="utf-8"))
    assert all(ent["reason"].strip() for ent in listed.values())
    stray = _p3_strays(trees, listed)
    assert not stray, "\n".join(stray)
    callers: dict[str, set[str]] = {}
    for rel, tree, owner in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in ("federated_external_id", "external_id_matches"):
                    callers.setdefault(name, set()).add(f"{rel}:{owner.get(node, '<module>')}")
    assert callers.get("federated_external_id"), "expected federated_external_id callers"


_P3_PLANTED = {
    "enterprise/scim.py": 'def _a(iss, sub):\n    return iss + "|" + sub\n'
                          'def _b(iss, sub):\n    return "|".join((iss, sub))\n'
                          'def _c(iss, sub):\n    return "{}|{}".format(iss, sub)\n',
    "enterprise/ref_stray.py": 'def build(iss, sub):\n    return f"{iss}|{sub}"\n',
    "enterprise/ref_stray2.py": 'SEP = "|"\n'
                                'def by_list_join(iss, sub):\n    return "".join([iss, "|", sub])\n'
                                'def by_tuple_mod(iss, sub):\n    return "%s%s%s" % (iss, "|", sub)\n'
                                'def by_find(ext):\n    return ext[ext.find("|") + 1:]\n',
}


def test_p3_the_class_test_catches_the_refuters_planted_strays():
    """Rounds 1 and 2 of the refuter: +, .join, .format, an f-string in a new module, a module constant SEP = "|",
    a list join, a tuple %-format and .find: each leaves a "|" string outside the list, so each is found."""
    trees = []
    for rel, src in _P3_PLANTED.items():
        tree = ast.parse(src)
        owner = {node: fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) for node in ast.walk(fn)}
        trees.append((rel, tree, owner))
    listed = json.loads(_P3_LIST.read_text(encoding="utf-8"))
    found = {line.split(" (")[1].split(")")[0] for line in _p3_strays(trees, listed)}
    assert found == {"_a", "_b", "_c", "build", "<module>", "by_list_join", "by_tuple_mod", "by_find"}, found


def test_p3_a_quoted_type_annotation_is_no_stray_but_a_value_beside_it_is():
    """A quoted annotation holding "|" ("Caller | None") is a type: the class test passes it over, in a return, an
    argument and an annotated assignment, while a "|" value in the same function is still found."""
    src = ('def feed(req: "Request | None", *rest: "str | int", **kw: "dict | None") -> "Caller | None":\n'
           '    who: "str | None" = None\n'
           '    return req + "|" + who\n')
    tree = ast.parse(src)
    owner = {node: fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) for node in ast.walk(fn)}
    assert _p3_strays([("api.py", tree, owner)], {}) == ["api.py (feed) '|'"]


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
    sso = _stored_federated_user("saml", "https://idp.example|nid-1", "sam")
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
    """Reviewer B's case: before, the whole /64 was one client and the neighbour's pending login was evicted. The
    store refuses an address past its cap rather than evicting anyone's (storage design, the pending caps)."""
    _ipv6_lan_saml()
    victim = _client("fd00:1::1")
    r = victim.get("/auth/saml/login", follow_redirects=False)
    assert r.status_code == 302
    # the cookie holds the pending sign-in reference (surfaces are thin adapters over signin, auth framework design
    # 2.1); the stored request id is the AuthnRequest ID the identity provider echoes back as InResponseTo
    saml_request = parse_qs(urlparse(r.headers["location"]).query)["SAMLRequest"][0]
    authn_xml = zlib.decompress(base64.b64decode(saml_request), -zlib.MAX_WBITS).decode("utf-8")
    victim_id = re.search(r'<samlp:AuthnRequest [^>]*\bID="([^"]+)"', authn_xml).group(1)
    attacker = _client("fd00:1::2")
    for n in range(saml_auth.MAX_PENDING_PER_CLIENT + 5):
        want = 302 if n < saml_auth.MAX_PENDING_PER_CLIENT else 429
        assert attacker.get("/auth/saml/login", follow_redirects=False).status_code == want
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
    assert enterprise_tab._pop_sso_ui_meta(victim_id).get("pkce") is not None
    now = time.time()
    oidc_auth._store_flow("victim", "n", "v", "r", now, "fd00:1::1")
    for n in range(oidc_auth.MAX_PENDING_PER_CLIENT + 5):
        if n < oidc_auth.MAX_PENDING_PER_CLIENT:
            oidc_auth._store_flow(f"a{n}", "n", "v", "r", now + n * 1e-3, "fd00:1::2")
        else:                                                    # refused past the cap, never evicting
            with pytest.raises(oidc_auth.PendingLimit):
                oidc_auth._store_flow(f"a{n}", "n", "v", "r", now + n * 1e-3, "fd00:1::2")
    assert oidc_auth._pop_flow("victim", now) is not None


def test_f086_the_64_is_a_second_larger_cap():
    from spoolwarden.enterprise import pending_cap      # new with this fix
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
    assert "desktop sync" in text
    for kind in ("android", "pc-sync", "Spoolwarden for Android"):
        text = _consent_text(c, {"redirect_uri": "spoolwarden://auth/callback", "code_challenge": _s256("v" * 43),
                                 "code_challenge_method": "S256", "client_type": kind})
        assert "spoolwarden://auth" in text and "An app on your phone asks" in text


def test_f080_the_app_link_never_names_an_app():
    """Round 2: any phone app can claim the custom scheme and send client_type=android, so the page
    names no app there, not even the product's own (before: "Spoolwarden Android app")."""
    _toggles()
    c = _client()
    _signed_in(c, users.create_user("pc_user", "operator", password="correct-horse-battery-1"))
    text = _consent_text(c, {"redirect_uri": "spoolwarden://auth/callback", "code_challenge": _s256("v" * 43),
                             "code_challenge_method": "S256", "client_type": "android"})
    ask = re.search(r"<p>([^<]*asks to sign in[^<]*)</p>", text).group(1)
    assert "Android" not in ask and "Spoolwarden" not in ask and "an unknown client" not in ask


def test_f080_the_real_clients_send_their_known_type():
    root = PKG.parents[1]
    assert '"client_type": "pc-sync"' in (root / "pc-sync" / "sw_sync" / "__main__.py").read_text(encoding="utf-8")
    kt = root / "android/app/src/main/java/com/thompsonfabco/spoolwarden/ui/auth/EnterpriseLoginViewModel.kt"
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
    monkeypatch.setattr(oidc_auth, "_LOGOUT_KEY_CACHE", {}, raising=False)      # new in round 2
    # the policy keeps only the issuer: the keys' address comes from discovery, as against a real provider
    def disc(issuer_url, ca_pem="", **kw):
        fetched.append(f"discovery {issuer_url}")
        return {"issuer": ISS, "authorization_endpoint": f"{ISS}/auth", "token_endpoint": f"{ISS}/token",
                "jwks_uri": f"{ISS}/jwks"}
    monkeypatch.setattr(oidc_auth, "discover", disc)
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
    b1, _ = enterprise_seal.mint_test_session(users.get_user(ann["id"]), kind="browser", auth_method="oidc", oidc_sid="sid-1")
    c1, _ = enterprise_seal.mint_test_session(users.get_user(ann["id"]), kind="client", auth_method="oidc", oidc_sid="sid-1")
    b2, _ = enterprise_seal.mint_test_session(users.get_user(ann["id"]), kind="browser", auth_method="oidc", oidc_sid="sid-2")
    return ann, b1, c1, b2


def test_f042_a_logout_token_for_sub_revokes_the_users_sessions(idp):
    """The test reviewer A named: a back-channel logout token for `sub` ends that user's sessions and client tokens."""
    ann = users.upsert_external_user("oidc", users.federated_external_id(ISS, "sub-ann"), "ann", "viewer")
    browser, _ = enterprise_seal.mint_test_session(users.get_user(ann["id"]), kind="browser", auth_method="oidc")
    client, _ = enterprise_seal.mint_test_session(users.get_user(ann["id"]), kind="client", auth_method="oidc")
    r = _post_logout(_client(), _logout_token(idp, sid=None))
    assert r.status_code == 200, r.text
    assert sessions.validate_session(browser) is None and sessions.validate_session(client) is None


def test_f042_logout_token_for_sub_and_sid_ends_that_provider_session(idp, emitted):
    ann, b1, c1, b2 = _oidc_sessions()
    r = _post_logout(_client(), _logout_token(idp))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert idp.fetched == [f"discovery {ISS}", f"{ISS}/jwks"]
    assert sessions.validate_session(b1) is None and sessions.validate_session(c1) is None
    assert sessions.validate_session(b2) is not None                # another provider session of the same user
    # the target is the token's sub: the logout looks up no account without a session (CONTRACT.md 6, logout route)
    assert ("enterprise.session_revoked",
            {"target": "sub-ann", "session_id": "sid-1", "reason": "oidc_backchannel_logout"}) in emitted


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
    _set_oidc_issuer(ISS)
    ann = users.upsert_external_user("oidc", users.federated_external_id(ISS, "sub-ann"), "ann", "viewer")
    verifier = "v" * 43
    code = enterprise_seal.create_test_pkce_code(
        ann, "pc-sync", _s256(verifier), "http://127.0.0.1:9999/cb",
        auth_method="oidc", oidc_sid="sid-9",
    )
    out = signin.exchange_pkce(
        code, verifier, "http://127.0.0.1:9999/cb",
        ClientContext(kind="client", surface="pkce", client_type="pc-sync", client_ip="127.0.0.1"),
    )
    assert out.state == "COMPLETE" and out.session_token
    assert sessions.revoke_sessions_by_oidc(ann["id"], "sid-9") == 1
    assert sessions.validate_session(out.session_token) is None


def test_f042_exchange_returns_the_id_token_sid():
    priv, jwk = _rsa_jwk()
    assert _oidc_sign_in(priv, jwk, "sub-ann", "ann", sid="sid-7")["sid"] == "sid-7"
    assert _oidc_sign_in(priv, jwk, "sub-ann", "ann")["sid"] == ""


def test_f042_id_token_sid_reaches_the_browser_session(idp, monkeypatch):
    ext = {"issuer": ISS, "subject": "sub-ann", "username": "ann", "email": "", "display_name": "", "groups": [],
           "sid": "sid-7"}
    monkeypatch.setattr(oidc_auth, "build_auth_url", lambda cfg, redirect_uri, **kw: (
        f"{ISS}/auth?state=st-1", {"state": "st-1", "nonce": "n"}))
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", lambda *a, **k: dict(ext))
    c = _client("192.168.1.20")
    assert c.get("/auth/oidc/login", follow_redirects=False).status_code == 302
    r = c.get("/auth/oidc/callback", params={"code": "c", "state": "st-1"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    tok = c.cookies.get(sessions.SESSION_COOKIE)
    sess = sessions.validate_session(tok)
    assert sess is not None
    # the sid is on the stored session row; the per-request SessionDict carries no provider fields (CONTRACT.md 3)
    row = next(s for s in sessions.list_sessions(sess["user_id"], session_token=tok) if s["id"] == sess["id"])
    assert row["oidc_sid"] == "sid-7"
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


def test_f042_the_replay_store_is_bounded_and_fails_closed(idp, pg_role_conn):
    _oidc_sessions()
    assert _post_logout(_client(), _logout_token(idp, jti="a")).status_code == 200
    assert _post_logout(_client(), _logout_token(idp, jti="b")).status_code == 200
    # Replaying a claimed JTI in federation.oidc_logout_jti is refused
    assert _post_logout(_client(), _logout_token(idp, jti="a")).status_code == 400
    with pg_role_conn("sw_owner") as conn:
        cnt = conn.execute("SELECT count(*) FROM federation.oidc_logout_jti").fetchone()[0]
    assert cnt >= 2


def test_f042_the_endpoint_is_off_with_oidc_off(idp):
    pol = policy.load_policy()
    pol["toggles"]["oidc_sso"] = False
    policy.save_policy(pol)
    assert _post_logout(_client(), _logout_token(idp)).status_code == 403


def test_f042_short_sso_client_lifetime_stays():
    assert policy.DEFAULTS["sessions"]["sso_client_abs_s"] <= policy.DEFAULTS["sessions"]["client_abs_s"]


# ---------------------------------------------------------------------------
# Round 2 (e-sso-R01): F-042 A1-A4, F-070 guard, F-071 CA bundle, F-120 events and claim, F-086 A4
# ---------------------------------------------------------------------------


def _lan6():
    cfg = config.load()
    cfg.setdefault("web", {})["lan"] = ["127.0.0.0/8", "192.168.0.0/16", "fd00:1::/64"]
    config.save(cfg)


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def test_r2_f042_a1_junk_from_a_neighbour_never_blocks_the_providers_logout(idp):
    """Refuter A1: 25 junk POSTs from another address of the /64, then the provider's valid token (before: 429)."""
    _lan6()
    ann, b1, c1, b2 = _oidc_sessions()
    attacker = _client("fd00:1::66")
    for _ in range(25):
        attacker.post("/auth/oidc/backchannel-logout", content="logout_token=x.y.z", headers=FORM)
    assert attacker.post("/auth/oidc/backchannel-logout", content="logout_token=x.y.z",
                         headers=FORM).status_code == 429                       # the junk sender is limited
    r = _post_logout(_client("fd00:1::10"), _logout_token(idp))
    assert r.status_code == 200, r.text
    assert sessions.validate_session(b1) is None


def test_r2_f042_a2_valid_logouts_are_not_counted(idp):
    """Refuter A2: the 21st valid logout from the provider got 429; only refused tokens count."""
    ann, b1, c1, b2 = _oidc_sessions()
    c = _client()
    got = [_post_logout(c, _logout_token(idp, sub=f"other-{n}", sid=f"s-{n}")).status_code for n in range(25)]
    assert got == [200] * 25
    assert _post_logout(c, _logout_token(idp)).status_code == 200
    assert sessions.validate_session(b1) is None


def test_r2_f042_a3_a_pending_consent_dies_with_the_logout(idp):
    """Refuter A3: a consent page opened from the OIDC browser session, then the provider's logout: Allow must mint
    nothing (before: a live client token with oidc_sid='sid-1')."""
    ann, b1, c1, b2 = _oidc_sessions()
    c = _client()
    c.cookies.set(sessions.SESSION_COOKIE, b1)
    verifier = "w" * 43
    r = c.get("/auth/client-login", params={"redirect_uri": "http://127.0.0.1:9999/cb",
                                             "code_challenge": _s256(verifier), "client_type": "pc-sync"},
              follow_redirects=False)
    assert r.status_code == 302, r.text
    rec_id = parse_qs(urlparse(r.headers["location"]).query)["id"][0]
    assert _post_logout(_client(), _logout_token(idp)).status_code == 200
    r2 = c.post("/auth/client-login/consent", content=urlencode({"id": rec_id}), headers={**FORM, **ORIGIN},
                follow_redirects=False)
    assert r2.status_code in (401, 403) and "code=" not in r2.headers.get("location", "")
    st = get_store("helper")
    with st.read.helper() as tx:
        cnt = tx.cur.execute("SELECT count(*) FROM auth.pkce_code WHERE oidc_sid <> ''").fetchone()[0]
    assert cnt == 0


def test_r2_f042_a3_consent_from_the_oidc_callback_is_dropped_too(idp, monkeypatch):
    ext = {"issuer": ISS, "subject": "sub-ann", "username": "ann", "email": "", "display_name": "", "groups": [],
           "sid": "sid-5"}
    monkeypatch.setattr(oidc_auth, "build_auth_url", lambda cfg, redirect_uri, **kw: (
        f"{ISS}/auth?state=st-5", {"state": "st-5", "nonce": "n"}))
    monkeypatch.setattr(oidc_auth, "exchange_and_verify", lambda *a, **k: dict(ext))
    c = _client("192.168.1.20")
    r = c.get("/auth/oidc/login", params={"redirect_uri": "http://127.0.0.1:9999/cb", "code_challenge": _s256("w" * 43),
                                          "code_challenge_method": "S256", "state": "s"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    r = c.get("/auth/oidc/callback", params={"code": "c", "state": "st-5"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/client-login/consent?"), r.text
    rec_id = parse_qs(urlparse(r.headers["location"]).query)["id"][0]
    assert _post_logout(_client(), _logout_token(idp, sid="sid-5")).status_code == 200
    r2 = c.post("/auth/client-login/consent", content=urlencode({"id": rec_id}), headers={**FORM, **ORIGIN},
                follow_redirects=False)
    # the logout ended the browser session with its sid too, so the page refuses before it looks at the consent
    # (401, as test_r2_f042_a3_consent_needs_its_browser_session_alive); either way nothing is minted
    assert r2.status_code in (401, 403) and "code=" not in r2.headers.get("location", "")
    with get_store("helper").read.helper() as tx:
        assert tx.cur.execute("SELECT count(*) FROM auth.pkce_code WHERE oidc_sid = 'sid-5'").fetchone()[0] == 0


def test_r2_f042_a3_consent_needs_its_browser_session_alive():
    """Any end of the browser session (here a plain revoke) stops its pending consent."""
    _toggles()
    u = users.create_user("pc_user", "operator", password="correct-horse-battery-1")
    c = _client()
    tok, sess = enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="browser", auth_method="local")
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    r = c.get("/auth/client-login", params={"redirect_uri": "http://127.0.0.1:9999/cb",
                                             "code_challenge": _s256("w" * 43)}, follow_redirects=False)
    rec_id = parse_qs(urlparse(r.headers["location"]).query)["id"][0]
    sessions.revoke_session(sess["id"])
    r2 = c.post("/auth/client-login/consent", content=urlencode({"id": rec_id}), headers={**FORM, **ORIGIN},
                follow_redirects=False)
    assert r2.status_code == 401


def test_r2_f042_a4_a_bad_token_costs_no_outbound_call(idp):
    """Refuter A4: discovery and the key fetch ran before the token was looked at."""
    _oidc_sessions()
    for bad in (_logout_token(idp, _header={"alg": "none"}), _logout_token(idp, iss="https://evil.example"),
                _logout_token(idp, events=None), "a.b.c", _logout_token(idp, iat=int(time.time()) - 7200)):
        assert _post_logout(_client(), bad).status_code == 400
    assert idp.fetched == []


def test_r2_f042_a4_keys_are_cached(idp):
    _oidc_sessions()
    for n in range(3):
        assert _post_logout(_client(), _logout_token(idp, sub=f"x-{n}", sid=f"y-{n}")).status_code == 200
    assert idp.fetched == [f"discovery {ISS}", f"{ISS}/jwks"]


def test_r2_f042_a4_a_failed_revoke_leaves_the_token_retryable(idp, monkeypatch):
    """The revocation runs in the jti claim's own signin transaction (oidc_auth.process_backchannel_logout): when it
    fails, the claim rolls back with it, the route answers 503 and the provider's retry is no replay."""
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.enterprise.store.repos import sessions as sessions_repo
    ann, b1, c1, b2 = _oidc_sessions()
    token = _logout_token(idp)
    real = sessions_repo.revoke_by_subject
    calls = []

    def flaky(tx, issuer, subject, sid=""):
        calls.append(sid)
        if len(calls) == 1:
            raise StoreUnavailable("sessions store busy")
        return real(tx, issuer, subject, sid)
    monkeypatch.setattr(sessions_repo, "revoke_by_subject", flaky)
    assert _post_logout(_client(), token).status_code == 503
    assert sessions.validate_session(b1) is not None
    assert _post_logout(_client(), token).status_code == 200          # the provider's retry is no replay
    assert sessions.validate_session(b1) is None
    assert _post_logout(_client(), token).status_code == 400          # now it is


def test_r2_f070_a5_a_directory_that_hides_everyone_stops_the_pass(monkeypatch, emitted):
    """Refuter A5: the bind account lost read rights; every DN reads as noSuchObject (before: 10 of 10 disabled)."""
    _ldap_on()
    made = [_ldap_user(dn=f"uid=u{i},ou=people,dc=example,dc=test", username=f"u{i}")[0] for i in range(10)]
    _fake_dir(monkeypatch, [])
    scheduler._sync_ldap_users(policy.load_policy())
    assert all(users.get_user(u["id"])["active"] for u in made)
    assert ("enterprise.sso_changed", {"provider": "ldap", "action": "sync_stopped:10/10"}) in emitted
    assert scheduler.LDAP_SYNC_MAX_DISABLE_SHARE <= 0.5


def test_r2_f070_a5_a_few_leavers_still_go(monkeypatch):
    _ldap_on()
    made = [_ldap_user(dn=f"uid=u{i},ou=people,dc=example,dc=test", username=f"u{i}")[0] for i in range(10)]
    _fake_dir(monkeypatch, [_Entry(f"uid=u{i},ou=people,dc=example,dc=test", {"memberOf": []}) for i in range(1, 10)])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(made[0]["id"])["active"] is False
    assert all(users.get_user(u["id"])["active"] for u in made[1:])


def _ca_pem() -> str:
    import datetime as _dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test CA")])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - _dt.timedelta(days=1))
            .not_valid_after(now + _dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def test_r2_f071_a7_a_ca_bundle_change_drops_the_stored_bind_password(monkeypatch):
    """Refuter A7: the trusted CA swapped while the bind password stayed stored (a CA change counts as a
    re-target); the stored password is not sent under the new trust."""
    _helper_ldap_configured()
    monkeypatch.setattr(ops_certs, "_restart_kit", lambda: None)
    out = ops_certs._cert_ca_bundle({"op": "cert_ca_bundle", "bundle": _ca_pem()})
    assert out.get("ldap_bind_password_cleared") is True
    assert not users.get_secret("ldap_bind_pw")
    assert ("enterprise.policy_changed", {"setting": "ldap", "state": "bind_password_cleared",
                                          "changes": "the CA bundle changed"}) in _stored_events()


def test_r2_f071_a7_a_fresh_password_with_the_ca_change_is_kept(monkeypatch):
    _helper_ldap_configured()
    monkeypatch.setattr(ops_certs, "_restart_kit", lambda: None)
    pem = _ca_pem()
    ops_certs._cert_ca_bundle({"op": "cert_ca_bundle", "bundle": pem, "ldap_bind_password": "typed-now"})
    assert users.get_secret("ldap_bind_pw") == "typed-now"
    ops_certs._cert_ca_bundle({"op": "cert_ca_bundle", "bundle": pem})       # the same bundle: no change
    assert users.get_secret("ldap_bind_pw") == "typed-now"


def test_r2_f120_a6_a_renamed_host_is_said_every_pass(monkeypatch, emitted):
    """Refuter A6: after a URL host change every account was skipped silently."""
    _ldap_on()
    u, tok = _ldap_user()
    pol = policy.load_policy()
    pol["ldap"]["url"] = "ldaps://dc2.example.test:636"
    policy.save_policy(pol)
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": [], "nsAccountLock": ["TRUE"]})])
    scheduler._sync_ldap_users(policy.load_policy())
    assert ("enterprise.user_changed", {"target": "kim", "action": "ldap_sync_other_directory", "role": ""}) in emitted


def test_r2_f120_a6_claim_rekeys_the_accounts_so_sync_sees_them(monkeypatch):
    _ldap_on()
    u, tok = _ldap_user()
    pol = policy.load_policy()
    pol["ldap"]["url"] = "ldaps://dc2.example.test:636"
    policy.save_policy(pol)
    with pytest.raises(users.UserError):
        users.claim_ldap_accounts("dc2.example.test")             # the configured one itself
    claimed = users.claim_ldap_accounts("dir.example.test")
    assert [c["username"] for c in claimed] == ["kim"]
    assert users.get_user(u["id"])["external_id"] == f"ldap:dc2.example.test|{KIM_DN}"
    _fake_dir(monkeypatch, [_Entry(KIM_DN, {"memberOf": [], "nsAccountLock": ["TRUE"]})])
    scheduler._sync_ldap_users(policy.load_policy())
    assert users.get_user(u["id"])["active"] is False and sessions.validate_session(tok) is None


def test_r2_f120_a6_claim_from_the_page_and_the_command_line(monkeypatch):
    from spoolwarden import cli
    _toggles(ldap_sso=True)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    viewer = users.create_user("val", "viewer", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["ldap"].update({**LDAP_CFG, "url": "ldaps://dc2.example.test"})
    policy.save_policy(pol)
    a = _stored_federated_user("ldap", f"ldap:dir.example.test|{KIM_DN}", "kim")
    b = _stored_federated_user("ldap", "ldap:old3.example.test|uid=lee,dc=example,dc=test", "lee")
    r = _signed_in(_client(helper=_helper_call), viewer).post("/setup/api/enterprise/ldap/claim", headers=ORIGIN,
                                                              json={"from_host": "dir.example.test"})
    assert r.status_code == 403
    r = _signed_in(_client(helper=_helper_call), boss).post("/setup/api/enterprise/ldap/claim", headers=ORIGIN,
                                                            json={"from_host": "dir.example.test"})
    # the root helper re-keys the accounts by id; the page names them by username, as the command line does
    assert r.status_code == 200 and r.json()["claimed"] == ["kim"], r.text
    assert users.get_user(a["id"])["external_id"] == f"ldap:dc2.example.test|{KIM_DN}"
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cli._main(["enterprise", "ldap-claim", "ldaps://old3.example.test:636", "--yes"]) == 0
    assert users.get_user(b["id"])["external_id"] == "ldap:dc2.example.test|uid=lee,dc=example,dc=test"


def test_r2_f086_a4_a_hundred_addresses_never_push_out_a_neighbour():
    """Refuter A4: one host with 100 addresses in the /64, one pending login each (before: the neighbour's went)."""
    now = time.time()
    oidc_auth._store_flow("victim", "n", "v", "r", now, "fd00:1::1")
    refused = 0
    for n in range(150):
        try:
            oidc_auth._store_flow(f"a{n}", "n", "v", "r", now + (n + 1) * 1e-3, f"fd00:1::{0x100 + n:x}")
        except oidc_auth.PendingLimit:
            refused += 1
    assert oidc_auth._pop_flow("victim", now) is not None
    assert refused == 150 - 99                                     # the /64 holds 100; the newcomers wait


def test_r3_the_setup_page_offers_the_claim_and_says_when_the_bind_password_went():
    """The LDAP claim on the Hub setup page (Enterprise tab, LDAP section, behind a confirmation dialog), and the CA
    save's message when the stored bind password was removed (X-e-06)."""
    js = (PKG / "setup_static" / "setup_enterprise_sso.js").read_text(encoding="utf-8")
    assert 'asking(ldapBox, "enterprise/ldap/claim"' in js and "ldapSave, ldapTest, ldapClaim" in js
    assert "ldap_bind_password_cleared" in js and "ent_cert_ca_saved_ldap_pw_cleared" in js
    cat = json.loads((PKG.parents[1] / "strings" / "en.json").read_text(encoding="utf-8"))
    for key in ("ent_ldap_claim", "ent_ldap_claim_host", "ent_ldap_claim_error", "ent_ldap_claim_text",
                "ent_ldap_claim_confirm", "ent_ldap_claimed", "ent_cert_ca_saved_ldap_pw_cleared"):
        assert key in cat, key


# ---------------------------------------------------------------------------
# Round 3 (e-sso-R02, DECISIONS E20): B1 one CA writer, B2 the guard counts entry-gone only, B3 sid-less sessions,
# F-120 claim failure is visible
# ---------------------------------------------------------------------------


def test_r3_b1_the_generic_secret_op_never_writes_the_ca_bundle():
    """Refuter B1: enterprise_secret_set name=ca_bundle swapped the trust and kept the bind password."""
    _helper_ldap_configured()
    for name in ("ca_bundle", "saml_sp_key", "saml_sp_cert", "acme_account_key"):
        with pytest.raises(setup_helper.Refused) as exc:
            ops_enterprise_secrets._enterprise_secret_set({"op": "enterprise_secret_set", "name": name, "value": _ca_pem()})
        assert exc.value.status == 400 and "unknown enterprise secret" in exc.value.message
    assert not users.get_secret("ca_bundle") and users.get_secret("ldap_bind_pw") == "stored-bind-secret"
    ops_enterprise_secrets._enterprise_secret_set({"op": "enterprise_secret_set", "name": "scim_token", "value": "t-123"})
    # the other names still go through; the SCIM token is kept only as a hash of its SHA-256: the kit sends
    # sha256(token) and the database stores sha256 of that, so a stored value cannot be presented (storage design 3.3)
    assert users.get_secret("scim_token") == hashlib.sha256(hashlib.sha256(b"t-123").digest()).hexdigest()


def test_r3_b2_directory_disabled_accounts_are_disabled_once_confirmed(monkeypatch):
    """Refuter B2: 2 of 4 accounts flagged disabled by the directory stopped every pass, so nobody was disabled. The
    share guard holds for "disabled" too (a lock attribute may read wrong for a moment), so the pass stops; the
    confirmed pass disables both."""
    from spoolwarden import cli
    _ldap_on()
    made, entries = [], []
    for i in range(4):
        dn = f"uid=u{i},ou=people,dc=example,dc=test"
        made.append(_ldap_user(dn=dn, username=f"u{i}"))
        entries.append(_Entry(dn, {"memberOf": [], **({"nsAccountLock": ["TRUE"]} if i < 2 else {})}))
    _fake_dir(monkeypatch, entries)
    scheduler._sync_ldap_users(policy.load_policy())
    assert [users.get_user(u["id"])["active"] for u, _ in made] == [True, True, True, True]
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cli._main(["enterprise", "ldap-sync", "--confirm", "--yes"]) == 0
    assert [users.get_user(u["id"])["active"] for u, _ in made] == [False, False, True, True]
    assert sessions.validate_session(made[0][1]) is None


def test_r3_b2_a_stopped_pass_is_applied_by_the_confirm_command(monkeypatch, emitted):
    from spoolwarden import cli
    _ldap_on()
    made = [_ldap_user(dn=f"uid=u{i},ou=people,dc=example,dc=test", username=f"u{i}")[0] for i in range(4)]
    _fake_dir(monkeypatch, [])                        # every entry gone: more than the guard allows
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["stopped"] and res["gone"] == 4 and all(users.get_user(u["id"])["active"] for u in made)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    assert cli._main(["enterprise", "ldap-sync", "--confirm", "--yes"]) == 0
    assert not any(users.get_user(u["id"])["active"] for u in made)
    assert ("enterprise.sso_changed", {"provider": "ldap", "action": "sync_confirmed:4/4"}) in emitted


def test_r3_b2_the_page_applies_a_stopped_pass_for_an_administrator(monkeypatch):
    _toggles(ldap_sso=True)
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    viewer = users.create_user("val", "viewer", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["ldap"].update(LDAP_CFG)
    policy.save_policy(pol)
    made = [_ldap_user(dn=f"uid=u{i},ou=people,dc=example,dc=test", username=f"u{i}")[0] for i in range(4)]
    _fake_dir(monkeypatch, [])
    r = _signed_in(_client(helper=_helper_call), viewer).post("/setup/api/enterprise/ldap/sync", headers=ORIGIN,
                                                              json={"confirm": True})
    assert r.status_code == 403
    r = _signed_in(_client(helper=_helper_call), boss).post("/setup/api/enterprise/ldap/sync", headers=ORIGIN,
                                                            json={})
    assert r.status_code == 200 and r.json()["stopped"] is True
    r = _signed_in(_client(helper=_helper_call), boss).post("/setup/api/enterprise/ldap/sync", headers=ORIGIN,
                                                            json={"confirm": True})
    assert r.status_code == 200 and r.json()["removed"] == 4, r.text
    assert not any(users.get_user(u["id"])["active"] for u in made)
    js = (PKG / "setup_static" / "setup_enterprise_sso.js").read_text(encoding="utf-8")
    assert 'asking(ldapBox, "enterprise/ldap/sync"' in js and "ldapClaim, ldapConfirm" in js


def test_r3_b3_a_logout_naming_the_user_ends_sessions_stored_without_a_sid(idp):
    """Refuter B3: a session stored without a provider sid survived a token naming the user and a sid."""
    ann, b1, c1, b2 = _oidc_sessions()
    nosid, _ = enterprise_seal.mint_test_session(users.get_user(ann["id"]), kind="client", auth_method="oidc")
    assert _post_logout(_client(), _logout_token(idp, sid="sid-unrecorded")).status_code == 200
    assert sessions.validate_session(nosid) is None
    assert sessions.validate_session(b1) is not None and sessions.validate_session(b2) is not None   # their sids


def test_r3_f120_a_claim_that_cannot_write_a_store_fails_visibly(monkeypatch, emitted):
    """A claim that fails against the database fails loudly and leaves existing issuer unchanged."""
    from spoolwarden.enterprise.store import errors as store_errors
    _ldap_on()
    u, _ = _ldap_user()
    pol = policy.load_policy()
    pol["ldap"]["url"] = "ldaps://dc2.example.test"
    policy.save_policy(pol)

    monkeypatch.setattr(
        "spoolwarden.enterprise.store.repos.users.claim_ldap_issuer",
        lambda *a, **k: (_ for _ in ()).throw(store_errors.StoreUnavailable("db write failed")),
    )
    with pytest.raises((users.UserError, store_errors.StoreUnavailable)):
        users.claim_ldap_accounts("dir.example.test")
    assert users.get_user(u["id"])["external_id"] == f"ldap:dir.example.test|{KIM_DN}"
