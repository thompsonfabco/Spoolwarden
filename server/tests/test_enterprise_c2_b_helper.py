"""Enterprise cycle-2 fixes, group b: the root helper.

P3: every request is normalised once at the helper's entry and only the normalised request reaches the access check
and the handler (F-063 padded or re-cased actions, F-089 role ids and booleans, F-088 certificate secrets and truthy
`delete`, F-121 deep requests and half-done ops). P4: the helper decides only from root-held state and the session it
resolved itself (F-066 + I15 second factor and failure delay in the helper, F-084 seal required, F-090 caller-bound
fields, F-111 ACME key and chain, F-113 seal drops). P6 for the helper's closed lists (F-074 + I16, F-091 role uses),
and F-092 (users and sessions only for their read right). Each test fails on 8a420c13c for the reason in its name."""
from __future__ import annotations

import ast
import datetime as dt
import inspect
import subprocess
import textwrap

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.applications import Starlette
from starlette.testclient import TestClient

from filament_kit import backup, config, pairing, setup_code, setup_helper, setup_page
from filament_kit.enterprise import (mfa, policy, rbac, secrets_store, service_accounts, sessions, siem, users)

CODE = "13572468"
HOST = "workshop-hub"
BASE = f"https://{HOST}:8710"
ORIGIN = {"Origin": BASE}
ADMIN_PW = "Tq7-zebra-lantern-91"
MGR_PW = "Kx4-orchid-harbor-52"
DOMAIN = "hub.example.test"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    setup_code.write(CODE)
    secrets_store._load_or_create_kek(create=True)
    sessions.clear_rate_limits()
    getattr(setup_helper, "_REPLY_EVENTS", []).clear()
    yield
    sessions.clear_rate_limits()


def _multiuser(**extra) -> None:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **extra})
    policy.save_policy(pol)


def _sealed(username: str, password: str) -> str:
    """A console sign-in without a second factor, as production makes it."""
    r = setup_helper.handle({"op": "enterprise_auth_local", "username": username, "password": password,
                             "client": "loopback"})
    assert r.get("ok"), r
    tok, _ = sessions.create_session(users.get_by_username(username), kind="browser", auth_method="local")
    setup_helper.handle({"op": "session_seal", "token": tok})
    assert sessions.sealed_session(tok) is not None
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
    users.create_user("boss", "administrator", password=ADMIN_PW)
    target = users.create_user("carol", "operator", password=MGR_PW)
    users.set_user_mfa(target["id"], True, secrets_store.encrypt_secret(f"mfa:{target['id']}",
                                                                        mfa.generate_totp_secret()), [], 0)
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    before = setup_helper._root_user(target["id"])["password_hash"]
    r = _call("enterprise_user_op", action="set_password ", user_id=target["id"], password="Nw6-copper-thistle-88",
              code=CODE)
    assert r.get("ok") is False and r["status"] == 403, r
    assert setup_helper._root_user(target["id"])["password_hash"] == before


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


def _fields_read(fn, seen=None) -> set[str]:
    """Every request field `fn` (and the helper functions it hands the request to) reads."""
    seen = set() if seen is None else seen
    if fn in seen:
        return set()
    seen.add(fn)
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError):
        return set()
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            args = n.args
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr == "get" and isinstance(f.value, ast.Name) and \
                    f.value.id == "req" and args and isinstance(args[0], ast.Constant):
                out.add(args[0].value)
            for i, a in enumerate(args):
                if isinstance(a, ast.Name) and a.id == "req":
                    if i + 1 < len(args) and isinstance(args[i + 1], ast.Constant) and \
                            isinstance(args[i + 1].value, str):
                        out.add(args[i + 1].value)
                    if isinstance(f, ast.Name) and callable(getattr(setup_helper, f.id, None)):
                        out |= _fields_read(getattr(setup_helper, f.id), seen)
        elif isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id == "req" and \
                isinstance(n.slice, ast.Constant):
            out.add(n.slice.value)
        elif isinstance(n, ast.Compare) and isinstance(n.left, ast.Constant) and \
                any(isinstance(c, ast.Name) and c.id == "req" for c in n.comparators):
            out.add(n.left.value)
    return out


