"""Enterprise cycle-2 fixes, group b: the root helper.

P3: every request is normalised once at the helper's entry and only the normalised request reaches the access check
and the handler (F-063 padded or re-cased actions, F-089 role ids and booleans, F-088 certificate secrets and truthy
`delete`, F-121 deep requests and half-done ops). P4: the helper decides only from root-held state and the session it
resolved itself (F-066 + I15 second factor and failure delay in the helper, F-084 seal required, F-090 caller-bound
fields, F-111 ACME key and chain, F-113 seal drops). P6 for the helper's closed lists (F-074 + I16, F-091 role uses),
and F-092 (users and sessions only for their read right). Each test fails on 8a420c13c for the reason in its name."""
from __future__ import annotations

import ast
import base64
import datetime as dt
import inspect
import secrets
import subprocess
import textwrap
import time

import enterprise_seal
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import backup, config, events, helper as setup_helper, pairing, setup_code, setup_page
from spoolwarden.helper import (
    _auth_crypto,
    access as helper_access,
    ops_system,
    protocol as helper_protocol,
    server as helper_server,
    tx as helper_tx,
)
from spoolwarden.enterprise import (mfa, policy, rbac, root_mfa, secrets_store, service_accounts, sessions, siem, users)
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos

CODE = "13572468"
HOST = "workshop-hub"
BASE = f"https://{HOST}:8710"
ORIGIN = {"Origin": BASE}
ADMIN_PW = "Tq7-zebra-lantern-91"
MGR_PW = "Kx4-orchid-harbor-52"
DOMAIN = "hub.example.test"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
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
    secrets_store._load_or_create_kek(create=True)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    getattr(setup_helper, "_REPLY_EVENTS", []).clear()
    yield
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


def _multiuser(**extra) -> None:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **extra})
    policy.save_policy(pol)


def _sealed(username: str, password: str) -> str:
    """A console sign-in sealed atomically by the root helper after password + root-held second factor (AAL 2)."""
    tok, _ = enterprise_seal.seal_local_browser_session(username, password)
    sess = sessions.validate_session(tok, touch=False)
    assert sess is not None and sess.get("sealed") is True
    return tok


def _usermgr() -> str:
    """Reviewer B's delegated role: enterprise.users and enterprise.roles RW and nothing else; its sealed session."""
    rbac.create_role("usermgr", "User manager", sections={},
                     functions={"enterprise.users": rbac.RW, "enterprise.roles": rbac.RW})
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("mgr", "usermgr", password=MGR_PW)
    _multiuser()
    return _sealed("mgr", MGR_PW)


def _call(op: str, tok: str = "", **fields) -> dict:
    return setup_helper.handle({"op": op, "client": "loopback", **({"enterprise_session": tok} if tok else {}),
                                **fields})


# ---------------------------------------------------------------- F-063 (P3): one normalised action


@pytest.mark.parametrize("action", ["create ", "CREATE", "create\u00a0", "\u2003create", " Create\t"])
def test_f063_padded_or_recased_create_makes_no_administrator(action):
    """B's PoC second case: on 8a420c13c `action='create '` answered 200 and evil1 was an administrator."""
    tok = _usermgr()
    assert _call("enterprise_user_op", tok, action="create", username="evil0", role="administrator",
                 password="Zz9-granite-falcon-31")["status"] == 403
    r = _call("enterprise_user_op", tok, action=action, username="evil1", role="administrator",
              password="Zz9-granite-falcon-31")
    assert r.get("ok") is False and r["status"] == 403, r
    assert users.get_by_username("evil1") is None


def test_f063_an_action_outside_the_closed_list_is_refused_before_any_check():
    tok = _usermgr()
    r = _call("enterprise_user_op", tok, action="create\u200b", username="evil1", role="administrator",
              password="Zz9-granite-falcon-31")
    assert r["status"] == 400 and r.get("field") == "action", r
    assert users.get_by_username("evil1") is None


def test_f063_padded_service_account_create_returns_no_administrator_key():
    tok = _usermgr()
    r = _call("enterprise_service_account_op", tok, action="create ", name="evil-sa", role="administrator")
    assert r.get("ok") is False and r["status"] == 403, r
    assert "token" not in r
    assert not [a for a in service_accounts.list_service_accounts() if a.get("name") == "evil-sa"]


def test_f063_padded_role_create_makes_no_administrator_class_role():
    tok = _usermgr()
    r = _call("enterprise_role_op", tok, action=" create", id="evilrole", sections={"system": rbac.RW})
    assert r.get("ok") is False and r["status"] == 403, r
    assert rbac.get_role("evilrole") is None


def test_f063_padded_set_password_with_the_code_skips_no_second_factor_guard():
    """_code_only_limits compared the raw action: `"set_password "` with the code reset an MFA account's password."""
    # D125: use first-admin bootstrap to exercise the code-only guards.
    target = users.create_user("carol", "operator", password=MGR_PW)
    enterprise_seal.enrol_totp(target["id"])
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    r = _call("enterprise_user_op", action="set_password ", user_id=target["id"], password="Nw6-copper-thistle-88",
              code=CODE)
    assert r.get("ok") is False and r["status"] == 403, r
    assert users.verify_local_password(target["id"], MGR_PW) is True


# ---------------------------------------------------------------- P3: a schema per op, the class


def test_every_op_has_a_schema_and_refuses_a_field_outside_it():
    assert set(setup_helper._SCHEMAS) == set(setup_helper.OPS)
    for op in setup_helper.OPS:
        r = setup_helper.handle({"op": op, "zz_not_a_field": 1, "client": "loopback"})
        assert r.get("ok") is False and r["status"] == 400 and "unknown field" in r["error"], (op, r)


def test_a_field_the_caller_sets_for_the_helper_itself_is_refused():
    """`device` is set by _access from a trusted token; a request that brings its own is refused."""
    r = setup_helper.handle({"op": "trust_list", "device": "dev_forged", "code": CODE, "client": "loopback"})
    assert r["status"] == 400 and r.get("field") == "device"


def _callee(fn, f):
    """The function a call's `f` names (a bare name, or `module.name` / `obj.name` chained from a global), or None."""
    if isinstance(f, ast.Name):
        found = fn.__globals__.get(f.id)
    elif isinstance(f, ast.Attribute):
        base = _callee(fn, f.value)
        found = getattr(base, f.attr, None) if base is not None else None
    else:
        return None
    return found if callable(found) or inspect.ismodule(found) else None


