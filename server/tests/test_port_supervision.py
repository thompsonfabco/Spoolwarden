"""The old-port responder is optional and cannot hold up job completion."""
import socket
import subprocess
import time
from unittest.mock import Mock

import pytest

from spoolwarden import config, port_handoff
from test_setup_page import env  # noqa: F401 -- isolated Hub state


OLD = 443  # Original HTTPS port.
PORT = 8443  # Requested destination.
JOB = "0123456789abcdef" * 2  # One fixed port submission.


@pytest.fixture
def supervisor(monkeypatch):
    monkeypatch.setattr(config, "load", lambda: {"port": PORT})
    bind = Mock(side_effect=OSError("address already in use"))
    launch = Mock(side_effect=PermissionError("cannot drop privileges"))
    monkeypatch.setattr(port_handoff, "_bind", bind)
    monkeypatch.setattr(port_handoff, "_launch", launch)
    return bind, launch


@pytest.mark.parametrize("old,configured,remaining", [
    (None, PORT, 60),
    (PORT, PORT, 60),
    (OLD, OLD, 60),
    (OLD, PORT, -1),
], ids=["unknown-old-port", "same-port", "stale-config", "expired"])
def test_skip_before_binding(supervisor, monkeypatch, old, configured, remaining):
    bind, launch = supervisor
    monkeypatch.setattr(config, "load", lambda: {"port": configured})
    with port_handoff.supervise(old, PORT, JOB, time.monotonic() + remaining) as publish:
        publish(True)
    bind.assert_not_called()
    launch.assert_not_called()


def test_busy_port_does_not_retry_or_spawn(supervisor):
    bind, launch = supervisor
    with port_handoff.supervise(OLD, PORT, JOB, time.monotonic() + 60) as publish:
        publish(False)
    bind.assert_called_once_with(OLD)
    launch.assert_not_called()


@pytest.mark.parametrize("failure", ["spawn", "early-exit", "eof"])
def test_startup_failure_releases_descriptors_and_allows_probe(supervisor, monkeypatch, failure):
    bind, launch = supervisor
    proc = Mock(spec=subprocess.Popen)
    proc.poll.return_value = 1 if failure == "early-exit" else None
    proc.wait.return_value = 1
    if failure != "spawn":
        # No child inherits the control endpoint. Closing the parent's copy
        # produces EOF before the serving acknowledgement.
        launch.side_effect = None
        launch.return_value = proc

    parent, child = socket.socketpair()
    with parent, child, socket.socket() as listener:
        monkeypatch.setattr(socket, "socketpair", lambda *a, **kw: (parent, child))
        bind.side_effect = None
        bind.return_value = listener
        with port_handoff.supervise(OLD, PORT, JOB, time.monotonic() + 60) as publish:
            assert listener.fileno() == child.fileno() == -1
            publish(True)
        assert parent.fileno() == -1
    bind.assert_called_once_with(OLD)
    launch.assert_called_once_with(listener, child)
    if failure != "spawn":
        proc.wait.assert_called()
        proc.kill.assert_not_called()


@pytest.mark.parametrize("timeouts,actions", [
    (0, ["wait"]),
    (1, ["wait", "terminate", "wait"]),
    (2, ["wait", "terminate", "wait", "kill", "wait"]),
])
def test_reap_escalates_only_after_bounded_waits(timeouts, actions):
    proc = Mock(spec=subprocess.Popen)
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("responder", 1) for _ in range(timeouts)] + [0]
    port_handoff._reap(proc)
    assert [name for name, _, _ in proc.method_calls if name != "poll"] == actions
    for args, kwargs in proc.wait.call_args_list:
        timeout = args[0] if args else kwargs.get("timeout")
        assert timeout is not None and 0 < timeout <= 3



@pytest.mark.parametrize("disconnect", [True, False])
def test_child_stops_on_parent_eof_or_deadline_without_polls(env, disconnect):
    import asyncio
    from spoolwarden import pairing
    from fakes import serving

    pairing.make_cert("port-server", [], config.paths().etc)

    async def exercise():
        with serving.bind() as listener:
            old = listener.getsockname()[1]
            parent, child = socket.socketpair()
            with parent, child:
                parent.setblocking(False)
                loop = asyncio.get_running_loop()
                end = time.monotonic() + (15 if disconnect else 2)
                await loop.sock_sendall(parent, port_handoff._INIT.pack(config.load()["port"], JOB.encode(), end))
                task = asyncio.create_task(port_handoff.serve_child(listener, child))
                assert await asyncio.wait_for(loop.sock_recv(parent, 1), 3) == b"A"
                if disconnect:
                    parent.close()
                await asyncio.wait_for(task, 4)
        with serving.bind(old):
            pass

    asyncio.run(exercise())
