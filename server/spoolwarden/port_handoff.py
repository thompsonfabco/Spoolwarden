"""Temporary, unprivileged status endpoint for one verified Hub port move."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import struct
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from urllib.parse import urlsplit

from . import config, hostaddr

_INIT = struct.Struct("!H32sd")  # Destination, submission ID and monotonic expiry on the private channel.


def _allowed(request, old_port, job_id):
    if (request.method != "GET" or request.scope["scheme"] != "https"
            or request.scope["path"] != "/setup/api/job"
            or request.scope["query_string"] != f"job_id={job_id}".encode("ascii")
            or "upgrade" in request.headers or request.client is None):
        return False
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or request.headers.getlist("origin") not in ([], ["https://" + hosts[0]]):
        return False
    try:
        authority = urlsplit("https://" + hosts[0])
        return (authority.hostname and authority.username is None and not authority.path
                and not authority.query and not authority.fragment and (443 if authority.port is None else authority.port) == old_port
                and hostaddr.reachable(ipaddress.ip_address(request.client.host)))
    except ValueError:
        return False


def status_app(old_port, job_id, status):
    from starlette.requests import Request
    from starlette.responses import Response
    from .setup_page import Refused, SetupPage

    def no_helper(*args, **kwargs):
        raise Refused(403, "Unavailable during port change")

    async def snapshot(request, body):
        return {k: status[k] for k in ("name", "job_id", "running", "exit", "lost", "ready_port") if k in status}

    guarded = SetupPage(helper=no_helper).guard(snapshot)

    async def app(scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close"})
            return
        request = Request(scope, receive)
        if _allowed(request, old_port, job_id):
            response = await guarded(request)
        else:
            response = Response(status_code=403, headers={"Cache-Control": "no-store"})
        await response(scope, receive, send)

    return app


def _bind(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
        sock.listen(16)
        return sock
    except BaseException:
        sock.close()
        raise


def _launch(sock, control):
    import grp
    import pwd

    uid = pwd.getpwnam(config.KIT_USER).pw_uid
    gid = grp.getgrnam(config.KIT_USER).gr_gid
    if uid <= 0 or gid <= 0:
        raise PermissionError("Missing unprivileged service identity")
    fds = (sock.fileno(), control.fileno())
    env = {"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")}   # only what a Python outside the system folders needs to start
    return subprocess.Popen(
        [sys.executable, "-I", "-m", "spoolwarden.port_handoff", *map(str, fds)],
        user=uid, group=gid, extra_groups=[], pass_fds=fds, cwd="/", env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _reap(proc):
    for stop in (None, "terminate", "kill"):
        if stop:
            with suppress(ProcessLookupError):
                getattr(proc, stop)()
        try:
            proc.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            continue


def _start(old, port, job_id, end, child):
    if (type(old) is not int or not (old == 443 or 1024 <= old <= 65535) or old == port or end <= time.monotonic()
            or not re.fullmatch("[0-9a-f]{32}", job_id) or config.load().get("port") != port):
        return None
    with _bind(old) as sock:
        return _launch(sock, child)


@contextmanager
def supervise(old, port, job_id, deadline):
    """A failed handoff must never change the command's result or suppress the probe."""
    parent = child = proc = None
    active = False
    end = min(deadline, time.monotonic() + 21)
    try:
        try:
            parent, child = socket.socketpair()
            with child:
                proc = _start(old, port, job_id, end, child)
            if proc is not None:
                parent.settimeout(min(3, max(0, end - time.monotonic())))
                parent.sendall(_INIT.pack(port, job_id.encode("ascii"), end))
                active = parent.recv(1) == b"A"
        except Exception:  # Optional startup must not prevent the independent readiness probe.
            active = False
        if not active and parent is not None:
            parent.close()

        def publish(ready):
            if active:
                with suppress(OSError):
                    parent.settimeout(min(3, max(0, end - time.monotonic())))
                    parent.sendall(b"Y" if ready else b"N")
                    parent.recv(1)  # EOF, shutdown or the bounded final delivery window.

        yield publish
    finally:
        for channel in (parent, child):
            if channel is not None:
                with suppress(OSError):
                    channel.close()
        if proc is not None:
            with suppress(OSError, subprocess.SubprocessError):
                _reap(proc)


async def _read_init(control):
    loop = asyncio.get_running_loop()
    data = bytearray()
    while len(data) < _INIT.size:
        part = await loop.sock_recv(control, _INIT.size - len(data))
        if not part:
            raise EOFError
        data.extend(part)
    port, raw, end = _INIT.unpack(data)
    return port, raw.decode("ascii"), end


async def serve_child(sock, control):
    import uvicorn
    from .__main__ import serve_options

    control.setblocking(False)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(3):
        port, job_id, end = await _read_init(control)
    cfg = config.load()
    if cfg.get("port") != port or end <= time.monotonic():
        return
    status = dict(name="port_change", job_id=job_id, running=True, lost=False, exit=None)
    app = status_app(sock.getsockname()[1], job_id, status)
    options = serve_options(cfg, config.paths().etc)
    options.update(lifespan="off", ws="none", timeout_graceful_shutdown=0, log_config=None)
    server = uvicorn.Server(uvicorn.Config(app, **options))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(max(0, min(21, end - time.monotonic()))):
            while not server.started:
                if task.done():
                    return
                await asyncio.sleep(0.01)
            await loop.sock_sendall(control, b"A")
            result = await loop.sock_recv(control, 1)
            if result not in (b"Y", b"N"):
                return
            status.update(running=False, exit=0)
            if result == b"Y":
                status["ready_port"] = port
            await loop.sock_recv(control, 1)
    except (TimeoutError, OSError):
        pass
    finally:
        server.should_exit = True
        with suppress(TimeoutError):
            await asyncio.wait_for(task, 1)


if __name__ == "__main__":
    if os.geteuid() == 0 or os.getegid() == 0:
        raise SystemExit(1)
    with socket.socket(fileno=int(sys.argv[1])) as listener, socket.socket(fileno=int(sys.argv[2])) as channel:
        asyncio.run(serve_child(listener, channel))
