import base64
import hashlib
import io
import json
import sys
import threading
import urllib.parse
import urllib.request

import pytest

from sw_sync import __main__ as cli
from sw_sync import client, config_gui, store
from tls_helper import TlsServer, make_cert

DEVICE_TOKEN = "fk_dev_" + "d" * 32
USER_TOKEN = "fk_usr_" + "u" * 32


# --- store: user_session & active_token ---------------------------------------------------------


def test_user_session_roundtrip_and_active_token(tmp_path):
    d = store.AppDirs(tmp_path / "fks")
    assert store.load_user_session(d) is None
    assert store.active_token(d) is None

    store.save_token(d, DEVICE_TOKEN)
    assert store.active_token(d) == DEVICE_TOKEN

    session = {
        "token": USER_TOKEN,
        "username": "alice",
        "role": "admin",
        "permissions": ["presets:write", "devices:read"],
    }
    store.save_user_session(d, session)
    raw = d.user_session.read_bytes()
    if sys.platform == "win32":
        assert USER_TOKEN.encode() not in raw
    else:
        assert (d.user_session.stat().st_mode & 0o777) == 0o600

    loaded = store.load_user_session(d)
    assert loaded == session
    assert store.active_token(d) == USER_TOKEN

    store.clear_user_session(d)
    store.clear_user_session(d)  # idempotent
    assert store.load_user_session(d) is None
    assert store.active_token(d) == DEVICE_TOKEN


def test_user_session_corrupt_returns_none(tmp_path):
    d = store.AppDirs(tmp_path / "fks")
    d.ensure()
    d.user_session.write_bytes(b"not-valid-session")
    assert store.load_user_session(d) is None


# --- client: enterprise auth routes -------------------------------------------------------------


