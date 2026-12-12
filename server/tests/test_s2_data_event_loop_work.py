"""X0021: the health answer collects the current checks off the event loop.
X0031: a write's events reach the open sockets at once, not one 2 s timeout after another."""
import asyncio
import threading
import time

from starlette.requests import Request

from spoolwarden import native_inventory_service as nis
from spoolwarden.api import routes_core


def test_health_collects_the_current_checks_in_a_worker_thread(monkeypatch):
    seen = {}
    monkeypatch.setattr(routes_core, "_current_checks", lambda: seen.setdefault("thread", threading.get_ident()) and [])
    monkeypatch.setattr(routes_core.health, "health_view", lambda days, current_checks: {"days": days})
    req = Request({"type": "http", "method": "GET", "path": "/api/health", "query_string": b"", "headers": []})

    async def go():
        loop_thread = threading.get_ident()
        await routes_core.health_get(req)
        return loop_thread

    loop_thread = asyncio.run(go())
    assert seen["thread"] != loop_thread


class _Slow:
    """An event socket that takes `delay` seconds per message, or never answers."""
    def __init__(self, delay):
        self.delay, self.got = delay, []

    async def send_json(self, message):
        await asyncio.sleep(self.delay)
        self.got.append(message)


def test_events_reach_every_socket_at_once_and_a_stuck_one_is_dropped():
    fast = [_Slow(0.2) for _ in range(5)]
    stuck = _Slow(60)
    listeners = {"spool": set(fast) | {stuck}}

    async def go():
        t = time.monotonic()
        await nis._publish_to(listeners, [("spool", "updated", {"id": 1})], 0.5)
        return time.monotonic() - t

    took = asyncio.run(go())
    assert took < 0.9, took                       # five 0.2 s sockets and one stuck one: about one timeout, not 1.5 s
    assert all(len(s.got) == 1 for s in fast)
    assert listeners["spool"] == set(fast)        # the stuck socket is dropped, the write still answers
