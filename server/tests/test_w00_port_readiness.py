"""X0390. Only this port job's verified destination can trigger navigation."""
import json
import os
import shutil
import subprocess
from contextlib import suppress

import pytest

from spoolwarden import config, helper, port_handoff
from spoolwarden.helper import _jobs
from spoolwarden.setup_console import jobs
from test_setup_page import CODE, STATIC, env  # noqa: F401


def _node() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    major = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")[0]
    return node if major.isdigit() and int(major) >= 22 else None


def _missing(why: str):
    if os.environ.get("AUT5_REQUIRED") == "1":
        pytest.fail(f"AUT5_REQUIRED=1 but {why}")
    pytest.skip(why)


@pytest.mark.parametrize("required", [False, True])
def test_missing_node_obeys_required_mode(monkeypatch, required):
    monkeypatch.setenv("AUT5_REQUIRED", "1" if required else "0")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _node() is None
    with pytest.raises(pytest.fail.Exception if required else pytest.skip.Exception, match="needs Node 22"):
        _missing("port readiness needs Node 22")


@pytest.fixture(autouse=True)
def no_system_listener(monkeypatch):
    # No test may accidentally start the installed responder or bind a public socket.
    monkeypatch.setattr(port_handoff, "_bind", lambda *args: pytest.fail("unexpected bind"))
    monkeypatch.setattr(port_handoff, "_launch", lambda *args: pytest.fail("unexpected launch"))


def _loopback(port):
    import socket

    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


class _ThreadChild:
    """Run the child on its own event loop with copies of both inherited handles."""

    def __init__(self, sock, control):
        import threading

        self.started = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(sock.dup(), control.dup()), daemon=True)
        self.thread.start()

    def _run(self, sock, control):
        import asyncio

        async def serve():
            self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
            self.started.set()
            await port_handoff.serve_child(sock, control)

        with sock, control, suppress(asyncio.CancelledError):
            asyncio.run(serve())

    def terminate(self):
        """What supervise does to a process that has not ended in time: the child's task is cancelled."""
        if self.started.wait(1):
            with suppress(RuntimeError):  # The loop has closed: the child has ended.
                self.loop.call_soon_threadsafe(self.task.cancel)

    kill = terminate  # A thread has no harder stop than the cancel.

    def poll(self):
        return None if self.thread.is_alive() else 0

    def wait(self, timeout=None):
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise subprocess.TimeoutExpired("handoff", timeout)
        return 0


def test_handoff_requires_client_certificate_before_http(env, monkeypatch, tmp_path):
    import ssl
    import time

    import httpx
    from fakes import serving
    from spoolwarden import enterprise, pairing

    etc = config.paths().etc
    pairing.make_cert("port-server", [], etc)
    client = tmp_path / "test-client"
    pairing.make_cert("port-client", [], client)
    # Trust this self-signed test client directly, independently of the Hub certificate.
    ca = etc / "enterprise" / "mtls_ca.pem"
    ca.parent.mkdir(parents=True, exist_ok=True)
    ca.write_bytes((client / "cert.pem").read_bytes())
    cfg = config.load()
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    monkeypatch.setattr(enterprise.policy, "get_toggles", lambda: {"mtls_enabled": True})
    monkeypatch.setattr(port_handoff, "_bind", _loopback)
    monkeypatch.setattr(port_handoff, "_launch", _ThreadChild)
    old = serving.free_port()
    trust = ssl.create_default_context(cafile=str(etc / "cert.pem"))
    trust.check_hostname = False
    trust.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    # An unrelated ID deliberately stops at the HTTP guard, before Enterprise session checks.
    url = f"https://127.0.0.1:{old}/setup/api/job?job_id=" + "b" * 32
    with port_handoff.supervise(old, cfg["port"], "a" * 32, time.monotonic() + 15):
        with httpx.Client(verify=trust, trust_env=False, timeout=3) as anonymous:
            with pytest.raises((httpx.NetworkError, httpx.RemoteProtocolError, ssl.SSLError)):
                anonymous.get(url)
        trust.load_cert_chain(client / "cert.pem", client / "key.pem")
        with httpx.Client(verify=trust, trust_env=False, timeout=3) as authenticated:
            assert authenticated.get(url).status_code == 403
    with _loopback(old) as reused:
        reused.listen()