def _fields_read(fn, seen=None, var=None) -> set[str]:
    """Every request field `fn` (and the helper functions it hands the request to, by bare or dotted name) reads;
    `var` is the name the request goes by in `fn` (its first parameter by default)."""
    seen = set() if seen is None else seen
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError):
        return set()                       # no Python source (a builtin): nothing to read
    except SyntaxError as e:               # a lambda's source line is a fragment of a larger expression
        raise AssertionError(f"cannot parse the source of {fn!r}: {e}") from None
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
             and (getattr(fn, "__name__", "") == "<lambda>") == isinstance(n, ast.Lambda)
             and (isinstance(n, ast.Lambda) or n.name == fn.__name__)]
    assert nodes, f"no definition of {fn!r} found in its source"
    out: set[str] = set()
    for node in nodes[:1] if not isinstance(nodes[0], ast.Lambda) else nodes:   # every lambda of the source
        params = node.args.args or node.args.kwonlyargs
        name = var or (params[0].arg if params else "req")
        key = (fn, name, node.lineno, node.col_offset)        # per node: several lambdas share one source
        if key in seen:
            continue
        seen.add(key)
        out |= _reads_in(fn, node, name, seen)
    return out


def _names_of(root, var) -> set[str]:
    """`var` and every name the request is also put under in `root` (`r = req`, chained)."""
    names = {var}
    grew = True
    while grew:
        grew = False
        for n in ast.walk(root):
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Name) and n.value.id in names:
                for t in n.targets:
                    if isinstance(t, ast.Name) and t.id not in names:
                        names.add(t.id)
                        grew = True
    return names


def _reads_in(fn, root, var, seen) -> set[str]:
    out: set[str] = set()
    names = _names_of(root, var)
    for n in ast.walk(root):
        if isinstance(n, ast.Call):
            args = n.args
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr == "get" and isinstance(f.value, ast.Name) and \
                    f.value.id in names and args and isinstance(args[0], ast.Constant):
                out.add(args[0].value)
            for kw in n.keywords:                               # handed on by keyword: that parameter
                if kw.arg and isinstance(kw.value, ast.Name) and kw.value.id in names:
                    callee = _callee(fn, f)
                    if inspect.isfunction(callee) and kw.arg in inspect.signature(callee).parameters:
                        out |= _fields_read(callee, seen, kw.arg)
            for i, a in enumerate(args):
                if isinstance(a, ast.Name) and a.id in names:
                    if i + 1 < len(args) and isinstance(args[i + 1], ast.Constant) and \
                            isinstance(args[i + 1].value, str):
                        out.add(args[i + 1].value)
                    callee = _callee(fn, f)
                    if inspect.isfunction(callee):
                        params = list(inspect.signature(callee).parameters)
                        if i < len(params):
                            out |= _fields_read(callee, seen, params[i])
        elif isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id in names and \
                isinstance(n.slice, ast.Constant):
            out.add(n.slice.value)
        elif isinstance(n, ast.Compare) and isinstance(n.left, ast.Constant) and \
                any(isinstance(c, ast.Name) and c.id in names for c in n.comparators):
            out.add(n.left.value)
    return out


def test_every_field_a_handler_reads_is_in_its_schema():
    """A walk over the op table: a handler that reads a field its schema does not take would always see it absent."""
    envelope = set(helper_protocol._ENVELOPE) | {"device"}
    for op, fn in setup_helper.OPS.items():
        missing = _fields_read(fn) - envelope - set(setup_helper._SCHEMAS[op])
        assert not missing, (op, sorted(missing))
    # the policy op reads its sections through siem.policy_updates
    assert set(siem.POLICY_SECTIONS) | {"policy"} <= set(setup_helper._SCHEMAS["enterprise_policy_set"])


# ---------------------------------------------------------------- F-089 role ids and booleans


@pytest.mark.parametrize("bad", ["false", 0, 1, "no"])
def test_f089_active_must_be_a_real_boolean(bad):
    """`active: "false"` became True and `active: 0` disabled without clearing seals on 8a420c13c."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    victim = users.create_user("vic", "operator", password=MGR_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("enterprise_user_op", tok, action="update", user_id=victim["id"], active=bad)
    assert r["status"] == 400 and r.get("field") == "active", r
    assert users.get_user(victim["id"])["active"] is True


def test_f089_must_change_password_string_is_refused():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("enterprise_user_op", tok, action="create", username="newbie", password="Pq2-harbor-maple-73",
              must_change_password="false")
    assert r["status"] == 400 and users.get_by_username("newbie") is None


@pytest.mark.parametrize("role", ["Administrator", "ADMINISTRATOR", "nosuchrole"])
def test_f089_role_ids_must_be_real_roles(role):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("enterprise_user_op", tok, action="create", username="newbie", password="Pq2-harbor-maple-73",
              role=role)
    assert r["status"] == 400 and r.get("field") == "role", r
    assert users.get_by_username("newbie") is None


# ---------------------------------------------------------------- F-088 secrets


def test_f088_ca_bundle_is_refused_by_the_generic_secret_op():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    for name in ("ca_bundle", " CA_BUNDLE", "saml_sp_key", "acme_account_key"):
        r = _call("enterprise_secret_set", tok, name=name, value="-----BEGIN CERTIFICATE-----\nx\n")
        assert r["status"] == 400, (name, r)
    assert not users.get_secret("ca_bundle")


def test_f088_delete_false_string_deletes_nothing():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    assert _call("enterprise_secret_set", tok, name="ldap_bind_pw", value="bind-secret-1")["ok"] is True
    r = _call("enterprise_secret_set", tok, name="ldap_bind_pw", delete="false")
    assert r["status"] == 400
    assert users.get_secret("ldap_bind_pw") == "bind-secret-1"
    assert _call("enterprise_secret_set", tok, name="ldap_bind_pw", delete=True)["ok"] is True
    assert not users.get_secret("ldap_bind_pw")


# ---------------------------------------------------------------- F-121 deep requests, half-done ops


def test_f121_deep_json_is_refused_before_parsing():
    raw = b'{"op":"general_group","values":' + b"[" * 50000 + b"]" * 50000 + b"}"
    assert helper_protocol._json_depth_ok(raw) is False
    assert helper_protocol._json_depth_ok(b'{"op":"check","code":"[[[[[[[[[[[[[[[[[[[[["}') is True
    deep: object = 1
    for _ in range(5000):
        deep = [deep]
    r = setup_helper.handle({"op": "general_group", "values": {"server_name": deep}, "code": CODE,
                             "client": "loopback"})
    assert r["status"] == 400, r


def test_f121_main_answers_a_deep_request_with_400(monkeypatch, capsysbinary):
    import io
    import sys
    raw = b'{"op":"check","x":' + b"[" * 5000 + b"]" * 5000 + b"}\n"
    assert len(raw) < setup_helper.MAX_REQUEST
    monkeypatch.setattr(sys, "stdout", sys.stdout)          # main points stdout at stderr; restored after the test
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    monkeypatch.setattr(helper_server, "_stdin_fd", lambda: None)
    assert setup_helper.main([]) == 0
    assert b'"status": 400' in capsysbinary.readouterr().out


def test_f121_create_as_disabled_is_one_write(monkeypatch):
    """Round 1 created the account active, then disabled it (a window, and a failed delete left it active)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)

    def must_not_run(*a, **kw):
        raise AssertionError("a second write")

    monkeypatch.setattr(users, "update_user", must_not_run)
    r = _call("enterprise_user_op", tok, action="create", username="half", password="Pq2-harbor-maple-73",
              active=False)
    assert r.get("ok"), r
    assert users.get_by_username("half")["active"] is False