def test_client_enterprise_routes(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")
    ent_state = {"enabled": True, "login_required": True, "methods": ["local", "saml"]}

    def respond(method, path, body):
        if path == "/api/info":
            if ent_state is None:
                return 200, "application/json", {"name": "fk-hub", "api": 1}
            return 200, "application/json", {"name": "fk-hub", "api": 1, "enterprise": ent_state}
        if method == "POST" and path == "/api/auth/login":
            payload = json.loads(body)
            if payload.get("username") == "alice" and payload.get("password") == "s3cr3t":
                return 200, "application/json", {
                    "token": USER_TOKEN,
                    "user": {"username": "alice"},
                    "role": "operator",
                    "permissions": ["presets:read"],
                }
            return 401, "application/json", {"error": "invalid_credentials", "message": "bad login"}
        if method == "POST" and path == "/api/auth/exchange":
            payload = json.loads(body)
            if payload.get("code") == "good-code" and payload.get("code_verifier"):
                return 200, "application/json", {
                    "token": USER_TOKEN,
                    "user": {"username": "sso-user"},
                    "role": "admin",
                    "permissions": ["*"],
                }
            return 200, "application/json", {}  # missing token -> ApiError bad_response
        if method == "GET" and path == "/api/auth/me":
            return 200, "application/json", {"username": "alice", "role": "operator"}
        if method == "POST" and path == "/api/auth/logout":
            return 200, "application/json", {"ok": True}
        return 404, "application/json", {"error": "not_found", "message": "unknown"}

    with TlsServer(cert, key, respond=respond) as srv:
        cfg = {"host": srv.host, "port": srv.port, "fp": fp, "ips": []}
        anon = client.Client(cfg, None, timeout=5)

        assert anon.enterprise_info() == {"enabled": True, "login_required": True, "methods": ["local", "saml"]}
        assert anon.login_required() is True

        res = anon.login_password("alice", "s3cr3t")
        assert res["token"] == USER_TOKEN
        assert srv.requests[-1]["auth"] is None
        assert json.loads(srv.requests[-1]["body"]) == {
            "username": "alice", "password": "s3cr3t", "client": "spoolwarden-sync",
        }

        with pytest.raises(client.ApiError) as ei:
            anon.login_password("alice", "wrong")
        assert ei.value.status == 401

        ex = anon.exchange_pkce("good-code", "verifier-123")
        assert ex["token"] == USER_TOKEN
        assert srv.requests[-1]["auth"] is None
        assert json.loads(srv.requests[-1]["body"]) == {
            "code": "good-code", "code_verifier": "verifier-123",
        }

        with pytest.raises(client.ApiError) as ei:
            anon.exchange_pkce("no-token", "v")
        assert ei.value.code == "bad_response"

        ent_state = None
        assert anon.enterprise_info() == {"enabled": False, "login_required": False, "methods": []}
        assert anon.login_required() is False

        authed = client.Client(cfg, USER_TOKEN, timeout=5)
        assert authed.me() == {"username": "alice", "role": "operator"}
        assert srv.requests[-1]["auth"] == f"Bearer {USER_TOKEN}"
        assert authed.logout() == {"ok": True}
        assert srv.requests[-1]["auth"] == f"Bearer {USER_TOKEN}"


# --- __main__: cmd_login & cmd_unpair -----------------------------------------------------------


def _paired_dirs(tmp_path, srv, fp) -> store.AppDirs:
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    store.save_config(dirs, {"host": srv.host, "port": srv.port, "fp": fp, "ips": [], "device": "dev-1"})
    store.save_token(dirs, DEVICE_TOKEN)
    return dirs


def test_cmd_login_requires_pairing_and_enterprise(tmp_path, capsys):
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    assert cli.cmd_login(dirs) == 1
    assert "not paired" in capsys.readouterr().out

    cert, key, fp = make_cert(tmp_path / "cert")

    def respond(m, p, b):
        return 200, "application/json", {"name": "fk-hub", "api": 1, "enterprise": {"enabled": False}}

    with TlsServer(cert, key, respond=respond) as srv:
        dirs = _paired_dirs(tmp_path, srv, fp)
        assert cli.cmd_login(dirs) == 1
        assert "not enabled" in capsys.readouterr().out


def test_cmd_login_password_interactive_and_failure(tmp_path, monkeypatch, capsys):
    cert, key, fp = make_cert(tmp_path / "cert")

    def respond(method, path, body):
        if path == "/api/info":
            return 200, "application/json", {
                "name": "fk-hub", "api": 1,
                "enterprise": {"enabled": True, "login_required": True, "methods": ["local", "ldap"]},
            }
        if path == "/api/auth/login":
            payload = json.loads(body)
            if payload["username"] == "bob" and payload["password"] == "pw123":
                return 200, "application/json", {
                    "token": USER_TOKEN,
                    "user": {"username": "bob"},
                    "role": "user",
                    "permissions": ["presets:read"],
                }
            return 401, "application/json", {"error": "unauthorized", "message": "bad password"}
        return 404, "application/json", {}

    with TlsServer(cert, key, respond=respond) as srv:
        dirs = _paired_dirs(tmp_path, srv, fp)
        monkeypatch.setattr(sys, "stdin", io.StringIO("bob\n"))
        monkeypatch.setattr("getpass.getpass", lambda _prompt="": "pw123")
        rc = cli.cmd_login(dirs)
        assert rc == 0
        out = capsys.readouterr().out
        assert "Signed in as bob" in out
        sess = store.load_user_session(dirs)
        assert sess == {
            "token": USER_TOKEN,
            "username": "bob",
            "role": "user",
            "permissions": ["presets:read"],
        }

        # Failed password login leaves no session when cleared first
        store.clear_user_session(dirs)
        monkeypatch.setattr("getpass.getpass", lambda _prompt="": "wrong")
        rc_fail = cli.cmd_login(dirs, username="bob")
        assert rc_fail == 1
        assert store.load_user_session(dirs) is None


def test_cmd_login_sso_loopback_pkce(tmp_path, monkeypatch, capsys):
    cert, key, fp = make_cert(tmp_path / "cert")
    seen_exchange = {}

    def respond(method, path, body):
        if path == "/api/info":
            return 200, "application/json", {
                "name": "fk-hub", "api": 1,
                "enterprise": {"enabled": True, "login_required": True, "methods": ["saml"]},
            }
        if path == "/api/auth/exchange":
            payload = json.loads(body)
            seen_exchange.update(payload)
            return 200, "application/json", {
                "token": USER_TOKEN,
                "user": {"id": "usr_0123456789abcdef", "username": "sso-alice"},
                "role": "admin",
                "permissions": ["presets:write"],
                "must_change_password": False,
            }
        return 404, "application/json", {}

    opened = {}

    def fake_open(url):
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        opened["path"] = parsed.path
        opened["qs"] = qs
        redirect_uri = qs["redirect_uri"][0]

        def send_callback():
            state = qs["state"][0]
            assert state
            with urllib.request.urlopen(
                f"{redirect_uri}?code=client-auth-code&state={state}"
            ) as resp:
                resp.read()

        threading.Thread(target=send_callback, daemon=True).start()
        return True

    monkeypatch.setattr("webbrowser.open", fake_open)

    with TlsServer(cert, key, respond=respond) as srv:
        dirs = _paired_dirs(tmp_path, srv, fp)
        rc = cli.cmd_login(dirs)
        assert rc == 0
        out = capsys.readouterr().out
        assert "Signed in as sso-alice" in out

    assert opened["path"] == "/auth/client-login"
    assert opened["qs"]["client_type"] == ["pc-sync"]
    assert seen_exchange["code"] == "client-auth-code"
    verifier = seen_exchange["code_verifier"]
    expected_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert opened["qs"]["code_challenge_method"] == ["S256"]
    assert opened["qs"]["code_challenge"] == [expected_challenge]
    assert store.load_user_session(dirs) == {
        "token": USER_TOKEN,
        "username": "sso-alice",
        "role": "admin",
        "permissions": ["presets:write"],
    }


@pytest.mark.parametrize(
    "methods,browser_flag",
    [
        (["oidc"], False),
        (["local", "ldap"], True),
    ],
)
def test_cmd_login_generic_client_login_for_oidc_and_local_browser(tmp_path, monkeypatch, capsys, methods, browser_flag):
    cert, key, fp = make_cert(tmp_path / "cert")
    seen_exchange = {}

    def respond(method, path, body):
        if path == "/api/info":
            return 200, "application/json", {
                "name": "fk-hub", "api": 1,
                "enterprise": {"enabled": True, "login_required": True, "methods": methods},
            }
        if path == "/api/auth/exchange":
            seen_exchange.update(json.loads(body))
            return 200, "application/json", {
                "token": USER_TOKEN,
                "user": {"id": "usr_abcdef0123456789", "username": "browser-user"},
                "role": "operator",
                "permissions": ["presets:read"],
                "must_change_password": False,
            }
        return 404, "application/json", {}

    opened = {}

    def fake_open(url):
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        opened["path"] = parsed.path
        opened["qs"] = qs
        redirect_uri = qs["redirect_uri"][0]
        state = qs["state"][0]

        def send_callback():
            with urllib.request.urlopen(f"{redirect_uri}?code=pkce-generic-code&state={state}") as resp:
                resp.read()

        threading.Thread(target=send_callback, daemon=True).start()
        return True

    monkeypatch.setattr("webbrowser.open", fake_open)

    with TlsServer(cert, key, respond=respond) as srv:
        dirs = _paired_dirs(tmp_path, srv, fp)
        rc = cli.cmd_login(dirs, browser=browser_flag)
        assert rc == 0
        assert "Signed in as browser-user" in capsys.readouterr().out

    assert opened["path"] == "/auth/client-login"
    assert opened["qs"]["code_challenge_method"] == ["S256"]
    assert opened["qs"]["client_type"] == ["pc-sync"]
    assert seen_exchange["code"] == "pkce-generic-code"
    assert store.load_user_session(dirs)["token"] == USER_TOKEN


def test_ent_db_unavailable_503_keeps_token_and_reports_message(tmp_path, monkeypatch, capsys):
    cert, key, fp = make_cert(tmp_path / "cert")
    mode = {"route": "state"}

    def respond(method, path, body):
        if mode["route"] == "info" and path == "/api/info":
            return 503, "application/json", {"error": "ent_db_unavailable"}
        if path == "/api/info":
            return 200, "application/json", {
                "name": "fk-hub", "api": 1,
                "enterprise": {"enabled": True, "login_required": True, "methods": ["local", "oidc"]},
            }
        if path == "/api/sync/state":
            return 503, "application/json", {"error": "ent_db_unavailable"}
        if path == "/api/auth/login":
            return 503, "application/json", {"error": "ent_db_unavailable"}
        return 404, "application/json", {}

    with TlsServer(cert, key, respond=respond) as srv:
        dirs = _paired_dirs(tmp_path, srv, fp)
        saved_session = {
            "token": USER_TOKEN,
            "username": "alice",
            "role": "operator",
            "permissions": ["presets:read"],
        }
        store.save_user_session(dirs, saved_session)

        # Client surfaces 503 ent_db_unavailable with the unavailable banner message
        cl = client.Client({"host": srv.host, "port": srv.port, "fp": fp, "ips": []}, USER_TOKEN, timeout=5)
        with pytest.raises(client.ApiError) as ei:
            cl.state()
        assert ei.value.status == 503
        assert ei.value.code == "ent_db_unavailable"
        assert ei.value.is_db_unavailable is True
        assert ei.value.message == client.ENT_DB_UNAVAILABLE_MSG

        # cmd_run keeps the stored user session token when Hub returns 503 ent_db_unavailable
        appdata = tmp_path / "appdata"
        user_dir = appdata / "BambuStudio" / "user" / "12345" / "filament" / "base"
        user_dir.mkdir(parents=True)
        monkeypatch.setattr("sw_sync.studio.running", lambda: False)
        monkeypatch.setattr("sw_sync.studio.orca_running", lambda: False)
        rc_run = cli.cmd_run(dirs, appdata, quiet=False)
        assert rc_run == 1
        assert client.ENT_DB_UNAVAILABLE_MSG in capsys.readouterr().out
        assert store.load_user_session(dirs) == saved_session

        # cmd_login hitting 503 ent_db_unavailable on /api/auth/login keeps stored token and prints message
        monkeypatch.setattr("getpass.getpass", lambda _prompt="": "pw123")
        rc_pw = cli.cmd_login(dirs, username="alice")
        assert rc_pw == 1
        assert client.ENT_DB_UNAVAILABLE_MSG in capsys.readouterr().out
        assert store.load_user_session(dirs) == saved_session

        # cmd_login hitting 503 ent_db_unavailable on /api/info keeps stored token and prints message
        mode["route"] = "info"
        rc_info = cli.cmd_login(dirs, username="alice")
        assert rc_info == 1
        assert client.ENT_DB_UNAVAILABLE_MSG in capsys.readouterr().out
        assert store.load_user_session(dirs) == saved_session

    # Tkinter config GUI label and error formatting for 503 ent_db_unavailable & 403 admins_local_only
    assert config_gui.BROWSER_SIGNIN_LABEL == "Sign in with browser"
    assert config_gui._format_auth_error(client.ApiError(503, "ent_db_unavailable", "")) == client.ENT_DB_UNAVAILABLE_MSG
    assert (
        config_gui._format_auth_error(client.ApiError(403, "admins_local_only", ""))
        == "Administrator accounts must sign in with a local account."
    )


def test_cmd_unpair_clears_user_session(tmp_path, capsys):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key) as srv:
        dirs = _paired_dirs(tmp_path, srv, fp)
        store.save_user_session(dirs, {
            "token": USER_TOKEN,
            "username": "alice",
            "role": "admin",
            "permissions": ["*"],
        })
        assert store.active_token(dirs) == USER_TOKEN

        rc = cli.cmd_unpair(dirs, yes=True)
        assert rc == 0
        assert "unpaired" in capsys.readouterr().out.lower()
        assert store.load_token(dirs) is None
        assert store.load_user_session(dirs) is None
        assert store.active_token(dirs) is None


