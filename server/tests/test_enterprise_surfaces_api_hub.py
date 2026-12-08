"""Proving tests for Kit API & Hub Setup Console surface adapters."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from starlette.testclient import TestClient

from spoolwarden import newnames
from spoolwarden import api, config, modules, pairing, helper as setup_helper, setup_page, trusted
from spoolwarden.helper import tx as helper_tx
from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.auth import helper_client, registry, signin
from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
from spoolwarden.enterprise.auth.types import (
    AccountRef,
    Assurance,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    EventSpec,
    FactorResult,
    Kind,
    Principal,
    UiDescriptor,
)
from spoolwarden.enterprise.store.errors import PermissionDenied, RestorePendingError, StoreUnavailable
from spoolwarden.enterprise.store.types import PublicPolicyRow

ROOT = Path(__file__).resolve().parents[2]
SERVER_PKG = ROOT / "server" / "spoolwarden"


def _make_session_dict(
    *,
    session_id: str = "ses_1111222233334444",
    user_id: str = "usr_1111222233334444",
    username: str = "alice",
    source: str = "local",
    role: str = "administrator",
    role_admin_class: bool = True,
    kind: str = "browser",
    client_type: str = "hub",
    auth_method: str = "local",
    amr: list[str] | None = None,
    aal: int = 2,
    phishing_resistant: bool = False,
    restrictions: list[str] | None = None,
    sealed: bool = True,
) -> dict:
    now = datetime.now(timezone.utc).timestamp()
    restr = list(restrictions or [])
    return {
        "id": session_id,
        "user_id": user_id,
        "username": username,
        "source": source,
        "role": role,
        "role_admin_class": role_admin_class,
        "kind": kind,
        "client_type": client_type,
        "auth_method": auth_method,
        "amr": list(amr or ["pwd", "otp"]),
        "aal": aal,
        "phishing_resistant": phishing_resistant,
        "auth_time": now,
        "restrictions": restr,
        "must_change_password": "change_password" in restr,
        "mfa_enroll_required": "enrol_factor" in restr,
        "mfa_enrolled": aal >= 2,
        "mfa_satisfied": aal >= 2,
        "sealed": sealed,
        "expires_at": now + 3600,
        "abs_expires_at": now + 86400,
        "policy_version": 1,
    }


def _make_principal(
    *,
    user_id: str = "usr_1111222233334444",
    username: str = "alice",
    role_id: str = "administrator",
    admin_class: bool = True,
    aal: int = 2,
    source: str = "local",
    auth_method: str = "local",
    restrictions: tuple[str, ...] = (),
    session_id: str = "ses_1111222233334444",
) -> Principal:
    return Principal(
        type="user",
        id=user_id,
        username=username,
        role_id=role_id,
        admin_class=admin_class,
        assurance=Assurance(
            amr=("pwd", "otp") if aal >= 2 else ("pwd",),
            aal=aal,
            phishing_resistant=False,
            auth_time=datetime.now(timezone.utc),
        ),
        session_id=session_id,
        source=source,
        auth_method=auth_method,
        restrictions=restrictions,
        sealed=aal >= 2,
        permissions={"enterprise.toggles": 2, "enterprise.users": 2, "spools.inventory": 2},
    )


def _make_pub_policy(
    *,
    toggles: tuple[str, ...] = ("multiuser_login", "setup_code_fallback", "rbac", "local_accounts"),
    admins_local_only: bool = False,
    active_admin_exists: bool = True,
) -> PublicPolicyRow:
    return PublicPolicyRow(
        version=1,
        toggles_on=frozenset(toggles),
        admins_local_only=admins_local_only,
        active_admin_exists=active_admin_exists,
    )


def _fake_store(pub: PublicPolicyRow | None = None, *, device_role: str = "device", read_error: Exception | None = None):
    class _Ctx:
        def __init__(self, val):
            self._val = val

        def __enter__(self):
            if read_error is not None:
                raise read_error
            return MagicMock(), self._val

        def __exit__(self, *args):
            return False

    class _Read:
        def public_policy(self):
            if read_error is not None:
                raise read_error
            return pub or _make_pub_policy()

        def device(self, kind):
            return _Ctx(device_role)

        def task(self, name, **kw):
            # a store that is down fails every read transaction (the policy read included), as the database would
            if read_error is not None:
                raise read_error
            raise AttributeError("the fake store opens no task transaction")

    class _Store:
        read = _Read()
        write = MagicMock()

    return _Store()


def _build_app(monkeypatch, *, helper_fn=None, ent_enabled: bool = True):
    cfg = {
        "server_name": "Test Hub",
        "spoolman_url": "http://127.0.0.1:7912",
        "reads_per_day": 50,
        "modules": {"server": True, **({"enterprise": True} if ent_enabled else {})},
        "web": {"lan": ["127.0.0.0/8", "::1/128"]},
    }
    monkeypatch.setattr(config, "load", lambda: cfg)
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "host_ok", lambda req, hosts=None: True)
    monkeypatch.setattr(setup_page.SetupPage, "_lan", lambda self, req: True)
    monkeypatch.setattr(setup_page.SetupPage, "_origin_ok", lambda self, req: True)
    page_kwargs = {"hosts": lambda: {"testserver", "localhost", "127.0.0.1"}}
    if helper_fn is not None:
        page_kwargs["helper"] = helper_fn
    app = api.create_app(MagicMock(), None, setup=page_kwargs)
    return app


# ---------- 1. Static / AST surface discipline & contract checks ----------


def test_no_legacy_helper_ops_or_direct_repo_calls_in_surfaces():
    owned_py = [
        *sorted((SERVER_PKG / "api").glob("*.py")),
        *sorted((SERVER_PKG / "setup_page").glob("*.py")),
        *sorted((SERVER_PKG / "setup_console" / "enterprise").rglob("*.py")),
        SERVER_PKG / "setup_console" / "alerts_tab.py",
        SERVER_PKG / "setup_console" / "history_tab.py",
        SERVER_PKG / "setup_console" / "jobs.py",
        SERVER_PKG / "setup_console" / "summaries.py",
    ]
    retired_ops = {
        "enterprise_auth_local",
        "enterprise_auth_mfa",
        "enterprise_mfa_enrol_begin",
        "enterprise_mfa_enrol_confirm",
        "enterprise_mfa_enrol_code",
        "enterprise_mfa_set",
        "session_seal",
    }
    for path in owned_py:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "store.repos" in node.module:
                pytest.fail(f"{path.name} imports enterprise.store.repos directly: {node.module}")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "store.repos" in alias.name:
                        pytest.fail(f"{path.name} imports enterprise.store.repos directly: {alias.name}")
            if path.parent.name == "api" and isinstance(node, ast.FunctionDef) and node.name == "_call_setup_helper":
                pytest.fail(f"{path.name} still defines _call_setup_helper")
            if path.parent.name == "api" or path.parent.name == "enterprise":
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in retired_ops:
                    pytest.fail(f"{path.name} still references retired helper op {node.value!r}")
                if isinstance(node, ast.Attribute) and node.attr == "set_user_mfa":
                    pytest.fail(f"{path.name} still calls set_user_mfa directly (B-02)")

    setup_src = "".join(p.read_text(encoding="utf-8") for p in sorted((SERVER_PKG / "setup_page").glob("*.py")))
    assert setup_src.count("store_reply_events") >= 4, "all 4 store_reply_events calls must stay intact for Enterprise-OFF"


def test_setup_enterprise_js_has_admins_local_only_and_db_panel_keys():
    js = "".join((SERVER_PKG / "setup_static" / n).read_text(encoding="utf-8") for n in ("setup_enterprise.js", "setup_enterprise_auth.js"))
    for key in (
        "admins_local_only",
        "ent_policy_admins_local_only",
        "ent_policy_admins_local_only_help",
        "ent_db_panel_title",
        "ent_db_panel_mode_local",
        "ent_db_panel_mode_remote",
        "ent_db_panel_schema",
        "ent_db_panel_last_drill",
        "ent_db_panel_spool",
        "ent_db_unavailable_banner",
        "ent_auth_step_up_title",
        "ent_auth_step_up_text",
        "ent_auth_admins_local_only_denied",
    ):
        assert key in js, f"setup_enterprise.js missing {key}"


# ---------- 2. Pre-sign-in unlock gate & per-request grant_ref ----------


def test_setup_page_pre_signin_unlock_gate_uses_public_policy_active_admin_exists(monkeypatch):
    helper_calls = []

    def fake_helper(req):
        helper_calls.append(dict(req))
        if req.get("op") == "check":
            return {"ok": True, "grant_ref": "gr_pre_signin_1", "admin_level": True, "expires_at": "2026-12-01T00:00:00Z"}
        return {"ok": True, "users": [], "roles": [], "sessions": []}

    app = _build_app(monkeypatch, helper_fn=fake_helper)
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"multiuser_login": True}, "network": {}})
    monkeypatch.setattr("spoolwarden.enterprise.policy.setup_code_fallback_break_glass", lambda: None)

    # No active admin exists yet -> explicit X-Setup-Code unlocks
    pub_no_admin = _make_pub_policy(active_admin_exists=False)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(pub_no_admin))
    with TestClient(app) as client:
        r = client.get("/setup/api/enterprise/overview", headers={"X-Setup-Code": "12345678"})
        assert r.status_code == 200
        assert any(c.get("op") == "check" and c.get("code") == "12345678" for c in helper_calls)

    # Active admin exists and no break-glass -> X-Setup-Code fallback refused (401 login_required)
    helper_calls.clear()
    pub_has_admin = _make_pub_policy(active_admin_exists=True)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(pub_has_admin))
    with TestClient(app) as client:
        r = client.get("/setup/api/enterprise/overview", headers={"X-Setup-Code": "12345678"})
        assert r.status_code == 401
        assert r.json().get("error") == "login_required"
        assert not helper_calls


def test_setup_code_grant_ref_captured_and_dropped_on_explicit_code_and_trusted_token(monkeypatch):
    seen_during_request: list[tuple[str | None, str, str | None]] = []

    def fake_helper(req):
        if req.get("op") == "check":
            code = str(req.get("code") or "")
            if code.startswith(trusted.PREFIX):
                return {"ok": True, "grant_ref": "gr_trusted_cookie_99", "admin_level": True, "expires_at": "2026-12-01T00:00:00Z"}
            return {"ok": True, "grant_ref": "gr_explicit_code_42", "admin_level": True, "expires_at": "2026-12-01T00:00:00Z"}
        return {"ok": True, "users": [], "roles": [], "sessions": []}

    page = setup_page.SetupPage(helper=fake_helper, hosts=lambda: {"testserver", "localhost", "127.0.0.1"})
    monkeypatch.setattr(page, "_lan", lambda req: True)
    monkeypatch.setattr(page, "_host_ok", lambda req: True)
    monkeypatch.setattr(page, "_origin_ok", lambda req: True)
    monkeypatch.setattr(config, "load", lambda: {
        "server_name": "Test Hub",
        "modules": {"server": True, "enterprise": True},
        "web": {"lan": ["127.0.0.0/8"]},
    })
    monkeypatch.setattr("spoolwarden.setup_code.is_set", lambda: True)
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"multiuser_login": False}, "network": {}})
    pub = _make_pub_policy(toggles=("local_accounts", "setup_code_fallback"), active_admin_exists=True)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(pub))

    async def probe(request, body):
        prin = getattr(request.state, "principal", None)
        seen_during_request.append((
            getattr(request.state, "setup_code_grant_ref", None),
            setup_page.current_setup_code_grant(),
            getattr(prin, "type", None),
        ))
        return {"ok": True}

    from starlette.applications import Starlette
    from starlette.routing import Route

    app = Starlette(routes=[Route("/setup/api/enterprise/probe", page.guard(probe), methods=["GET"])])
    valid_trust_tok = "a" * 43                  # trusted.TOKEN: 43 url-safe characters

    with TestClient(app) as client:
        # Branch 1: explicit X-Setup-Code
        r1 = client.get("/setup/api/enterprise/probe", headers={"X-Setup-Code": "12345678"})
        assert r1.status_code == 200
        assert seen_during_request[-1] == ("gr_explicit_code_42", "gr_explicit_code_42", "setup_code")
        assert setup_page.current_setup_code_grant() == ""

        # Branch 2: trusted-computer token cookie
        r2 = client.get("/setup/api/enterprise/probe", cookies={trusted.COOKIE: valid_trust_tok})
        assert r2.status_code == 200
        assert seen_during_request[-1] == ("gr_trusted_cookie_99", "gr_trusted_cookie_99", "setup_code")
        assert setup_page.current_setup_code_grant() == ""


# ---------- 3. Enterprise-OFF store_reply_events preservation ----------


def test_setup_page_helper_calls_store_reply_events_when_enterprise_off(monkeypatch):
    stored = []
    monkeypatch.setattr(helper_tx, "store_reply_events", lambda r: stored.append(r))

    def fake_helper(req):
        return {"ok": True, "events": [{"kind": "settings.changed"}]}

    page = setup_page.SetupPage(helper=fake_helper)
    import anyio

    res = anyio.run(page._helper, {"op": "check", "code": "12345678"})
    assert res["ok"] is True
    assert stored == [{"ok": True, "events": [{"kind": "settings.changed"}]}]


# ---------- 4. Frozen §7.2 /auth/client-login, consent & /api/auth/exchange ----------


def test_client_login_redirect_and_consent_flow_local_and_federated(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    pub = _make_pub_policy(admins_local_only=False)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(pub))
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"multiuser_login": True}, "network": {}})
    challenge = "A" * 43
    q = f"redirect_uri=http://127.0.0.1:43210/cb&code_challenge={challenge}&code_challenge_method=S256&state=st1&client_type=pc-sync"

    # Unauthenticated -> 302 /auth/login?<query>
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: None)
    with TestClient(app, follow_redirects=False) as client:
        r0 = client.get(f"/auth/client-login?{q}")
        assert r0.status_code == 302
        assert r0.headers["location"].startswith("/auth/login?")
        assert "code_challenge=" in r0.headers["location"]

    # Authenticated local browser session -> 302 consent -> GET consent ("desktop sync") -> POST consent (enterprise_pkce_create_local)
    sess = _make_session_dict(source="local", auth_method="local")
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: sess)
    helper_ops = []

    def fake_transport(req):
        helper_ops.append(dict(req))
        if req.get("op") == "enterprise_pkce_create_local":
            return {"ok": True, "code": "pkce_local_raw_123", "expires_at": "2026-12-01T00:00:00Z"}
        return {"ok": True}

    helper_client.set_transport(fake_transport)
    try:
        with TestClient(app, follow_redirects=False) as client:
            r1 = client.get(f"/auth/client-login?{q}", cookies={setup_page.sessions.SESSION_COOKIE: "fks_tok"})
            assert r1.status_code == 302
            loc = r1.headers["location"]
            assert loc.startswith("/auth/client-login/consent?id=")
            rec_id = loc.split("id=", 1)[1]
            consent_cookie = r1.cookies.get(newnames.CONSENT_COOKIE)
            assert consent_cookie

            r2 = client.get(loc, cookies={"__Host-fk_consent": consent_cookie})
            assert r2.status_code == 200
            assert "desktop sync" in r2.text

            r3 = client.post(
                "/auth/client-login/consent",
                data={"id": rec_id},
                cookies={"__Host-fk_consent": consent_cookie, setup_page.sessions.SESSION_COOKIE: "fks_tok"},
            )
            assert r3.status_code == 302
            assert r3.headers["location"] == "http://127.0.0.1:43210/cb?code=pkce_local_raw_123&state=st1"
            assert any(op["op"] == "enterprise_pkce_create_local" for op in helper_ops)
    finally:
        helper_client.set_transport(None)

    # admins_local_only blocks non-local admin on /auth/client-login
    pub_local_only = _make_pub_policy(admins_local_only=True)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(pub_local_only))
    fed_admin_sess = _make_session_dict(source="oidc", auth_method="oidc", role="administrator", role_admin_class=True, aal=1, amr=["fed"])
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: fed_admin_sess)
    with TestClient(app, follow_redirects=False) as client:
        r4 = client.get(f"/auth/client-login?{q}", cookies={setup_page.sessions.SESSION_COOKIE: "fks_fed"})
        assert r4.status_code == 403
        assert r4.json()["error"] == "admins_local_only"


def test_client_login_json_consent_form_on_login_and_mfa_verify(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
    sess = _make_session_dict()
    prin = _make_principal()
    challenge = "B" * 43
    # the engine is faked below, so the try waits in no account gate (the gate reads the store this fake lacks)
    monkeypatch.setattr(signin, "gate_place", lambda ctx, **kw: signin.GatePlace())

    # 1) POST /auth/login completing a PKCE login returns 200 JSON consent form
    monkeypatch.setattr(
        signin,
        "begin",
        lambda pid, proof, ctx, **kw: signin.SignInOutcome(
            state="COMPLETE",
            session_token="fks_new_tok",
            session=sess,
            principal=prin,
        ),
    )
    with TestClient(app, follow_redirects=False) as client:
        r = client.post(
            "/auth/login",
            json={
                "username": "alice",
                "password": "correct-password-123",
                "redirect_uri": "http://127.0.0.1:43210/cb",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "client_type": "pc-sync",
            },
        )
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-store"
        body = r.json()
        assert body["ok"] is True
        assert body["user"]["username"] == "alice"
        assert body["redirect_uri"].startswith("/auth/client-login/consent?id=")
        assert r.cookies.get(newnames.CONSENT_COOKIE)

    # 2) POST /auth/mfa/verify serves BOTH 200 JSON form (Accept: application/json) AND 302 redirect form
    monkeypatch.setattr(
        signin,
        "continue_step",
        lambda ref, pid, proof, ctx: signin.SignInOutcome(
            state="COMPLETE",
            session_token="fks_mfa_tok",
            session={**sess, "redirect_uri": "http://127.0.0.1:43210/cb", "code_challenge": challenge, "client_type": "pc-sync"},
            principal=prin,
        ),
    )
    with TestClient(app, follow_redirects=False) as client:
        r_json = client.post(
            "/auth/mfa/verify",
            json={"mfa_token": "p_1", "code": "123456"},
            headers={"Accept": "application/json"},
        )
        assert r_json.status_code == 200
        assert r_json.json()["redirect_uri"].startswith("/auth/client-login/consent?id=")
        assert r_json.cookies.get(newnames.CONSENT_COOKIE)

        r_redir = client.post(
            "/auth/mfa/verify",
            json={"mfa_token": "p_1", "code": "123456"},
            headers={"Accept": "text/html"},
        )
        assert r_redir.status_code == 302
        assert r_redir.headers["location"].startswith("/auth/client-login/consent?id=")
        assert r_redir.cookies.get(newnames.CONSENT_COOKIE)


def test_api_auth_exchange_frozen_wire_shape_and_errors(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    seen_args = []

    def fake_exchange(code, verifier, redirect_uri, ctx):
        seen_args.append((code, verifier, redirect_uri))
        if code == "bad":
            return signin.SignInOutcome(state="REFUSED", error_code="invalid_code", http_status=401)
        if code == "localonly":
            return signin.SignInOutcome(state="REFUSED", error_code="admins_local_only", http_status=403)
        if code == "dbdown":
            raise StoreUnavailable("pg down")
        return signin.SignInOutcome(
            state="COMPLETE",
            session_token="fks_client_tok",
            session=_make_session_dict(kind="client", auth_method="local"),
            principal=_make_principal(),
        )

    monkeypatch.setattr(signin, "exchange_pkce", fake_exchange)
    # the route's store check reads the public policy before the exchange: a store that answers it
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store())
    cb = "http://127.0.0.1:43210/cb"
    with TestClient(app) as client:
        # every code is minted for a redirect: an exchange that names none is refused before any code is tried
        r_none = client.post("/api/auth/exchange", json={"code": "good", "code_verifier": "ver_123"})
        assert r_none.status_code == 400 and r_none.json()["field"] == "redirect_uri", r_none.text
        assert seen_args == []

        r_ok = client.post("/api/auth/exchange", json={"code": "good", "code_verifier": "ver_123", "redirect_uri": cb})
        assert r_ok.status_code == 200
        assert seen_args[-1] == ("good", "ver_123", cb)
        body = r_ok.json()
        assert body["token"] == "fks_client_tok"
        assert body["user"] == {"id": "usr_1111222233334444", "username": "alice"}
        assert body["role"] == "administrator"
        assert isinstance(body["permissions"], list)
        assert body["must_change_password"] is False

        r_bad = client.post("/api/auth/exchange", json={"code": "bad", "code_verifier": "v", "redirect_uri": cb})
        assert r_bad.status_code == 401
        assert r_bad.json()["error"] == "invalid_code"

        r_local = client.post("/api/auth/exchange", json={"code": "localonly", "code_verifier": "v",
                                                          "redirect_uri": cb})
        assert r_local.status_code == 403
        assert r_local.json()["error"] == "admins_local_only"

        r_down = client.post("/api/auth/exchange", json={"code": "dbdown", "code_verifier": "v", "redirect_uri": cb})
        assert r_down.status_code == 503
        assert r_down.json()["error"] == "ent_db_unavailable"

        # a store that does not answer the policy read: 503 before any code is exchanged
        tries = len(seen_args)
        monkeypatch.setattr("spoolwarden.enterprise.store.get",
                            lambda proc="service": _fake_store(read_error=StoreUnavailable("pg down")))
        r_unread = client.post("/api/auth/exchange", json={"code": "good", "code_verifier": "ver_123",
                                                           "redirect_uri": cb})
        assert r_unread.status_code == 503 and r_unread.json()["error"] == "ent_db_unavailable"
        assert len(seen_args) == tries


# ---------- 5. Generic factor routes (Invariant 9) & B-02 / enrol-code / LDAP text ----------


def test_generic_factor_routes_serve_newly_registered_provider_on_api_and_hub(monkeypatch):
    @dataclass
    class _DummyProvider:
        id: str = "custom_key_test"
        kind: Kind = Kind.POSSESSION
        roles: frozenset = frozenset({"first", "second"})
        phishing_resistant: bool = True
        verifier: str = "helper"
        credential_type: str = "custom_key"
        events: EventSpec = EventSpec()
        ui: UiDescriptor = UiDescriptor(
            label_key="ent_auth_provider_totp_label",
            prompt_key="ent_auth_provider_totp_prompt",
            input_kind="custom",
            surfaces=frozenset({"hub", "api"}),
            fields=("assertion",),
        )

        def applicable(self, account, pol, client):
            return True

        def begin(self, pending, account, pol, client):
            return Challenge(provider_id=self.id, input_kind="custom", data={"nonce": "n1"})

        def verify(self, pending, account, proof, pol, client):
            return FactorResult(provider_id=self.id, kind=self.kind, amr=("hwk",), phishing_resistant=True)

        def enrol_begin(self, account, ctx, pol):
            return EnrolChallenge(provider_id=self.id, credential_id="cr_1111222233334444", data={"nonce": "e1"})

        def enrol_finish(self, account, ctx, proof, pol):
            now = datetime.now(timezone.utc)
            return CredentialMeta(
                id="cr_1111222233334444",
                user_id=account.id,
                type="custom_key",
                state="active",
                name="My Key",
                created_at=now,
                changed_at=now,
                last_used_at=None,
                expires_at=None,
            )

        def revoke(self, account, credential_id, pol):
            return None

    dummy = _DummyProvider()
    registry.register(dummy)
    try:
        app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
        monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
        monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"local_accounts": True}, "network": {}})
        sess = _make_session_dict()
        prin = _make_principal()
        monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: sess)
        # the engine is faked below, so a try waits in no account gate (the gate reads the store this fake lacks)
        monkeypatch.setattr(signin, "gate_place", lambda ctx, **kw: signin.GatePlace())
        monkeypatch.setattr(
            signin,
            "begin",
            lambda pid, proof, ctx, **kw: signin.SignInOutcome(
                state="CHALLENGE",
                pending_ref="p_custom",
                challenge=Challenge(provider_id=pid, input_kind="custom", data={"nonce": "n1"}),
            ),
        )
        monkeypatch.setattr(
            signin,
            "continue_step",
            lambda ref, pid, proof, ctx: signin.SignInOutcome(
                state="COMPLETE",
                session_token="fks_custom_tok",
                session=sess,
                principal=prin,
            ),
        )
        now = datetime.now(timezone.utc)
        cred_meta = CredentialMeta(
            id="cr_1111222233334444",
            user_id=prin.id,
            type="custom_key",
            state="active",
            name="Key",
            created_at=now,
            changed_at=now,
            last_used_at=None,
            expires_at=None,
        )
        monkeypatch.setattr(
            signin,
            "enrol_begin",
            lambda p, pid, req, ctx: EnrolChallenge(provider_id=pid, credential_id="cr_1111222233334444", data={"nonce": "e1"}),
        )
        monkeypatch.setattr(signin, "enrol_finish", lambda p, pid, proof, ctx: cred_meta)
        revoked_calls = []
        monkeypatch.setattr(signin, "revoke_credential", lambda p, uid, cid, proof, ctx: revoked_calls.append((uid, cid)))
        monkeypatch.setattr(signin, "step_up_begin", lambda p, pid, ctx: Challenge(provider_id=pid, input_kind="custom", data={"nonce": "s1"}))
        monkeypatch.setattr(
            signin,
            "step_up_verify",
            lambda p, pid, proof, ctx: signin.SignInOutcome(state="COMPLETE", session_token="fks_up", session=sess, principal=prin),
        )

        with TestClient(app) as client:
            # Kit API generic factor routes; anonymous callers get the policy's first factors, a session its own list
            anon = client.get("/api/auth/factors/available")
            assert anon.status_code == 200
            assert any(p["id"] == "custom_key_test" and "enrolled" not in p for p in anon.json()["providers"])
            own_acct = AccountRef(
                id=prin.id, username=prin.username, display_name="", email="", source="local", issuer=None,
                subject=None, role_id=prin.role_id, active=True, must_change_password=False, admin_class=False,
                credential_types=frozenset({"password", "custom_key"}),
            )
            monkeypatch.setattr(signin_fd, "_lookup_account", lambda _tx, **kw: (own_acct, False))
            avail = client.get("/api/auth/factors/available", params={"role": "second"},
                               headers={"Authorization": "Bearer fks_custom_tok"})
            assert avail.status_code == 200
            assert any(p["id"] == "custom_key_test" and p["enrolled"] is True for p in avail.json()["providers"])

            r_beg = client.post("/api/auth/factor/begin", json={"provider": "custom_key_test"})
            assert r_beg.status_code == 200
            assert r_beg.json()["challenge"]["provider_id"] == "custom_key_test"

            r_ver = client.post("/api/auth/factor/verify", json={"pending_ref": "p_custom", "provider": "custom_key_test", "proof": {"assertion": "ok"}})
            assert r_ver.status_code == 200
            assert r_ver.json()["token"] == "fks_custom_tok"

            r_unk = client.post("/api/auth/factor/begin", json={"provider": "no_such_provider"})
            assert r_unk.status_code == 400
            assert r_unk.json()["error"] == "provider_unknown"

            auth_hdr = {"Authorization": "Bearer fks_custom_tok"}
            assert client.post("/api/auth/factors/enrol/begin", json={"provider": "custom_key_test"}, headers=auth_hdr).status_code == 200
            assert client.post("/api/auth/factors/enrol/confirm", json={"provider": "custom_key_test", "proof": {}}, headers=auth_hdr).status_code == 200
            assert client.delete("/api/auth/factors/cr_1111222233334444", headers=auth_hdr).status_code == 200
            assert client.post("/api/auth/step-up/begin", json={"provider": "custom_key_test"}, headers=auth_hdr).status_code == 200
            assert client.post("/api/auth/step-up/verify", json={"provider": "custom_key_test", "proof": {}}, headers=auth_hdr).status_code == 200

            # Hub generic factor routes
            hub_avail = client.get("/auth/factors/available")
            assert hub_avail.status_code == 200
            assert any(p["id"] == "custom_key_test" for p in hub_avail.json()["providers"])
            assert client.post("/auth/factor/begin", json={"provider": "custom_key_test"}).status_code == 200
            assert client.post("/auth/factor/verify", json={"pending_ref": "p_custom", "provider": "custom_key_test", "proof": {}}).status_code == 200
            hub_cookies = {setup_page.sessions.SESSION_COOKIE: "fks_custom_tok"}
            assert client.post("/auth/factors/enrol/begin", json={"provider": "custom_key_test"}, cookies=hub_cookies).status_code == 200
            assert client.post("/auth/factors/enrol/confirm", json={"provider": "custom_key_test", "proof": {}}, cookies=hub_cookies).status_code == 200
            assert client.delete("/auth/factors/cr_1111222233334444", cookies=hub_cookies).status_code == 200
            assert len(revoked_calls) == 2
    finally:
        registry.unregister("custom_key_test")


def test_b02_mfa_disable_enrol_code_op_and_ldap_directory_url_text(monkeypatch):
    helper_ops = []

    def fake_helper(req):
        helper_ops.append(dict(req))
        if req.get("op") == "enterprise_enrol_code_issue":
            return {"ok": True, "enrol_code": "ABCD-EFGH", "expires_at": 1900000000, "ttl_s": 900}
        return {"ok": True}

    app = _build_app(monkeypatch, helper_fn=fake_helper)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
    sess = _make_session_dict()
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: sess)
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {
        "toggles": {"multiuser_login": True, "rbac": True},
        "network": {},
        "ldap": {"url": "ldaps://old.example:636", "bind_dn": "cn=bind", "verify_tls": True, "starttls": False},
    })
    monkeypatch.setattr("spoolwarden.enterprise.users.get_user", lambda uid, **kw: {"id": uid, "username": "bob", "role": "viewer", "active": True})
    monkeypatch.setattr("spoolwarden.enterprise.users.get_secret", lambda name: "saved_pw" if name == "ldap_bind_pw" else "")
    monkeypatch.setattr(signin, "step_up_requirement", lambda *a, **kw: None)

    revoked = []
    monkeypatch.setattr(signin, "revoke_credential", lambda p, uid, cid, proof, ctx: revoked.append((uid, cid, proof)))

    cookies = {setup_page.sessions.SESSION_COOKIE: "fks_admin"}
    with TestClient(app) as client:
        # B-02: /auth/mfa/disable routes through signin.revoke_credential (never users.set_user_mfa)
        r_dis = client.post("/auth/mfa/disable", json={"code": "123456", "password": "pw"}, cookies=cookies)
        assert r_dis.status_code == 200
        assert len(revoked) == 1
        assert revoked[0][0] == sess["user_id"]

        # enterprise_tab.py:930 calls enterprise_enrol_code_issue
        r_ec = client.post("/setup/api/enterprise/users/usr_2222333344445555/mfa-enrol-code", json={}, cookies=cookies)
        assert r_ec.status_code == 200
        assert r_ec.json()["enrol_code"] == "ABCD-EFGH"
        assert any(op["op"] == "enterprise_enrol_code_issue" for op in helper_ops)

        # enterprise_tab.py:976 preserves "directory URL" error text on LDAP retarget without bind_password
        r_ldap = client.post("/setup/api/enterprise/ldap", json={"url": "ldaps://new.example:636"}, cookies=cookies)
        assert r_ldap.status_code == 400
        assert "directory URL" in r_ldap.json()["error"]


# ---------- 6. StoreUnavailable / RestorePendingError -> 503 & PermissionDenied -> 401 ----------


@pytest.mark.parametrize("exc_cls", [StoreUnavailable, RestorePendingError])
def test_store_unavailable_and_restore_pending_map_to_503_never_401(monkeypatch, exc_cls):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    err = exc_cls("database offline")
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(read_error=err))
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: (_ for _ in ()).throw(err))
    monkeypatch.setattr(signin, "begin", lambda *a, **kw: (_ for _ in ()).throw(err))
    monkeypatch.setattr(signin, "exchange_pkce", lambda *a, **kw: (_ for _ in ()).throw(err))

    with TestClient(app) as client:
        for method, url, kwargs in (
            ("GET", "/api/auth/me", {"headers": {"Authorization": "Bearer fks_tok"}}),
            ("POST", "/api/auth/login", {"json": {"username": "alice", "password": "pw"}}),
            ("POST", "/api/auth/exchange", {"json": {"code": "c", "code_verifier": "v"}}),
            ("GET", "/setup/api/state", {}),
            ("GET", "/setup/api/enterprise/overview", {}),
            ("POST", "/auth/login", {"json": {"username": "alice", "password": "pw"}}),
            ("GET", "/auth/client-login?redirect_uri=http://127.0.0.1:43210/cb&code_challenge=" + "A" * 43, {}),
        ):
            r = client.request(method, url, **kwargs)
            assert r.status_code == 503, f"{method} {url} returned {r.status_code}: {r.text}"
            assert r.json()["error"] == "ent_db_unavailable"


def test_permission_denied_maps_to_401(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: (_ for _ in ()).throw(PermissionDenied("session ended")))
    with TestClient(app) as client:
        r = client.get("/api/auth/me", headers={"Authorization": "Bearer fks_revoked"})
        assert r.status_code == 401
        assert r.json()["error"] == "session_expired"


# ---------- 7. Principal resolution, restrictions, RBAC step-up & database panel ----------


def test_non_interactive_tokens_resolve_to_principal_and_step_up_enforced(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy(), device_role="device"))
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"multiuser_login": True, "rbac": True, "allow_legacy_device_tokens": True}, "network": {}})
    monkeypatch.setattr("spoolwarden.enterprise.policy.get_toggles", lambda *a, **kw: {"multiuser_login": True, "rbac": True, "allow_legacy_device_tokens": True})

    # Device token resolves via ctx.begin_device
    monkeypatch.setattr(pairing, "authorize", lambda tok, client=None: ("dev_1", None) if tok == "dev_tok" else None)
    monkeypatch.setattr(pairing, "devices", lambda: [{"id": "dev_1", "name": "Phone"}])
    monkeypatch.setattr(pairing, "role_of", lambda dev_id: None)
    with TestClient(app) as client:
        r_dev = client.get("/api/auth/me", headers={"Authorization": "Bearer dev_tok"})
        assert r_dev.status_code == 200
        assert r_dev.json()["device"] == "dev_1"

    # Service account token resolves to Principal(type="service")
    monkeypatch.setattr("spoolwarden.enterprise.service_accounts.verify_token", lambda tok, client_ip="": {"id": "sa_1111222233334444", "name": "ci", "role": "operator"} if tok == "fka_tok" else None)
    with TestClient(app) as client:
        r_sa = client.get("/api/auth/me", headers={"Authorization": "Bearer fka_tok"})
        assert r_sa.status_code == 200
        assert r_sa.json()["user"]["id"] == "sa_1111222233334444"

    # RBAC step-up returns 403 step_up_required on Kit API, Hub, and POST /setup/api/job
    sess = _make_session_dict(aal=1, amr=["pwd"])
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: sess)
    monkeypatch.setattr(
        signin,
        "step_up_requirement",
        lambda fn_key, level, principal, pol: {
            "required_aal": 2,
            "max_age_s": 300,
            "pending_ref": "su_123",
            "options": [{"id": "totp"}],
        },
    )
    with TestClient(app) as client:
        r_api = client.get("/api/spools", headers={"Authorization": "Bearer fks_aal1"})
        assert r_api.status_code == 403
        assert r_api.json()["error"] == "step_up_required"
        assert r_api.json()["required_aal"] == 2
        assert r_api.json()["pending_ref"] == "su_123"

        r_hub = client.get("/setup/api/enterprise/overview", cookies={setup_page.sessions.SESSION_COOKIE: "fks_aal1"})
        assert r_hub.status_code == 403
        assert r_hub.json()["error"] == "step_up_required"

        r_job = client.post(
            "/setup/api/job",
            json={"name": "backup"},
            cookies={setup_page.sessions.SESSION_COOKIE: "fks_aal1"},
        )
        assert r_job.status_code == 403
        assert r_job.json()["error"] == "step_up_required"


def test_restrictions_enforced_via_auth_restrictions_module(monkeypatch):
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"multiuser_login": True, "rbac": True}, "network": {}})

    # enrol_factor restriction blocks normal routes, allows /api/auth/me and /api/auth/mfa/enroll
    sess_mfa = _make_session_dict(restrictions=["enrol_factor"])
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: sess_mfa)
    with TestClient(app) as client:
        r_blocked = client.get("/api/spools", headers={"Authorization": "Bearer fks_r"})
        assert r_blocked.status_code == 403
        assert r_blocked.json()["error"] == "mfa_enroll_required"

        r_allowed = client.get("/api/auth/me", headers={"Authorization": "Bearer fks_r"})
        assert r_allowed.status_code == 200

        r_hub_blocked = client.get("/setup/api/enterprise/overview", cookies={setup_page.sessions.SESSION_COOKIE: "fks_r"})
        assert r_hub_blocked.status_code == 403
        assert r_hub_blocked.json()["error"] == "mfa_enroll_required"


def test_enterprise_overview_includes_database_panel_and_toggles_admins_local_only(monkeypatch):
    helper_ops = []

    def fake_helper(req):
        helper_ops.append(dict(req))
        if req.get("op") == "enterprise_policy_set":
            return {"ok": True, "policy": {"toggles": req.get("toggles") or {}}}
        return {"ok": True, "users": [], "roles": [], "sessions": []}

    app = _build_app(monkeypatch, helper_fn=fake_helper)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store(_make_pub_policy()))
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy", lambda *a, **kw: {"toggles": {"multiuser_login": True, "rbac": True}, "network": {}})
    monkeypatch.setattr("spoolwarden.enterprise.policy.get_toggles", lambda *a, **kw: {"multiuser_login": True, "rbac": True, "admins_local_only": False})
    monkeypatch.setattr(signin, "step_up_requirement", lambda *a, **kw: None)

    db_summary = {
        "mode": "local",
        "connected": True,
        "pg_major": 16,
        "schema_version": 4,
        "pool_used": 1,
        "pool_max": 8,
        "last_drill": {"ok": True, "at": "2026-11-29T10:00:00+00:00"},
        "spool_backlog": 0,
        "restore_incomplete": None,
        "break_glass": False,
    }
    monkeypatch.setattr("spoolwarden.enterprise.store.health.db_panel_summary", lambda: db_summary)

    admin_sess = _make_session_dict(role="administrator", role_admin_class=True)
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: admin_sess)
    with TestClient(app) as client:
        r_ov = client.get("/setup/api/enterprise/overview", cookies={setup_page.sessions.SESSION_COOKIE: "fks_admin"})
        assert r_ov.status_code == 200
        assert r_ov.json()["database"] == db_summary

        r_tog = client.post(
            "/setup/api/enterprise/toggles",
            json={"toggles": {"admins_local_only": True}},
            cookies={setup_page.sessions.SESSION_COOKIE: "fks_admin"},
        )
        assert r_tog.status_code == 200
        assert any(op.get("op") == "enterprise_policy_set" and op.get("toggles", {}).get("admins_local_only") is True for op in helper_ops)

    # Non-administrator role cannot change admins_local_only
    non_admin_sess = _make_session_dict(role="toggles_mgr", role_admin_class=False)
    monkeypatch.setattr("spoolwarden.enterprise.sessions.validate_session", lambda tok, **kw: non_admin_sess)
    monkeypatch.setattr("spoolwarden.enterprise.rbac.allows", lambda role, fn_key, need, **kw: True)
    # a custom role is read from the store; the fake store has none, so the session's role is given here
    real_get_role = rbac.get_role
    monkeypatch.setattr(rbac, "get_role", lambda rid, **kw: (
        {"id": rid, "name": "Toggles", "builtin": False, "device": False, "admin_class": False,
         "sections": {}, "functions": {}} if rid == "toggles_mgr" else real_get_role(rid, **kw)))
    with TestClient(app) as client:
        r_deny = client.post(
            "/setup/api/enterprise/toggles",
            json={"toggles": {"admins_local_only": True}},
            cookies={setup_page.sessions.SESSION_COOKIE: "fks_nonadmin"},
        )
        assert r_deny.status_code == 403