def test_every_field_a_handler_reads_is_in_its_schema():
    """A walk over the op table: a handler that reads a field its schema does not take would always see it absent."""
    envelope = set(setup_helper._ENVELOPE) | {"device"}
    for op, fn in setup_helper.OPS.items():
        if getattr(fn, "__name__", "") == "<lambda>":
            continue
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
    assert setup_helper._json_depth_ok(raw) is False
    assert setup_helper._json_depth_ok(b'{"op":"check","code":"[[[[[[[[[[[[[[[[[[[[["}') is True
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
    monkeypatch.setattr(setup_helper, "_stdin_fd", lambda: None)
    assert setup_helper.main([]) == 0
    assert b'"status": 400' in capsysbinary.readouterr().out


def test_f121_create_as_disabled_never_leaves_an_active_account(monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)

    def broken(*a, **kw):
        raise users.UserError("disk full")

    monkeypatch.setattr(users, "update_user", broken)
    r = _call("enterprise_user_op", tok, action="create", username="half", password="Pq2-harbor-maple-73",
              active=False)
    assert r.get("ok") is False
    assert users.get_by_username("half") is None


def test_f121_a_restart_that_times_out_is_no_uncaught_error(monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD")

    def slow(*a, **kw):
        raise subprocess.TimeoutExpired(a[0], 30)

    monkeypatch.setattr(subprocess, "run", slow)
    setup_helper._restart_kit()                 # 8a420c13c: TimeoutExpired, after the change was saved
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._start_job("check", checked=True)
    assert e.value.status == 500


# ---------------------------------------------------------------- F-066 + I15: the helper checks the factor


def _enrolled_admin(name: str = "boss") -> tuple[dict, str]:
    """An administrator enrolled through the helper, as the Hub page does it (root keeps its copy)."""
    admin = users.create_user(name, "administrator", password=ADMIN_PW)
    _multiuser(mfa_enabled=True, mfa_require_admins=True)
    secret = mfa.generate_totp_secret()
    _, rec = mfa.generate_recovery_codes()
    enc = secrets_store.encrypt_secret(f"mfa:{admin['id']}", secret)
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    r = _call("enterprise_mfa_set", tok, user_id=admin["id"], enabled=True, secret_enc=enc,
              recovery_hashes=list(rec), last_step=0)
    assert r.get("ok"), r
    from filament_kit.enterprise import root_mfa
    assert root_mfa.enrolled(admin["id"])
    return admin, secret


def _password_then_seal(username: str, password: str) -> str:
    r = _call("enterprise_auth_local", username=username, password=password)
    assert r.get("ok"), r
    tok, _ = sessions.create_session(users.get_by_username(username), kind="browser", auth_method="local")
    _call("session_seal", token=tok)
    return tok


def test_f066_password_alone_seals_nothing_for_an_enrolled_administrator():
    """B's test: right password, no code, then session_seal, then _access for enterprise_role_op must be refused.
    A's PoC ended with mfa_require_admins switched off through the helper with no code and no TOTP."""
    _enrolled_admin()
    tok = _password_then_seal("boss", ADMIN_PW)
    assert sessions.sealed_session(tok) is None
    with pytest.raises(setup_helper.Refused):
        setup_helper._access({"op": "enterprise_role_op", "action": "list", "enterprise_session": tok,
                              "client": "loopback"})
    r = _call("enterprise_policy_set", tok, toggles={"mfa_require_admins": False})
    assert r.get("ok") is False
    assert policy.get_toggles()["mfa_require_admins"] is True


def test_f066_password_and_the_live_code_checked_by_the_helper_seal_the_session():
    admin, secret = _enrolled_admin()
    assert _call("enterprise_auth_local", username="boss", password=ADMIN_PW).get("ok")
    assert _call("enterprise_auth_mfa", user_id=admin["id"], mfa_code="000000" if mfa.totp_code(secret) != "000000"
                 else "111111")["status"] == 401
    assert _call("enterprise_auth_mfa", user_id=admin["id"], mfa_code=mfa.totp_code(secret)).get("ok")
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    _call("session_seal", token=tok)
    assert sessions.sealed_session(tok) is not None
    assert setup_helper._access({"op": "enterprise_role_op", "action": "list", "enterprise_session": tok,
                                 "client": "loopback"}) is None


def test_f066_the_kit_store_rewritten_does_not_move_roots_copy():
    """The service user rewrites its own MFA store with a seed it knows; the helper checks root's copy."""
    admin, secret = _enrolled_admin()
    mine = mfa.generate_totp_secret()
    users.set_user_mfa(admin["id"], True, secrets_store.encrypt_secret(f"mfa:{admin['id']}", mine), [], 0)
    assert _call("enterprise_auth_local", username="boss", password=ADMIN_PW).get("ok")
    if mfa.totp_code(mine) != mfa.totp_code(secret):
        assert _call("enterprise_auth_mfa", user_id=admin["id"], mfa_code=mfa.totp_code(mine))["status"] == 401


def test_f066_helper_slows_down_password_guessing_through_the_socket():
    """A's PoC: 25 wrong passwords through the helper, all 401 and no lockout; then the right one 200."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    for i in range(25):
        assert _call("enterprise_auth_local", username="boss", password=f"wrong-{i}")["status"] == 401
    r = _call("enterprise_auth_local", username="boss", password=ADMIN_PW)
    assert r.get("ok") is False and r["status"] == 401, r


def test_f066_helper_slows_down_code_guessing():
    admin, secret = _enrolled_admin()
    good = {mfa.totp_code(secret, __import__("time").time() + d * 30) for d in (-1, 0, 1)}
    wrong = next(c for c in ("000000", "111111", "222222", "333333") if c not in good)
    assert _call("enterprise_auth_local", username="boss", password=ADMIN_PW).get("ok")
    for _ in range(12):
        assert _call("enterprise_auth_mfa", user_id=admin["id"], mfa_code=wrong)["status"] == 401
    assert _call("enterprise_auth_mfa", user_id=admin["id"], mfa_code=mfa.totp_code(secret))["status"] == 401


def test_i15_account_enrolled_before_roots_copy_fails_closed():
    """Migration: the kit store and root's marker say enrolled, root holds no copy: no seal until it enrols again."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    secret = mfa.generate_totp_secret()
    users.set_user_mfa(admin["id"], True, secrets_store.encrypt_secret(f"mfa:{admin['id']}", secret), [], 0)
    _multiuser(mfa_enabled=True)
    assert _call("enterprise_auth_local", username="boss", password=ADMIN_PW).get("ok")
    assert _call("enterprise_auth_mfa", user_id=admin["id"], mfa_code=mfa.totp_code(secret))["status"] == 409
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    _call("session_seal", token=tok)
    assert sessions.sealed_session(tok) is None


def test_i15_an_unsealed_session_cannot_replace_roots_copy():
    admin, secret = _enrolled_admin()
    from filament_kit.enterprise import root_mfa
    before = root_mfa.decrypt_all()[admin["id"]]
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    mine = secrets_store.encrypt_secret(f"mfa:{admin['id']}", mfa.generate_totp_secret())
    r = _call("enterprise_mfa_set", tok, user_id=admin["id"], enabled=True, secret_enc=mine, recovery_hashes=[],
              last_step=0)
    assert r.get("ok") is False and r["status"] == 403, r
    assert root_mfa.decrypt_all()[admin["id"]] == before


def test_i15_console_sign_in_with_the_code_leaves_a_sealable_session():
    """The page's MFA step asks the helper too (enterprise_tab.mfa_verify_post), so its session can be sealed."""
    admin, secret = _enrolled_admin()
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE)
    r = c.post("/auth/login", headers=ORIGIN, json={"username": "boss", "password": ADMIN_PW})
    assert r.status_code == 200 and r.json().get("mfa_token"), r.text
    v = c.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": r.json()["mfa_token"],
                                                          "code": mfa.totp_code(secret)})
    assert v.status_code == 200, v.text
    tok = v.cookies.get(sessions.SESSION_COOKIE) or c.cookies.get(sessions.SESSION_COOKIE)
    assert tok
    _call("session_seal", token=tok)            # what create_session asks over the socket
    assert sessions.sealed_session(tok) is not None