def test_client_login_password_mfa_and_must_change_password(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")

    def respond(method, path, body):
        if method == "POST" and path == "/api/auth/login":
            payload = json.loads(body)
            user = payload.get("username")
            if user == "mfa-user":
                return 200, "application/json", {"mfa_required": True, "message": "enter 2FA code"}
            if user == "expired-pw-user":
                return 200, "application/json", {"must_change_password": True}
            if user == "pw-change-flag-user":
                return 200, "application/json", {"password_change_required": True, "message": "rotate password"}
        return 404, "application/json", {"error": "not_found"}

    with TlsServer(cert, key, respond=respond) as srv:
        cfg = {"host": srv.host, "port": srv.port, "fp": fp, "ips": []}
        anon = client.Client(cfg, None, timeout=5)

        with pytest.raises(client.ApiError) as ei_mfa:
            anon.login_password("mfa-user", "pw")
        assert ei_mfa.value.status == 200
        assert ei_mfa.value.code == "mfa_required"
        assert "2FA" in ei_mfa.value.message

        assert "mfa_token" not in json.loads(srv.requests[-1]["body"])  # /api/auth/login takes no MFA code (RTA-X0148)

        with pytest.raises(client.ApiError) as ei_mcp:
            anon.login_password("expired-pw-user", "pw")
        assert ei_mcp.value.status == 200
        assert ei_mcp.value.code == "password_change_required"

        with pytest.raises(client.ApiError) as ei_pcr:
            anon.login_password("pw-change-flag-user", "pw")
        assert ei_pcr.value.status == 200
        assert ei_pcr.value.code == "password_change_required"
        assert "rotate password" in ei_pcr.value.message


def test_browser_sign_in_exchanges_the_code_with_the_redirect_it_was_minted_for(monkeypatch):
    """The Hub requires the exchange to name the code's redirect. Before: the loopback sign-in sent none."""
    import webbrowser

    def browser(url):           # the Hub's sign-in page sends the browser back to the loopback redirect
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        back = q["redirect_uri"][0] + "?" + urllib.parse.urlencode({"code": "c0de", "state": q["state"][0]})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        threading.Thread(target=lambda: opener.open(back, timeout=10).read(), daemon=True).start()
        return True

    seen: dict = {}

    class Hub:
        def exchange_pkce(self, code, verifier, redirect_uri=None):
            seen.update(code=code, verifier=verifier, redirect_uri=redirect_uri)
            return {"token": USER_TOKEN}

    monkeypatch.setattr(webbrowser, "open", browser)
    monkeypatch.setattr(cli, "_out", lambda *a, **k: None)
    assert cli._loopback_browser_login({"host": "hub.test", "port": 8443}, Hub(), timeout=20)["token"] == USER_TOKEN
    assert seen["code"] == "c0de" and seen["verifier"]
    assert seen["redirect_uri"] and seen["redirect_uri"].startswith("http://127.0.0.1:")
    assert seen["redirect_uri"].endswith("/callback")


def test_paired_pc_proof_travels_with_the_user_only_on_sync_routes(tmp_path):
    from sw_sync import __main__ as cli

    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key) as hub:
        dirs = _paired_dirs(tmp_path, hub, fp)
        cfg = store.load_config(dirs)
        paired_token = store.load_token(dirs)
        assert paired_token and paired_token != USER_TOKEN
        sync = cli._sync_client(dirs, cfg, USER_TOKEN)
        sync.state()
        sync.info()

    sync_request, info_request = hub.requests
    assert sync_request["path"] == "/api/sync/state"
    assert sync_request["auth"] == f"Bearer {USER_TOKEN}"
    assert sync_request["pc"] == paired_token
    assert info_request["path"] == "/api/info"
    assert info_request["pc"] is None
