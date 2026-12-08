"""Regression tests for C3 enterprise hardening fixes (RH-001..RH-010, RH-017)."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.testclient import TestClient

import enterprise_seal
import pytest

from spoolwarden import backup, config, events, pairing, report, setup_code, helper as setup_helper, setup_page, trusted
from spoolwarden.helper import _jobs as helper_jobs
from spoolwarden.enterprise import policy, rbac, service_accounts, sessions, users
from spoolwarden.enterprise.users import roles_binding as users_rb
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.store import break_glass, errors as store_errors, network_lkg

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
    def _helper(req: dict) -> dict:
        return setup_helper.handle(req)

    def _open_file(req: dict):
        r = setup_helper.handle(req)
        fd = r.pop("fd", None)
        return r, (os.fdopen(fd, "rb") if fd is not None else None)

    _helper.open_file = _open_file
    page = setup_page.SetupPage(helper=_helper, hosts=lambda: {"workshop-hub"})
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


# ---------------------------------------------------------------- RH-001


def test_rh001_unsealed_local_builtin_admin_with_code_succeeds_while_federated_and_client_401(
    enterprise_env, monkeypatch
):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
        admins_local_only=False,
    )
    started: list[str] = []
    from spoolwarden.helper import server as helper_server
    for mod in (helper_jobs, helper_server):
        monkeypatch.setattr(mod, "_start_job", lambda name, why="", checked=False: started.append(name))

    tok_local, _ = enterprise_seal.mint_test_session(boss, kind="browser", auth_method="local", seal=False)
    r_chk = _call("check", tok_local, code=CODE)
    assert r_chk.get("ok") is True and r_chk.get("admin_level") is True, r_chk
    assert _call("enterprise_get", tok_local, code=CODE).get("ok") is True
    assert _call("job", tok_local, code=CODE, name="backup").get("ok") is True
    assert "backup" in started
    assert _call(
        "enterprise_user_op",
        tok_local,
        code=CODE,
        action="create",
        username="viewer_rh1",
        role="viewer",
        password=OPS_PW,
    ).get("ok") is True

    fed = users.create_user("fedadm", "administrator", source="ldap", external_id="ext_fed_rh1")
    tok_fed, _ = enterprise_seal.mint_test_session(fed, kind="browser", auth_method="ldap", seal=False)
    tok_client, _ = enterprise_seal.mint_test_session(boss, kind="client", auth_method="local", seal=False)
    for bad_tok in (tok_fed, tok_client):
        for op, fields in (
            ("check", {}),
            ("enterprise_get", {}),
            ("job", {"name": "backup"}),
            ("enterprise_user_op", {"action": "create", "username": "v_nope", "role": "viewer", "password": OPS_PW}),
        ):
            r = _call(op, bad_tok, code=CODE, **fields)
            assert r.get("ok") is False and r["status"] == 401, (op, r)


def test_rh001_unsealed_local_builtin_admin_hub_gets_return_200_with_counts(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
    )
    _, client = _make_page_and_client()
    _signed_in(client, boss, kind="browser", auth_method="local", seal=False)
    for ep in ("overview", "users", "roles", "certs", "service-accounts"):
        r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": CODE})
        assert r.status_code == 200, (ep, r.text)
        if ep == "overview":
            assert r.json()["counts"]["users"] >= 1, r.json()


def test_rh001_wrong_code_on_state_and_printers_states_does_not_burn_lockout_while_users_propagates_403(
    enterprise_env, pg_role_conn
):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
    )
    _, client = _make_page_and_client()
    _signed_in(client, boss, kind="browser", auth_method="local", seal=False)

    with pg_role_conn("helper_w") as conn:
        grants_before = conn.execute("SELECT count(*) FROM auth.code_grant").fetchone()[0]

    for _ in range(6):
        client.get("/setup/api/state", headers={"X-Setup-Code": "00000000"})
        client.get("/setup/api/printers/states", headers={"X-Setup-Code": "00000000"})

    with pg_role_conn("helper_w") as conn:
        grants_after = conn.execute("SELECT count(*) FROM auth.code_grant").fetchone()[0]
    assert grants_after == grants_before

    r_ok = client.post("/setup/api/code/check", headers=ORIGIN, json={"code": CODE})
    assert r_ok.status_code == 200, r_ok.text

    r_users = client.get("/setup/api/enterprise/users", headers={"X-Setup-Code": "00000000"})
    assert r_users.status_code == 403, r_users.text
    assert "tries_left" in r_users.json(), r_users.json()


def test_rh001_sealed_delegated_sso_ro_and_unsealed_boss_report_download(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
    )
    rbac.create_role("secops", "SecOps", sections={}, functions={"enterprise.sso": rbac.RO})
    sec = users.create_user("sec_rh1", "secops", password=OPS_PW)
    enterprise_seal.enrol_totp(sec["id"])

    _, client = _make_page_and_client()
    _signed_in(client, sec, kind="browser", auth_method="local", mfa_satisfied=True, seal=True)
    r_sso = client.get("/setup/api/enterprise/sso", headers={"X-Setup-Code": CODE})
    assert r_sso.status_code == 200, r_sso.text

    _signed_in(client, boss, kind="browser", auth_method="local", seal=False)
    r_dl = client.get("/setup/api/report/download", headers={"X-Setup-Code": CODE})
    assert r_dl.status_code == 404, r_dl.text


# ---------------------------------------------------------------- RH-002


def test_rh002_delegated_users_rw_cannot_clear_must_change_password(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    rbac.create_role(
        "usrrw",
        "Users RW",
        sections=dict(rbac.get_role("viewer")["sections"]),
        functions={**rbac.BUILTIN_ROLES["viewer"]["functions"], "enterprise.users": rbac.RW},
    )
    mgr = users.create_user("mgr", "usrrw", password=OPS_PW)
    enterprise_seal.enrol_totp(mgr["id"])
    tok, _ = enterprise_seal.mint_test_session(
        users.get_user(mgr["id"]), kind="browser", auth_method="local", mfa_satisfied=True, seal=True
    )

    r_create = _call(
        "enterprise_user_op",
        tok,
        code=CODE,
        action="create",
        username="bob_rh2",
        role="viewer",
        password=OPS_PW,
    )
    assert r_create.get("ok") is True, r_create
    bob = r_create["user"]
    assert bob["must_change_password"] is True

    r_clear = _call(
        "enterprise_user_op",
        tok,
        code=CODE,
        action="update",
        user_id=bob["id"],
        must_change_password=False,
    )
    assert r_clear.get("ok") is False and r_clear["status"] == 403, r_clear
    assert users.get_user(bob["id"])["must_change_password"] is True

    r_pw = _call(
        "enterprise_user_op",
        tok,
        code=CODE,
        action="set_password",
        user_id=bob["id"],
        password="New-ops-pass-8821!",
    )
    assert r_pw.get("ok") is True, r_pw
    assert users.get_user(bob["id"])["must_change_password"] is True


# ---------------------------------------------------------------- RH-003 & RH-017


def test_rh003_rh017_break_glass_hub_routes_preserve_lockout_and_overview_survives_pg_down(
    enterprise_env, monkeypatch
):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    break_glass.set_login_off(reason="administrators locked out", actor="pytest")

    _, client = _make_page_and_client()
    r_bad = client.post("/setup/api/code/check", headers=ORIGIN, json={"code": "00000000"})
    assert r_bad.status_code == 403
    tries_before = r_bad.json()["tries_left"]

    for ep in ("overview", "users", "roles", "certs", "service-accounts"):
        r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": CODE})
        assert r.status_code == 200, (ep, r.text)

    r_bad2 = client.post("/setup/api/code/check", headers=ORIGIN, json={"code": "00000000"})
    assert r_bad2.status_code == 403
    assert r_bad2.json()["tries_left"] == tries_before - 1

    r_ok = client.post("/setup/api/code/check", headers=ORIGIN, json={"code": CODE})
    assert r_ok.status_code == 200, r_ok.text

    monkeypatch.setattr(policy, "load_policy", lambda *a, **kw: (_ for _ in ()).throw(store_errors.StoreUnavailable("pg down")))
    monkeypatch.setattr(policy, "get_toggles", lambda *a, **kw: (_ for _ in ()).throw(store_errors.StoreUnavailable("pg down")))
    r_ov = client.get("/setup/api/enterprise/overview", headers={"X-Setup-Code": CODE})
    assert r_ov.status_code == 200, r_ov.text
    ov = r_ov.json()
    assert ov["db_unavailable"] is True
    assert ov["database"]["break_glass"] is True


# ---------------------------------------------------------------- RH-004


def test_rh004_restore_upload_and_password_include_etc_files_and_host_files(enterprise_env, tmp_path):
    (tmp_path / "etc" / "config.json").write_text("{}\n", encoding="utf-8")
    z_plain = backup.create(tmp_path / "out_plain")

    config.save({"placement": {"box_count": 2}, "modules": {"server": True, "enterprise": True}})
    z_enc = backup.create(tmp_path / "out_enc", password="test-backup-pw-1")

    _, client = _make_page_and_client()
    r_up = client.post(
        "/setup/api/restore/upload",
        headers={**ORIGIN, "X-Setup-Code": CODE},
        content=z_plain.read_bytes(),
    )
    assert r_up.status_code == 200, r_up.text
    d_up = r_up.json()
    assert "config.json" in d_up["etc_files"], d_up
    assert "enterprise/database.xml" in d_up["host_files"], d_up

    r_up_enc = client.post(
        "/setup/api/restore/upload",
        headers={**ORIGIN, "X-Setup-Code": CODE},
        content=z_enc.read_bytes(),
    )
    assert r_up_enc.status_code == 200 and r_up_enc.json().get("needs_password") is True, r_up_enc.text

    r_pw = client.post(
        "/setup/api/restore/password",
        headers=ORIGIN,
        json={"code": CODE, "password": "test-backup-pw-1"},
    )
    assert r_pw.status_code == 200, r_pw.text
    d_pw = r_pw.json()
    assert "etc_files" in d_pw and "host_files" in d_pw, d_pw
    for name in ("cert.pem", "key.pem", "setup_code"):
        assert name in d_pw["host_files"], (name, d_pw)

    js_path = Path(__file__).resolve().parents[1] / "spoolwarden" / "setup_static" / "setup_backup.js"
    js_text = js_path.read_text(encoding="utf-8")
    assert "s.etc_files" in js_text and "s.host_files" in js_text


# ---------------------------------------------------------------- RH-005


def test_rh005_check_admin_sign_in_keeps_condition_raised_during_break_glass(enterprise_env, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(local_accounts=False, setup_code_fallback=False)
    break_glass.set_login_off(reason="locked out", actor="pytest")
    monkeypatch.setattr(users_rb, "_require_root", lambda *_a, **_kw: None)

    assert users.check_admin_sign_in("maintenance") is True
    assert users.admin_sign_in_condition_raised() is True


# ---------------------------------------------------------------- RH-006


def test_rh006_signin_begin_off_allowlist_admin_reserves_attempt_row(enterprise_env, pg_role_conn):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.0.0.0/8"]
    policy.save_policy(pol)

    ctx = signin.ClientContext(kind="browser", surface="hub", client_type="browser", client_ip="192.0.2.99")
    out_admin = signin.begin("password", {"username": "boss", "password": ADMIN_PW}, ctx)
    out_unk = signin.begin("password", {"username": "nobody_rh6", "password": ADMIN_PW}, ctx)
    assert out_admin.http_status == 401 and out_admin.error_code == "invalid_credentials"
    assert out_unk.http_status == 401 and out_unk.error_code == "invalid_credentials"

    with pg_role_conn("helper_w") as conn:
        keys = {r[0] for r in conn.execute("SELECT DISTINCT key FROM auth.attempt").fetchall()}
    assert len(keys) >= 2, keys


# ---------------------------------------------------------------- RH-007


def test_rh007_delegated_allrw_creates_custom_admin_role_and_user_and_toggles_delegated_max_days(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    all_sections = {s: rbac.RW for s in rbac.SECTIONS}
    rbac.create_role("allrw", "All RW", all_sections, {})
    mgr = users.create_user("mgr", "allrw", password=OPS_PW)
    enterprise_seal.enrol_totp(mgr["id"])
    enterprise_seal.enrol_totp(boss["id"])

    _, client = _make_page_and_client()
    _signed_in(client, mgr, mfa_satisfied=True, seal=True)

    r_role = client.post(
        "/setup/api/enterprise/roles",
        headers=ORIGIN,
        json={"id": "customadm", "name": "Custom Admin", "sections": {"system": "RW"}},
    )
    assert r_role.status_code == 200, r_role.text
    assert rbac.is_admin_role("customadm")

    r_user = client.post(
        "/setup/api/enterprise/users",
        headers=ORIGIN,
        json={"username": "u_custom_adm", "role": "customadm", "password": OPS_PW},
    )
    assert r_user.status_code == 200, r_user.text

    _signed_in(client, boss, mfa_satisfied=True, seal=True)
    r_tog = client.post(
        "/setup/api/enterprise/toggles",
        headers=ORIGIN,
        json={"code": CODE, "service_accounts": {"delegated_max_days": 30}},
    )
    assert r_tog.status_code == 200, r_tog.text
    assert policy.load_policy()["service_accounts"]["delegated_max_days"] == 30


# ---------------------------------------------------------------- RH-008


def test_rh008_service_account_create_code_only_refused_during_break_glass(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    break_glass.set_login_off(reason="locked out", actor="pytest")

    r = _call("enterprise_service_account_op", code=CODE, action="create", name="ci-bot", role="viewer")
    assert r.get("ok") is False and r["status"] in (400, 401), r
    assert service_accounts.list_service_accounts() == []


# ---------------------------------------------------------------- RH-009


def test_rh009_setup_css_503_on_store_unavailable_and_proxy_cache_invalidated_on_break_glass(
    enterprise_env, monkeypatch
):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    monkeypatch.setitem(setup_page._proxy_cache, "until", 0.0)
    monkeypatch.setitem(setup_page._proxy_cache, "gen", -1)
    monkeypatch.setitem(setup_page._proxy_cache, "glass", False)
    monkeypatch.setitem(setup_page._proxy_cache, "nets", None)
    monkeypatch.setitem(setup_page._proxy_cache, "last", None)

    monkeypatch.setattr(policy, "load_policy", lambda *a, **kw: (_ for _ in ()).throw(store_errors.StoreUnavailable("pg down")))
    monkeypatch.setattr(network_lkg, "fallback", lambda: (_ for _ in ()).throw(store_errors.StoreUnavailable("no lkg")))

    _, client = _make_page_and_client()
    assert client.get("/setup/setup.css").status_code == 503
    assert client.get("/setup").status_code == 503

    break_glass.set_login_off(reason="pg down", actor="pytest")
    assert client.get("/setup").status_code == 200

    break_glass.clear(actor="pytest")
    assert client.get("/setup").status_code == 503


# ---------------------------------------------------------------- RH-010


def test_rh010_pg_event_store_read_stops_at_read_rows_max(enterprise_env, monkeypatch, pg_store):
    from spoolwarden.enterprise.store import get as get_store

    monkeypatch.setattr(events.PgEventStore, "_open_write", staticmethod(lambda _st: get_store("helper").write.helper()))
    st = events.PgEventStore()
    total = events.READ_ROWS_MAX + 50
    st.write_many([
        {
            "kind": "hub.started",
            "subject": {"type": "hub", "id": f"u{i}"},
            "actor": {"type": "hub", "id": "test"},
            "data": {"version": f"1.0.{i}"},
        }
        for i in range(total)
    ])

    scanned_rows: list[int] = []
    real_events_after = st._events_after

    def _spy_events_after(*args, **kwargs):
        scanned_rows.append(kwargs.get("rows"))
        return real_events_after(*args, **kwargs)

    monkeypatch.setattr(st, "_events_after", _spy_events_after)

    res_kind = st.read(kinds=("nonmatch",), limit=5)
    assert res_kind["events"] == []
    assert res_kind["next"] <= events.READ_ROWS_MAX
    assert scanned_rows[-1] == events.READ_ROWS_MAX

    res_since = st.read(since_at="2099-01-01T00:00:00Z", limit=5)
    assert res_since["events"] == []
    assert res_since["next"] <= events.READ_ROWS_MAX
    assert scanned_rows[-1] == events.READ_ROWS_MAX


# ---------------------------------------------------------------- RI-001


def test_ri001_federated_and_client_admin_overview_and_sealed_code_not_burned(enterprise_env, pg_role_conn):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    enterprise_seal.enrol_totp(boss["id"])
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
        admins_local_only=False,
    )
    _, client = _make_page_and_client()
    report.collect(cfg={"modules": {}}, journal_fn=lambda u, n: [])

    for auth_method in ("oidc", "ldap"):
        fed = users.create_user(f"fed_{auth_method}", "administrator", source=auth_method, external_id=f"ext_{auth_method}")
        _signed_in(client, fed, kind="browser", auth_method=auth_method, seal=False)
        for ep in ("overview", "sso", "siem", "network", "activity", "sessions"):
            r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": CODE})
            assert r.status_code == 200, (auth_method, ep, r.text)

    _signed_in(client, boss, kind="client", auth_method="local", mfa_satisfied=True, seal=False)
    for ep in ("overview", "sso", "siem", "network", "activity", "sessions"):
        r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": CODE})
        assert r.status_code == 200, ("client", ep, r.text)

    with pg_role_conn("helper_w") as conn:
        grants_before = conn.execute("SELECT count(*) FROM auth.code_grant").fetchone()[0]
    with pg_role_conn("sw_owner") as conn:
        used_before = conn.execute(
            "SELECT count(*) FROM audit.event WHERE kind = 'auth.setup_code_used'"
        ).fetchone()[0]

    _signed_in(client, boss, kind="browser", auth_method="local", mfa_satisfied=True, seal=True)
    for code_hdr in (CODE, "00000000"):
        for ep in ("users", "sso"):
            r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": code_hdr})
            assert r.status_code == 200, (code_hdr, ep, r.text)
        r_rep = client.get("/setup/api/report/download", headers={"X-Setup-Code": code_hdr})
        assert r_rep.status_code == 200, (code_hdr, "report/download", r_rep.text)

    with pg_role_conn("helper_w") as conn:
        grants_after = conn.execute("SELECT count(*) FROM auth.code_grant").fetchone()[0]
    with pg_role_conn("sw_owner") as conn:
        used_after = conn.execute(
            "SELECT count(*) FROM audit.event WHERE kind = 'auth.setup_code_used'"
        ).fetchone()[0]
    assert grants_after == grants_before
    assert used_after == used_before

    boss_nomfa = users.create_user("boss_nomfa", "administrator", password=ADMIN_PW)
    _signed_in(client, boss_nomfa, kind="browser", auth_method="local", seal=False)
    r_rc6 = client.get("/setup/api/enterprise/users", headers={"X-Setup-Code": CODE})
    assert r_rc6.status_code == 200, r_rc6.text
    with pg_role_conn("sw_owner") as conn:
        used_rc6 = conn.execute(
            "SELECT count(*) FROM audit.event WHERE kind = 'auth.setup_code_used'"
        ).fetchone()[0]
    assert used_rc6 - used_before == 1


# ---------------------------------------------------------------- RI-002


@pytest.mark.parametrize("mode", ["non_multiuser", "break_glass"])
def test_ri002_state_and_users_wrong_code_propagate_403_and_429(enterprise_env, mode):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    if mode == "break_glass":
        _multiuser()
        break_glass.set_login_off(reason="locked out", actor="pytest")
    else:
        pol = policy.load_policy()
        pol["toggles"]["multiuser_login"] = False
        policy.save_policy(pol)

    _, client = _make_page_and_client()
    r_state_none = client.get("/setup/api/state")
    assert r_state_none.status_code == 200, r_state_none.text
    assert r_state_none.json().get("printers_redacted") is True, r_state_none.json()

    for _ in range(6):
        r_s = client.get("/setup/api/state", headers={"X-Setup-Code": "00000000"})
        assert r_s.status_code == 200, r_s.text
        assert r_s.json().get("printers_redacted") is True, r_s.json()
        r_p = client.get("/setup/api/printers/states", headers={"X-Setup-Code": "00000000"})
        assert r_p.status_code == 200, r_p.text
        assert r_p.json().get("printers_redacted") is True, r_p.json()

    r_chk = client.post("/setup/api/code/check", headers=ORIGIN, json={"code": CODE})
    assert r_chk.status_code == 200, r_chk.text

    r_state_ok = client.post("/setup/api/state", headers=ORIGIN, json={"code": CODE})
    assert r_state_ok.status_code == 200, r_state_ok.text
    assert r_state_ok.json().get("printers_redacted") is False, r_state_ok.json()

    r_printers_ok = client.post("/setup/api/printers/states", headers=ORIGIN, json={"code": CODE})
    assert r_printers_ok.status_code == 200, r_printers_ok.text
    assert r_printers_ok.json().get("printers_redacted") is False, r_printers_ok.json()

    r_act_bad = client.get("/setup/api/activity", headers={"X-Setup-Code": "00000000"})
    assert r_act_bad.status_code == 403, r_act_bad.text
    assert r_act_bad.json().get("field") == "code", r_act_bad.json()
    assert "tries_left" in r_act_bad.json(), r_act_bad.json()

    seen_tries = [r_act_bad.json()["tries_left"]]
    locked_out = False
    for ep in ("/setup/api/enterprise/users", "/setup/api/activity") * 5:
        r_bad = client.get(ep, headers={"X-Setup-Code": "00000000"})
        if r_bad.status_code == 429:
            assert "retry_at" in r_bad.json(), r_bad.json()
            locked_out = True
            break
        assert r_bad.status_code == 403, (ep, r_bad.text)
        assert r_bad.json().get("field") == "code", (ep, r_bad.json())
        assert "tries_left" in r_bad.json(), (ep, r_bad.json())
        assert r_bad.json()["tries_left"] < seen_tries[-1], (seen_tries, r_bad.json())
        seen_tries.append(r_bad.json()["tries_left"])
    assert locked_out and len(seen_tries) >= 2, seen_tries


def test_ri002_trust_endpoint_returns_false_when_multiuser_login_enabled(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    added = trusted.add("trusted-box", "127.0.0.1")
    assert added is not None
    _, tok = added

    _, client = _make_page_and_client()
    _signed_in(client, boss, kind="browser", auth_method="local", seal=True)
    r = client.get("/setup/api/trust", cookies={trusted.COOKIE: tok})
    assert r.status_code == 200, r.text
    assert r.json()["trusted"] is False, r.json()


def test_ri002_unsealed_rc6_overview_without_and_with_wrong_code(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
    )
    _, client = _make_page_and_client()
    _signed_in(client, boss, kind="browser", auth_method="local", seal=False)

    r_no_code = client.get("/setup/api/enterprise/overview")
    assert r_no_code.status_code == 200, r_no_code.text
    assert r_no_code.json().get("counts_locked") is True, r_no_code.json()

    r_bad = client.get("/setup/api/enterprise/overview", headers={"X-Setup-Code": "00000000"})
    assert r_bad.status_code == 403, r_bad.text
    assert "tries_left" in r_bad.json(), r_bad.json()


# ---------------------------------------------------------------- RI-003


def test_ri003_2fa_enrolled_unsealed_local_admin_with_code_gets_401_even_when_mfa_off(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    enterprise_seal.enrol_totp(boss["id"])
    _multiuser(
        mfa_require_admins=False,
        mfa_require_all_local=False,
        setup_code_fallback=False,
    )
    tok, _ = enterprise_seal.mint_test_session(
        users.get_user(boss["id"]), kind="browser", auth_method="local", mfa_satisfied=True, seal=False
    )
    r = _call("enterprise_get", tok, code=CODE)
    assert r.get("ok") is False and r["status"] == 401, r


# ---------------------------------------------------------------- RI-004


def test_ri004_since_at_subsecond_precision_and_newest_wait_returns_promptly(enterprise_env, monkeypatch):
    from spoolwarden.enterprise.store import get as get_store
    from spoolwarden.enterprise.store.repos import events as events_repo

    monkeypatch.setattr(events.PgEventStore, "_open_write", staticmethod(lambda _st: get_store("helper").write.helper()))
    with get_store("helper").write.helper() as tx:
        h0 = events_repo.append_via_api(
            tx,
            at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
            kind="hub.started",
            severity="info",
            subject=("hub", "h0", "Hub"),
            actor=("hub", "test", "Test"),
            data={"version": "1.0.0"},
        )
        h1 = events_repo.append_via_api(
            tx,
            at=datetime(2026, 12, 1, 10, 0, 0, 200000, tzinfo=timezone.utc),
            kind="hub.started",
            severity="info",
            subject=("hub", "h1", "Hub"),
            actor=("hub", "test", "Test"),
            data={"version": "1.0.1"},
        )
        h2 = events_repo.append_via_api(
            tx,
            at=datetime(2026, 12, 1, 10, 0, 1, tzinfo=timezone.utc),
            kind="hub.started",
            severity="info",
            subject=("hub", "h2", "Hub"),
            actor=("hub", "test", "Test"),
            data={"version": "1.0.2"},
        )

    st = events.PgEventStore()
    r1 = st.read(since_at="2026-12-01T10:00:00Z", limit=10)
    ids1 = {e["id"] for e in r1["events"]}
    assert h1 in ids1 and h2 in ids1, ids1

    r2 = st.read(since_at="2026-12-01T10:00:00.500000Z", limit=10)
    ids2 = {e["id"] for e in r2["events"]}
    assert h0 not in ids2 and h1 not in ids2 and h2 in ids2, ids2

    total = events.READ_ROWS_MAX + 50
    st.write_many([
        {
            "kind": "hub.started",
            "subject": {"type": "hub", "id": f"n{i}"},
            "actor": {"type": "hub", "id": "test"},
            "data": {"version": f"2.0.{i}"},
        }
        for i in range(total)
    ])
    top = st.last_id()
    t0 = time.monotonic()
    r_wait = st.read(kinds=("nonmatch",), newest=5, wait=1.5)
    elapsed = time.monotonic() - t0
    assert r_wait["events"] == []
    assert r_wait["next"] == top
    assert elapsed < 0.8, elapsed


# ---------------------------------------------------------------- RI-005


def test_ri005_signin_begin_off_allowlist_invokes_helper_factor_verify(enterprise_env, pg_role_conn, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.0.0.0/8"]
    policy.save_policy(pol)

    calls: list[tuple[str, dict]] = []
    real_call = helper_client.call

    def _spy_call(op: str, *args, **kwargs):
        req = dict(args[0]) if args and isinstance(args[0], dict) else {}
        calls.append((op, req))
        return real_call(op, *args, **kwargs)

    monkeypatch.setattr(helper_client, "call", _spy_call)

    ctx = signin.ClientContext(kind="browser", surface="hub", client_type="browser", client_ip="192.0.2.99")
    out_unk = signin.begin("password", {"username": "nobody_ri5", "password": ADMIN_PW}, ctx)
    unk_calls = list(calls)
    calls.clear()

    with pg_role_conn("sw_owner") as conn:
        helper_attempts_before = conn.execute("SELECT count(*) FROM identity.helper_attempt").fetchone()[0]
        signin_proofs_before = conn.execute("SELECT count(*) FROM auth.signin_proof").fetchone()[0]

    out_adm = signin.begin("password", {"username": "boss", "password": ADMIN_PW}, ctx)
    adm_ok_calls = list(calls)
    calls.clear()
    out_adm_bad = signin.begin("password", {"username": "boss", "password": "wrong-password"}, ctx)
    adm_bad_calls = list(calls)

    assert out_unk.http_status == 401 and out_unk.error_code == "invalid_credentials"
    assert out_adm.http_status == 401 and out_adm.error_code == "invalid_credentials"
    assert out_adm_bad.http_status == 401 and out_adm_bad.error_code == "invalid_credentials"
    assert any(op == "enterprise_factor_verify" for op, _ in unk_calls)
    for label, call_list in (("admin_ok", adm_ok_calls), ("admin_bad", adm_bad_calls)):
        verify_reqs = [req for op, req in call_list if op == "enterprise_factor_verify"]
        assert verify_reqs, (label, call_list)
        for req in verify_reqs:
            assert "user_id" not in req, (label, req)
            assert req.get("username") == "__admin_ip_denied_dummy__", (label, req)

    with pg_role_conn("sw_owner") as conn:
        helper_attempts_after = conn.execute("SELECT count(*) FROM identity.helper_attempt").fetchone()[0]
        signin_proofs_after = conn.execute("SELECT count(*) FROM auth.signin_proof").fetchone()[0]
    assert helper_attempts_after == helper_attempts_before
    assert signin_proofs_after == signin_proofs_before

    calls.clear()
    out_empty = signin.begin("password", {"username": "boss", "password": ""}, ctx)
    assert out_empty.http_status == 401 and out_empty.error_code == "invalid_credentials"
    assert not any(op == "enterprise_factor_verify" for op, _ in calls), calls

    pend_out = signin.begin("password", {"init_only": True}, ctx)
    assert pend_out.state == "CHALLENGE" and pend_out.pending_ref
    calls.clear()
    out_cont_empty = signin.continue_step(
        pend_out.pending_ref, "password", {"username": "boss", "password": ""}, ctx
    )
    assert out_cont_empty.http_status == 401 and out_cont_empty.error_code == "invalid_credentials"
    assert not any(op == "enterprise_factor_verify" for op, _ in calls), calls

    out_cont_init = signin.continue_step(pend_out.pending_ref, "password", {"init_only": True}, ctx)
    assert out_cont_init.state == "CHALLENGE"
    assert not any(op == "enterprise_factor_verify" for op, _ in calls), calls

    from spoolwarden.enterprise import ldap_auth

    pol = policy.load_policy()
    pol["toggles"].update({"ldap_sso": True, "admins_local_only": False})
    pol["ldap"] = {
        "url": "ldaps://ldap.example.test:636",
        "base_dn": "dc=example,dc=test",
        "bind_dn": "cn=svc,dc=example,dc=test",
    }
    policy.save_policy(pol)
    users.create_user("fed_ldap", "administrator", source="ldap", external_id="ext_ldap")

    monkeypatch.setattr(ldap_auth, "get_ldap_secrets", lambda: ("", ""))
    monkeypatch.setattr(ldap_auth, "resolve_subject", lambda *a, **kw: None)

    ldap_binds: list[tuple[str, str]] = []

    class _FakeLdapConn:
        def __init__(self):
            self.entries = []
            self.result = {"result": 0}

        def search(self, **kwargs):
            flt = kwargs.get("search_filter", "")
            if "__admin_ip_denied_dummy__" in flt:
                self.entries = []
            elif "fed_ldap" in flt:
                self.entries = [SimpleNamespace(entry_dn="uid=fed_ldap,ou=people,dc=example,dc=com")]
            else:
                self.entries = []
            return True

        def unbind(self):
            return True

    def _spy_open_connection(ldap3, server, use_ssl, starttls, bind_dn="", bind_pw="", *, allow_insecure=False):
        ldap_binds.append((bind_dn, bind_pw))
        return _FakeLdapConn()

    monkeypatch.setattr(ldap_auth, "_open_connection", _spy_open_connection)
    with pg_role_conn("sw_owner") as conn:
        display_before = conn.execute(
            "SELECT display_name FROM identity.app_user WHERE username = %s",
            ("fed_ldap",),
        ).fetchone()[0]
        attempts_before = conn.execute("SELECT count(*) FROM auth.attempt WHERE key LIKE 'dn:%'").fetchone()[0]

    out_ldap_unk = signin.begin("ldap", {"username": "nobody_ldap_ri5", "password": "wrong-password"}, ctx)
    assert out_ldap_unk.http_status == 401 and out_ldap_unk.error_code == "invalid_credentials"
    assert len(ldap_binds) == 1 and ldap_binds[0][0] == "cn=svc,dc=example,dc=test", ldap_binds
    ldap_binds.clear()

    out_ldap = signin.begin("ldap", {"username": "fed_ldap", "password": "wrong-password"}, ctx)
    assert out_ldap.http_status == 401 and out_ldap.error_code == "invalid_credentials"
    assert len(ldap_binds) == 1 and ldap_binds[0][0] == "cn=svc,dc=example,dc=test", ldap_binds
    assert not any("fed_ldap" in dn for dn, _ in ldap_binds), ldap_binds
    ldap_binds.clear()

    out_ldap_cont = signin.continue_step(
        pend_out.pending_ref, "ldap", {"username": "fed_ldap", "password": "wrong-password"}, ctx
    )
    assert out_ldap_cont.http_status == 401 and out_ldap_cont.error_code == "invalid_credentials"
    assert len(ldap_binds) == 1 and ldap_binds[0][0] == "cn=svc,dc=example,dc=test", ldap_binds
    assert not any("fed_ldap" in dn for dn, _ in ldap_binds), ldap_binds
    ldap_binds.clear()

    out_ldap_empty = signin.begin("ldap", {"username": "fed_ldap", "password": ""}, ctx)
    assert out_ldap_empty.http_status == 401 and out_ldap_empty.error_code == "invalid_credentials"
    assert ldap_binds == [], ldap_binds

    out_ldap_cont_empty = signin.continue_step(
        pend_out.pending_ref, "ldap", {"username": "fed_ldap", "password": ""}, ctx
    )
    assert out_ldap_cont_empty.http_status == 401 and out_ldap_cont_empty.error_code == "invalid_credentials"
    assert ldap_binds == [], ldap_binds

    with pg_role_conn("sw_owner") as conn:
        display_after = conn.execute(
            "SELECT display_name FROM identity.app_user WHERE username = %s",
            ("fed_ldap",),
        ).fetchone()[0]
        attempts_after = conn.execute("SELECT count(*) FROM auth.attempt WHERE key LIKE 'dn:%'").fetchone()[0]
    assert display_after == display_before
    assert attempts_after == attempts_before


# ---------------------------------------------------------------- RI-006


def test_ri006_pg_event_store_read_prefix_kind_stops_at_read_rows_max(enterprise_env, monkeypatch):
    from spoolwarden import audit_read, health
    from spoolwarden.enterprise.store import get as get_store

    monkeypatch.setattr(events.PgEventStore, "_open_write", staticmethod(lambda _st: get_store("helper").write.helper()))
    st = events.PgEventStore()
    total = events.READ_ROWS_MAX + 50
    st.write_many([
        {
            "kind": "hub.started",
            "subject": {"type": "hub", "id": f"p{i}"},
            "actor": {"type": "hub", "id": "test"},
            "data": {"version": f"3.0.{i}"},
        }
        for i in range(total)
    ])

    scanned_rows: list[int] = []
    real_events_after = st._events_after

    def _spy_events_after(*args, **kwargs):
        scanned_rows.append(kwargs.get("rows"))
        return real_events_after(*args, **kwargs)

    monkeypatch.setattr(st, "_events_after", _spy_events_after)

    res = st.read(kinds=("bogus.",), limit=5)
    assert res["events"] == []
    assert res["next"] <= events.READ_ROWS_MAX
    assert scanned_rows == [events.READ_ROWS_MAX]

    t0 = time.monotonic()
    res_wait = st.read(kinds=("bogus.",), limit=5, wait=1.5)
    assert time.monotonic() - t0 < 1.0
    assert res_wait["next"] <= events.READ_ROWS_MAX

    monkeypatch.setattr(st, "_events_after", real_events_after)

    st.write("check.failed", {"type": "hub"}, {"type": "hub"}, {"text": "Spoolman is down"}, key="spoolman_ri6")
    st.write("check.ok", {"type": "hub"}, {"type": "hub"}, {"text": "Spoolman is ok"}, key="spoolman_ri6")

    mixed_batch = (
        [
            {
                "kind": "backup.finished",
                "subject": {"type": "hub", "id": f"m_bak_early_{i}"},
                "actor": {"type": "hub", "id": "test"},
                "data": {"file": "b.zip", "bytes": 1024},
            }
            for i in range(5)
        ]
        + [
            {
                "kind": "settings.changed",
                "subject": {"type": "hub", "id": f"m_set_{i}"},
                "actor": {"type": "hub", "id": "test"},
                "data": {"group": "general", "names": ["k"]},
            }
            for i in range(252)
        ]
        + [
            {
                "kind": "hub.started",
                "subject": {"type": "hub", "id": f"m_hub_{i}"},
                "actor": {"type": "hub", "id": "test"},
                "data": {"version": f"4.0.{i}"},
            }
            for i in range(1120)
        ]
        + [
            {
                "kind": "backup.finished",
                "subject": {"type": "hub", "id": f"m_bak2_{i}"},
                "actor": {"type": "hub", "id": "test"},
                "data": {"file": "b.zip", "bytes": 1024},
            }
            for i in range(253)
        ]
    )
    st.write_many(mixed_batch)

    r_bak = st.read(since=0, limit=1000, kinds=("backup.",))
    early_subjects = {f"m_bak_early_{i}" for i in range(5)}
    got_subjects = {e["subject"]["id"] for e in r_bak["events"]}
    assert early_subjects <= got_subjects, (early_subjects - got_subjects, len(r_bak["events"]))
    assert len(r_bak["events"]) >= 258, len(r_bak["events"])
    assert all(e["kind"].startswith("backup.") for e in r_bak["events"])

    audit_ok = audit_read.decide(None, unlocked=True)
    r_set = st.read(since=0, newest=10, kinds=("settings.",), audit=audit_ok)
    assert len(r_set["events"]) == 10, len(r_set["events"])
    assert all(e["kind"].startswith("settings.") for e in r_set["events"])

    st.write(
        "auth.login",
        {"type": "hub", "id": "u_ri6"},
        {"type": "user", "id": "u_ri6"},
        {"method": "code", "ip": "127.0.0.1", "surface": "hub"},
    )
    st.write(
        "auth.login_failed",
        {"type": "hub", "id": "u_ri6"},
        {"type": "user", "id": "u_ri6"},
        {"username": "u_ri6", "method": "code", "ip": "127.0.0.1", "reason": "bad_code"},
    )
    r_auth = st.read(since=0, kinds=("auth.login",), audit=audit_ok)
    assert {e["kind"] for e in r_auth["events"]} == {"auth.login", "auth.login_failed"}, r_auth["events"]
    r_auth_newest = st.read(since=0, newest=10, kinds=("auth.login",), audit=audit_ok)
    assert {e["kind"] for e in r_auth_newest["events"]} == {"auth.login", "auth.login_failed"}, r_auth_newest["events"]

    evs = st.all_events(audit=audit_ok)
    assert len(evs) >= 2100, len(evs)
    ids = [e["id"] for e in evs]
    assert ids == sorted(ids)

    hv = health.health_view(30, store=st)
    matching_checks = [c for c in hv["checks"] if c["key"] == "spoolman_ri6"]
    assert matching_checks and matching_checks[0]["spans"], hv["checks"]


# ---------------------------------------------------------------- RJ-005


def test_rj005_http_events_since_at_preserves_subseconds(enterprise_env, monkeypatch):
    from spoolwarden import alerts_api
    from spoolwarden.enterprise.store import get as get_store
    from spoolwarden.enterprise.store.repos import events as events_repo

    monkeypatch.setattr(events.PgEventStore, "_open_write", staticmethod(lambda _st: get_store("helper").write.helper()))
    with get_store("helper").write.helper() as tx:
        h0 = events_repo.append_via_api(
            tx,
            at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
            kind="hub.started",
            severity="info",
            subject=("hub", "rj0", "Hub"),
            actor=("hub", "test", "Test"),
            data={"version": "1.0.0"},
        )
        h1 = events_repo.append_via_api(
            tx,
            at=datetime(2026, 12, 1, 10, 0, 0, 200000, tzinfo=timezone.utc),
            kind="hub.started",
            severity="info",
            subject=("hub", "rj1", "Hub"),
            actor=("hub", "test", "Test"),
            data={"version": "1.0.1"},
        )
        h2 = events_repo.append_via_api(
            tx,
            at=datetime(2026, 12, 1, 10, 0, 0, 800000, tzinfo=timezone.utc),
            kind="hub.started",
            severity="info",
            subject=("hub", "rj2", "Hub"),
            actor=("hub", "test", "Test"),
            data={"version": "1.0.2"},
        )

    assert alerts_api.parse_time("2026-12-01T10:00:00.500000Z") == "2026-12-01T10:00:00.500000Z"

    _, client = _make_page_and_client()
    r = client.get(
        "/setup/api/events",
        params={"since_at": "2026-12-01T10:00:00.500000Z"},
        headers={"X-Setup-Code": CODE},
    )
    assert r.status_code == 200, r.text
    ids = [e["id"] for e in r.json().get("events", [])]
    assert ids == [h2] and h0 not in ids and h1 not in ids, (ids, h0, h1, h2)

    from spoolwarden import api

    api_client = TestClient(api.create_app())
    tok = pairing.redeem_code(pairing.issue("Pixel").code)
    r_api = api_client.get(
        "/api/events",
        params={"since_at": "2026-12-01T10:00:00.500000Z"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r_api.status_code == 200, r_api.text
    api_ids = [e["id"] for e in r_api.json().get("events", [])]
    assert api_ids == [h2] and h0 not in api_ids and h1 not in api_ids, (api_ids, h0, h1, h2)


# ---------------------------------------------------------------- RI-007


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Windows TCP connect timeout on stopped pg_cluster")
def test_ri007_real_pg_stop_break_glass_routes_and_sanitized_503(enterprise_env, pg_cluster):
    from spoolwarden.enterprise import store as store_pkg

    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    break_glass.set_login_off(reason="pg outage", actor="pytest")
    _, client = _make_page_and_client()

    pg_cluster.stop(mode="immediate")
    store_pkg.reset_for_tests()
    try:
        for ep in ("overview", "sso", "certs", "siem", "network"):
            r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": CODE})
            assert r.status_code == 200, (ep, r.text)
            if ep == "certs":
                assert r.json().get("cert") is not None, r.json()

        r_sess = client.get("/setup/api/enterprise/sessions", headers={"X-Setup-Code": CODE})
        assert r_sess.status_code == 503, r_sess.text
        assert ".s.PGSQL" not in r_sess.text

        for ep in ("users", "roles", "service-accounts", "activity"):
            r = client.get(f"/setup/api/enterprise/{ep}", headers={"X-Setup-Code": CODE})
            assert r.status_code == 503, (ep, r.text)
            assert r.json().get("message") == setup_page._db_unavailable_banner(), (ep, r.json())
            assert ".s.PGSQL" not in r.text

        for post_ep in (
            "/setup/api/enterprise/users/u_fake0001/delete",
            "/setup/api/enterprise/sessions/s_fake0001/revoke",
        ):
            r = client.post(post_ep, headers=ORIGIN, json={"code": CODE})
            assert r.status_code == 503, (post_ep, r.text)
            assert r.json().get("code") == "ent_db_unavailable", (post_ep, r.json())
            assert r.json().get("message") == setup_page._db_unavailable_banner(), (post_ep, r.json())
            assert ".s.PGSQL" not in r.text

        for static_path in ("/setup/shared/tokens.css", "/setup/shared/strings.js"):
            r = client.get(static_path)
            assert r.status_code == 200, (static_path, r.status_code)
    finally:
        pg_cluster.start()
        store_pkg.reset_for_tests()


def test_viewer_and_must_change_password_can_post_state_and_printers_states(enterprise_env):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=False, mfa_require_all_local=False, setup_code_fallback=False)
    viewer = users.create_user("viewer_st", "viewer", password=OPS_PW)
    _, client = _make_page_and_client()
    _signed_in(client, viewer, kind="browser", auth_method="local", seal=False)
    r_ps = client.post("/setup/api/printers/states", headers=ORIGIN, json={"code": CODE})
    assert r_ps.status_code == 200, r_ps.text
    r_st = client.post("/setup/api/state", headers=ORIGIN, json={"code": CODE})
    assert r_st.status_code == 200, r_st.text

    restricted = users.create_user("mcp_st", "viewer", password=OPS_PW, must_change_password=True)
    _signed_in(client, restricted, kind="browser", auth_method="local", seal=False)
    r_mcp = client.post("/setup/api/state", headers=ORIGIN, json={"code": CODE})
    assert r_mcp.status_code == 200, r_mcp.text


def test_non_enterprise_wrong_code_on_state_and_printers_states_does_not_burn_lockout(enterprise_env):
    cfg = config.load()
    cfg["modules"]["enterprise"] = False
    config.save(cfg)
    _, client = _make_page_and_client()
    for _ in range(6):
        r_st = client.get("/setup/api/state")
        assert r_st.status_code == 200, r_st.text
        assert r_st.json().get("printers_redacted") is True, r_st.json()
        r_ps = client.get("/setup/api/printers/states")
        assert r_ps.status_code == 200, r_ps.text
        assert r_ps.json().get("printers_redacted") is True, r_ps.json()
    r_ok = client.post("/setup/api/code/check", headers=ORIGIN, json={"code": CODE})
    assert r_ok.status_code == 200, r_ok.text

    for ep in ("/setup/api/state", "/setup/api/printers/states"):
        r_good = client.get(ep, headers={"X-Setup-Code": CODE})
        assert r_good.status_code == 200, (ep, r_good.text)
        assert r_good.json().get("printers_redacted") is False, (ep, r_good.json())

        r_bad = client.get(ep, headers={"X-Setup-Code": "00000000"})
        assert r_bad.status_code == 403, (ep, r_bad.text)
        assert r_bad.json().get("field") == "code", (ep, r_bad.json())

    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = False
    policy.save_policy(pol)
    _, ent_client = _make_page_and_client(peer="127.0.0.2")
    for _ in range(6):
        r_st = ent_client.get("/setup/api/state", headers={"X-Setup-Code": "00000000"})
        assert r_st.status_code == 200, r_st.text
        assert r_st.json().get("printers_redacted") is True, r_st.json()
        r_ps = ent_client.get("/setup/api/printers/states", headers={"X-Setup-Code": "00000000"})
        assert r_ps.status_code == 200, r_ps.text
        assert r_ps.json().get("printers_redacted") is True, r_ps.json()
    r_ent_ok = ent_client.post("/setup/api/code/check", headers=ORIGIN, json={"code": CODE})
    assert r_ent_ok.status_code == 200, r_ent_ok.text