# ---------------------------------------------------------------- F-084 seal required


def test_f084_code_and_an_unsealed_session_reach_no_break_glass_op():
    """A's test: fallback off, a session the kit wrote; `trust_revoke_all` with the code answered 200."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    assert policy.setup_code_fallback_effective() is False
    forged, _ = sessions.create_session(admin, kind="browser", auth_method="local")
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
    assert sessions.sealed_session(tok) is not None
    assert _call("session_seals_forget", tok, session_ids=[other]).get("ok") is True      # its own seal
    assert sessions.sealed_session(tok) is None
    tok2 = _sealed("boss", ADMIN_PW)
    assert _call("session_seals_forget", all=True, code=CODE).get("ok") is True
    assert sessions.sealed_session(tok2) is None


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
    assert sessions.sealed_session(b) is None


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
    users.create_user("boss", "administrator", password=ADMIN_PW)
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
    assert r.get("ok") is False and r["status"] == 403 and r["error"] == setup_helper.CONFIRM_CODE, r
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
    users.create_user("boss", "administrator", password=ADMIN_PW)
    rbac.create_role("custom-r", "Custom", sections={"spools": rbac.RO}, functions={})
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    if use == "service_account":
        service_accounts.create_service_account("sa1", "custom-r", owner_id="x")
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


# The reviewed classification of every op (P6). A new op fails here until it is put in one class, in the code and here.
_REVIEWED_CODE_ALWAYS = {"backup_password_set", "backup_password_remove", "backup_open"}
_REVIEWED_SESSION_ENOUGH = {
    "enterprise_get", "enterprise_policy_set", "enterprise_user_op", "enterprise_role_op", "enterprise_secret_set",
    "enterprise_saml_sp_key", "enterprise_mfa_reset", "enterprise_service_account_op", "cert_info",
    "cert_renew_self", "cert_csr", "cert_upload", "cert_ca_bundle", "cert_acme_renew", "module", "apply", "mode",
    "job", "setting", "general", "general_group", "spoolman_url", "port_change", "backup_keep", "backup_list",
    "journal", "report_open", "station_pairing", "reader_usb", "local_intake_token_set",
    "local_intake_token_remove", "session_seals_drop"}
_REVIEWED_CODE_ALWAYS_JOBS = {"backup", "restore"}


def test_p6_every_op_is_in_exactly_one_access_class():
    classes = {
        "no_code": set(setup_helper.NO_CODE_OPS),
        "break_glass": set(setup_helper._BREAK_GLASS_OPS),
        "map": set(setup_helper._ENTERPRISE_OP_PERMS),
        "code_outside_map": set(setup_helper._CODE_OUTSIDE_MAP_OPS),
        "self": set(setup_helper._SELF_OPS),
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
    mapped = set(setup_helper._ENTERPRISE_OP_PERMS)
    assert mapped == _REVIEWED_CODE_ALWAYS | _REVIEWED_SESSION_ENOUGH, sorted(mapped ^ (
        _REVIEWED_CODE_ALWAYS | _REVIEWED_SESSION_ENOUGH))
    assert set(setup_helper._CODE_ALWAYS_OPS) == _REVIEWED_CODE_ALWAYS
    assert set(setup_helper._CODE_ALWAYS_JOBS) == _REVIEWED_CODE_ALWAYS_JOBS


def test_p6_every_job_has_a_permission_class():
    jobs = set(setup_helper.JOBS)
    perms, features = set(setup_helper._JOB_PERMISSIONS), set(setup_helper._FEATURE_JOBS)
    assert not perms & features
    assert jobs == perms | features, sorted(jobs ^ (perms | features))