def test_f121_a_restart_or_job_that_does_not_go_through_is_a_stored_event(monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD")
    real_run = subprocess.run

    def slow(*a, **kw):
        cmd = a[0] if a else kw.get("args")
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("systemctl"):
            raise subprocess.TimeoutExpired(cmd, 30)
        return real_run(*a, **kw)           # anything else (the test cluster's pg_ctl at teardown) runs as before

    monkeypatch.setattr(subprocess, "run", slow)
    setup_helper._REPLY_EVENTS.clear()
    ops_system._restart_kit()                 # 8a420c13c: TimeoutExpired, after the change was saved
    with pytest.raises(setup_helper.Refused) as e:
        helper_server._start_job("check", checked=True)
    assert e.value.status == 500
    # Enterprise ON writes directly to PG audit.event; Enterprise OFF uses _REPLY_EVENTS
    kinds = [ev["kind"] for ev in setup_helper._REPLY_EVENTS if ev["kind"] == "check.failed"]
    if not kinds:
        kinds = [ev["kind"] for ev in events.read(limit=100)["events"] if ev["kind"] == "check.failed"]
    assert len(kinds) >= 2, kinds
    assert "check.failed" in helper_tx.REPLY_EVENT_KINDS


# ---------------------------------------------------------------- F-066 + I15 (E11): root's own second factor


def _enrol_through_helper(user: dict, tok: str) -> str:
    """Enrolment through the new PG-backed root helper ops: enrol_code -> factor_enrol_begin -> factor_enrol_confirm."""
    code, _ = root_mfa.issue_enrol_code(user["id"])
    got = _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=user["id"], enrol_code=code)
    assert got.get("ok"), got
    data = got.get("data") or got
    secret = data.get("secret")
    assert secret, got
    conf = _call(
        "enterprise_factor_enrol_confirm",
        tok,
        provider="totp",
        user_id=user["id"],
        credential_id=got.get("credential_id"),
        proof={"code": mfa.totp_code(secret)},
    )
    assert conf.get("ok"), conf
    return secret


def _enrolled_admin(name: str = "boss") -> tuple[dict, str]:
    admin = users.create_user(name, "administrator", password=ADMIN_PW)
    _multiuser(mfa_enabled=True, mfa_require_admins=True)
    tok, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    secret = _enrol_through_helper(admin, tok)
    assert root_mfa.enrolled(admin["id"])
    return admin, secret


def _next_code(secret: str) -> str:
    """A code the helper has not seen yet (the enrolment spent the current step)."""
    return mfa.totp_code(secret, time.time() + 30)


def _password_only_mint(username: str, password: str) -> dict:
    """The helper's answer to minting a local session on the password alone."""
    ref = secrets.token_urlsafe(24)
    r = _call(
        "enterprise_factor_verify",
        pending_ref=ref,
        provider="password",
        username=username,
        proof={"password": password},
    )
    assert r.get("ok"), r
    m = _call(
        "enterprise_session_create_local",
        pending_ref=ref,
        kind="browser",
        client_type="hub",
        client_ip="127.0.0.1",
        user_agent="pytest",
    )
    return m


def _password_only_session(username: str, password: str) -> tuple[str, dict]:
    m = _password_only_mint(username, password)
    assert m.get("ok"), m
    return m["token"], m


def _assert_password_alone_mints_nothing(username: str, password: str) -> None:
    """An account holding a second factor gets no session on the password alone: an AAL-1 record of it would be
    refused at every use (storage design 5.2.1), so the helper refuses to mint it (no token, no seal)."""
    m = _password_only_mint(username, password)
    assert m.get("ok") is False and m["status"] == 403 and m.get("code") == "mfa_required", m
    assert not m.get("token") and not m.get("sealed")


def test_f066_password_alone_seals_nothing_for_an_enrolled_administrator():
    """Right password, no second factor: no session and no seal; with no session the helper refuses privileged ops."""
    _enrolled_admin()
    _assert_password_alone_mints_nothing("boss", ADMIN_PW)
    with pytest.raises(setup_helper.Refused):
        helper_access._access({"op": "enterprise_role_op", "action": "list", "client": "loopback"})
    r = _call("enterprise_policy_set", toggles={"mfa_require_admins": False})
    assert r.get("ok") is False
    assert policy.get_toggles()["mfa_require_admins"] is True


def test_e11_no_seal_on_a_password_alone_even_without_a_factor():
    """SEAL_MIN_AAL = 2 (D-04): even without an enrolled second factor, an AAL-1 password session gets no seal."""
    assert helper_access.SEAL_MIN_AAL == 2
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, minted = _password_only_session("boss", ADMIN_PW)
    assert minted.get("sealed") is False
    sess = sessions.validate_session(tok, touch=False)
    assert sess is not None and sess.get("sealed") is False


def test_f066_password_and_the_live_code_checked_by_the_helper_seal_the_session():
    admin, secret = _enrolled_admin()
    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="boss",
                 proof={"password": ADMIN_PW}).get("ok")
    wrong = "000000" if _next_code(secret) != "000000" else "111111"
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
                 proof={"code": wrong})["status"] == 401
    ok_2fa = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
                   proof={"code": _next_code(secret)})
    assert ok_2fa.get("ok") is True and ok_2fa.get("verified") is True
    # Replay of same TOTP step is refused
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
                 proof={"code": _next_code(secret)})["status"] == 401

    minted = _call("enterprise_session_create_local", pending_ref=ref, kind="browser", client_type="hub",
                   client_ip="127.0.0.1", user_agent="pytest")
    assert minted.get("ok") is True and minted.get("sealed") is True
    tok = minted["token"]
    sess = sessions.validate_session(tok, touch=False)
    assert sess is not None and sess.get("sealed") is True
    assert helper_access._access({"op": "enterprise_role_op", "action": "list", "enterprise_session": tok,
                                 "client": "loopback"}) is None


