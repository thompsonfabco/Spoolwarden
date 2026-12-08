"""Tests for C2 refutation fixes: RG-001 (break-glass toggles), RC-6 narrowing, LOW #1 (ldap_sync), LOW #2 (_pin_summary)."""
from __future__ import annotations

from starlette.applications import Starlette
from starlette.testclient import TestClient

import enterprise_seal
import pytest

from spoolwarden import backup, config, pairing, setup_code, helper as setup_helper, setup_page, trusted
from spoolwarden.helper import ops_backup, server as helper_server
from spoolwarden.enterprise import ldap_auth, policy, rbac, scheduler, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import break_glass

BASE = "https://workshop-hub:8710"
ORIGIN = {"Origin": BASE}
CODE = "13572468"
ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"


@pytest.fixture
def enterprise_env(tmp_path, monkeypatch, pg_store):
    db_xml = config.paths().etc / "enterprise" / "database.xml"
    db_xml_bytes = db_xml.read_bytes() if db_xml.is_file() else None
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    if db_xml_bytes is not None:
        moved = config.paths().etc / "enterprise" / "database.xml"
        moved.parent.mkdir(parents=True, exist_ok=True)
        moved.write_bytes(db_xml_bytes)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(sessions, "_RATE_LIMIT_BUCKETS", {})
    helper_client.set_transport(setup_helper.handle)
    setup_code.write(CODE)
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)


def _multiuser(**extra) -> None:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **extra})
    policy.save_policy(pol)


def _call(op: str, tok: str = "", **fields) -> dict:
    return setup_helper.handle({
        "op": op,
        "client": "loopback",
        **({"enterprise_session": tok} if tok else {}),
        **fields,
    })


def _make_page_and_client(peer: str = "127.0.0.1") -> tuple[setup_page.SetupPage, TestClient]:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    client = TestClient(Starlette(routes=page.routes()), client=(peer, 1234), base_url=BASE)
    return page, client


def _signed_in(c: TestClient, user: dict, **kw) -> TestClient:
    tok, _ = enterprise_seal.mint_test_session(
        users.get_user(user["id"]),
        kind=kw.pop("kind", "browser"),
        auth_method=kw.pop("auth_method", "local"),
        **kw,
    )
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    return c


# ---------------------------------------------------------------- RG-001


