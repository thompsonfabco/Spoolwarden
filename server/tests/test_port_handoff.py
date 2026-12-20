"""The old HTTPS port serves only the moving job's public status."""
import os
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from spoolwarden import config, port_handoff
from spoolwarden.setup_page import app as setup_app, auth_gate
from test_setup_page import env  # noqa: F401


OLD = 8710  # Hub port before the move.
BASE = f"https://127.0.0.1:{OLD}"  # Browser origin during restart.
JOB = "0123456789abcdef" * 2  # Submission ID bound to this responder.
PATH = "/setup/api/job"  # Only route retained on the old port.
QUERY = f"job_id={JOB}"  # Exactly one scoped query parameter.
URL = f"{PATH}?{QUERY}"  # Valid polling target.
SECRET = "private-job-output"  # Log marker that must never reach the browser.


@pytest.fixture
def status(env):
    return {"name": "port_change", "job_id": JOB, "running": True, "lost": False,
            "exit": None, "text": SECRET, "log": SECRET, "offset": 123}


def client(status, peer="127.0.0.1"):
    return TestClient(port_handoff.status_app(OLD, JOB, status), base_url=BASE,
                      client=(peer, 50000), follow_redirects=False)


def assert_denied(response):
    assert 400 <= response.status_code < 500
    assert "access-control-allow-origin" not in response.headers
    assert SECRET not in response.text
    assert JOB not in response.text
    assert "port_change" not in response.text


@pytest.mark.parametrize("result", [{"exit": 0, "ready_port": 8443}, {"exit": 0}, {"exit": 1}])
def test_public_snapshot_tracks_completion(status, result):
    hub = client(status)
    expected = {"name": "port_change", "job_id": JOB, "running": True, "lost": False, "exit": None}
    pending = hub.get(URL)
    assert pending.status_code == 200
    assert "no-store" in pending.headers["cache-control"]
    assert pending.json() == expected

    status.update(running=False, **result)
    finished = hub.get(URL, headers={"Origin": BASE})
    assert finished.status_code == 200
    assert "no-store" in finished.headers["cache-control"]
    assert finished.json() == {**expected, "running": False, **result}


@pytest.mark.parametrize("path", [
    "/setup", "/setup/api/state", "/setup/setup.css", "/setup/api/job/", "/setup/api/job/log",
])
def test_only_job_path(status, path):
    assert_denied(client(status).get(f"{path}?{QUERY}"))


@pytest.mark.parametrize("query", [
    "", "job_id=", "job_id=" + "f" * 32, "from=0", f"{QUERY}&{QUERY}",
    f"job_id=wrong&{QUERY}", f"{QUERY}&job_id=wrong", f"{QUERY}&from=0", f"{QUERY}&extra=",
])
def test_only_one_matching_job_id(status, query):
    assert_denied(client(status).get(f"{PATH}?{query}"))


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_only_get(status, method):
    assert_denied(client(status).request(method, URL))


@pytest.mark.parametrize("headers", [
    {"Host": "other.invalid:8710"}, {"Host": "127.0.0.1:8443"}, {"Host": "127.0.0.1"},
    {"Origin": "https://other.invalid:8710"}, {"Origin": "https://127.0.0.1:8443"},
    {"Origin": "http://127.0.0.1:8710"}, {"Origin": "null"},
    {"Connection": "Upgrade", "Upgrade": "websocket"}, {"X-Display-Session": "display-only"},
])
def test_authority_origin_upgrade_and_setup_guard(status, headers):
    assert_denied(client(status).get(URL, headers=headers))


@pytest.mark.parametrize("peer", ["203.0.113.9", "192.0.2.20", "192.168.20.41"])
def test_peer_must_meet_service_and_setup_lan_rules(status, peer):
    # env allows 192.0.2.0/24 for Setup. Only the private address meets service reach.
    assert_denied(client(status, peer).get(URL, headers={"X-Forwarded-For": "127.0.0.1"}))


def test_configured_private_lan(status):
    cfg = config.load()
    cfg["web"]["lan"] = ["192.168.20.0/24"]
    config.save(cfg)
    assert client(status, "192.168.20.41").get(URL).status_code == 200
    assert_denied(client(status, "192.168.21.41").get(URL))