def test_e11_the_kit_keeps_no_seed_and_cannot_read_roots(pg_role_conn):
    """TOTP seeds live in PG identity.credential_totp encrypted under root mfa.key (enc:v2:); service roles cannot read them."""
    import os
    admin, secret = _enrolled_admin()
    # Service read role has zero access to identity.credential_totp
    with pg_role_conn("sw_service_r") as sr:
        with pytest.raises(Exception):
            sr.execute("SELECT seed_enc FROM identity.credential_totp")
        sr.rollback()

    st = get_store("helper")
    assert st.write is not None
    with st.write.helper() as tx:
        totp_row = cred_repos.get_totp_for_update(tx, admin["id"])
    assert totp_row is not None
    blob = totp_row[1]
    assert secret not in blob and blob.startswith("enc:v2:")
    try:  # the master key (which the kit reads) opens nothing here
        assert secrets_store.decrypt_secret(f"mfa:{admin['id']}", blob) != secret
    except secrets_store.SecretsError:
        pass
    if hasattr(os, "geteuid"):
        for p in (root_mfa._key_path(), root_mfa._dir()):
            assert p.stat().st_mode & 0o077 == 0, p
    assert f"{root_mfa.FOLDER}/mfa.key" in root_mfa.BACKUP_EXCLUDE


def test_e11_another_hosts_key_leaves_the_store_unreadable_and_closed():
    """Disaster restore to another host without root mfa.key leaves TOTP unreadable (409) until re-enrolment."""
    admin, secret = _enrolled_admin()
    root_mfa._key_path().write_bytes(base64.b64encode(b"k" * 32) + b"\n")
    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="boss",
                 proof={"password": ADMIN_PW}).get("ok")
    r = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
              proof={"code": _next_code(secret)})
    assert r.get("ok") is False and r["status"] in (409, 401), r


def test_e11_first_enrolment_needs_the_administrators_code_in_the_helper():
    """First enrolment requires a single-use administrator-issued enrol_code stored in PostgreSQL identity.enrol_code."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=True)
    tok, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    assert _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=admin["id"])["status"] == 403
    assert _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=admin["id"],
                 enrol_code="FAKE-CODE-1234-5678")["status"] == 403
    code, _ = root_mfa.issue_enrol_code(admin["id"])
    got = _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=admin["id"], enrol_code=code)
    assert got.get("ok") and (got.get("data") or {}).get("secret"), got
    # Enrol code is single-use
    assert _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=admin["id"],
                 enrol_code=code)["status"] == 403


def test_e11_replacing_roots_factor_needs_a_code_from_it():
    admin, secret = _enrolled_admin()
    tok, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local", mfa_satisfied=True)
    assert _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=admin["id"],
                 step_up_proof={"code": "000000"})["status"] == 403
    got = _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=admin["id"],
                step_up_proof={"code": _next_code(secret)})
    new_secret = (got.get("data") or {}).get("secret")
    assert got.get("ok") and new_secret and new_secret != secret


def test_e11_the_helper_takes_no_seed_the_kit_made():
    """Retired op enterprise_mfa_set is deleted; helper never accepts a kit-supplied seed."""
    assert "enterprise_mfa_set" not in setup_helper.OPS
    assert "session_seal" not in setup_helper.OPS
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    enc = secrets_store.encrypt_secret(f"mfa:{admin['id']}", mfa.generate_totp_secret())
    r = _call("enterprise_mfa_set", tok, user_id=admin["id"], enabled=True, secret_enc=enc, recovery_hashes=[],
              last_step=0)
    assert r.get("ok") is False and r["status"] in (400, 403), r
    assert not root_mfa.enrolled(admin["id"])


def test_e11_a_kit_api_enrolment_goes_through_the_helper():
    """Kit enrolment flows through helper_client -> enterprise_factor_enrol_begin."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    code, _ = root_mfa.issue_enrol_code(admin["id"])
    tok, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    sent = []

    def spy_helper(req):
        sent.append(req["op"])
        return setup_helper.handle({**req, "client": "loopback"})

    helper_client.set_transport(spy_helper)
    try:
        got = helper_client.call(
            "enterprise_factor_enrol_begin",
            {"provider": "totp", "user_id": admin["id"], "enrol_code": code},
            client="loopback",
            enterprise_session=tok,
        )
    finally:
        helper_client.set_transport(setup_helper.handle)
    assert (got.get("data") or {}).get("secret") and sent == ["enterprise_factor_enrol_begin"]


def test_f066_helper_slows_down_password_guessing_through_the_socket():
    """Helper-side attempt gate (identity.helper_attempt) slows password guessing through the socket: a growing delay,
    not a lock (I9, as the file-backed gate had it). Right after a counted failure past FREE_FAILS even the
    right password waits; once the delay has run, it is checked and signs in."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    statuses = []
    for i in range(25):
        r = _call("enterprise_factor_verify", pending_ref=f"p{i}", provider="password",
                  username="boss", proof={"password": f"wrong-{i}"})
        assert r["status"] in (401, 429)
        statuses.append(r["status"])
    assert statuses[:root_mfa.FREE_FAILS] == [401] * root_mfa.FREE_FAILS and 429 in statuses, statuses
    st = get_store("helper")

    def age(seconds):
        with st.write.helper() as tx:
            tx.cur.execute("UPDATE identity.helper_attempt SET at = at - make_interval(secs => %s) "
                           "WHERE user_id = %s", (seconds, admin["id"]))

    age(_auth_crypto._HELPER_DELAY_CAP_S)                 # whatever delay ran, it is over: the next try is counted
    r = _call("enterprise_factor_verify", pending_ref="p_more", provider="password",
              username="boss", proof={"password": "wrong-more"})
    assert r["status"] == 401, r
    r = _call("enterprise_factor_verify", pending_ref="p_final", provider="password",
              username="boss", proof={"password": ADMIN_PW})
    assert r.get("ok") is False and r["status"] == 429 and int(r.get("wait_s") or 0) > 0, r
    age(_auth_crypto._HELPER_DELAY_CAP_S)
    r = _call("enterprise_factor_verify", pending_ref="p_after", provider="password",
              username="boss", proof={"password": ADMIN_PW})
    assert r.get("ok") is True, r


def test_f066_parallel_tries_each_count():
    """Reserve, then check: tries in flight together are each counted in identity.helper_attempt."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    st = get_store("helper")
    assert st.write is not None
    ids = []
    for _ in range(root_mfa.FREE_FAILS):
        with st.write.helper() as tx:
            att_id, _ = cred_repos.helper_attempt_reserve(tx, admin["id"], window_s=300, max_attempts=root_mfa.FREE_FAILS)
        assert att_id is not None
        ids.append(att_id)
    with st.write.helper() as tx:
        capped, _ = cred_repos.helper_attempt_reserve(tx, admin["id"], window_s=300, max_attempts=root_mfa.FREE_FAILS)
    assert capped is None