@pytest.mark.parametrize("fault", ["missing-key", "invalid-cert"])
def test_handoff_tls_startup_failure_releases_old_socket(env, monkeypatch, fault):
    import ssl
    import time

    from fakes import serving
    from spoolwarden import pairing

    etc = config.paths().etc
    pairing.make_cert("port-server", [], etc)
    if fault == "missing-key":
        (etc / "key.pem").unlink()
    else:
        (etc / "cert.pem").write_bytes(b"invalid certificate")
    children = []

    class FailedChild(_ThreadChild):
        def _run(self, sock, control):
            try:
                super()._run(sock, control)
            except (FileNotFoundError, ssl.SSLError):
                # The real child exits on TLS initialization failure.
                pass

    def launch(sock, control):
        children.append(FailedChild(sock, control))
        return children[-1]

    monkeypatch.setattr(port_handoff, "_bind", _loopback)
    monkeypatch.setattr(port_handoff, "_launch", launch)
    old = serving.free_port()
    with port_handoff.supervise(old, config.load()["port"], "a" * 32, time.monotonic() + 15) as publish:
        child, = children
        child.wait(timeout=2)
        with _loopback(old) as reused:
            reused.listen()
        publish(False)
    assert child.poll() == 0


def test_no_handoff_for_missing_submission_override_or_other_job(env, monkeypatch):
    commands = []
    monkeypatch.setattr(_jobs, "_exec_job_cmd", lambda name, cmd, fh: commands.append(name) or 0)
    monkeypatch.setattr(_jobs, "_port_ready", lambda *args: pytest.fail("unexpected probe"))
    monkeypatch.setattr(port_handoff, "supervise", lambda *args: pytest.fail("unexpected handoff"))
    assert helper.run_job("port_change") == 1
    assert jobs.view(0)["exit"] == 1
    assert helper.run_job("port_change", ["override"]) == 0
    assert helper.run_job("report") == 0
    assert commands == ["port_change", "report"]


def test_rollback_leaves_old_port_free_and_preserves_exit(env, monkeypatch):
    monkeypatch.setattr(_jobs, "_exec_job_cmd", lambda *args: 17)
    monkeypatch.setattr(_jobs, "_port_ready", lambda *args: pytest.fail("probe after rollback"))
    monkeypatch.setattr(port_handoff, "supervise", lambda *args: pytest.fail("handoff after rollback"))
    started = helper.handle({"op": "port_change", "code": CODE, "port": 8443})
    assert helper.run_job("port_change") == 17
    status = jobs.view(0)
    assert status["job_id"] == started["job_id"] and status["exit"] == 17
    assert not status["running"] and "ready_port" not in status


@pytest.mark.parametrize("old", [443, 8710, 8443, 22, 65536, None])
@pytest.mark.parametrize("ready", [True, False])
def test_handoff_snapshots_before_restart_and_publishes_after_flush(env, monkeypatch, old, ready):
    import time
    from contextlib import contextmanager

    started = helper.handle({"op": "port_change", "code": CODE, "port": 8443})
    events = []

    def read_settings():
        if old is None:
            raise ValueError("unreadable settings")
        return {"port": old}

    def restart(*args):
        events.append("restart")
        monkeypatch.setattr(config, "load", lambda: {"port": 8443})
        return 0

    @contextmanager
    def supervise(previous, port, job_id, deadline):
        assert previous == (old if old in (443, 8710) else None)
        assert port == 8443 and job_id == started["job_id"]
        assert before + 90 <= deadline <= time.monotonic() + 90
        events.append("start")

        def publish(result):
            status = jobs.view(0)
            assert status["exit"] == 0 and not status["running"]
            assert status.get("ready_port") == (port if ready else None)
            assert result is ready
            events.append("publish")

        yield publish
        events.append("stop")

    monkeypatch.setattr(config, "load", read_settings)
    monkeypatch.setattr(_jobs, "_exec_job_cmd", restart)
    monkeypatch.setattr(_jobs, "_port_ready", lambda port: events.append("probe") or ready)
    monkeypatch.setattr(port_handoff, "supervise", supervise)
    before = time.monotonic()
    assert helper.run_job("port_change") == 0
    assert events == ["restart", "start", "probe", "publish", "stop"]


