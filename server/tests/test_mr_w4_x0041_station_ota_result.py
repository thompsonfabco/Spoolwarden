"""RTA-X0041 (station half, wave 4): the station shows the root helper's answer to its update request.

The station runs unprivileged and leaves station-ota/request.xml for the root service (station/ota_apply.py), which
answers in result.xml beside it (`state` working/done/error, `action`, `error`, `finished_at`). The station's OTA status
stayed "queued" whatever that answer said, and its default update runner still called a `updates.apply_update` that
does not exist instead of leaving the request. Now the status follows the answer to this request, and only that one."""
from __future__ import annotations

import time

import pytest

from spoolwarden import updates
from spoolwarden.profiles import statexml
from spoolwarden.station import ota, ota_apply, state as st


@pytest.fixture
def station(tmp_path, monkeypatch):
    """An unprivileged station whose state folder is the one the root service reads; returns its station-ota folder."""
    blank = dict(state="idle", target_version=None, started_at=None, finished_at=None, error=None, last_result=None)
    with ota._lock:
        ota._status.update(blank)
    monkeypatch.setattr(ota, "_answer_since", None, raising=False)
    state = tmp_path / "station-state"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(state))
    monkeypatch.setenv("STATE_DIRECTORY", str(state))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    (tmp_path / "etc").mkdir()
    monkeypatch.setitem(st.settings, "auto_ota", True)
    monkeypatch.setattr(ota, "_is_unprivileged", lambda: True)
    yield state / "station-ota"
    with ota._lock:
        ota._status.update(blank)


def _wait_not_updating():
    deadline = time.time() + 5
    while ota._status["state"] == "updating" and time.time() < deadline:
        time.sleep(0.01)


def _queue_update():
    code, _ = ota.trigger_update(None)
    assert code == 200
    _wait_not_updating()
    assert ota._status["state"] == "queued"


def _answer(where, state, action="update", error=None, finished_at=None):
    where.mkdir(parents=True, exist_ok=True)
    at = time.time() if finished_at is None else finished_at
    (where / "result.xml").write_bytes(statexml.dumps(
        "result", {"action": action, "state": state, "error": error, "finished_at": at}))


def test_x0041_the_default_runner_leaves_a_request_and_never_calls_apply_update(station, monkeypatch):
    monkeypatch.setattr(updates, "apply_update", lambda *a: pytest.fail("called updates.apply_update"), raising=False)
    _queue_update()
    req = statexml.loads((station / "request.xml").read_bytes(), "request")
    assert req["action"] == "update" and req["target_version"] is None


def test_x0041_a_done_answer_from_the_root_service_ends_the_update_as_ok(station, monkeypatch):
    calls = []
    monkeypatch.setattr(updates, "update", lambda cfg: calls.append(1) or 0)
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: 0)
    _queue_update()
    assert ota.status()["state"] == "queued"
    assert ota_apply.main() == 0 and calls == [1]       # the root service consumes the station's own request
    s = ota.status()
    assert s["state"] == "idle" and s["last_result"] == "ok" and s["error"] is None and s["finished_at"] > 0


def test_x0041_an_error_answer_ends_the_update_as_an_error_with_its_reason(station, monkeypatch):
    monkeypatch.setattr(updates, "update", lambda cfg: 3)
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: 0)
    _queue_update()
    assert ota_apply.main() == 1
    s = ota.status()
    assert s["state"] == "error" and s["last_result"] == "error" and "3" in s["error"]


def test_x0041_while_the_root_service_works_the_update_is_running_and_another_is_refused(station):
    _queue_update()
    _answer(station, "working")
    assert ota.status()["state"] == "updating"
    code, body = ota.trigger_update(None)
    assert code == 409 and body["error"] == "ota_in_progress"
    _answer(station, "done")
    assert ota.status()["state"] == "idle" and ota.status()["last_result"] == "ok"


def test_x0041_a_working_answer_older_than_the_service_may_run_is_an_error(station):
    _queue_update()
    _answer(station, "working", finished_at=time.time() - ota.WORKING_LIMIT - 5)
    ota._answer_since = 0.0                     # the request is as old as the answer
    s = ota.status()
    assert s["state"] == "error" and s["last_result"] == "error" and s["error"]


def test_x0041_an_answer_older_than_the_request_or_to_a_restart_is_not_this_ones(station):
    _queue_update()
    _answer(station, "done", finished_at=time.time() - 3600)
    assert ota.status()["state"] == "queued"
    _answer(station, "done", action="restart")
    assert ota.status()["state"] == "queued"
    (station / "result.xml").write_bytes(b"<result><broken")
    assert ota.status()["state"] == "queued"


def test_x0041_after_the_update_restarted_the_station_its_answer_is_still_shown(station):
    _answer(station, "done")
    ota._answer_since = 0.0                     # a fresh start: whatever the last update request ended as
    s = ota.status()
    assert s["state"] == "idle" and s["last_result"] == "ok"


def test_x0041_a_working_answer_from_before_this_boot_is_an_interrupted_update(station, monkeypatch):
    """The root service is a oneshot: it cannot outlive a reboot, so its "working" from before the boot is dead and
    must not refuse the update or the restart a user tries next."""
    now = time.time()
    monkeypatch.setattr(ota, "_boot_time", lambda: now - 60, raising=False)
    _answer(station, "working", finished_at=now - 120)
    ota._answer_since = 0.0                     # a fresh start after the reboot
    s = ota.status()
    assert s["state"] == "error" and s["last_result"] == "error" and "interrupted" in s["error"]
    code, body = ota.trigger_restart()
    assert code == 202 and body["queued"] is True
    request = statexml.loads((station / "request.xml").read_bytes(), "request")
    assert request["action"] == "restart"
    _queue_update()


def test_x0041_a_working_answer_from_this_boot_still_protects_the_running_update(station, monkeypatch):
    now = time.time()
    monkeypatch.setattr(ota, "_boot_time", lambda: now - 600, raising=False)
    _answer(station, "working", finished_at=now - 120)
    ota._answer_since = 0.0
    assert ota.status()["state"] == "updating"
    assert ota.trigger_update(None)[0] == 409 and ota.trigger_restart()[0] == 409
    monkeypatch.setattr(ota, "_boot_time", lambda: None, raising=False)     # no boot time known (not Linux)
    assert ota.status()["state"] == "updating"