def test_f066_helper_gate_is_a_growing_delay_not_a_lock():
    """I9: past FREE_FAILS a try waits min(DELAY_CAP_S, 2 ** (fails - FREE_FAILS)) after the latest failure and is
    then checked again; the gate never refuses for the whole failure window."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    st = get_store("helper")
    assert st.write is not None

    def reserve():
        with st.write.helper() as tx:
            return cred_repos.helper_attempt_reserve(tx, admin["id"], window_s=int(root_mfa.FAIL_WINDOW_S),
                                                     max_attempts=root_mfa.FREE_FAILS, delay_cap_s=10)

    def age_latest(seconds):
        with st.write.helper() as tx:
            tx.cur.execute("UPDATE identity.helper_attempt SET at = at - make_interval(secs => %s) "
                           "WHERE user_id = %s", (seconds, admin["id"]))

    for _ in range(root_mfa.FREE_FAILS):
        att_id, _ = reserve()
        assert att_id is not None
    assert reserve()[0] is None                           # inside the first 1 s delay
    age_latest(2)
    att_id, recent = reserve()                            # the delay ran: one more try is checked
    assert att_id is not None and recent == root_mfa.FREE_FAILS + 1
    age_latest(1)
    assert reserve()[0] is None                           # 11 failures: 2 s after the latest, 1 s gone
    age_latest(2)
    assert reserve()[0] is not None
    for _ in range(4):                                    # the delay is capped at delay_cap_s, never a lock
        age_latest(11)
        assert reserve()[0] is not None
    age_latest(9)
    assert reserve()[0] is None
    age_latest(2)
    assert reserve()[0] is not None


def test_f066_helper_slows_down_code_guessing():
    admin, secret = _enrolled_admin()
    good = {mfa.totp_code(secret, time.time() + d * 30) for d in (-1, 0, 1)}
    wrong = next(c for c in ("000000", "111111", "222222", "333333") if c not in good)
    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="boss",
                 proof={"password": ADMIN_PW}).get("ok")
    for _ in range(12):
        r = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
                  proof={"code": wrong})
        assert r["status"] in (401, 429)
    r_ok = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
                 proof={"code": _next_code(secret)})
    assert r_ok.get("ok") is False and r_ok["status"] in (401, 429)


def test_i15_account_enrolled_before_roots_copy_fails_closed():
    """Without an active second-factor credential in PostgreSQL, helper refuses TOTP verify and never seals."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_enabled=True)
    ref = secrets.token_urlsafe(24)
    assert _call("enterprise_factor_verify", pending_ref=ref, provider="password", username="boss",
                 proof={"password": ADMIN_PW}).get("ok")
    r_totp = _call("enterprise_factor_verify", pending_ref=ref, provider="totp", user_id=admin["id"],
                   proof={"code": "123456"})
    # An account without the factor is refused as factor_not_applicable (400), not a wrong code.
    assert r_totp.get("ok") is False and r_totp["status"] == 400, r_totp
    assert r_totp.get("code") == "factor_not_applicable", r_totp
    minted = _call("enterprise_session_create_local", pending_ref=ref, kind="browser", client_type="hub",
                   client_ip="127.0.0.1", user_agent="pytest")
    assert minted.get("ok") is True and minted.get("sealed") is False


