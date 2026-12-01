"""Regression tests for C3 enterprise hardening fixes (RH-001..RH-010, RH-017)."""
from __future__ import annotations

import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.testclient import TestClient

import enterprise_seal
import pytest

from filament_kit import backup, config, events, pairing, setup_code, setup_helper, setup_page, trusted
from filament_kit.enterprise import policy, rbac, service_accounts, sessions, users
from filament_kit.enterprise.auth import helper_client, signin
from filament_kit.enterprise.store import break_glass, errors as store_errors, network_lkg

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
    monkeypatch.setattr(setup_helper, "_start_job", lambda name, why="", checked=False: started.append(name))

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
        functions={"enterprise.users": rbac.RW},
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

    js_path = Path(__file__).resolve().parents[1] / "filament_kit" / "setup_static" / "setup_backup.js"
    js_text = js_path.read_text(encoding="utf-8")
    assert "s.etc_files" in js_text and "s.host_files" in js_text


# ---------------------------------------------------------------- RH-005


def test_rh005_check_admin_sign_in_keeps_condition_raised_during_break_glass(enterprise_env, monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(local_accounts=False, setup_code_fallback=False)
    break_glass.set_login_off(reason="locked out", actor="pytest")
    monkeypatch.setattr(users, "_require_root", lambda *_a, **_kw: None)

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
    from filament_kit.enterprise.store import get as get_store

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
