"""Hub and Client subprocesses for the 3-VLAN isolated print-management boundary suite."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import json
import os
from pathlib import Path
import queue
import socket
import ssl
import sys
import threading
import time
import traceback
from types import SimpleNamespace
import urllib.request
from uuid import UUID, uuid4


_HUB = "hub.pm109.test"  # Test-only certificate and DNS identity.
_HUB_IPS = ("192.0.2.2", "fd00:109:1::2")  # Fixed dual-stack Hub namespace addresses.
_PRINTER = "198.51.100.2"  # Reserved documentation address inside the isolated printer VLAN.
_DEVICE = "pm109-fixture"  # Local synthetic printer registry identity.
_BACKEND_LEAKS = (_PRINTER, "fd00:109:3::2", ":7125", ":8080", "printer.pm109.test", "access_code")  # Forbidden backend markers.


class FixtureProvider:
    """Klipper provider bridging ExternalRuns status polling and KlipperDispatchPort."""

    def __init__(self, device_id: str = _DEVICE) -> None:
        from spoolwarden.bridge.klipper import moonraker

        self._device_id = device_id  # Registered printer identifier served by this fixture.
        self._report = None  # Latest normalized production_status dict.
        self._moonraker = moonraker.Moonraker(_PRINTER, 7125)  # Enrolled Moonraker client in device VLAN.

    def _need(self, printer: str):
        if printer != self._device_id:
            raise KeyError(printer)
        return SimpleNamespace(client=self._moonraker)

    def production_dispatch_port(self, printer: str):
        """Return KlipperDispatchPort for the fixture printer."""
        from spoolwarden.plugins.print_management.dispatch_ports import KlipperDispatchPort

        return KlipperDispatchPort(self, printer) if printer == self._device_id else None

    def state(self, printer: str) -> str:
        """Poll mock Moonraker /printer/objects/query for ExternalRuns."""
        if printer != self._device_id:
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
            raw_state = status["print_stats"]["state"]
            gcode_state = "RUNNING" if raw_state == "printing" else ("IDLE" if raw_state in ("standby", "cancelled", "complete") else "UNKNOWN")
            self._report = {
                "gcode_state": gcode_state,
                "percent": 100 * status["display_status"]["progress"],
                "updated": payload["observed_at"],
            }
            return "connected"
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return "offline"
        finally:
            conn.close()

    def production_status(self, printer: str):
        """Return last observed production_status dict."""
        return self._report if printer == self._device_id else None


async def _proxy_camera_frames(_endpoint_id: str):
    """Stream MJPEG frames from the isolated device :8080/stream via Hub VLAN 101."""
    loop = asyncio.get_running_loop()
    frame_q: queue.Queue[bytes | None] = queue.Queue(maxsize=16)
    stop_evt = threading.Event()

    def _reader():
        try:
            with urllib.request.urlopen(f"http://{_PRINTER}:8080/stream", timeout=5) as resp:
                while not stop_evt.is_set():
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(64)
                    if not chunk:
                        break
                    try:
                        frame_q.put(chunk, timeout=0.5)
                    except queue.Full:
                        pass
        except OSError:
            pass
        finally:
            try:
                frame_q.put(None, timeout=0.2)
            except queue.Full:
                pass

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    try:
        while True:
            chunk = await loop.run_in_executor(None, frame_q.get)
            if chunk is None:
                break
            yield chunk
    finally:
        stop_evt.set()
        thread.join(timeout=2)


class _DispatchTriggerMiddleware:
    """ASGI wrapper that dispatches queued attempt commands via KlipperDispatchPort in at034 mode."""

    def __init__(self, app, printers, fixture: dict) -> None:
        self.app = app  # Wrapped Starlette application.
        self.printers = printers  # Printers registry providing KlipperDispatchPort.
        self.fixture = fixture  # Synthetic at034 fixture identifiers and digests.
        self._last_obs: dict[str, str] = {}  # Correlated running observation IDs keyed by attempt_id.

    def _run_and_observe(self, cmd_id: str, path: str, op_key: str | None = None) -> None:
        from datetime import datetime, timezone
        from spoolwarden.enterprise import store
        from spoolwarden.enterprise.store.repos import production_jobs, production_runs
        from spoolwarden.plugins.print_management import dispatch
        from spoolwarden.plugins.print_management.fleet import Observation, PhysicalSnapshot

        dispatch.execute_command(self.printers, UUID(cmd_id), worker_id="mvlan-at034")
        if not path.endswith("/start"):
            return
        conn = http.client.HTTPConnection(_PRINTER, 7125, timeout=2)
        try:
            conn.request("GET", "/printer/objects/query?print_stats")
            ps = json.loads(conn.getresponse().read(8193))["result"]["status"]["print_stats"]
        finally:
            conn.close()
        if ps.get("state") != "printing" or not ps.get("filename"):
            return
        attempt_id = str(self.fixture["attempt_id"])
        printer_id = str(self.fixture["printer_id"])
        plate_id = str(self.fixture["plate_id"])
        digest = str(self.fixture["digest"])
        cfg_digest = str(self.fixture["cfg_digest"])
        enrollment = int(self.fixture["enrollment"])
        run_id = str(ps["filename"])
        event_epoch = UUID(str(self.fixture["event_epoch"]))
        time.sleep(1.05)
        now_ts = int(time.time())
        now_dt = datetime.fromtimestamp(now_ts, timezone.utc)
        snapshot = PhysicalSnapshot("nozzle-1", "feed-0", "mapping-1", cfg_digest, "physical-1")
        obs = Observation("klipper", 1, 1, now_ts, now_ts, "online", "printing", run_id, (), "e" * 32, physical_snapshot=snapshot)
        with store.get("service").write.task("production_ingest") as tx:
            production_runs.record(tx, printer_id, event_epoch, "collector", obs, [], enrollment)
        obs_id = uuid4()
        with store.get("service").write.task("production_run_observe") as tx:
            obs_res = production_jobs.observe_attempt(
                tx,
                observation_id=obs_id,
                attempt_id=UUID(attempt_id),
                printer_id=printer_id,
                generation=1,
                run=run_id,
                state="running",
                artifact_digest=digest,
                plate_id=UUID(plate_id),
                operation_id=UUID(op_key) if op_key else uuid4(),
                occurred_at=now_dt,
                proof="correlated_run",
                epoch=event_epoch,
                enrollment=enrollment,
            )
            if not isinstance(obs_res, dict) or obs_res.get("outcome") != "ok":
                raise RuntimeError(f"observe_attempt failed: {obs_res}")
        self._last_obs[attempt_id] = str(obs_id)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/__at034/obs/"):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
            if headers.get("authorization") != f"Bearer {self.fixture['token']}":
                raw = json.dumps({"error": "unauthorized"}).encode("utf-8")
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode("ascii"))]})
                await send({"type": "http.response.body", "body": raw, "more_body": False})
                return
            att_key = scope["path"].rsplit("/", 1)[-1]
            raw = json.dumps({"observation_id": self._last_obs.get(att_key)}).encode("utf-8")
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode("ascii"))]})
            await send({"type": "http.response.body", "body": raw, "more_body": False})
            return

        if scope["type"] != "http" or scope.get("method") != "POST" or "/attempts/" not in scope.get("path", ""):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        req_chunks: list[bytes] = []
        status_box = [0]
        chunks: list[bytes] = []

        async def _capture_receive():
            msg = await receive()
            if msg.get("type") == "http.request" and msg.get("body"):
                req_chunks.append(msg["body"])
            return msg

        async def _capture_send(message):
            if message["type"] == "http.response.start":
                status_box[0] = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body") or b"")
            await send(message)

        await self.app(scope, _capture_receive, _capture_send)
        if status_box[0] == 202:
            try:
                payload = json.loads(b"".join(chunks))
                req_payload = json.loads(b"".join(req_chunks)) if req_chunks else {}
                op_key = req_payload.get("operation_key") if isinstance(req_payload, dict) else None
                cmd_id = payload.get("command_id")
                if cmd_id:
                    threading.Thread(target=self._run_and_observe, args=(cmd_id, path, op_key), daemon=True).start()
            except (ValueError, TypeError):
                pass


def _mount_at055_native(app, printers) -> None:
    """Mount real listener.handle_native with MoonrakerAdapter dispatch and live VLAN 103 snapshot."""
    from starlette.routing import Route
    from spoolwarden.api.middleware import _authed
    from spoolwarden.plugins.print_management.gateway import listener

    orig_dispatch = listener.dispatch_native_request

    def _wrapped_dispatch(**kwargs):
        path = str(kwargs.get("path") or "")
        if kwargs.get("profile_id") == "orca-host" and path.startswith(("/server/", "/printer/")):
            kwargs["profile_id"] = "orca-moonraker"
        ctx = dict(kwargs.get("adapter_ctx") or {})
        if "snapshot" not in ctx:
            fleet = getattr(printers, "production_fleet", None)
            snap = None
            if fleet is not None and hasattr(fleet, "klipper"):
                state = fleet.klipper.state(_DEVICE)
                status = fleet.klipper.production_status(_DEVICE) or {}
                snap = {
                    "connection_state": state,
                    "printer_state": "printing" if status.get("gcode_state") == "RUNNING" else "idle",
                    "progress_percent": status.get("percent"),
                    "temperatures_c": {"nozzle": 25.0, "bed": 25.0},
                }
            ctx["snapshot"] = snap or {
                "connection_state": "connected",
                "printer_state": "idle",
                "temperatures_c": {"nozzle": 25.0, "bed": 25.0},
            }
        kwargs["adapter_ctx"] = ctx
        return orig_dispatch(**kwargs)

    listener.dispatch_native_request = _wrapped_dispatch

    async def _native_route(request):
        rest = str(request.path_params.get("rest") or "").lstrip("/")
        request.scope["path"] = "/" + rest
        if hasattr(request, "_url"):
            delattr(request, "_url")
        return await listener.handle_native(request)

    app.router.routes.insert(
        0,
        Route(
            "/api/production/v1/gateway/native/{profile_id}/{id}/{rest:path}",
            _authed(_native_route),
            methods=["GET", "POST"],
        ),
    )


def _hub(root: Path, mode: str) -> None:
    """Start the Hub ASGI server inside VLAN 101 with strict TLS 1.2+."""
    import uvicorn
    from spoolwarden.api import create_app
    from spoolwarden.bridge.family import Printers
    from spoolwarden.plugins.print_management import admission_anchor
    from spoolwarden.plugins.print_management.external_runs import ExternalRuns

    admission_anchor._trusted_owner = os.geteuid

    with socket.socket() as check:
        check.bind((_HUB_IPS[0], 0))
    fixture = json.loads((root / "client.json").read_text()) if (root / "client.json").exists() else {}
    provider = FixtureProvider(device_id=str(fixture.get("printer_id") or _DEVICE))
    printers = Printers(klipper=provider)
    collector = ExternalRuns(printers.production_fleet)
    stop = threading.Event()

    def poll():
        while not stop.is_set():
            collector.tick()
            stop.wait(1.5)

    thread = threading.Thread(target=poll, daemon=True)
    app = create_app(sm=object(), printers=printers, mapper=object())
    if mode == "at055":
        app.state.gateway_camera_source = _proxy_camera_frames
        _mount_at055_native(app, printers)
    elif mode == "at034":
        app = _DispatchTriggerMiddleware(app, printers, fixture)

    settings = uvicorn.Config(
        app,
        access_log=False,
        proxy_headers=False,
        log_level="warning",
        ssl_keyfile=str(root / "key.pem"),
        ssl_certfile=str(root / "cert.pem"),
    )
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(("::", 8765))
        sock.listen(16)
        if mode not in ("at034", "at042"):
            thread.start()
        try:
            uvicorn.Server(settings).run(sockets=[sock])
        finally:
            stop.set()
            if thread.is_alive():
                thread.join(timeout=5)


def _tls_ctx(root: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(root / "ca.pem"))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _request(root: Path, ip: str, method: str, path: str, token: str | None = None, *,
             body: object = None, extra_headers: dict[str, str] | None = None,
             stream: bool = False, timeout: float = 8.0):
    """Send a strict TLS 1.2+ request to Hub on `ip:8765` with SNI `hub.pm109.test`."""
    ctx = _tls_ctx(root)
    conn = http.client.HTTPSConnection(_HUB, 8765, context=ctx, timeout=timeout)
    raw_sock = socket.create_connection((ip, 8765), timeout=timeout)
    conn.sock = ctx.wrap_socket(raw_sock, server_hostname=_HUB)
    headers = dict(extra_headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    payload_bytes = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            payload_bytes = bytes(body)
        else:
            payload_bytes = json.dumps(body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=payload_bytes, headers=headers)
    response = conn.getresponse()
    if stream:
        return conn, response
    try:
        raw = response.read(1024 * 1024)
        parsed = json.loads(raw) if raw else {}
        return response.status, parsed
    finally:
        conn.close()


def _assert_no_leaks(obj: object, *, include_device: bool = False) -> None:
    """Fail if any backend IP, port, or secret marker appears in serialized Hub output."""
    text = json.dumps(obj) if not isinstance(obj, str) else obj
    markers = _BACKEND_LEAKS + ((_DEVICE,) if include_device else ())
    if any(marker in text for marker in markers):
        raise ValueError("fixture projection exposed backend details")


def _wait_connected(root: Path, ip: str, path: str, token: str) -> dict:
    deadline = time.monotonic() + 20
    last = None
    while True:
        status, frame = _request(root, ip, "GET", path + "/status", token)
        last = (status, frame)
        if status == 200 and frame.get("connection_state") == "connected":
            return frame
        if time.monotonic() >= deadline:
            raise ValueError(f"no fresh authorized fixture observation: {last}")
        time.sleep(0.2)


def _client_at033(root: Path, fixture: dict) -> dict:
    path = "/api/production/v1/gateway/endpoints/" + fixture["endpoint"]
    checks = []
    for ip in _HUB_IPS:
        frame = _wait_connected(root, ip, path, fixture["token"])
        if (
            frame["stale"]
            or frame["printer_state"] != "printing"
            or frame["progress_percent"] != 37
            or frame["endpoint_id"] != fixture["endpoint"]
            or frame["observed_at_utc"] is None
        ):
            raise ValueError("unexpected fixture projection")
        _assert_no_leaks(frame, include_device=True)
        anon, _ = _request(root, ip, "GET", path + "/status")
        foreign, _ = _request(root, ip, "GET", path + "/status", fixture["foreign"])
        conn, resp = _request(root, ip, "GET", path + "/events", fixture["token"], stream=True)
        try:
            if resp.status != 200 or resp.headers.get_content_type() != "text/event-stream":
                raise ValueError("unexpected subscription media type")
            snapshot = None
            for _ in range(8):
                line = resp.readline(8192)
                if line.startswith(b"data: "):
                    snapshot = json.loads(line[6:])
                    break
            if snapshot is None:
                raise ValueError("missing bounded snapshot frame")
        finally:
            conn.close()
        if (anon, foreign, resp.status) != (401, 404, 200) or snapshot.get("progress_percent") != 37 or snapshot["stale"]:
            raise ValueError("fixture scope or stream check failed")
        checks.append({
            "family": "ipv6" if ":" in ip else "ipv4",
            "status": 200,
            "stream": resp.status,
            "anonymous": anon,
            "foreign": foreign,
            "progress_percent": frame["progress_percent"],
        })
    return {"hub_tls_verified": True, "gateway": checks}


def _poll_command(root: Path, ip: str, cmd_id: str, token: str, expected_states: tuple[str, ...]) -> dict:
    deadline = time.monotonic() + 20
    while True:
        st, body = _request(root, ip, "GET", f"/api/production/v1/commands/{cmd_id}", token)
        if st != 200:
            raise ValueError(f"command status HTTP {st}")
        _assert_no_leaks(body)
        if body.get("state") in expected_states:
            return body
        if body.get("state") in ("held", "aborted", "failed"):
            raise ValueError(f"command entered unexpected state {body.get('state')}")
        if time.monotonic() >= deadline:
            raise ValueError("command did not finish in time")
        time.sleep(0.15)


def _client_at034(root: Path, fixture: dict) -> dict:
    token = fixture["token"]
    attempt_id = fixture["attempt_id"]
    circuit_id = fixture["circuit_id"]
    readiness_id = fixture["readiness_id"]
    gcode = fixture["gcode"].encode("utf-8")
    gcode_sha = hashlib.sha256(gcode).hexdigest()

    # Verify upload API over IPv6 TLS and full stage->start->cancel over IPv4+IPv6 TLS.
    st_up, up = _request(root, _HUB_IPS[1], "POST", "/api/production/v1/uploads", token,
                         body={"filename": "mvlan_test.gcode", "size": len(gcode), "sha256": gcode_sha})
    if st_up not in (200, 201):
        raise ValueError(f"upload init failed: {st_up} {up}")
    _assert_no_leaks(up)
    upload_id = up["upload_id"]
    st_put, put_res = _request(root, _HUB_IPS[1], "PUT", f"/api/production/v1/uploads/{upload_id}/chunks",
                               token, body=gcode, extra_headers={"Content-Type": "application/octet-stream", "Upload-Offset": "0"})
    if st_put != 200:
        raise ValueError(f"upload chunk failed: {st_put}")
    _assert_no_leaks(put_res)
    st_fin, fin = _request(root, _HUB_IPS[1], "POST", f"/api/production/v1/uploads/{upload_id}/finalize", token, body={})
    if st_fin not in (200, 201):
        raise ValueError(f"upload finalize failed: {st_fin}")
    _assert_no_leaks(fin)

    # Stage via IPv4 TLS (exercises KlipperDispatchPort.stage + SHA-256 readback across v101 -> v103).
    st_stage, stage_body = _request(
        root, _HUB_IPS[0], "POST", f"/api/production/v1/attempts/{attempt_id}/stage", token,
        body={"revision": 1, "circuit_id": circuit_id, "circuit_revision": 1},
    )
    if st_stage != 202:
        raise ValueError(f"stage failed: {st_stage}")
    _assert_no_leaks(stage_body)
    stage_cmd = _poll_command(root, _HUB_IPS[0], stage_body["command_id"], token, ("confirmed", "acknowledged"))

    # Start via IPv6 TLS using the live attempt revision after stage confirmation.
    job_id = fixture["job_id"]
    _, job_detail = _request(root, _HUB_IPS[0], "GET", f"/api/production/v1/jobs/{job_id}", token)
    live_att = next(
        (a for a in (job_detail.get("attempts") or ()) if str(a.get("attempt_id") or a.get("id")) == str(attempt_id)),
        {},
    )
    start_rev = int(live_att.get("revision") or 3)
    start_op_key = str(uuid4())
    st_start, start_body = _request(
        root, _HUB_IPS[1], "POST", f"/api/production/v1/attempts/{attempt_id}/start", token,
        body={
            "revision": start_rev,
            "readiness_id": readiness_id,
            "circuit_id": circuit_id,
            "circuit_revision": 1,
            "operation_key": start_op_key,
        },
    )
    if st_start != 202:
        raise ValueError(f"start failed (att={live_att}): {st_start} {start_body}")
    _assert_no_leaks(start_body)
    start_cmd = _poll_command(root, _HUB_IPS[1], start_body["command_id"], token, ("acknowledged", "confirmed"))

    # Wait for correlated running observation_id, then cancel via IPv4 TLS.
    obs_id = None
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        st_obs, obs_body = _request(root, _HUB_IPS[0], "GET", f"/__at034/obs/{attempt_id}", token)
        if st_obs == 200 and obs_body.get("observation_id"):
            obs_id = obs_body["observation_id"]
            break
        time.sleep(0.15)
    if not obs_id:
        raise ValueError("correlated running observation missing after start")
    _, job_running = _request(root, _HUB_IPS[0], "GET", f"/api/production/v1/jobs/{job_id}", token)
    run_att = next(
        (a for a in (job_running.get("attempts") or ()) if str(a.get("attempt_id") or a.get("id")) == str(attempt_id)),
        {},
    )
    cancel_rev = int(run_att.get("revision") or (start_rev + 2))
    st_cancel, cancel_body = _request(
        root, _HUB_IPS[0], "POST", f"/api/production/v1/attempts/{attempt_id}/cancel", token,
        body={"revision": cancel_rev, "observation_id": obs_id, "circuit_id": circuit_id, "circuit_revision": 1},
    )
    if st_cancel != 202:
        raise ValueError(f"cancel failed (att={run_att}): {st_cancel} {cancel_body}")
    _assert_no_leaks(cancel_body)
    cancel_cmd = _poll_command(root, _HUB_IPS[0], cancel_body["command_id"], token, ("acknowledged", "confirmed"))

    return {
        "hub_tls_verified": True,
        "upload_id": upload_id,
        "stage_state": stage_cmd["state"],
        "start_state": start_cmd["state"],
        "cancel_state": cancel_cmd["state"],
    }


def _client_at055(root: Path, fixture: dict) -> dict:
    ep = fixture["endpoint"]
    token = fixture["token"]
    path = f"/api/production/v1/gateway/endpoints/{ep}"
    native_base = f"/api/production/v1/gateway/native/orca-host/{ep}"
    family_results = []
    last_cursor = None

    boundary = "----pm109mvlanboundary"
    upload_body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="print"\r\n\r\n'
        "true\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="mvlan_native.gcode"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
        "; mvlan native upload\nG28\nM84\n\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    for ip in _HUB_IPS:
        frame = _wait_connected(root, ip, path, token)
        _assert_no_leaks(frame)
        last_cursor = frame.get("cursor")

        # Exercise real native Moonraker protocol endpoints over TLS via listener.handle_native.
        st_info, info_body = _request(root, ip, "GET", native_base + "/server/info", token)
        if st_info != 200:
            raise ValueError(f"native /server/info failed: {st_info} {info_body}")
        _assert_no_leaks(info_body)

        st_qry, qry_body = _request(
            root, ip, "GET", native_base + "/printer/objects/query?print_stats&heater_bed&extruder", token,
        )
        if st_qry != 200:
            raise ValueError(f"native /printer/objects/query failed: {st_qry} {qry_body}")
        _assert_no_leaks(qry_body)

        st_roots, roots_body = _request(root, ip, "GET", native_base + "/server/files/roots", token)
        if st_roots != 200 or "/virtual/gcodes" not in json.dumps(roots_body):
            raise ValueError(f"native /server/files/roots failed: {st_roots} {roots_body}")
        _assert_no_leaks(roots_body)

        st_up, up_body = _request(
            root, ip, "POST", native_base + "/server/files/upload", token,
            body=upload_body,
            extra_headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "X-File-Name": "mvlan_native.gcode",
            },
        )
        up_item = up_body.get("result") or up_body
        if st_up not in (201, 202) or up_item.get("outcome") != "quarantined" or up_item.get("quarantine_only") is not True:
            raise ValueError(f"native /server/files/upload did not quarantine: {st_up} {up_body}")
        _assert_no_leaks(up_body)

        d_conn, d_resp = _request(root, ip, "GET", path + "/device", token, stream=True)
        try:
            d_html = d_resp.read(65536).decode("utf-8", errors="replace")
            if d_resp.status != 200:
                raise ValueError(f"device html failed: {d_resp.status}")
            if d_resp.getheader("Cache-Control") != "private, no-store":
                raise ValueError(f"unexpected Cache-Control: {d_resp.getheader('Cache-Control')}")
            if not d_resp.getheader("Content-Security-Policy"):
                raise ValueError("missing Content-Security-Policy header on /device")
            _assert_no_leaks(d_html)
        finally:
            d_conn.close()

        # Gateway submit holds as quarantined (no auto-start).
        st_sub, sub_body = _request(root, ip, "POST", path + "/submit", token, body={"filename": "mvlan_part.gcode"})
        if st_sub != 202 or sub_body.get("outcome") != "quarantined" or sub_body.get("quarantine_only") is not True:
            raise ValueError(f"unexpected submit outcome: {st_sub} {sub_body}")
        _assert_no_leaks(sub_body)

        # Real seeded unapproved attempt start command is strictly refused with 403 or 409 (never 404).
        st_cmd, cmd_body = _request(
            root, ip, "POST", path + "/commands", token,
            body={
                "action": "start",
                "attempt_id": fixture["unapproved_attempt_id"],
                "attempt_revision": int(fixture["unapproved_attempt_revision"]),
                "operation_key": str(uuid4()),
            },
        )
        if st_cmd not in (403, 409):
            raise ValueError(f"unapproved start was not strictly refused (403/409): {st_cmd} {cmd_body}")
        _assert_no_leaks(cmd_body)
        family_results.append({
            "family": "ipv6" if ":" in ip else "ipv4",
            "server_info": st_info,
            "objects_query": st_qry,
            "files_roots": st_roots,
            "files_upload": st_up,
            "device_html": d_resp.status,
            "submit": st_sub,
            "start_refused": st_cmd,
        })

    # Issue camera ticket, stream frames via X-Media-Ticket, then PATCH endpoint (disables & bumps revision) and verify <=5s closure + 409 reset.
    st_tick, tick_body = _request(root, _HUB_IPS[0], "POST", path + "/camera", token, body={})
    if st_tick != 201 or not tick_body.get("ticket"):
        raise ValueError(f"ticket issue failed: {st_tick} {tick_body}")
    _assert_no_leaks(tick_body)

    conn, resp = _request(
        root, _HUB_IPS[1], "GET", path + "/camera", None,
        extra_headers={"X-Media-Ticket": tick_body["ticket"]},
        stream=True, timeout=6.0,
    )
    try:
        if resp.status != 200:
            raise ValueError(f"camera stream HTTP {resp.status}")
        first_chunk = resp.read(256)
        if b"FAKEJPEG" not in first_chunk:
            raise ValueError("camera stream missing FAKEJPEG frame")
        # PATCH endpoint (bumps revision and disables enabled), revoking stream within <=5s.
        t0 = time.monotonic()
        st_rev1, rev1 = _request(root, _HUB_IPS[0], "PATCH", path, token, body={"revision": 1, "display_name": "Revised MVLAN"})
        if st_rev1 != 200:
            raise ValueError(f"revision bump failed: {st_rev1} {rev1}")
        while True:
            more = resp.readline()
            if not more:
                break
            if time.monotonic() - t0 > 5.0:
                raise ValueError("camera stream did not terminate within 5s")
        close_elapsed = time.monotonic() - t0
    finally:
        conn.close()

    # Stale cursor after PATCH revision bump triggers 409 / snapshot_required.
    st_ev, ev_body = _request(root, _HUB_IPS[0], "GET", f"{path}/events?cursor={last_cursor}", token)
    if st_ev != 409 or ev_body.get("error") != "snapshot_required":
        raise ValueError(f"expected 409 snapshot_required, got {st_ev} {ev_body}")

    return {
        "hub_tls_verified": True,
        "families": family_results,
        "revision_reset_status": st_ev,
        "revision_reset_error": ev_body.get("error"),
        "camera_revoked_close_s": round(close_elapsed, 3),
    }


def _dispatch_at042(root: Path, phase: str) -> None:
    """Execute real dispatch.execute_command for at042 pre/post phases inside VLAN 101."""
    from spoolwarden.bridge.family import Printers
    from spoolwarden.plugins.print_management import admission_anchor, dispatch

    admission_anchor._trusted_owner = os.geteuid
    fixture = json.loads((root / "client.json").read_text())
    printer_id = str(fixture.get("printer_id") or _DEVICE)
    provider = FixtureProvider(device_id=printer_id)
    printers = Printers(klipper=provider)

    if phase == "pre":
        # Stage the deterministic G-code artifact on the VLAN 103 printer before executing cmd_pre.
        fname = f"sw-{UUID(fixture['attempt_pre']).hex}-{fixture['digest']}.gcode"
        boundary = "----pm109at042stage"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{fname}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
            f"{fixture['gcode']}\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        conn = http.client.HTTPConnection(_PRINTER, 7125, timeout=5)
        try:
            conn.request(
                "POST",
                "/server/files/upload",
                body=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            resp = conn.getresponse()
            if resp.status not in (200, 201):
                raise RuntimeError(f"at042 pre upload failed: {resp.status}")
        finally:
            conn.close()
        import psycopg

        with psycopg.connect(fixture["owner_dsn"], autocommit=True) as owner_conn:
            owner_conn.execute(
                "UPDATE production.printer_guard SET ready_report=clock_timestamp(), ready_snapshot=%s::jsonb WHERE printer_id=%s",
                (fixture["snap_json"], printer_id),
            )
        res_pre = dispatch.execute_command(printers, UUID(fixture["cmd_pre"]), worker_id="mvlan-at042")
        if res_pre.get("state") not in ("acknowledged", "confirmed"):
            raise RuntimeError(f"at042 pre start failed: {res_pre}")
    elif phase == "post":
        import psycopg
        from spoolwarden.enterprise import store
        from spoolwarden.enterprise.store.repos import production_automation

        # Release attempt_pre's claim, claim attempt_post, and refresh guard snapshot before readiness + enqueue.
        with psycopg.connect(fixture["owner_dsn"], autocommit=True) as owner_conn:
            owner_conn.execute(
                "UPDATE production.execution_claim SET state='released' WHERE attempt_id=%s",
                (fixture["attempt_pre"],),
            )
            owner_conn.execute(
                "INSERT INTO production.execution_claim(attempt_id,printer_id,generation,lease_owner,lease_until,state) "
                "VALUES(%s,%s,1,'adapter',now()+interval '1 hour','active')",
                (fixture["attempt_post"], printer_id),
            )
            owner_conn.execute(
                "UPDATE production.printer_guard SET ready_report=clock_timestamp(), ready_snapshot=%s::jsonb WHERE printer_id=%s",
                (fixture["snap_json"], printer_id),
            )
            cur_idle_epoch = owner_conn.execute(
                "SELECT idle_epoch FROM production.printer_guard WHERE printer_id=%s",
                (printer_id,),
            ).fetchone()[0]

        # Now that cmd_pre consumed rdy_pre, confirm readiness for plate_post and enqueue cmd_post.
        with store.get("service").write.user(hashlib.sha256(fixture["token"].encode("utf-8")).digest()) as (tx, _):
            tx.cur.execute(
                "SELECT api.production_confirm_readiness(%s, %s::uuid, 1, %s::uuid, %s, %s::jsonb, %s::uuid, 1, %s::jsonb)",
                (
                    printer_id,
                    fixture["plate_post"],
                    fixture["qual_id"],
                    int(cur_idle_epoch),
                    fixture["snap_json"],
                    fixture["circuit_id"],
                    json.dumps({
                        "bed_cleared": True,
                        "plate_checked": True,
                        "tool_checked": True,
                        "filament_checked": True,
                        "area_safe": True,
                    }),
                ),
            )
            rdy_res = tx.cur.fetchone()[0]
        if not isinstance(rdy_res, dict) or not rdy_res.get("readiness_id"):
            raise RuntimeError(f"at042 post readiness failed: {rdy_res}")
        with store.get("service").write.task("production_automation") as tx:
            enq_post = production_automation.enqueue_automated_command(
                tx,
                attempt_id=UUID(fixture["attempt_post"]),
                action="start",
                attempt_revision=int(fixture["attempt_post_rev"]),
                operation_key=uuid4(),
                epoch=UUID(fixture["epoch"]),
                readiness_id=UUID(str(rdy_res["readiness_id"])),
                circuit_id=UUID(fixture["circuit_id"]),
                circuit_revision=1,
                config_revision=1,
                grant_id=UUID(fixture["grant_id"]),
                latch_generation=int(fixture["latch_generation"]),
            )
        if enq_post.get("outcome") not in ("queued", "ok"):
            raise RuntimeError(f"at042 post enqueue failed: {enq_post}")
        cmd_post_id = str(enq_post["command_id"])
        (root / "cmd_post.txt").write_text(cmd_post_id, encoding="utf-8")

        orig_port_fn = printers.production_dispatch_port

        def _post_port(pid: str):
            port = orig_port_fn(pid)
            if port is None:
                return None
            orig_start = port.start

            def _start_with_guard_first(attempt_id, *, review=None, pre_send_check=None):
                if pre_send_check is not None:
                    pre_send_check()
                return orig_start(attempt_id, review=review, pre_send_check=pre_send_check)

            port.start = _start_with_guard_first
            return port

        printers.production_dispatch_port = _post_port
        with psycopg.connect(fixture["owner_dsn"], autocommit=True) as owner_conn:
            owner_conn.execute(
                "UPDATE production.printer_guard SET ready_report=clock_timestamp(), ready_snapshot=%s::jsonb WHERE printer_id=%s",
                (fixture["snap_json"], printer_id),
            )
        res_post = dispatch.execute_command(printers, UUID(cmd_post_id), worker_id="mvlan-at042")
        if res_post.get("state") != "rejected":
            raise RuntimeError(f"at042 post start did not reject: {res_post}")
    else:
        raise ValueError(f"unknown at042 phase: {phase}")


def _client_at042(root: Path, fixture: dict, phase: str) -> dict:
    token = fixture["token"]
    if phase == "pre":
        cmd_id = fixture["cmd_pre"]
    elif phase == "post":
        cmd_path = root / "cmd_post.txt"
        cmd_id = cmd_path.read_text(encoding="utf-8").strip() if cmd_path.exists() else fixture["cmd_post"]
    else:
        raise ValueError(f"unknown at042 phase: {phase}")
    results = []
    for ip in _HUB_IPS:
        st, body = _request(root, ip, "GET", f"/api/production/v1/commands/{cmd_id}", token)
        if st != 200:
            raise ValueError(f"command status HTTP {st}: {body}")
        _assert_no_leaks(body)
        results.append({"family": "ipv6" if ":" in ip else "ipv4", "status": st, "state": body.get("state"), "body": body})
    if phase == "pre":
        if not all(r["state"] in ("acknowledged", "confirmed") for r in results):
            raise ValueError(f"expected pre command acknowledged/confirmed: {results}")
    else:
        if not all(r["state"] == "rejected" for r in results):
            raise ValueError(f"expected post command rejected: {results}")
    return {"hub_tls_verified": True, "phase": phase, "command_state": results[0]["state"], "checks": results}


def _client(root: Path, mode: str, phase: str | None) -> None:
    fixture = json.loads((root / "client.json").read_text())
    answers = {r[4][0] for r in socket.getaddrinfo(_HUB, 8765, type=socket.SOCK_STREAM)}
    if answers != set(_HUB_IPS):
        raise ValueError("fixture DNS differs from the isolated address pair")
    if mode == "at033":
        out = _client_at033(root, fixture)
    elif mode == "at034":
        out = _client_at034(root, fixture)
    elif mode == "at055":
        out = _client_at055(root, fixture)
    elif mode == "at042":
        out = _client_at042(root, fixture, phase or "pre")
    else:
        raise ValueError(f"unknown mode: {mode}")
    print(json.dumps(out, sort_keys=True), flush=True)


def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("hub", "client", "dispatch"))
    parser.add_argument("mode", choices=("at033", "at034", "at055", "at042"))
    parser.add_argument("context")
    parser.add_argument("--phase")
    opts = parser.parse_args()
    root = Path(opts.context).resolve().parent
    if os.stat("/proc/self/ns/net").st_ino == int((root / "parent-namespace").read_text()):
        raise SystemExit("multivlan worker must run inside its isolated network namespace")
    if opts.role == "hub":
        _hub(root, opts.mode)
    elif opts.role == "dispatch":
        _dispatch_at042(root, opts.phase or "pre")
    else:
        _client(root, opts.mode, opts.phase)


if __name__ == "__main__":
    try:
        _main()
    except Exception as exc:
        trace = traceback.extract_tb(exc.__traceback__)
        origin = next((f for f in reversed(trace) if Path(f.filename).resolve() == Path(__file__).resolve()), trace[-1])
        role = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ("hub", "client", "dispatch") else "setup"
        print(
            f"MVLAN_PROCESS_ERROR {role} {type(exc).__name__} {origin.name}:{origin.lineno} "
            f"errno={getattr(exc, 'errno', None)} {exc}",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1) from None