def test_e11_console_enrolment_and_sign_in_through_the_helper():
    """The Hub page end to end: enrol through helper, sign in with password + TOTP -> atomically sealed session."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=True, mfa_enabled=True)
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE)
    r = c.post("/auth/login", headers=ORIGIN, json={"username": "boss", "password": ADMIN_PW})
    assert r.status_code == 200, r.text
    code, _ = root_mfa.issue_enrol_code(admin["id"])
    e = c.post("/auth/mfa/enroll", headers=ORIGIN, json={"enrol_code": code})
    assert e.status_code == 200 and e.json().get("secret"), e.text
    secret = e.json()["secret"]
    f = c.post("/auth/mfa/confirm", headers=ORIGIN, json={"code": mfa.totp_code(secret)})
    assert f.status_code == 200, f.text
    assert root_mfa.enrolled(admin["id"]) is True
    c.cookies.clear()
    r = c.post("/auth/login", headers=ORIGIN, json={"username": "boss", "password": ADMIN_PW})
    assert r.status_code == 200 and r.json().get("mfa_token"), r.text
    v = c.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": r.json()["mfa_token"],
                                                          "code": _next_code(secret)})
    assert v.status_code == 200, v.text
    tok = v.cookies.get(sessions.SESSION_COOKIE) or c.cookies.get(sessions.SESSION_COOKIE)
    assert tok
    sess = sessions.validate_session(tok, touch=False)
    assert sess is not None and sess.get("sealed") is True


def test_a4_code_only_guard_reads_roots_marker_not_the_kit_store():
    """Code-only set_password guard reads authoritative PostgreSQL identity.credential (no kit-writable XML)."""
    # D125: use first-admin bootstrap to exercise the code-only guards.
    target = users.create_user("carol", "operator", password=MGR_PW)
    enterprise_seal.enrol_totp(target["id"])
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    st = get_store("helper")
    with st.read.helper() as tx:
        before_phc = cred_repos.get_password_phc(tx, target["id"])[1]
    r = _call("enterprise_user_op", action="set_password", user_id=target["id"], password="Nw6-copper-thistle-88",
              code=CODE)
    assert r["status"] == 403, r
    with st.read.helper() as tx:
        after_phc = cred_repos.get_password_phc(tx, target["id"])[1]
    assert after_phc == before_phc


# ---------------------------------------------------------------- F-084 seal required


def test_f084_code_and_an_unsealed_session_reach_no_break_glass_op():
    """Fallback off + unsealed AAL-1 session: break-glass and policy writes refused once policy asks a second factor
    of administrators; sealed AAL-2 succeeds. While it asks none, the built-in administrator's own unsealed session
    with the code passes (the owner's rule for second factors off)."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    assert policy.setup_code_fallback_effective() is False
    forged, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local", seal=False)
    assert _call("trust_revoke_all", forged, code=CODE).get("ok") is True
    _multiuser(mfa_require_admins=True)
    r = _call("trust_revoke_all", forged, code=CODE)
    assert r.get("ok") is False and r["status"] == 401, r
    r = _call("enterprise_policy_set", forged, code=CODE, toggles={"activity_audit": True})
    assert r.get("ok") is False and r["status"] == 401, r
    sealed = _sealed("boss", ADMIN_PW)
    assert _call("trust_revoke_all", sealed, code=CODE).get("ok") is True


# ---------------------------------------------------------------- F-113 seal drops need a credential


def test_f113_dropping_every_seal_needs_the_code():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("session_seals_forget", all=True)
    assert r.get("ok") is False and r["status"] == 403
    other = sessions.validate_session(tok, touch=False)["id"]
    assert _call("session_seals_forget", session_ids=[other])["status"] == 403
    assert sessions.validate_session(tok, touch=False)["sealed"] is True
    assert _call("session_seals_forget", tok, session_ids=[other]).get("ok") is True      # its own seal
    assert sessions.validate_session(tok, touch=False)["sealed"] is False
    tok2 = _sealed("boss", ADMIN_PW)
    # every seal, as session_seals_drop all: the code alone is refused, the code with the built-in administrator's
    # sealed session drops them
    assert _call("session_seals_forget", all=True, code=CODE)["status"] == 403
    assert sessions.validate_session(tok2, touch=False)["sealed"] is True
    assert _call("session_seals_forget", tok2, all=True, code=CODE).get("ok") is True
    assert sessions.validate_session(tok2, touch=False)["sealed"] is False


# ---------------------------------------------------------------- F-090 caller-bound fields


def test_f090_another_sessions_keep_id_does_not_keep_its_seal():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    a = _sealed("boss", ADMIN_PW)
    b = _sealed("boss", ADMIN_PW)
    b_id = sessions.validate_session(b, touch=False)["id"]
    uid = users.get_by_username("boss")["id"]
    r = _call("enterprise_change_password", a, user_id=uid, current_password=ADMIN_PW,
              new_password="Hj3-cobalt-pioneer-64", keep_session_id=b_id)
    assert r.get("ok"), r
    sess_b = sessions.validate_session(b, touch=False)
    assert sess_b is None or sess_b["sealed"] is False


def test_f090_service_account_owner_is_the_caller_not_the_request():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    other = users.create_user("other", "viewer", password=MGR_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("enterprise_service_account_op", tok, action="create", name="ci", role="viewer",
              owner_id=other["id"], created_by="other")
    assert r.get("ok"), r
    sa = next(a for a in service_accounts.list_service_accounts() if a["name"] == "ci")
    assert sa.get("owner_id") == boss["id"]


def test_f090_code_made_service_account_without_an_owner_is_refused():
    # D125: use first-admin bootstrap to exercise the code-only guards.
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    r = _call("enterprise_service_account_op", action="create", name="orphan", role="viewer", code=CODE)
    assert r.get("ok") is False and r["status"] == 400, r
    assert not [a for a in service_accounts.list_service_accounts() if a["name"] == "orphan"]


# ---------------------------------------------------------------- F-111 ACME key and chain


def _acme_policy() -> None:
    pol = policy.load_policy()
    pol["toggles"]["acme_enabled"] = True
    pol["acme"]["domains"] = [DOMAIN]
    policy.save_policy(pol)


def _ca():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test ACME CA")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def _leaf(public_key, names, ca_key, ca_cert) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
            .issuer_name(ca_cert.subject).public_key(public_key)
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=20))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def test_f111_a_second_acme_csr_does_not_replace_the_pending_key():
    _acme_policy()
    first = x509.load_pem_x509_csr(_call("acme_csr")["csr"].encode("ascii"))
    second = x509.load_pem_x509_csr(_call("acme_csr")["csr"].encode("ascii"))
    pub = serialization.PublicFormat.SubjectPublicKeyInfo
    assert first.public_key().public_bytes(serialization.Encoding.PEM, pub) == \
        second.public_key().public_bytes(serialization.Encoding.PEM, pub)