@pytest.mark.parametrize("failure", ["busy", "launch"])
def test_handoff_failure_does_not_suppress_readiness(env, monkeypatch, failure):
    from fakes import serving

    with serving.bind() as old:
        port = old.getsockname()[1]
        cfg = config.load()
        cfg["port"] = port
        config.save(cfg)
        started = helper.handle({"op": "port_change", "code": CODE, "port": 8443})
        calls = []

        def restart(*args):
            old.close()
            cfg["port"] = 8443
            config.save(cfg)
            return 0

        def bind(previous):
            assert previous == port
            calls.append("bind")
            if failure == "busy":
                raise OSError("busy")
            return _loopback(previous)

        def launch(sock, control):
            calls.append("launch")
            raise OSError("launch failed")

        monkeypatch.setattr(port_handoff, "_bind", bind)
        monkeypatch.setattr(port_handoff, "_launch", launch)
        monkeypatch.setattr(_jobs, "_exec_job_cmd", restart)
        monkeypatch.setattr(_jobs, "_port_ready", lambda target: True)
        assert helper.run_job("port_change") == 0
        assert calls == (["bind"] if failure == "busy" else ["bind", "launch"])
        status = jobs.view(0)
        assert status["job_id"] == started["job_id"] and status["ready_port"] == 8443
        with _loopback(port) as reused:
            reused.listen()


@pytest.mark.parametrize("status,leaf,media,body,expected", [
    (200, b"hub", "text/html; charset=utf-8", b"<link href='/setup/setup.css'>", True),
    (200, b"other", "text/html", b"<link href='/setup/setup.css'>", False),
    (302, b"hub", "text/html", b"/setup/setup.css", False),
    (503, b"hub", "text/html", b"/setup/setup.css", False),
    (200, b"hub", "application/json", b"/setup/setup.css", False),
    (200, b"hub", "text/html", b"<html>Another page</html>", False),
    (200, b"hub", "text/html", b" " * 16384 + b"/setup/setup.css", False),
], ids=["ready", "wrong-hub", "redirect", "unavailable", "not-html", "wrong-page", "oversize"])
def test_setup_probe_is_pinned_local_bounded_and_credential_free(monkeypatch, status, leaf, media, body, expected):
    import asyncio
    import hashlib
    import ssl
    from types import SimpleNamespace

    import httpx

    requests = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    real_client = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        tls = SimpleNamespace(getpeercert=lambda binary_form: leaf if binary_form else None)
        stream = SimpleNamespace(get_extra_info=lambda name: tls if name == "ssl_object" else None)
        return httpx.Response(status, headers={"Content-Type": media, "Location": "https://other.invalid/"},
                              extensions={"network_stream": stream}, stream=httpx.ByteStream(body))

    def local_client(**kwargs):
        assert kwargs["verify"] is context
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        assert 0 < kwargs["timeout"] <= 2
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", local_client)
    pin = hashlib.sha256(b"hub").digest()
    assert asyncio.run(_jobs._setup_available(8443, context, pin)) is expected
    request, = requests
    assert request.method == "GET" and str(request.url) == "https://127.0.0.1:8443/setup"
    assert not {"authorization", "cookie", "x-setup-code", "proxy-authorization"}.intersection(request.headers)


