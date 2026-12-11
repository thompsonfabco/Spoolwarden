"""RTA-X0041 (station half): a request that only waits for the root helper is not reported as done.

On a deployed Linux unit the station runs unprivileged and writes station-ota/request.xml for a root helper. The update
then ended as state idle / last_result "ok" and /restart answered 200 "restarting" before anything had happened. Now
the update ends as "queued" and /restart answers 202 queued; a request file that cannot be written is a 503. (The root
side that consumes the file is a contract request for the install owner.)"""
from __future__ import annotations

import time

import pytest

from spoolwarden.station import ota, state as st


@pytest.fixture
def unprivileged(monkeypatch):
    blank = dict(state="idle", target_version=None, started_at=None, finished_at=None, error=None, last_result=None)
    with ota._lock:
        ota._status.update(blank)
    monkeypatch.setitem(st.settings, "auto_ota", True)
    monkeypatch.setattr(ota, "_is_unprivileged", lambda: True)
    written = []
    monkeypatch.setattr(ota, "_write_request", lambda action, target_version=None: written.append(action))
    yield written
    with ota._lock:
        ota._status.update(blank)


def _wait_not_updating():
    deadline = time.time() + 5
    while ota.status()["state"] == "updating" and time.time() < deadline:
        time.sleep(0.01)


def test_an_update_left_as_a_request_is_queued_not_ok(unprivileged):
    code, _ = ota.trigger_update(None)
    assert code == 200
    _wait_not_updating()
    s = ota.status()
    assert unprivileged == ["update"]
    assert s["state"] == "queued" and s["last_result"] == "queued" and s["error"] is None


def test_a_restart_left_as_a_request_is_202_queued(unprivileged):
    code, body = ota.trigger_restart()
    assert code == 202 and body["queued"] is True and body["restarting"] is False
    assert unprivileged == ["restart"]


def test_a_restart_request_that_cannot_be_written_is_a_503(unprivileged, monkeypatch):
    def refuse(action, target_version=None):
        raise RuntimeError("cannot perform station restart as unprivileged user")
    monkeypatch.setattr(ota, "_write_request", refuse)
    code, body = ota.trigger_restart()
    assert code == 503 and body["error"] == "restart_not_possible"


def test_a_queued_update_does_not_block_the_next_one(unprivileged):
    ota.trigger_update(None)
    _wait_not_updating()
    code, _ = ota.trigger_update(None)
    assert code == 200
    _wait_not_updating()
