"""MR-AT-X0148: a restricted or unfinished Enterprise sign-in is never stored or used as a full one.

The restricted answer is the key set the Enterprise Hub returns for a user who still has to enrol a factor
(server routes_enterprise._format_session_outcome: token plus restrictions and mfa_enroll_required). Oracle from the
product contract: no "Signed in", non-zero exit, no stored user session, the pairing token stays the sync token; a
complete session answer still signs in.
"""
import io
import json
import sys

import pytest

from sw_sync import __main__ as cli
from sw_sync import client, store

from tls_helper import TlsServer, make_cert

DEVICE_TOKEN = "sw_dev_" + "d" * 32  # pairing token fixture
USER_TOKEN = "sw_usr_" + "r" * 32  # session token fixture the Hub hands out
INFO = {"name": "sw-hub", "api": 1,
        "enterprise": {"enabled": True, "login_required": True, "methods": ["local"]}}  # /api/info of an Enterprise Hub
BASE = {"token": USER_TOKEN, "user": {"id": "usr_x", "username": "w25mf"}, "role": "tenant",
        "permissions": ["spools.inventory"], "client": "spoolwarden-sync"}  # a complete session answer
RESTRICTED = {  # answers that carry a token but are not a complete sign-in
    "enrol_factor": {**BASE, "mfa_enroll_required": True, "restrictions": ["enrol_factor"]},
    "change_password": {**BASE, "must_change_password": True, "restrictions": ["change_password"]},
    "enrol_phr": {**BASE, "phr_enroll_required": True, "restrictions": ["enrol_phr"]},
    "other_restriction": {**BASE, "restrictions": ["review_pending"]},
    "need": {"state": "NEED", "mfa_required": True, "mfa_token": "p-1", "pending_ref": "p-1", "options": ["totp"]},
    "challenge": {"state": "CHALLENGE", "pending_ref": "p-2", "challenge": None, "options": []},
}


def _hub(answer):
    def respond(method, path, body):
        if path == "/api/info":
            return 200, "application/json", INFO
        if path in ("/api/auth/login", "/api/auth/exchange"):
            return 200, "application/json", answer
        return 404, "application/json", {}
    return respond


def _login(tmp_path, monkeypatch, capsys, answer):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key, respond=_hub(answer)) as srv:
        dirs = store.data_dirs(tmp_path / "local")
        dirs.ensure()
        store.save_config(dirs, {"host": srv.host, "port": srv.port, "fp": fp, "ips": [], "device": "dev-1"})
        store.save_token(dirs, DEVICE_TOKEN)
        monkeypatch.setattr(sys, "stdin", io.StringIO("w25mf\n"))
        monkeypatch.setattr("getpass.getpass", lambda _prompt="": "pw")
        rc = cli.cmd_login(dirs)
        return rc, capsys.readouterr().out, dirs


@pytest.mark.parametrize("kind", sorted(RESTRICTED))
def test_mr_at_x0148_restricted_answer_is_not_a_sign_in(tmp_path, monkeypatch, capsys, kind):
    rc, out, dirs = _login(tmp_path, monkeypatch, capsys, RESTRICTED[kind])
    assert rc == 1
    assert "Signed in" not in out and "Sign-in failed" in out
    assert USER_TOKEN not in out
    assert store.load_user_session(dirs) is None
    assert store.active_token(dirs) == DEVICE_TOKEN


def test_mr_at_x0148_complete_answer_still_signs_in(tmp_path, monkeypatch, capsys):
    rc, out, dirs = _login(tmp_path, monkeypatch, capsys, BASE)
    assert rc == 0 and "Signed in as w25mf" in out
    assert store.active_token(dirs) == USER_TOKEN


@pytest.mark.parametrize("kind", sorted(RESTRICTED))
def test_mr_at_x0148_browser_exchange_refuses_restricted(tmp_path, kind):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key, respond=_hub(RESTRICTED[kind])) as srv:
        cl = client.Client({"host": srv.host, "port": srv.port, "fp": fp, "ips": []}, None, timeout=5)
        with pytest.raises(client.ApiError) as ei:
            cl.exchange_pkce("code", "verifier", "http://127.0.0.1:1/cb")
        assert ei.value.code in ("mfa_required", "password_change_required", "mfa_enroll_required", "restricted")
        assert USER_TOKEN not in str(ei.value)


def test_mr_at_x0148_login_sends_no_mfa_token(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key, respond=_hub(BASE)) as srv:
        cl = client.Client({"host": srv.host, "port": srv.port, "fp": fp, "ips": []}, None, timeout=5)
        assert cl.login_password("w25mf", "pw")["token"] == USER_TOKEN
        assert set(json.loads(srv.requests[-1]["body"])) == {"username", "password", "client"}