def test_probe_stops_retrying_an_unavailable_listener(monkeypatch):
    import asyncio
    import ssl

    attempts = []

    async def refused(port, context, pin):
        attempts.append(port)
        raise ConnectionRefusedError

    async def skip_delay(seconds):
        assert 0 < seconds <= 1

    monkeypatch.setattr(_jobs, "_setup_available", refused)
    monkeypatch.setattr(asyncio, "sleep", skip_delay)
    assert not asyncio.run(_jobs._wait_for_port(8443, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), b"pin"))
    assert 1 < len(attempts) <= 12 and set(attempts) == {8443}


@pytest.mark.parametrize("fault", [ImportError, RuntimeError])
def test_unexpected_probe_failure_still_finishes_job_unverified(env, monkeypatch, fault):
    from spoolwarden import pairing

    pairing.make_cert("port-guard", [], config.paths().etc)
    monkeypatch.setattr(_jobs, "_exec_job_cmd", lambda *args: 0)

    async def broken_probe(*args):
        raise fault("unexpected readiness error")

    monkeypatch.setattr(_jobs, "_wait_for_port", broken_probe)
    started = helper.handle({"op": "port_change", "code": CODE, "port": 8443})
    assert started["ok"]
    assert helper.run_job("port_change") == 0
    status = jobs.view(0)
    assert status["job_id"] == started["job_id"]
    assert not status["running"] and not status["lost"] and status["exit"] == 0
    assert status.get("ready_port") is None


@pytest.mark.parametrize("outage", [False, True])
@pytest.mark.parametrize("enabled", [False, True, None, 1, "false"])
def test_probe_uses_effective_mtls_policy(env, monkeypatch, outage, enabled):
    from spoolwarden import enterprise
    from spoolwarden.enterprise.store import network_lkg
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    cfg = config.load()
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    policy = {"mtls_enabled": enabled}

    def read_policy():
        if outage:
            raise StoreUnavailable()
        return policy

    monkeypatch.setattr(enterprise.policy, "get_toggles", read_policy)
    monkeypatch.setattr(network_lkg, "fallback", lambda: policy if outage else pytest.fail("unexpected fallback"))
    if type(enabled) is bool:
        assert _jobs._probe_mtls(cfg) is enabled
    else:
        with pytest.raises(ValueError):
            _jobs._probe_mtls(cfg)


@pytest.mark.parametrize("enterprise_on", [False, True])
def test_probe_ignores_broken_client_when_mtls_off(env, monkeypatch, enterprise_on):
    import ssl

    from spoolwarden import enterprise, pairing

    etc = config.paths().etc
    pairing.make_cert("port-server", [], etc)
    directory = etc / "enterprise"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mtls_client.pem").write_bytes(b"invalid")
    cfg = config.load()
    cfg["modules"]["enterprise"] = enterprise_on
    config.save(cfg)

    def read_policy():
        if not enterprise_on:
            pytest.fail("policy read with Enterprise disabled")
        return {"mtls_enabled": False}

    async def ready(port, context, pin):
        return True

    monkeypatch.setattr(enterprise.policy, "get_toggles", read_policy)
    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", lambda *a, **kw: pytest.fail("unexpected client load"))
    monkeypatch.setattr(_jobs, "_wait_for_port", ready)
    assert _jobs._port_ready(8443)


@pytest.mark.parametrize("fault", ["unknown", "missing-policy", "missing-ca", "missing-pem", "wrong-key", "bad-key"])
def test_invalid_mtls_configuration_stops_before_connection(env, monkeypatch, tmp_path, fault):
    from spoolwarden import enterprise, pairing

    etc = config.paths().etc
    pairing.make_cert("port-server", [], etc)
    cfg = config.load()
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    policy = {"mtls_enabled": "off" if fault == "unknown" else True}
    monkeypatch.setattr(enterprise.policy, "get_toggles", lambda: {} if fault == "missing-policy" else policy)
    monkeypatch.setattr(_jobs, "_wait_for_port", lambda *args: pytest.fail("unexpected connection"))
    directory = etc / "enterprise"
    _install_loopback_client(etc, tmp_path, "missing" if fault == "missing-pem" else "combined")
    if fault == "missing-ca":
        (directory / "mtls_ca.pem").unlink()
    elif fault in ("wrong-key", "bad-key"):
        # A present separate key takes precedence even over a valid combined identity.
        key = (etc / "key.pem").read_bytes() if fault == "wrong-key" else b"invalid"
        (directory / "mtls_client.key").write_bytes(key)
    assert _jobs._port_ready(8443) is False