def test_f111_acme_install_refuses_a_chain_from_an_unknown_ca():
    _acme_policy()
    csr = x509.load_pem_x509_csr(_call("acme_csr")["csr"].encode("ascii"))
    ca_key, ca_cert = _ca()
    good_pem = _leaf(csr.public_key(), [DOMAIN], ca_key, ca_cert)
    r = _call("acme_install", cert=good_pem)
    assert r.get("ok") is False and r["status"] == 403, r
    users.set_secret("ca_bundle", ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"))
    ok = _call("acme_install", cert=good_pem)
    assert ok.get("ok") is True, ok


# ---------------------------------------------------------------- F-074 + I16, F-092, F-091


def test_f074_setting_a_backup_password_needs_the_code_even_for_a_sealed_admin():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("backup_password_set", tok, password="Bk7-saffron-lattice-29")
    assert r.get("ok") is False and r["status"] == 403 and r["error"] == helper_access.CONFIRM_CODE, r
    assert not backup.password_set()
    assert _call("backup_password_set", tok, password="Bk7-saffron-lattice-29", code=CODE).get("ok") is True


def test_f092_toggles_reader_gets_no_users_or_sessions():
    rbac.create_role("togglereader", "Toggles reader", sections={}, functions={"enterprise.toggles": rbac.RO})
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("tr", "togglereader", password=MGR_PW)
    _multiuser()
    tok = _sealed("tr", MGR_PW)
    r = _call("enterprise_get", tok)
    assert r.get("ok"), r
    assert r["users"] == [] and r["sessions"] == []
    admin = _call("enterprise_get", _sealed("boss", ADMIN_PW))
    assert admin["users"] and admin["sessions"]


@pytest.mark.parametrize("use", ["service_account", "group_map", "default_role", "device_role"])
def test_f091_a_role_in_use_outside_users_is_not_deleted(use):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    rbac.create_role("custom-r", "Custom", sections={"spools": rbac.RO}, functions={})
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    if use == "service_account":
        # the owner is an account the Hub holds (`service_account.owner_id` references `identity.app_user`)
        service_accounts.create_service_account("sa1", "custom-r", owner_id=boss["id"])
    else:
        pol = policy.load_policy()
        if use == "group_map":
            pol["oidc"]["group_map"] = {"staff": "custom-r"}
        elif use == "default_role":
            pol["saml"]["default_role"] = "custom-r"
        else:
            pol["devices"]["web_role"] = "custom-r"
        policy.save_policy(pol)
    r = _call("enterprise_role_op", tok, action="delete", id="custom-r")
    assert r.get("ok") is False and r["status"] == 400, r
    assert rbac.get_role("custom-r") is not None


# ---------------------------------------------------------------- P6: the helper's closed lists


# The reviewed classification of every op (P6).
# enterprise_sessions_revoke_all ends every session and drops every seal, like session_seals_drop all (F-113)
# Helper operations that require a fresh setup code even with a valid account session.
_REVIEWED_CODE_ALWAYS = {"backup_password_set", "backup_password_remove", "backup_open", "backup_assurance",
                         "enterprise_sessions_revoke_all"}
_REVIEWED_SESSION_ENOUGH = {
    "enterprise_get", "enterprise_policy_set", "enterprise_user_op", "enterprise_role_op", "enterprise_secret_set",
    "enterprise_saml_sp_key", "enterprise_mfa_reset", "enterprise_service_account_op", "enterprise_scim_op",
    "enterprise_enrol_code_issue", "enterprise_ldap_claim", "enterprise_factor_revoke",
    "cert_info", "cert_renew_self", "cert_csr", "cert_upload", "cert_ca_bundle", "cert_acme_renew", "module",
    "apply", "mode", "job", "setting", "general", "general_group", "spoolman_url", "port_change", "backup_keep",
    "backup_list", "journal", "report_open", "station_pairing", "reader_usb", "local_intake_token_set",
    "local_intake_token_remove", "session_seals_drop", "klipper_listener",
    # the Hub-started LDAP pass: an administrator's sealed session (or a live admin code grant) is enough; it only
    # reads accounts and applies root's own sync rules (leavers deactivated, roles as api.user_upsert_federated)
    "enterprise_ldap_sync_op",
}
_REVIEWED_CODE_ALWAYS_JOBS = {"backup", "restore"}


def test_p6_every_op_is_in_exactly_one_access_class():
    classes = {
        "no_code": set(setup_helper.NO_CODE_OPS),
        "break_glass": set(helper_access._BREAK_GLASS_OPS),
        "map": set(helper_access._ENTERPRISE_OP_PERMS),
        "code_outside_map": set(helper_access._CODE_OUTSIDE_MAP_OPS),
        "self": set(helper_access._SELF_OPS),
    }
    for op in setup_helper.OPS:
        hits = [name for name, members in classes.items() if op in members]
        assert len(hits) == 1, (op, hits)
    assert set().union(*classes.values()) <= set(setup_helper.OPS)


def test_p6_an_unclassified_op_is_refused_by_access(monkeypatch):
    monkeypatch.setitem(setup_helper.OPS, "zz_new_op", lambda req: {})
    monkeypatch.setitem(setup_helper._SCHEMAS, "zz_new_op", {})
    r = setup_helper.handle({"op": "zz_new_op", "code": CODE, "client": "loopback"})
    assert r.get("ok") is False and r["status"] == 500


def test_p6_every_mapped_op_is_reviewed_for_the_code_always_list():
    mapped = set(helper_access._ENTERPRISE_OP_PERMS)
    unreviewed = mapped - (_REVIEWED_CODE_ALWAYS | _REVIEWED_SESSION_ENOUGH)
    assert unreviewed == set(), f"unreviewed mapped ops: {sorted(unreviewed)}"
    assert set(helper_access._CODE_ALWAYS_OPS) == _REVIEWED_CODE_ALWAYS
    assert set(helper_access._CODE_ALWAYS_JOBS) == _REVIEWED_CODE_ALWAYS_JOBS


def test_p6_every_job_has_a_permission_class():
    jobs = set(setup_helper.JOBS)
    perms, features = set(helper_access._JOB_PERMISSIONS), set(helper_access._FEATURE_JOBS)
    assert not perms & features
    assert jobs == perms | features, sorted(jobs ^ (perms | features))


# ---------------------------------------------------------------- round 2: the reviewer's attacks A1..A6, kept on PG


def test_r1_a1_service_user_cannot_read_seed_or_mint_local_seal(pg_role_conn):
    """Service roles cannot SELECT identity.credential_totp or INSERT auth.session_seal."""
    admin, _ = _enrolled_admin()
    with pg_role_conn("sw_service_r") as sr:
        with pytest.raises(Exception):
            sr.execute("SELECT * FROM identity.credential_totp WHERE credential_id IS NOT NULL")
        sr.rollback()
    with pg_role_conn("sw_service_w") as sw:
        with pytest.raises(Exception):
            sw.execute("INSERT INTO auth.session_seal (session_id, aal, factor_count) VALUES ('ses_fake', 2, 2)")
        sw.rollback()
    # Password-only local session is never minted, so never sealed
    _assert_password_alone_mints_nothing("boss", ADMIN_PW)
    p = _call("enterprise_policy_set", toggles={"mfa_require_admins": False})
    assert p.get("ok") is False


def test_r1_a2_pre_change_enrolment_cannot_be_replaced_by_deleted_mfa_set():
    """Retired enterprise_mfa_set cannot inject or replace a second factor."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_enabled=True, mfa_require_admins=True)
    forged, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    mine = mfa.generate_totp_secret()
    r = _call("enterprise_mfa_set", forged, user_id=admin["id"], enabled=True,
              secret_enc=secrets_store.encrypt_secret(f"mfa:{admin['id']}", mine), recovery_hashes=[], last_step=0)
    assert r.get("ok") is False
    assert root_mfa.enrolled(admin["id"]) is False


def test_r1_a3_unsealed_record_drops_every_seal_with_seals_drop():
    """F-113 sibling: an unsealed session cannot drop seals with session_seals_drop all=True."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    assert policy.setup_code_fallback_effective() is False
    sealed = _sealed("boss", ADMIN_PW)
    assert sessions.validate_session(sealed, touch=False)["sealed"] is True
    # an unsealed record that otherwise validates: boss holds a second factor, so it is at aal 2 (storage design 5.2.1)
    forged, _ = enterprise_seal.mint_test_session(users.get_by_username("boss"), kind="browser", auth_method="local",
                                                  aal=2)
    r = _call("session_seals_drop", forged, all=True)
    assert r.get("ok") is False
    assert sessions.validate_session(sealed, touch=False)["sealed"] is True


def test_r1_a4_code_only_guard_reads_the_pg_credential_table():
    """_code_only_limits reads authoritative PostgreSQL identity.credential; kit cannot clear MFA state."""
    # D125: use first-admin bootstrap to exercise the code-only guards.
    target = users.create_user("carol", "operator", password=MGR_PW)
    enterprise_seal.enrol_totp(target["id"])
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    st = get_store("helper")
    with st.read.helper() as tx:
        before = cred_repos.get_password_phc(tx, target["id"])[1]
    r = _call("enterprise_user_op", action="set_password", user_id=target["id"], password="Nw6-copper-thistle-88",
              code=CODE)
    assert r.get("ok") is False and r["status"] == 403
    with st.read.helper() as tx:
        after = cred_repos.get_password_phc(tx, target["id"])[1]
    assert after == before


def test_r1_a5_first_enrolment_skips_the_enrolment_code():
    """First enrolment without an administrator-issued enrol_code is refused."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=True)
    forged, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    r = _call("enterprise_factor_enrol_begin", forged, provider="totp", user_id=admin["id"])
    assert r.get("ok") is False and r["status"] == 403, r


def test_r1_a6_forged_record_id_keeps_another_sessions_seal_on_password_change():
    """Password change voids other sessions' seals (and password credential rotation invalidates seal_credential)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    a = _sealed("boss", ADMIN_PW)
    b = _sealed("boss", ADMIN_PW)
    assert sessions.validate_session(a, touch=False)["sealed"] is True
    assert sessions.validate_session(b, touch=False)["sealed"] is True
    b_id = sessions.validate_session(b, touch=False)["id"]
    uid = users.get_by_username("boss")["id"]
    r = _call("enterprise_change_password", a, user_id=uid, current_password=ADMIN_PW,
              new_password="Hj3-cobalt-pioneer-64", keep_session_id=b_id)
    assert r.get("ok"), r
    sess_b = sessions.validate_session(b, touch=False)
    assert sess_b is None or sess_b["sealed"] is False


def test_r1_seals_drop_all_needs_the_code_even_with_a_sealed_session():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    r = _call("session_seals_drop", tok, all=True)
    assert r["status"] == 403 and r.get("field") == "code", r
    assert sessions.validate_session(tok, touch=False)["sealed"] is True
    assert _call("session_seals_drop", tok, all=True, code=CODE).get("ok") is True
    assert sessions.validate_session(tok, touch=False)["sealed"] is False


def test_r1_f089_role_ids_on_the_rbac_off_administrator_path():
    """RBAC off (no subset check), a sealed administrator: "Administrator" is no role id."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(rbac=False)
    tok = _sealed("boss", ADMIN_PW)
    r = _call("enterprise_user_op", tok, action="create", username="newbie", password="Pq2-harbor-maple-73",
              role="Administrator")
    assert r["status"] == 400 and r.get("field") == "role", r
    assert users.get_by_username("newbie") is None
    r = _call("enterprise_user_op", tok, action="update", user_id=users.get_by_username("boss")["id"],
              active="false")
    assert r["status"] == 400 and r.get("field") == "active", r


def test_r1_f089_role_ids_on_the_code_path():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    r = _call("enterprise_user_op", action="create", username="newbie", password="Pq2-harbor-maple-73",
              role="Administrator", code=CODE)
    assert r["status"] == 400 and r.get("field") == "role", r
    assert users.get_by_username("newbie") is None


def test_r1_xe_external_id_of_a_federated_account_is_qualified():
    """Helper's federated user create qualifies issuer/subject cleanly."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    assert _call("enterprise_user_op", tok, action="create", username="fed1", source="oidc",
                 external_id="sub-1")["status"] == 400                         # no issuer configured
    pol = policy.load_policy()
    pol["oidc"]["issuer_url"] = "https://idp.example.test"
    policy.save_policy(pol)
    r = _call("enterprise_user_op", tok, action="create", username="fed1", source="oidc", external_id="sub-1")
    assert r.get("ok"), r
    stored = users.get_by_username("fed1")
    assert stored is not None
    assert stored["external_id"] == users.federated_external_id(users.configured_issuer("oidc"), "sub-1")


