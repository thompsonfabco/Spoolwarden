"""Two subprocesses of the isolated AT-033 fixture. Only synthetic, fixed namespace addresses are used."""
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import threading
import traceback
import time


_HUB = "hub.pm109.test"  # Test-only certificate and DNS identity.
_HUB_IPS = ("192.0.2.2", "fd00:109:1::2")  # Fixed dual-stack Hub namespace addresses.
_PRINTER = "198.51.100.2"  # Reserved documentation address inside the isolated printer VLAN.
_DEVICE = "pm109-fixture"  # Local synthetic printer registry identity.


class FixtureProvider:
    """Read the synthetic printer through the only backend operation permitted by the fixture."""
    def __init__(self):
        self._report = None

    def state(self, printer):
        if printer != _DEVICE:
            return "offline"
        conn = http.client.HTTPConnection(_PRINTER, 7125, timeout=2)
        self._report = None
        try:
            conn.request("GET", "/printer/objects/query?print_stats&display_status")
            answer = conn.getresponse()
            if answer.status != 200:
                return "offline"
            payload = json.loads(answer.read(8193))
            if payload.get("fixture") != "pm109-read-only":
                return "offline"
            status = payload["result"]["status"]
            self._report = {"gcode_state": "RUNNING" if status["print_stats"]["state"] == "printing" else "UNKNOWN",
                            "percent": 100*status["display_status"]["progress"], "updated": payload["observed_at"]}
            return "connected"
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return "offline"
        finally:
            conn.close()

    def production_status(self, printer):
        return self._report if printer == _DEVICE else None


def _hub(root):
    import uvicorn
    from spoolwarden.api import create_app
    from spoolwarden.bridge.family import Printers
    from spoolwarden.plugins.print_management.external_runs import ExternalRuns

    # Verify the isolated Hub address is local before opening any backend connection.
    with socket.socket() as check:
        check.bind((_HUB_IPS[0], 0))
    provider = Printers(klipper=FixtureProvider())
    collector = ExternalRuns(provider.production_fleet)
    stop = threading.Event()
    def poll():
        while not stop.is_set():
            collector.tick()
            stop.wait(2)
    thread = threading.Thread(target=poll, daemon=True)
    app = create_app(sm=object(), printers=provider, mapper=object())
    settings = uvicorn.Config(app, access_log=False, proxy_headers=False, log_level="warning",
                              ssl_keyfile=str(root/"key.pem"), ssl_certfile=str(root/"cert.pem"))
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(("::", 8765))
        sock.listen(16)
        thread.start()
        try:
            uvicorn.Server(settings).run(sockets=[sock])
        finally:
            stop.set()
            thread.join(timeout=5)


def _request(root, ip, path, token=None, *, stream=False):
    ctx = ssl.create_default_context(cafile=str(root/"ca.pem"))
    conn = http.client.HTTPSConnection(_HUB, 8765, context=ctx, timeout=4)
    try:
        conn.sock = ctx.wrap_socket(socket.create_connection((ip, 8765), timeout=4), server_hostname=_HUB)
        conn.request("GET", path, headers={"Authorization": "Bearer "+token} if token else {})
        response = conn.getresponse()
        if stream and response.status == 200:
            if response.headers.get_content_type() != "text/event-stream":
                raise ValueError("unexpected subscription media type")
            for _ in range(8):
                line = response.readline(8192)
                if line.startswith(b"data: "):
                    return response.status, json.loads(line[6:])
            raise ValueError("missing bounded snapshot frame")
        return response.status, json.loads(response.read(8192))
    finally:
        conn.close()


def _client(root):
    fixture = json.loads((root/"client.json").read_text())
    answers = {r[4][0] for r in socket.getaddrinfo(_HUB, 8765, type=socket.SOCK_STREAM)}
    if answers != set(_HUB_IPS):
        raise ValueError("fixture DNS differs from the isolated address pair")
    path = "/api/production/v1/gateway/endpoints/"+fixture["endpoint"]
    checks = []
    for ip in _HUB_IPS:
        deadline = time.monotonic()+20
        while True:
            status, frame = _request(root, ip, path+"/status", fixture["token"])
            if status == 200 and frame.get("connection_state") == "connected":
                break
            if time.monotonic() >= deadline:
                raise ValueError("no fresh authorized fixture observation")
            time.sleep(0.2)
        if (frame["stale"] or frame["printer_state"] != "printing" or frame["progress_percent"] != 37
                or frame["endpoint_id"] != fixture["endpoint"] or frame["observed_at_utc"] is None):
            raise ValueError("unexpected fixture projection")
        if any(marker in json.dumps(frame) for marker in (_PRINTER, _DEVICE, ":7125", "access_code")):
            raise ValueError("fixture projection exposed backend details")
        anon, _ = _request(root, ip, path+"/status")
        foreign, _ = _request(root, ip, path+"/status", fixture["foreign"])
        sse, snapshot = _request(root, ip, path+"/events", fixture["token"], stream=True)
        if (anon, foreign, sse) != (401, 404, 200) or snapshot.get("progress_percent") != 37 or snapshot["stale"]:
            raise ValueError("fixture scope or stream check failed")
        checks.append({"family": "ipv6" if ":" in ip else "ipv4", "status": status, "stream": sse,
                       "anonymous": anon, "foreign": foreign, "progress_percent": frame["progress_percent"]})
    print(json.dumps({"hub_tls_verified": True, "gateway": checks}, sort_keys=True), flush=True)


def _main():
    mode, name = sys.argv[1:]
    root = Path(name).resolve().parent
    if os.stat("/proc/self/ns/net").st_ino == int((root/"parent-namespace").read_text()):
        raise SystemExit("AT-033 must run inside its isolated network namespace")
    if mode == "hub":
        _hub(root)
    elif mode == "client":
        _client(root)
    else:
        raise SystemExit("unknown fixture mode")

if __name__ == "__main__":
    try:
        _main()
    except Exception as exc:
        trace = traceback.extract_tb(exc.__traceback__)
        origin = next((f for f in reversed(trace) if Path(f.filename).resolve() == Path(__file__).resolve()), trace[-1])
        mode = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ("hub", "client") else "setup"
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) in {
            "unexpected subscription media type", "missing bounded snapshot frame", "no fresh authorized fixture observation",
            "unexpected fixture projection", "fixture projection exposed backend details", "fixture scope or stream check failed",
            "fixture DNS differs from the isolated address pair"} else "process failure"
        print(f"AT033_PROCESS_ERROR {mode} {type(exc).__name__} {origin.name}:{origin.lineno} "
              f"errno={getattr(exc, 'errno', None)} {reason}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