def _install_loopback_client(etc, tmp_path, identity):
    from spoolwarden import pairing

    trusted = tmp_path / "trusted-client"
    pairing.make_cert("trusted-client", [], trusted)
    directory = etc / "enterprise"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mtls_ca.pem").write_bytes((trusted / "cert.pem").read_bytes())
    if identity != "missing":
        installed = trusted
        if identity == "wrong":
            installed = tmp_path / "untrusted-client"
            pairing.make_cert("untrusted-client", [], installed)
        cert = (installed / "cert.pem").read_bytes()
        key = (installed / "key.pem").read_bytes()
        if identity == "combined":
            cert += key
        else:
            (directory / "mtls_client.key").write_bytes(key)
        (directory / "mtls_client.pem").write_bytes(cert)


@pytest.mark.parametrize("identity", ["ordinary", "separate", "combined", "missing", "wrong"])
def test_old_https_origin_serves_only_this_job_and_drives_verified_navigation(env, monkeypatch, tmp_path, identity):
    """Exercise both TLS sockets and the shipped poller across a simulated restart."""
    import asyncio
    import ssl
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    import httpx
    from fakes import serving
    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse
    from starlette.routing import Route

    from spoolwarden import pairing

    node = _node()
    if not node:
        _missing("port navigation requires Node 22 or later")
    etc = config.paths().etc
    pairing.make_cert("port-test", [], etc)
    tls = dict(ssl_certfile=str(etc / "cert.pem"), ssl_keyfile=str(etc / "key.pem"), lifespan="off")
    trust = ssl.create_default_context(cafile=tls["ssl_certfile"])
    trust.check_hostname = False  # self-signed test certificate issued to port-test, loopback transport
    trust.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN

    async def setup(request):
        return HTMLResponse("<!doctype html><link rel=stylesheet href='/setup/setup.css'>")

    app = Starlette(routes=[Route("/setup", setup)])
    monkeypatch.setattr(port_handoff, "_bind", _loopback)
    monkeypatch.setattr(port_handoff, "_launch", _ThreadChild)
    old = serving.start(app, sock=_loopback(0), **tls)
    origin = f"https://127.0.0.1:{old.port}"
    cfg = config.load()
    cfg["port"] = old.port
    config.save(cfg)
    probe_started = threading.Event()
    release = threading.Event()
    real_probe = _jobs._port_ready
    verified = identity not in ("missing", "wrong")
    attempts = []

    async def probe_once(port, context, pin):
        # The listener is already running. One real handshake suffices for rejection cases.
        attempts.append(port)
        async with asyncio.timeout(2):
            return await _jobs._setup_available(port, context, pin)

    if not verified:
        monkeypatch.setattr(_jobs, "_wait_for_port", probe_once)

    def controlled_probe(port):
        probe_started.set()
        assert release.wait(12), "test did not release the destination probe"
        return real_probe(port)

    def restart(name, cmd, fh):
        assert name == "port_change"
        old.stop()
        cfg["port"] = int(cmd[-2])
        config.save(cfg)
        return 0

    monkeypatch.setattr(_jobs, "_exec_job_cmd", restart)
    monkeypatch.setattr(_jobs, "_port_ready", controlled_probe)
    with serving.bind() as destination, httpx.Client(verify=trust, trust_env=False, timeout=2.0) as client:
        port = destination.getsockname()[1]
        started = helper.handle({"op": "port_change", "code": CODE, "port": port})
        job_id = started["job_id"]
        endpoint = f"{origin}/setup/api/job?job_id={job_id}"
        new = None
        try:
            # Close the first connection on the client before the simulated restart.
            assert client.get(origin + "/setup", headers={"Connection": "close"}).status_code == 200
            with ThreadPoolExecutor(max_workers=1) as executor:
                job = executor.submit(helper.run_job, "port_change")
                try:
                    assert probe_started.wait(5)
                    deadline = time.monotonic() + 4
                    while True:
                        try:
                            pending = client.get(endpoint)
                            break
                        except httpx.TransportError:
                            if time.monotonic() >= deadline:
                                pytest.fail("old HTTPS origin stopped answering before readiness was verified")
                            time.sleep(0.05)
                    assert pending.status_code == 200
                    assert pending.json()["job_id"] == job_id and pending.json()["running"]
                    assert pending.json().get("ready_port") is None
                    assert set(pending.json()) <= {"name", "job_id", "running", "exit", "lost"}
                    assert "no-store" in pending.headers["cache-control"]
                    assert client.get(endpoint + "&job_id=" + job_id).status_code in (400, 403, 404)
                    assert client.get(endpoint + "&log=1").status_code in (400, 403, 404)
                    for path in ("/setup", "/setup/api/job", "/setup/api/job/log", "/setup/api/state",
                                 "/setup/api/job?job_id=" + "0" * 32):
                        assert client.get(origin + path).status_code in (400, 403, 404, 405)
                    assert client.post(endpoint).status_code in (403, 404, 405)
                    if identity != "ordinary":
                        # Only the destination requires mTLS. Leave the old Setup session guard unchanged.
                        _install_loopback_client(etc, tmp_path, identity)
                        monkeypatch.setattr(_jobs, "_probe_mtls", lambda cfg: True)
                        tls.update(ssl_cert_reqs=ssl.CERT_REQUIRED,
                                   ssl_ca_certs=str(etc / "enterprise" / "mtls_ca.pem"))
                    new = serving.start(app, sock=destination, **tls)
                    release.set()
                    deadline = time.monotonic() + 5
                    while True:
                        reply = client.get(endpoint)
                        assert reply.status_code == 200
                        status = reply.json()
                        if not status["running"]:
                            break
                        assert time.monotonic() < deadline
                        time.sleep(0.05)
                    assert status["job_id"] == job_id
                    if verified:
                        assert status["ready_port"] == port
                    else:
                        assert "ready_port" not in status
                        assert attempts == ([port] if identity == "wrong" else [])
                    assert status["exit"] == 0 and status["lost"] is False
                    assert set(status) <= {"name", "job_id", "running", "exit", "lost", "ready_port"}
                finally:
                    release.set()
                assert job.result(timeout=12) == 0
                with _loopback(old.port) as reused:
                    reused.listen()
        finally:
            old.stop()
            if new is not None:
                new.stop()

    # Feed the actual old-origin response to the shipped JS, including the exact job URL it requested.
    source = (STATIC / "setup_settings_system.js").read_text(encoding="utf-8")
    wait = source[source.index("function waitNewPort("):source.index("function openPortDialog(")]
    script = wait + """
const [origin, port, status] = JSON.parse(process.argv[1]);
const calls = [], navigation = [];
Object.assign(globalThis, {
  location:{origin, href:origin+"/setup", replace:url=>navigation.push(url)},
  api:async path=>{ calls.push(new URL("/setup/api/"+path,origin).href); return status; },
  SW:{t:key=>key}, followApply(){}, say(){}, h:(tag,attrs)=>({tag,...attrs}), setTimeout:()=>1
});
waitNewPort(port, {}, status.job_id);
setImmediate(()=>console.log(JSON.stringify({calls,navigation})));
"""
    run = subprocess.run([node, "-e", script, json.dumps([origin, port, status])],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        "calls": [endpoint], "navigation": [f"https://127.0.0.1:{port}/setup#settings/network"] if verified else [],
    }