# ---------------------------------------------------------------- round 3: non-local credentials refused & single pending per user


def test_r3_non_local_account_gets_no_credential_entry(pg_role_conn):
    """Non-local (LDAP/SAML/OIDC) accounts cannot enrol or hold any local second factor."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    # a directory account as the helper stores it (no directory configured here, so no sign-in could make one)
    ext = users.create_user("ldap-kit", "viewer", source="ldap", external_id="ldap:dir.example.test|uid=x")
    tok, _ = enterprise_seal.mint_test_session(ext, kind="browser", auth_method="ldap")
    assert _call("enterprise_factor_enrol_begin", tok, provider="totp", user_id=ext["id"],
                 enrol_code="ABCD-EFGH-IJKL-MNOP")["status"] in (400, 403)
    assert _call("enterprise_factor_verify", pending_ref="p_ext", provider="totp", user_id=ext["id"],
                 proof={"code": "123456"})["status"] in (400, 401, 403, 409)
    assert _call("enterprise_factor_verify", pending_ref="p_inv", provider="totp",
                 user_id="usr_invented0000000", proof={"code": "123456"})["status"] in (400, 401, 403, 409)
    st = get_store("helper")
    with st.read.helper() as tx:
        assert cred_repos.list_meta(tx, ext["id"], state=None) == []


def test_r3_one_pending_enrolment_per_account():
    """Starting a second pending TOTP enrolment replaces the prior pending row so only one exists per user."""
    u = users.create_user("solo", "operator", password=MGR_PW)
    root_mfa.issue_enrol_code(u["id"])
    root_mfa.begin(u["id"])
    root_mfa.begin(u["id"])
    st = get_store("helper")
    with st.read.helper() as tx:
        pending = cred_repos.list_meta(tx, u["id"], cred_type="totp", state="pending")
    assert len(pending) == 1


def test_r3_xe_an_already_qualified_external_id_is_kept():
    """An already-qualified external_id ("issuer|sub") is not double-qualified."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    pol = policy.load_policy()
    pol["oidc"]["issuer_url"] = "https://idp.example.test"
    policy.save_policy(pol)
    qualified = users.federated_external_id(users.configured_issuer("oidc"), "sub-2")
    r = _call("enterprise_user_op", tok, action="create", username="fed2", source="oidc", external_id=qualified)
    assert r.get("ok"), r
    stored = users.get_by_username("fed2")
    assert stored is not None and stored["external_id"] == qualified
