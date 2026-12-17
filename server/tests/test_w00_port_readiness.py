"""X0390. Only this port job's verified destination can trigger navigation."""
import json
import subprocess

import pytest

from spoolwarden import helper
from spoolwarden.helper import _jobs
from spoolwarden.setup_console import jobs
from test_hub_page_audit import _missing, _node
from test_setup_page import CODE, STATIC, env  # noqa: F401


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
    SW:{t:key => key}, followApply(){}, setTimeout:fn => timers.push(fn), clearTimeout(){},
    h:(tag, attrs) => ({tag, ...attrs}),
    say:(box, value) => {
      const parts = Array.isArray(value) ? value : [value];
      for (const item of parts) if (item?.href) links.push(item.href);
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
        assert result["requests"] == ["job"], name
        assert result["navigation"] == ([target] if name == "ready" else []), name
        if name != "ready":
            assert result["links"] == [], name
    for name in ("exitOnly", "stale", "wrongPort", "late"):
        assert target in cases[name]["messages"][-1], name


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