def test_finished_port_job_does_not_prove_destination_is_ready():
    node = _node()
    if not node:
        _missing("port readiness requires Node 22 or later")
    source = (STATIC / "setup_settings_system.js").read_text(encoding="utf-8")
    script = source[source.index("function waitNewPort("):source.index("function openPortDialog(")] + """
const id = "a".repeat(32);
const finished = {name:"port_change", job_id:id, next:2, running:false, lost:false, exit:0};
const ready = {...finished, ready_port:8443};
async function scenario(reply, elapsed = 0) {
  const navigation = [], links = [], messages = [], requests = [], timers = [];
  let now = 100;
  Date.now = () => now;
  Object.assign(globalThis, {
    location:{href:"https://kit.invalid:8710/setup#settings/network", origin:"https://kit.invalid:8710",
              replace:url => navigation.push(url)},
    SW:{t:(key, vars) => vars?.address ? key + " " + vars.address : key},
    followApply(){}, setTimeout:fn => timers.push(fn), clearTimeout(){},
    h:(tag, attrs) => ({tag, ...attrs}),
    say:(box, value) => {
      const parts = Array.isArray(value) ? value : [value];
      for (const item of parts) if (item?.href) links.push({href:item.href, label:item.textContent, at:now});
      messages.push(parts.join(""));
    },
    fetch:async url => {requests.push(String(url)); throw new TypeError("unexpected browser probe");},
    api:async path => {requests.push(path); now += elapsed; return reply;}
  });
  waitNewPort(8443, {}, id);
  await new Promise(setImmediate);
  now += 91000;
  if (timers.length) await timers.shift()();
  return {navigation, links, messages, requests};
}
(async () => {
  const out = {};
  for (const [name, reply] of Object.entries({
      exitOnly:finished, stale:{...ready,job_id:"b".repeat(32)}, wrongPort:{...ready,ready_port:8444},
      wrongJob:{...ready,name:"apply"}, lost:{...ready,lost:true}, running:{...ready,running:true},
      failed:{...ready,exit:1}, ready
  })) out[name] = await scenario(reply);
  out.late = await scenario(ready, 91000);
  console.log(JSON.stringify(out));
})();
"""
    run = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    cases = json.loads(run.stdout)
    target = "https://kit.invalid:8443/setup#settings/network"
    for name, result in cases.items():
        assert result["requests"] == ["job?job_id=" + "a" * 32], name
        assert result["navigation"] == ([target] if name == "ready" else []), name
        if name in ("ready", "failed"):
            assert result["links"] == [], name
        else:
            link, = result["links"]
            assert link["href"] == target and link["label"] == f"port_unverified_link {target}", name
            if name in ("running", "wrongJob", "stale", "late"):
                assert link["at"] >= 90100, name