def test_rg001_break_glass_refuses_toggles_save_on_helper_and_setup_page(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    break_glass.set_login_off(reason="administrators locked out", actor="pytest")

    _, client = _make_page_and_client()
    r_ov = client.get("/setup/api/enterprise/overview", headers={"X-Setup-Code": CODE})
    assert r_ov.status_code == 200, r_ov.text
    ov_toggles = r_ov.json()["toggles"]
    assert ov_toggles["multiuser_login"] is True and ov_toggles["rbac"] is True
    ov_pol_toggles = r_ov.json()["policy"]["toggles"]
    assert ov_pol_toggles["multiuser_login"] is True and ov_pol_toggles["rbac"] is True

    r_helper = _call(
        "enterprise_policy_set",
        code=CODE,
        toggles={"multiuser_login": False, "rbac": False},
    )
    assert r_helper.get("ok") is False and r_helper["status"] == 400, r_helper

    r_page = client.post(
        "/setup/api/enterprise/toggles",
        headers=ORIGIN,
        json={"toggles": {"multiuser_login": False, "rbac": False}, "code": CODE},
    )
    assert r_page.status_code == 400, r_page.text

    r_unrelated = client.post(
        "/setup/api/enterprise/toggles",
        headers=ORIGIN,
        json={"toggles": {"siem_forwarding": True}, "code": CODE},
    )
    assert r_unrelated.status_code == 200, r_unrelated.text
    assert r_unrelated.json()["toggles"]["siem_forwarding"] is True

    assert break_glass.clear(actor="pytest") is True
    stored = policy.load_policy(apply_break_glass=False)["toggles"]
    assert stored["multiuser_login"] is True and stored["rbac"] is True
    assert stored["siem_forwarding"] is True


# ---------------------------------------------------------------- RC-6 narrowing


def test_rc6_local_browser_builtin_admin_with_code_passes_admin_ops(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    pol = policy.load_policy()
    pol["toggles"]["mfa_require_admins"] = False
    pol["toggles"]["mfa_require_all_local"] = False
    policy.save_policy(pol)
    trusted.set_enabled(True)

    tok, _ = enterprise_seal.mint_test_session(boss, kind="browser", auth_method="local", seal=False)
    assert _call("enterprise_policy_set", tok, code=CODE, sessions={"root_op_max_age_s": 300}).get("ok") is True
    assert _call("enterprise_secret_set", tok, code=CODE, name="ldap_bind_pw", value="bind-secret-1").get("ok") is True
    assert _call("trust_add", tok, code=CODE, name="Desk Browser").get("ok") is True


@pytest.mark.parametrize("auth_method", ["ldap", "saml", "oidc"])
def test_rc6_federated_builtin_admin_with_code_is_refused_403(enterprise_env, auth_method):
    _multiuser()
    pol = policy.load_policy()
    pol["toggles"]["mfa_require_admins"] = False
    pol["toggles"]["mfa_require_all_local"] = False
    pol["toggles"]["admins_local_only"] = False
    policy.save_policy(pol)
    boss = users.create_user("boss", "administrator", source=auth_method, external_id=f"ext_{auth_method}")
    trusted.set_enabled(True)

    tok, _ = enterprise_seal.mint_test_session(boss, kind="browser", auth_method=auth_method, seal=False)
    for op, fields in (
        ("enterprise_policy_set", {"sessions": {"root_op_max_age_s": 300}}),
        ("enterprise_secret_set", {"name": "ldap_bind_pw", "value": "bind-secret-1"}),
        ("trust_add", {"name": "Desk Browser"}),
    ):
        r = _call(op, tok, code=CODE, **fields)
        assert r.get("ok") is False and r["status"] in (401, 403), (auth_method, op, r)


def test_rc6_local_client_builtin_admin_with_code_is_refused_403(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    pol = policy.load_policy()
    pol["toggles"]["mfa_require_admins"] = False
    pol["toggles"]["mfa_require_all_local"] = False
    policy.save_policy(pol)
    trusted.set_enabled(True)

    tok, _ = enterprise_seal.mint_test_session(boss, kind="client", auth_method="local", seal=False)
    for op, fields in (
        ("enterprise_policy_set", {"sessions": {"root_op_max_age_s": 300}}),
        ("enterprise_secret_set", {"name": "ldap_bind_pw", "value": "bind-secret-1"}),
        ("trust_add", {"name": "Desk Browser"}),
    ):
        r = _call(op, tok, code=CODE, **fields)
        assert r.get("ok") is False and r["status"] in (401, 403), (op, r)


# ---------------------------------------------------------------- LOW #1 (ldap_sync delegated caller)


def test_low1_delegated_enterprise_sso_rw_role_can_call_ldap_sync(enterprise_env, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(ldap_sso=True)
    rbac.create_role("ssorw", "SSO RW", sections={}, functions={"enterprise.sso": rbac.RW})
    rbac.create_role("ssoro", "SSO RO", sections={}, functions={"enterprise.sso": rbac.RO})

    pol = policy.load_policy()
    pol["ldap"]["url"] = "ldaps://ldap.example.com"
    pol["ldap"]["default_role"] = "ssoro"
    policy.save_policy(pol)

    sam = users.create_user("sam", "ssorw", password=OPS_PW)
    ron = users.create_user("ron", "ssoro", password=OPS_PW)
    users.create_user(
        "diruser",
        "ssoro",
        source="ldap",
        external_id="ldap:ldap.example.com|uid=diruser,ou=people,dc=example,dc=com",
    )

    enterprise_seal.enrol_totp(sam["id"])
    enterprise_seal.enrol_totp(ron["id"])

    monkeypatch.setattr(scheduler, "_root", lambda: False)
    monkeypatch.setattr(ldap_auth, "sync_user_status", lambda *a, **kw: {"active": True, "groups": []})

    helper_calls: list[tuple[str | None, str | None]] = []
    real_handle = setup_helper.handle

    def _spy_handle(req: dict) -> dict:
        helper_calls.append((req.get("op"), req.get("action")))
        return real_handle(req)

    monkeypatch.setattr(helper_server, "handle", _spy_handle)
    helper_client.set_transport(_spy_handle)

    _, client = _make_page_and_client()

    r_denied = _signed_in(client, ron, mfa_satisfied=True, seal=True).post(
        "/setup/api/enterprise/ldap/sync", headers=ORIGIN, json={}
    )
    assert r_denied.status_code == 403, r_denied.text

    r_unsealed = _signed_in(client, sam, mfa_satisfied=True, seal=False).post(
        "/setup/api/enterprise/ldap/sync", headers=ORIGIN, json={}
    )
    assert r_unsealed.status_code == 401, r_unsealed.text

    helper_calls.clear()
    r_ok = _signed_in(client, sam, mfa_satisfied=True, seal=True).post(
        "/setup/api/enterprise/ldap/sync", headers=ORIGIN, json={}
    )
    assert r_ok.status_code == 200 and r_ok.json().get("ok") is True, r_ok.text
    assert r_ok.json().get("checked") == 1, r_ok.json()
    assert not r_ok.json().get("refused"), r_ok.json()
    assert ("enterprise_ldap_sync_op", "accounts") in helper_calls
    assert ("enterprise_ldap_sync_op", "apply") in helper_calls


def test_ldap_sync_apply_propagates_helper_refused_without_revoking_sessions(enterprise_env, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(ldap_sso=True)
    u = users.create_user(
        "ldap_u",
        "operator",
        source="ldap",
        external_id="ldap:ldap.example.com|uid=ldap_u,ou=people,dc=example,dc=com",
    )
    tok, _ = enterprise_seal.mint_test_session(u, kind="browser", auth_method="ldap")
    assert sessions.validate_session(tok) is not None

    pol = policy.load_policy()

    def _raise_refused(*_a, **_kw):
        raise helper_client.HelperRefused(403, "step_up_required")

    monkeypatch.setattr(scheduler, "_apply_changes", _raise_refused)

    with pytest.raises(helper_client.HelperRefused) as exc_info:
        scheduler.ldap_sync_apply(pol, [(u, None)])
    assert exc_info.value.status == 403
    assert sessions.validate_session(tok) is not None


# ---------------------------------------------------------------- LOW #2 (_pin_summary host_files)


def test_low2_pin_summary_lists_host_files_separately_from_etc_files(enterprise_env, tmp_path):
    (tmp_path / "etc" / "config.json").write_text("{}\n", encoding="utf-8")
    z = backup.create(tmp_path / "out")

    m_verified = backup.verify(z)
    backup.uploaded().parent.mkdir(parents=True, exist_ok=True)
    backup.uploaded().write_bytes(z.read_bytes())
    m_pinned, sha = backup.pin_upload()

    summary_verified = ops_backup._pin_summary(m_verified, sha)
    summary_pinned = ops_backup._pin_summary(m_pinned, sha)

    for summary in (summary_verified, summary_pinned):
        assert "config.json" in summary["etc_files"], summary
        assert "enterprise/database.xml" in summary["host_files"], summary
        assert "enterprise/database.xml" not in summary["etc_files"], summary

    config.save({"placement": {"box_count": 2}, "modules": {"server": True, "enterprise": True}})
    z_ent = backup.create(tmp_path / "out_ent", password="test-backup-pw-1")
    backup.uploaded().parent.mkdir(parents=True, exist_ok=True)
    backup.uploaded().write_bytes(z_ent.read_bytes())
    with pytest.raises(backup.NeedsPassword):
        backup.pin_upload()
    m_ent, sha_ent = backup.unlock_pending("test-backup-pw-1")
    summary_ent = ops_backup._pin_summary(m_ent, sha_ent)
    assert "server" in summary_ent["modules"], summary_ent
    for name in ("cert.pem", "key.pem", "setup_code"):
        assert name in summary_ent["host_files"], (name, summary_ent)
        assert name not in summary_ent["etc_files"], (name, summary_ent)