def test_expired_enterprise_session(status, monkeypatch):
    cfg = config.load()
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    policy = SimpleNamespace(toggles_on={"multiuser_login"}, admins_local_only=False, active_admin_exists=True)
    monkeypatch.setattr(setup_app, "policy_read_state", lambda: (None, False))
    monkeypatch.setattr(setup_app, "_public_policy", lambda: policy)
    monkeypatch.setattr(auth_gate, "_load_admin_allowlist", lambda: [])
    validate = Mock(return_value=None)
    monkeypatch.setattr(setup_app.sessions, "validate_session", validate)
    hub = client(status)
    hub.cookies.set(setup_app.sessions.SESSION_COOKIE, "expired")
    response = hub.get(URL)
    validate.assert_called_once_with("expired")
    assert response.status_code == 401
    assert_denied(response)


@pytest.fixture
def launch_args(monkeypatch):
    # Supply the POSIX account databases on Windows too.
    pwd = Mock(getpwnam=Mock(return_value=SimpleNamespace(pw_uid=101, pw_gid=102)))
    grp = Mock(getgrnam=Mock(return_value=SimpleNamespace(gr_gid=102)))
    monkeypatch.setitem(sys.modules, "pwd", pwd)
    monkeypatch.setitem(sys.modules, "grp", grp)
    spawn = Mock()
    monkeypatch.setattr(subprocess, "Popen", spawn)
    sock, control = Mock(), Mock()
    sock.fileno.return_value = 17
    control.fileno.return_value = 23
    return sock, control, pwd, grp, spawn


def test_launch_drops_privileges_and_limits_inheritance(launch_args, monkeypatch):
    sock, control, pwd, grp, spawn = launch_args
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/private")
    port_handoff._launch(sock, control)
    pwd.getpwnam.assert_called_once_with(config.KIT_USER)
    grp.getgrnam.assert_called_once_with(config.KIT_USER)
    spawn.assert_called_once()
    args, options = spawn.call_args
    assert list(args[0][:4]) == [sys.executable, "-I", "-m", "spoolwarden.port_handoff"]
    assert options["user"] == 101
    assert options["group"] == 102
    assert options["extra_groups"] == []
    assert options["pass_fds"] == (17, 23)
    assert options.get("close_fds", True)
    assert options["cwd"] == "/"
    assert options["env"] == {"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")}      # nothing else of ours reaches the child


def test_launch_names_the_library_folder_of_the_interpreter_that_starts_the_child(launch_args, monkeypatch):
    """A Python outside the system folders (a CI runner's, a bundled one) cannot load libpython with an empty environment."""
    sock, control, pwd, grp, spawn = launch_args
    monkeypatch.setattr(sys, "base_prefix", "/opt/fake-python")
    monkeypatch.setattr(sys, "executable", "/opt/fake-python/bin/python3")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/not/for/the/child")
    monkeypatch.setenv("PYTHONPATH", "/not/for/the/child")
    port_handoff._launch(sock, control)
    args, options = spawn.call_args
    assert args[0][0] == "/opt/fake-python/bin/python3"
    assert options["env"] == {"LD_LIBRARY_PATH": os.path.join("/opt/fake-python", "lib")}


@pytest.mark.parametrize("identity", ["user", "group"])
@pytest.mark.parametrize("missing", [True, False])
def test_launch_refuses_missing_or_root_identity(launch_args, identity, missing):
    sock, control, pwd, grp, spawn = launch_args
    lookup = pwd.getpwnam if identity == "user" else grp.getgrnam
    if missing:
        lookup.side_effect = KeyError(config.KIT_USER)
    elif identity == "user":
        lookup.return_value.pw_uid = 0
    else:
        lookup.return_value.gr_gid = 0
    with pytest.raises(KeyError if missing else PermissionError):
        port_handoff._launch(sock, control)
    spawn.assert_not_called()


def test_bind_privileged_port_once(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(socket, "socket", factory)
    sock = port_handoff._bind(443)
    factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
    assert sock is factory.return_value
    sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind.assert_called_once_with(("0.0.0.0", 443))