@pytest.mark.parametrize("exit_code, verified", [(0, True), (0, False), (1, False)])
def test_job_readiness_is_bound_to_one_submission_and_port(env, monkeypatch, exit_code, verified):
    probes = []
    monkeypatch.setattr(_jobs, "_port_ready", lambda port: probes.append(port) or verified)
    monkeypatch.setattr(_jobs, "_exec_job_cmd", lambda name, cmd, fh: exit_code)
    first = helper.handle({"op": "port_change", "code": CODE, "port": 8443})
    assert first["ok"] and first.get("job_id")
    assert helper.run_job("port_change") == exit_code
    assert probes == ([8443] if exit_code == 0 else [])
    for with_text in (True, False):
        status = jobs.view(0, with_text=with_text)
        assert status["job_id"] == first["job_id"]
        assert status["exit"] == exit_code and not status["running"]
        assert status.get("ready_port") == (8443 if verified else None)

    # The same target and same exit code cannot make a previous verification current.
    second = helper.handle({"op": "port_change", "code": CODE, "port": 8443})
    assert second["ok"] and second["job_id"] != first["job_id"]
    monkeypatch.setattr(_jobs, "_port_ready", lambda port: False)
    assert helper.run_job("port_change") == exit_code
    status = jobs.view(0)
    assert status["job_id"] == second["job_id"]
    assert status.get("ready_port") is None
