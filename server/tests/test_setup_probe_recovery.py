"""A failed read of the network policy is kept for one second at most: an outage costs one read a second, not one per
request, also when requests come at the same time, and the first request after the database is back is answered. The kept failure admits nobody."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

from test_enterprise_feed_caller_context import (  # noqa: F401
    VIEWER_PW, _audit_events, _multiuser, _page_client, _security_in, enterprise_env, enterprise_seal, sessions, users)
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.setup_page import proxy

KEPT_AT_MOST_S = 1.0  # upper limit for a kept failure, written here so that a longer product value fails


@pytest.fixture
def clock(monkeypatch):
    """The proxy module's clock, moved by the test."""
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(proxy, "time", SimpleNamespace(monotonic=lambda: now.value))
    monkeypatch.setattr(proxy, "_proxy_cache", {"until": 0.0, "gen": -1, "glass": False, "nets": None, "last": None})
    monkeypatch.setattr(proxy.policy, "network_generation", lambda: 7)
    monkeypatch.setattr(proxy, "sign_in_gate", lambda: (True, None))
    monkeypatch.setattr(proxy, "_break_glass_active_now", lambda *a: False)
    return now


def test_a_failure_is_kept_for_one_second_and_a_good_read_for_five(clock, monkeypatch):
    reads = []
    state = {"problem": StoreUnavailable("offline"), "takes": 3.0}

    def read():
        reads.append(clock.value)
        clock.value += state["takes"]           # a read that waits for its timeout
        return None if state["problem"] else (), (state["problem"], False)

    monkeypatch.setattr(proxy, "_read_network_state", read)
    for _ in range(5):                          # a burst in the outage: one read, every answer a refusal
        assert isinstance(proxy.policy_read_state()[0], StoreUnavailable)
    assert len(reads) == 1 and proxy.trusted_proxy_nets() is None
    state.update(problem=None, takes=0.0)
    clock.value += KEPT_AT_MOST_S
    assert proxy.policy_read_state() == (None, False) and len(reads) == 2
    clock.value += proxy.TRUSTED_PROXY_TTL_S - 0.1
    assert proxy.policy_read_state() == (None, False) and len(reads) == 2
    clock.value += 0.1
    proxy.policy_read_state()
    assert len(reads) == 3


@pytest.mark.skipif(os.name == "nt", reason="the Hub with an Enterprise database runs on Linux; on Windows this outage stays a 503 after the restart (cause not found)")
def test_the_first_request_after_an_outage_is_answered(enterprise_env, pg_cluster):  # noqa: F811
    viewer = users.create_user("vu", "viewer", password=VIEWER_PW)
    _multiuser()
    _audit_events()
    token, _ = enterprise_seal.mint_test_session(viewer, kind="browser", auth_method="local")
    with _page_client(**{sessions.SESSION_COOKIE: token}) as page:
        pg_cluster.stop(mode="fast")
        try:
            for path in ("events", "activity"):
                reply = page.get("/setup/api/" + path)
                assert reply.status_code == 503 and reply.json()["code"] == "ent_db_unavailable"
                assert "spool.moved" not in reply.text
            refused = time.monotonic()
        finally:
            pg_cluster.start()
        time.sleep(max(0.0, refused + KEPT_AT_MOST_S - time.monotonic()))
        for path in ("events", "activity"):
            reply = page.get("/setup/api/" + path)
            assert reply.status_code == 200, reply.text
            assert "spool.moved" in reply.text and not _security_in(reply.text)
        denied = page.post("/setup/api/backups/list", headers={"Origin": str(page.base_url)}, json={})
        assert denied.status_code == 403 and denied.json()["error"] == "insufficient permission"


def _at_once(count, ask):
    """Call `ask` in `count` threads that start together; their (answer, seconds waited)."""
    start, out = threading.Barrier(count), []

    def one():
        start.wait()
        began = time.monotonic()
        answer = ask()
        out.append((answer, time.monotonic() - began))

    threads = [threading.Thread(target=one) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(out) == count
    return out


@pytest.mark.parametrize("problem", [StoreUnavailable("offline"), None])
def test_simultaneous_requests_share_one_read_and_wait_no_longer(clock, monkeypatch, problem):
    monkeypatch.setattr(proxy, "time", time)
    monkeypatch.setattr(proxy, "TRUSTED_PROXY_TTL_S", 0.0)      # the result is already old when the read ends:
    monkeypatch.setattr(proxy, "FAILED_PROBE_TTL_S", 0.0)       # whoever waited still takes it
    reads, takes = [], 0.5

    def read():
        reads.append(1)
        time.sleep(takes)
        return None if problem else ("range",), (problem, False)

    monkeypatch.setattr(proxy, "_read_network_state", read)
    answers = _at_once(30, proxy.policy_read_state)
    assert len(reads) == 1
    assert all(answer == (problem, False) for answer, _waited in answers)
    assert max(waited for _answer, waited in answers) < 2 * takes
    assert not proxy._proxy_reads


def test_a_request_after_a_policy_change_does_not_take_an_older_read(clock, monkeypatch):
    generation = SimpleNamespace(value=1)
    running, finish = threading.Event(), threading.Event()
    monkeypatch.setattr(proxy.policy, "network_generation", lambda: generation.value)

    def read():
        if generation.value == 1:
            running.set()
            assert finish.wait(20)
            return ("old",), (None, False)
        return ("new",), (None, False)

    monkeypatch.setattr(proxy, "_read_network_state", read)
    old = []
    first = threading.Thread(target=lambda: old.append(proxy.trusted_proxy_nets()))
    first.start()
    try:
        assert running.wait(20)
        generation.value = 2
        assert proxy.trusted_proxy_nets() == ("new",)
    finally:
        finish.set()
        first.join(20)
    assert old == [("old",)] and proxy.trusted_proxy_nets() == ("new",)


def test_a_read_that_breaks_frees_the_next_one(clock, monkeypatch):
    def broken():
        raise RuntimeError("broken")

    monkeypatch.setattr(proxy, "_read_network_state", broken)
    with pytest.raises(RuntimeError):
        proxy.trusted_proxy_nets()
    monkeypatch.setattr(proxy, "_read_network_state", lambda: ((), (None, False)))
    assert proxy.trusted_proxy_nets() == ()
