"""Proving tests for the Web Unit & Phone Web App Surface Adapter on `sw_web_r`.

Covers:
- `web_access.py`: removal of `ENTERPRISE_ETC_FILES`, `ENTERPRISE_STATE_FILES`, and `reapply_enterprise_file_acl`
- `web/app.py`: `enterprise_login_required()` via `store.get("web").read.public_policy()`, R5 password+code relay in
  `hub_admin_approval` using `sw_web_r` `ctx.begin_user`, F-069 `hub_approver_ok` (`POST /api/auth/approver`, zero
  `api.*` calls), and `StoreUnavailable` / `RestorePendingError` / `admins_local_only` mapping
- `web/auth.py`: `APPROVER_TTL == 0`, fail-closed OAuth `Provider`, HTTP 503 on `/login` for `StoreUnavailable` /
  `RestorePendingError` (never 401, releases lockout attempt), HTTP 403 for `admins_local_only`
- `web/intake_app.py`: `sw_web_r` (`ctx.public_policy()` + `ctx.begin_user`), `/intake/sw.js` unwrapped from `api()`,
  `enterprise.auth.restrictions.allowed_during_restriction("web_intake", ...)` replacing dead `/auth/*` allow-list,
  HTTP 503 `ent_db_unavailable` (never 401), F-093 `auth.denied` emission, F-076 security-event stripping
- `web/pages.py` & `web/static/app.js`: standalone 503 page and client 503 `ent_db_unavailable` handling
- Static AST & PostgreSQL `pg_store` proofs: zero write role, zero `api.*` calls, zero direct `repos` imports
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import io
import json
import os
import secrets
import sys
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, event_sink, modules, storage, web_access
from spoolwarden.enterprise import store as ent_store
from spoolwarden.enterprise.sessions import SESSION_COOKIE
from spoolwarden.enterprise.store import break_glass
from spoolwarden.enterprise.store.errors import RestorePendingError, StoreUnavailable
from spoolwarden.enterprise.store.types import PublicPolicyRow, UserRow
from spoolwarden.web import pages as web_pages
from spoolwarden.web.intake import IntakeApp

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "spoolwarden"
ORIGIN = "https://mcp.example.test"
PUBLIC = f"{ORIGIN}/filament"
HOME = ("192.168.1.20", 50000)
LAN = ["192.168.1.0/24"]
BANNER_TEXT = "Enterprise database is unavailable. Sign-in and changes are paused until it returns."
ADMINS_LOCAL_TEXT = "Administrator accounts must sign in with a local account."


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_user_row(
    *,
    user_id: str = "usr_0123456789abcdef",
    session_id: str = "ses_0123456789abcdef",
    username: str = "alice",
    source: str = "local",
    role_id: str = "operator",
    role_admin_class: bool = False,
    restrictions: tuple[str, ...] = (),
    aal: int = 2,
    has_second_factor: bool = True,
    sealed: bool = True,
) -> UserRow:
    now = datetime.now(timezone.utc)
    return UserRow(
        session_id=session_id,
        user_id=user_id,
        username=username,
        source=source,  # type: ignore[arg-type]
        role_id=role_id,
        role_admin_class=role_admin_class,
        kind="browser",
        client_type="browser",
        auth_method="local" if source == "local" else source,  # type: ignore[arg-type]
        amr=("pwd", "otp") if aal >= 2 else ("pwd",),
        aal=aal,
        phishing_resistant=False,
        auth_time=now,
        expires_at=now + timedelta(hours=1),
        abs_expires_at=now + timedelta(hours=8),
        has_second_factor=has_second_factor,
        sealed=sealed,
        restrictions=restrictions,
        policy_version=1,
    )


class _FakeReadHandle:
    def __init__(
        self,
        *,
        toggles_on: frozenset[str] = frozenset({"multiuser_login"}),
        users_by_hash: dict[bytes, UserRow] | None = None,
        public_error: BaseException | None = None,
        user_error: BaseException | None = None,
    ):
        self.toggles_on = toggles_on
        self.users_by_hash = dict(users_by_hash or {})
        self.public_error = public_error
        self.user_error = user_error
        self.public_calls = 0
        self.user_calls: list[bytes] = []

    def public_policy(self) -> PublicPolicyRow:
        self.public_calls += 1
        if self.public_error is not None:
            raise self.public_error
        return PublicPolicyRow(
            version=1,
            toggles_on=self.toggles_on,
            admins_local_only=False,
            active_admin_exists=True,
        )

    @contextlib.contextmanager
    def user(self, token_hash: bytes, *, consistency: str = "fresh"):
        self.user_calls.append(token_hash)
        if self.user_error is not None:
            raise self.user_error
        yield SimpleNamespace(cur=None), self.users_by_hash.get(token_hash)


class _FakeWebStore:
    def __init__(self, read: _FakeReadHandle):
        self.read = read
        self.write = None  # sw_web_r has no write role


class _FakeTools:
    def __init__(self, cfg: dict):
        self._cfg = cfg
        self.sm = SimpleNamespace(get=lambda path: {"id": 1}, find=lambda *a, **kw: [])

    def cfg(self) -> dict:
        return self._cfg

    def storage_list(self):
        return storage.Storage([
            storage.Location(
                name="Rack 1",
                fill=storage.ANY,
                overflow=True,
                default_overflow=True,
                sealed=True,
            )
        ])

    def find_spools(self, *a, **kw):
        return {"matches": 0, "spools": []}


class _FakeKit:
    def __init__(self, events_payload: dict | None = None):
        self.events_payload = events_payload or {
            "events": [
                {"id": 1, "kind": "spool.added", "subject": {"type": "spool", "id": "1"}},
                {"id": 2, "kind": "auth.login", "subject": {"type": "hub", "id": "alice"}},
                {"id": 3, "kind": "audit.restored", "subject": {"type": "hub", "id": "db"}},
            ],
            "conditions": [],
        }

    def get(self, path: str, *, bearer: str | None = None):
        if path.startswith("/api/events"):
            return {
                "events": list(self.events_payload["events"]),
                "conditions": list(self.events_payload["conditions"]),
            }
        if path == "/api/hub":
            return {"demo": False}
        if path == "/api/languages":
            return {"languages": [], "hub": "en"}
        return {}


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "web"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    cfg = {
        "modules": {"server": True, "spoolman": True, "web": True, "enterprise": True},
        "web": {"public_url": PUBLIC, "lan": LAN},
        "spoolman_url": "http://127.0.0.1:9",
    }
    config.save(cfg)
    return tmp_path, cfg


def _intake_client(
    cfg: dict,
    *,
    public_url: str | None = PUBLIC,
    kit: _FakeKit | None = None,
    store_process: str | None = None,
    with_lan_wrapper: bool = False,
):
    from spoolwarden.web import auth as web_auth

    intake = IntakeApp(
        _FakeTools(cfg),  # type: ignore[arg-type]
        public_url=public_url,
        lan_cidrs=LAN,
        kit_api=kit or _FakeKit(),
        push=False,
        store_process=store_process,
    )
    app = Starlette(routes=intake.routes())
    if with_lan_wrapper:
        app = web_auth.lan_only(app, LAN)
    return intake, TestClient(app, base_url=ORIGIN, client=HOME, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# 1. web_access.py: enterprise XML ACL removal
# ---------------------------------------------------------------------------


def test_web_access_removes_enterprise_xml_acl_symbols():
    assert not hasattr(web_access, "ENTERPRISE_ETC_FILES")
    assert not hasattr(web_access, "ENTERPRISE_STATE_FILES")
    assert not hasattr(web_access, "reapply_enterprise_file_acl")
    src = (PKG / "web_access.py").read_text(encoding="utf-8")
    for forbidden in (
        "ENTERPRISE_ETC_FILES",
        "ENTERPRISE_STATE_FILES",
        "reapply_enterprise_file_acl",
        "enterprise.xml",
        "roles.xml",
        "sessions.xml",
        "users.xml",
    ):
        assert forbidden not in src, forbidden


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ACLs only")
def test_web_access_grant_never_grants_enterprise_xml_or_state_enterprise(isolated_env, monkeypatch):
    from spoolwarden import acl

    if not acl.supported():
        pytest.skip("POSIX ACLs unsupported on this filesystem")
    tmp_path, _cfg = isolated_env
    etc_ent = tmp_path / "etc" / "enterprise"
    state_ent = tmp_path / "state" / "enterprise"
    etc_ent.mkdir()
    state_ent.mkdir()
    for name in ("enterprise.xml", "roles.xml", "users.xml"):
        (etc_ent / name).write_text("<x/>", encoding="utf-8")
    (etc_ent / "database.xml").write_text("<enterprise-database version='1'/>", encoding="utf-8")
    (state_ent / "sessions.xml").write_text("<x/>", encoding="utf-8")
    try:
        acl.grant(tmp_path / "etc" / "config.xml", {54321: acl.R})
    except OSError:
        pytest.skip("ACLs not permitted on temp filesystem")

    granted = web_access.grant(54321, os.getuid())
    granted_strs = [str(p) for p in granted]
    for xml_name in ("enterprise.xml", "roles.xml", "users.xml", "sessions.xml"):
        assert not any(p.endswith(xml_name) for p in granted_strs), granted_strs
    assert 54321 not in acl.users_of(state_ent)
    assert 54321 not in acl.users_of(state_ent / "sessions.xml")
    assert 54321 not in acl.users_of(etc_ent / "users.xml")
    assert acl.users_of(etc_ent / "database.xml").get(54321) == acl.R


# ---------------------------------------------------------------------------
# 2. web/app.py: sw_web_r public_policy, R5 relay, F-069 approver check
# ---------------------------------------------------------------------------


def test_web_app_enterprise_login_required_uses_sw_web_r_and_ignores_break_glass(isolated_env, monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app

    seen_procs: list[str] = []
    read = _FakeReadHandle(toggles_on=frozenset({"multiuser_login"}))

    def fake_get(proc: str = "service"):
        seen_procs.append(proc)
        return _FakeWebStore(read)

    monkeypatch.setattr(ent_store, "get", fake_get)
    monkeypatch.setattr(break_glass, "is_active", lambda: False)
    assert web_app.enterprise_login_required() is True
    assert seen_procs == ["web"]

    # Toggle off
    read.toggles_on = frozenset()
    assert web_app.enterprise_login_required() is False

    # Break-glass is not read by the web unit (revision 5 sections 10.1, 10.2): active with the database down it still
    # fails closed with StoreUnavailable (the /login route answers 503), and active with the database up it does not
    # turn login off
    read.toggles_on = frozenset({"multiuser_login"})
    monkeypatch.setattr(break_glass, "is_active", lambda: True)
    assert web_app.enterprise_login_required() is True
    read.public_error = StoreUnavailable("db down")
    with pytest.raises(StoreUnavailable):
        web_app.enterprise_login_required()

    # Break-glass inactive + DB down propagates StoreUnavailable / RestorePendingError
    monkeypatch.setattr(break_glass, "is_active", lambda: False)
    with pytest.raises(StoreUnavailable):
        web_app.enterprise_login_required()

    read.public_error = RestorePendingError("restore pending")
    with pytest.raises(RestorePendingError):
        web_app.enterprise_login_required()

    # Module off returns False without touching store
    config.save({"modules": {"server": True, "web": True}})
    seen_procs.clear()
    assert web_app.enterprise_login_required() is False
    assert seen_procs == []


def test_web_app_hub_approver_ok_calls_hub_route_and_fails_closed(monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app, slots

    calls: list[tuple[str, str, dict, str]] = []

    def fake_http_json(req, timeout, ctx):
        calls.append((req.get_method(), req.full_url, json.loads(req.data.decode()), req.get_header("Authorization")))
        return {"approver": True}

    monkeypatch.setattr(slots, "_http_json", fake_http_json)
    kit = SimpleNamespace(base="https://127.0.0.1:8710", _token=lambda: "webtok", _ctx=lambda: None)
    assert web_app.hub_approver_ok(lambda: kit, "usr_boss", 1234.5, "stamp1") is True
    assert calls == [
        ("POST", "https://127.0.0.1:8710/api/auth/approver",
         {"user_id": "usr_boss", "approved_at": 1234.5, "recheck": True, "approval": "stamp1"}, "Bearer webtok")
    ]
    # a grant without the Hub's stamp of its approval is not re-checked: no approval
    calls.clear()
    assert web_app.hub_approver_ok(lambda: kit, "usr_boss", 1234.5) is False
    assert calls == []

    # HTTP 503 -> fail closed (False)
    def err_503(req, timeout, ctx):
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b'{"error":"ent_db_unavailable"}')
        )

    monkeypatch.setattr(slots, "_http_json", err_503)
    assert web_app.hub_approver_ok(lambda: kit, "usr_boss", 1234.5, "stamp1") is False


def test_web_app_hub_admin_approval_r5_relay_uses_sw_web_r(monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app, slots

    raw_token = "sess-tok-" + secrets.token_hex(8)
    tok_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()
    admin_row = _make_user_row(user_id="usr_admin01", username="boss", role_id="administrator", role_admin_class=True)
    op_row = _make_user_row(user_id="usr_op01", username="op", role_id="operator", role_admin_class=False)
    restricted_row = _make_user_row(
        user_id="usr_admin02",
        username="boss2",
        role_id="administrator",
        role_admin_class=True,
        restrictions=("enrol_factor",),
    )

    read = _FakeReadHandle(users_by_hash={tok_hash: admin_row})
    seen_procs: list[str] = []

    def fake_get(proc: str = "service"):
        seen_procs.append(proc)
        return _FakeWebStore(read)

    monkeypatch.setattr(ent_store, "get", fake_get)

    http_trace: list[tuple[str, str]] = []

    def fake_http(req, timeout, ctx):
        path = req.full_url.split("8710", 1)[1]
        http_trace.append((req.get_method(), path))
        if path == "/api/auth/login":
            return {"mfa_required": True, "mfa_token": "mfa-pending-1"}
        if path == "/api/auth/mfa/verify":
            return {"token": raw_token}
        if path == "/api/auth/me":
            return {"user": {"id": "usr_admin01", "username": "boss"}, "role": "administrator"}
        if path == "/api/auth/logout":
            return {"logged_out": True}
        if path == "/api/auth/approver":
            # the Hub's answer (POST /api/auth/approver -> the root helper's enterprise_approver_check): the
            # administrator holds devices.paired RW and every permission of the web unit's role; others do not
            uid = json.loads(req.data.decode("utf-8")).get("user_id")
            return {"approver": True, "approval": "stamp-admin01"} if uid == "usr_admin01" else {"approver": False}
        raise AssertionError(path)

    monkeypatch.setattr(slots, "_http_json", fake_http)
    kit = SimpleNamespace(base="https://127.0.0.1:8710", _token=lambda: "webtok", _ctx=lambda: None)

    # Missing code when MFA required -> signin_admin_code_needed
    assert web_app.hub_admin_approval(lambda: kit, "boss", "pw", "", "192.168.1.20") == "signin_admin_code_needed"

    # Full R5 password+code relay succeeds and logs out approval session
    http_trace.clear()
    seen_procs.clear()
    got = web_app.hub_admin_approval(lambda: kit, "boss", "pw", "123456", "192.168.1.20")
    assert isinstance(got, dict) and isinstance(got.pop("approved_at"), float), got
    assert got == {"id": "usr_admin01", "approval": "stamp-admin01"}
    assert seen_procs == ["web"]
    assert http_trace == [
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/mfa/verify"),
        ("GET", "/api/auth/me"),
        ("POST", "/api/auth/approver"),
        ("POST", "/api/auth/logout"),
    ]

    # Non-admin refused via UserRow.role_admin_class (zero rbac.is_admin_role call)
    read.users_by_hash[tok_hash] = op_row
    assert web_app.hub_admin_approval(lambda: kit, "op", "pw", "123456", "192.168.1.20") == "signin_admin_not_admin"

    # Restricted session refused
    read.users_by_hash[tok_hash] = restricted_row
    assert web_app.hub_admin_approval(lambda: kit, "boss2", "pw", "123456", "192.168.1.20") == "signin_admin_wrong"

    # StoreUnavailable during begin_user -> ent_db_unavailable_banner (not signin_admin_wrong)
    read.user_error = RestorePendingError("restore in progress")
    assert web_app.hub_admin_approval(lambda: kit, "boss", "pw", "123456", "192.168.1.20") == "ent_db_unavailable_banner"
    read.user_error = None

    # Hub 503 ent_db_unavailable -> ent_db_unavailable_banner
    def hub_503(req, timeout, ctx):
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b'{"error":"ent_db_unavailable"}')
        )

    monkeypatch.setattr(slots, "_http_json", hub_503)
    assert web_app.hub_admin_approval(lambda: kit, "boss", "pw", "123456", "192.168.1.20") == "ent_db_unavailable_banner"

    # Hub 403 admins_local_only -> ent_auth_admins_local_only_denied
    def hub_local_only(req, timeout, ctx):
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"admins_local_only"}')
        )

    monkeypatch.setattr(slots, "_http_json", hub_local_only)
    assert (
        web_app.hub_admin_approval(lambda: kit, "boss", "pw", "123456", "192.168.1.20")
        == "ent_auth_admins_local_only_denied"
    )


# ---------------------------------------------------------------------------
# 3. web/auth.py: APPROVER_TTL = 0, 503 on StoreUnavailable/RestorePendingError
# ---------------------------------------------------------------------------


def test_web_auth_approver_ttl_zero_and_login_maps_503_and_403(tmp_path):
    pytest.importorskip("mcp")
    from spoolwarden.web import auth as web_auth

    assert web_auth.APPROVER_TTL == 0

    passfile = tmp_path / "web_passphrase"
    passfile.write_text(web_auth.hash_passphrase("correct horse battery") + "\n", encoding="utf-8")
    oauth_store = web_auth.Store(tmp_path / "oauth.json")

    def _seed_pending(rid: str):
        oauth_store.pending[rid] = {
            "t": time.time(),
            "client_id": "cid",
            "client_name": "Example Client",
            "params": {
                "code_challenge": "x" * 43,
                "redirect_uri": "https://example.invalid/oauth/callback",
                "redirect_uri_provided_explicitly": True,
                "state": "st",
                "scopes": ["filament"],
            },
        }

    # Case 1: admin_required raises StoreUnavailable -> GET /login returns 503 (never 401)
    _seed_pending("r-unavail")
    routes = web_auth.login_routes(
        oauth_store,
        PUBLIC,
        passfile,
        lan_cidrs=LAN,
        lockout=web_auth.Lockout(),
        admin_required=lambda: (_ for _ in ()).throw(StoreUnavailable("db down")),
    )
    r = TestClient(Starlette(routes=routes), client=HOME).get("/login", params={"req": "r-unavail"})
    assert r.status_code == 503
    assert BANNER_TEXT in r.text

    # Case 2: admin_required raises RestorePendingError -> GET /login returns 503
    _seed_pending("r-restore")
    routes2 = web_auth.login_routes(
        oauth_store,
        PUBLIC,
        passfile,
        lan_cidrs=LAN,
        lockout=web_auth.Lockout(),
        admin_required=lambda: (_ for _ in ()).throw(RestorePendingError("restore pending")),
    )
    r2 = TestClient(Starlette(routes=routes2), client=HOME).get("/login", params={"req": "r-restore"})
    assert r2.status_code == 503
    assert BANNER_TEXT in r2.text

    # Case 3: admin_check returns ent_db_unavailable_banner -> POST /login returns 503 and releases lockout
    _seed_pending("r-hub503")
    lockout = web_auth.Lockout(max_fails=1, window=600)
    routes3 = web_auth.login_routes(
        oauth_store,
        PUBLIC,
        passfile,
        lan_cidrs=LAN,
        lockout=lockout,
        admin_required=lambda: True,
        admin_check=lambda u, p, c, ip: "ent_db_unavailable_banner",
    )
    r3 = TestClient(Starlette(routes=routes3), client=HOME).post(
        "/login",
        data={
            "req": "r-hub503",
            "passphrase": "correct horse battery",
            "admin_username": "boss",
            "admin_password": "pw",
            "admin_code": "123456",
        },
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert r3.status_code == 503
    assert BANNER_TEXT in r3.text
    assert lockout.fails == []  # DB outage must not consume lockout attempts

    # Case 4: admin_check returns ent_auth_admins_local_only_denied -> 403 with exact text
    _seed_pending("r-local")
    routes4 = web_auth.login_routes(
        oauth_store,
        PUBLIC,
        passfile,
        lan_cidrs=LAN,
        lockout=web_auth.Lockout(),
        admin_required=lambda: True,
        admin_check=lambda u, p, c, ip: "ent_auth_admins_local_only_denied",
    )
    r4 = TestClient(Starlette(routes=routes4), client=HOME).post(
        "/login",
        data={
            "req": "r-local",
            "passphrase": "correct horse battery",
            "admin_username": "boss",
            "admin_password": "pw",
            "admin_code": "",
        },
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert r4.status_code == 403
    assert ADMINS_LOCAL_TEXT in r4.text

    # Case 5: OAuth Provider fails closed on StoreUnavailable
    prov = web_auth.Provider(
        oauth_store,
        PUBLIC,
        admin_required=lambda: (_ for _ in ()).throw(StoreUnavailable("db down")),
        approver_ok=lambda uid, ts, approval: False,
    )
    tok = prov._issue("cid", ["filament"], None, approved_by="usr_boss", approved_at=time.time())
    assert asyncio.run(prov.load_access_token(tok.access_token)) is None


# ---------------------------------------------------------------------------
# 4. web/intake_app.py: sw_web_r, /intake/sw.js, restrictions, 503, F-093, F-076
# ---------------------------------------------------------------------------


def test_intake_sw_js_is_unwrapped_from_api_auth(isolated_env, monkeypatch):
    pytest.importorskip("mcp")
    _tmp, cfg = isolated_env
    read = _FakeReadHandle(toggles_on=frozenset({"multiuser_login"}))
    monkeypatch.setattr(ent_store, "get", lambda proc="service": _FakeWebStore(read))
    monkeypatch.setattr(break_glass, "is_active", lambda: False)

    _intake, client = _intake_client(cfg, public_url=PUBLIC, with_lan_wrapper=True)
    # Without any Enterprise session cookie, /intake/sw.js still serves JS on LAN
    r = client.get("/intake/sw.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert read.user_calls == []

    # Outside LAN it is still refused by lan_only
    away_client = TestClient(client.app, base_url=ORIGIN, client=("203.0.113.9", 50000), raise_server_exceptions=False)
    assert away_client.get("/intake/sw.js").status_code == 403


def test_intake_valid_session_on_sw_web_r_and_503_on_store_unavailable(isolated_env, monkeypatch):
    pytest.importorskip("mcp")
    _tmp, cfg = isolated_env
    tok = "intake-sess-" + secrets.token_hex(8)
    tok_hash = hashlib.sha256(tok.encode("utf-8")).digest()
    op_row = _make_user_row(user_id="usr_op1", username="op1", role_id="operator", role_admin_class=False)
    read = _FakeReadHandle(toggles_on=frozenset({"multiuser_login"}), users_by_hash={tok_hash: op_row})
    seen_procs: list[str] = []

    def fake_get(proc: str = "service"):
        seen_procs.append(proc)
        return _FakeWebStore(read)

    monkeypatch.setattr(ent_store, "get", fake_get)
    monkeypatch.setattr(break_glass, "is_active", lambda: False)

    _intake, client = _intake_client(cfg, public_url=PUBLIC)

    # Missing cookie -> 401 on API, 401 refusal on public_url page
    assert client.get("/intake/api/find").status_code == 401
    assert client.get("/intake").status_code == 401

    # Valid cookie -> 200 via sw_web_r (ctx.begin_user), zero users.xml needed
    r_api = client.get("/intake/api/find", cookies={SESSION_COOKIE: tok})
    assert r_api.status_code == 200, r_api.text
    assert all(p == "web" for p in seen_procs)

    r_page = client.get("/intake", cookies={SESSION_COOKIE: tok})
    assert r_page.status_code == 200, r_page.text

    # StoreUnavailable on public_policy -> 503 ent_db_unavailable (NEVER 401)
    read.public_error = StoreUnavailable("pg down")
    r_503 = client.get("/intake/api/find", cookies={SESSION_COOKIE: tok})
    assert r_503.status_code == 503
    assert r_503.json()["error"] == "ent_db_unavailable"
    assert r_503.json()["message"] == BANNER_TEXT

    r_page_503 = client.get("/intake", cookies={SESSION_COOKIE: tok})
    assert r_page_503.status_code == 503
    assert BANNER_TEXT in r_page_503.text

    # RestorePendingError on begin_user -> 503 ent_db_unavailable (NEVER 401)
    read.public_error = None
    read.user_error = RestorePendingError("restore in progress")
    r_rp = client.get("/intake/api/find", cookies={SESSION_COOKIE: tok})
    assert r_rp.status_code == 503
    assert r_rp.json()["error"] == "ent_db_unavailable"

    r_labels_503 = client.get("/intake/labels", params={"ids": "1"}, cookies={SESSION_COOKIE: tok})
    assert r_labels_503.status_code == 503
    assert BANNER_TEXT in r_labels_503.text


def test_intake_uses_restrictions_allowlist_for_restricted_sessions(isolated_env, monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.enterprise.auth import restrictions as auth_restrictions

    _tmp, cfg = isolated_env
    tok_pw = "sess-pw-" + secrets.token_hex(8)
    tok_mfa = "sess-mfa-" + secrets.token_hex(8)
    read = _FakeReadHandle(
        toggles_on=frozenset({"multiuser_login"}),
        users_by_hash={
            hashlib.sha256(tok_pw.encode()).digest(): _make_user_row(
                user_id="usr_pw", username="pwu", restrictions=("change_password",)
            ),
            hashlib.sha256(tok_mfa.encode()).digest(): _make_user_row(
                user_id="usr_mfa", username="mfau", restrictions=("enrol_factor",)
            ),
        },
    )
    monkeypatch.setattr(ent_store, "get", lambda proc="service": _FakeWebStore(read))
    monkeypatch.setattr(break_glass, "is_active", lambda: False)

    checked: list[tuple[str, str, str, tuple[str, ...]]] = []
    real_allowed = auth_restrictions.allowed_during_restriction

    def spy_allowed(surface, method, path, restrictions):
        checked.append((surface, method, path, tuple(restrictions)))
        return real_allowed(surface, method, path, restrictions)

    monkeypatch.setattr(auth_restrictions, "allowed_during_restriction", spy_allowed)

    _intake, client = _intake_client(cfg, public_url=PUBLIC)

    r_pw = client.get("/intake/api/find", cookies={SESSION_COOKIE: tok_pw})
    assert r_pw.status_code == 403
    assert r_pw.json()["error"] == "password_change_required"

    r_mfa = client.get("/intake/api/find", cookies={SESSION_COOKIE: tok_mfa})
    assert r_mfa.status_code == 403
    assert r_mfa.json() == {"error": "mfa_enroll_required", "mfa_enroll_required": True}

    r_page_mfa = client.get("/intake", cookies={SESSION_COOKIE: tok_mfa})
    assert r_page_mfa.status_code == 403

    assert any(s == "web_intake" and r == ("change_password",) for s, _m, _p, r in checked)
    assert any(s == "web_intake" and r == ("enrol_factor",) for s, _m, _p, r in checked)


def test_intake_f093_emits_auth_denied_on_rbac_refusal(isolated_env, monkeypatch):
    pytest.importorskip("mcp")
    _tmp, cfg = isolated_env
    tok = "sess-viewer-" + secrets.token_hex(8)
    viewer_row = _make_user_row(user_id="usr_v1", username="vuser", role_id="viewer", role_admin_class=False)
    read = _FakeReadHandle(
        toggles_on=frozenset({"multiuser_login", "rbac"}),
        users_by_hash={hashlib.sha256(tok.encode()).digest(): viewer_row},
    )
    monkeypatch.setattr(ent_store, "get", lambda proc="service": _FakeWebStore(read))
    monkeypatch.setattr(break_glass, "is_active", lambda: False)

    emitted: list[tuple[str, dict, dict, dict | None]] = []
    monkeypatch.setattr(
        event_sink,
        "emit",
        lambda kind, subject, data=None, *, actor=None, **kw: emitted.append((kind, subject, data or {}, actor)),
    )

    _intake, client = _intake_client(cfg, public_url=PUBLIC)
    r = client.post(
        "/intake/api/add",
        json={"items": []},
        headers={"Origin": ORIGIN},
        cookies={SESSION_COOKIE: tok},
    )
    assert r.status_code == 403
    assert r.json()["error"] == "forbidden"
    assert any(
        kind == "auth.denied"
        and subject.get("id") == "/intake/api/add"
        and data.get("method") == "POST"
        and actor == {"type": "user", "id": "usr_v1", "name": "vuser"}
        for kind, subject, data, actor in emitted
    ), emitted


def test_intake_f076_strips_security_events_without_audit_right(isolated_env, monkeypatch):
    pytest.importorskip("mcp")
    _tmp, cfg = isolated_env
    tok_op = "sess-op-" + secrets.token_hex(8)
    op_row = _make_user_row(user_id="usr_op", username="op", role_id="operator", role_admin_class=False)
    read = _FakeReadHandle(
        toggles_on=frozenset(),  # multiuser_login OFF -> anonymous phone user
        users_by_hash={hashlib.sha256(tok_op.encode()).digest(): op_row},
    )
    monkeypatch.setattr(ent_store, "get", lambda proc="service": _FakeWebStore(read))
    monkeypatch.setattr(break_glass, "is_active", lambda: False)

    _intake, client = _intake_client(cfg, public_url=PUBLIC)
    # Anonymous caller when Enterprise is ON (multiuser_login OFF): security events stripped
    r_anon = client.get("/intake/api/events")
    assert r_anon.status_code == 200
    assert [e["kind"] for e in r_anon.json()["events"]] == ["spool.added"]

    # Operator (no enterprise.audit) when multiuser_login ON: security events stripped
    read.toggles_on = frozenset({"multiuser_login"})
    r_op = client.get("/intake/api/activity", cookies={SESSION_COOKIE: tok_op})
    assert r_op.status_code == 200
    assert [e["kind"] for e in r_op.json()["events"]] == ["spool.added"]


# ---------------------------------------------------------------------------
# 5. pages.py, app.js, and static AST surface-adapter invariants
# ---------------------------------------------------------------------------


def test_pages_db_unavailable_renders_exact_catalogue_text():
    html_out = web_pages.db_unavailable({}, "/intake")
    assert "Database" in html_out
    assert BANNER_TEXT in html_out


def test_web_static_app_js_handles_503_ent_db_unavailable():
    src = "".join((PKG / "web" / "static" / n).read_text(encoding="utf-8") for n in ("app-core.js", "app-offline.js"))
    assert "ent_db_unavailable" in src
    assert "ent_db_unavailable_banner" in src
    assert "ent-db-banner" in src


def test_web_surface_files_never_import_repos_or_call_write_handle():
    for rel in (
        "web/app.py",
        "web/auth.py",
        *[f"web/intake/{p.name}" for p in sorted((PKG / "web" / "intake").glob("*.py"))],
        "web/pages.py",
        "web_access.py",
    ):
        src = (PKG / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "repos" not in node.module, f"{rel} imports repo module {node.module}"
                assert "psycopg" not in node.module, f"{rel} imports psycopg"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "repos" not in alias.name, f"{rel} imports repo module {alias.name}"
                    assert "psycopg" not in alias.name, f"{rel} imports psycopg"
        assert "store.get(\"web\").write" not in src, rel
        assert ".write." not in src, rel
        if rel == "web/intake/state.py":
            assert "store.get" in src, rel
        if rel.startswith("web/intake/"):
            assert "/auth/mfa/enroll" not in src, "dead /auth/* allow-list must be removed"


# ---------------------------------------------------------------------------
# 6. End-to-end PostgreSQL proving tests (`pg_store` fixture, Linux)
# ---------------------------------------------------------------------------


def test_sw_web_r_end_to_end_public_policy_and_begin_user(pg_store, isolated_env, monkeypatch):
    """Against a real PostgreSQL cluster, `store.get('web')` (`sw_web_r`) has no write handle,
    reads `ctx.public_policy()` and `ctx.begin_user()`, rejects `api.*`, and serves `/intake`."""
    pytest.importorskip("mcp")
    from spoolwarden.enterprise import policy as ent_policy
    from spoolwarden.enterprise.store.repos import sessions as sess_repo, users as user_repo
    from spoolwarden.web import app as web_app

    _tmp, cfg = isolated_env
    web_store = pg_store["web"]
    assert web_store.write is None

    # Seed an active operator, a must-change-password user, and browser sessions via helper write handle
    phc = "$scrypt$ln=17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    with pg_store["helper"].write.helper() as tx:
        user = user_repo.create_local(
            tx,
            username="web_op",
            display_name="Web Op",
            email="web_op@example.test",
            role_id="operator",
            phc=phc,
            must_change_password=False,
            active=True,
        )
        restricted_user = user_repo.create_local(
            tx,
            username="web_pw_chg",
            display_name="Web Pw Change",
            email="web_pw_chg@example.test",
            role_id="operator",
            phc=phc,
            must_change_password=True,
            active=True,
        )
        raw_tok = secrets.token_urlsafe(32)
        tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).digest()
        sess_repo.mint_local(
            tx,
            user_id=user.id,
            token_hash=tok_hash,
            kind="browser",
            client_type="browser",
            amr=("pwd", "otp"),
            aal=2,
            phishing_resistant=False,
            auth_time=datetime.now(timezone.utc),
            client_ip="192.168.1.20",
            user_agent="pytest",
            seal=False,
            credential_ids=(),
        )
        raw_tok_pw = secrets.token_urlsafe(32)
        sess_repo.mint_local(
            tx,
            user_id=restricted_user.id,
            token_hash=hashlib.sha256(raw_tok_pw.encode("utf-8")).digest(),
            kind="browser",
            client_type="browser",
            amr=("pwd",),
            aal=1,
            phishing_resistant=False,
            auth_time=datetime.now(timezone.utc),
            client_ip="192.168.1.20",
            user_agent="pytest",
            seal=False,
            credential_ids=(),
        )

    pol = ent_policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    ent_policy.save_policy(pol)

    assert web_app.enterprise_login_required() is True

    _intake, client = _intake_client(cfg, public_url=PUBLIC, store_process="web")
    assert client.get("/intake/api/find").status_code == 401
    r_ok = client.get("/intake/api/find", cookies={SESSION_COOKIE: raw_tok})
    assert r_ok.status_code == 200, r_ok.text
    r_restricted = client.get("/intake/api/find", cookies={SESSION_COOKIE: raw_tok_pw})
    assert r_restricted.status_code == 403
    assert r_restricted.json()["error"] == "password_change_required"
    r_sw = client.get("/intake/sw.js")
    assert r_sw.status_code == 200
