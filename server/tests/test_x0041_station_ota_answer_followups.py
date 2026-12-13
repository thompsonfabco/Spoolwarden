"""RTA-X0041 (station half, follow-ups): what the station shows of the root service's answer to its update request.

Three faults around the request file station-ota/request.xml and the answer in result.xml beside it:
- a restart asked for while an update request waits replaced that request, so the update was lost;
- an answer the root service writes for a request it refused (no `action`) left the station "queued" for ever;
- the last answer on file was shown again after every start of the station, so an error from long ago came back.
Now a restart leaves a waiting update request in place (the update restarts the station anyway), a refusal newer than
the request ends it as an error, and an answer that was shown once is not shown again after the next start."""
from __future__ import annotations

import time

from spoolwarden.profiles import statexml
from spoolwarden.station import ota, ota_apply

from test_mr_w4_x0041_station_ota_result import _answer, _queue_update, station  # noqa: F401


def _fresh_start():
    """The station's process starts again: nothing in memory, whatever answer is on file may be the last update's."""
    with ota._lock:
        ota._status.update(state="idle", target_version=None, started_at=None, finished_at=None, error=None,
                           last_result=None)
    ota._answer_since = 0.0


def test_a_restart_while_an_update_request_waits_keeps_the_update(station):
    _queue_update()
    code, body = ota.trigger_restart()
    assert code == 202 and body["queued"] is True and body["restarting"] is False
    request = statexml.loads((station / "request.xml").read_bytes(), "request")
    assert request["action"] == "update"
    assert ota.status()["state"] == "queued"


def test_a_restart_with_no_update_waiting_is_still_asked_for(station):
    code, body = ota.trigger_restart()
    assert code == 202 and body["queued"] is True
    assert statexml.loads((station / "request.xml").read_bytes(), "request")["action"] == "restart"


def test_a_refused_request_answered_without_an_action_ends_the_update_as_an_error(station):
    _queue_update()
    (station / "request.xml").write_bytes(b"<request><broken")       # the root service cannot read it
    assert ota_apply.main() == 1
    answer = statexml.loads((station / "result.xml").read_bytes(), "result")
    assert answer.get("action") is None and answer["state"] == "error"
    s = ota.status()
    assert s["state"] == "error" and s["last_result"] == "error" and "XML" in s["error"]


def test_a_refusal_older_than_the_request_is_not_this_ones(station):
    _queue_update()
    _answer(station, "error", action=None, error="old", finished_at=time.time() - 3600)
    assert ota.status()["state"] == "queued"
    _answer(station, "done", action=None)                       # only a refusal comes without an action
    assert ota.status()["state"] == "queued"


def test_an_answer_shown_once_is_not_shown_again_after_the_next_start(station):
    _answer(station, "error", error="old")
    _fresh_start()                                              # the start right after the update: shown
    s = ota.status()
    assert s["state"] == "error" and s["error"] == "old"
    _fresh_start()                                              # any later start: the station starts idle
    s = ota.status()
    assert s["state"] == "idle" and s["error"] is None and s["last_result"] is None


def test_a_done_answer_after_the_update_restarted_the_station_is_shown_once(station):
    _answer(station, "done")
    _fresh_start()
    assert ota.status()["last_result"] == "ok"
    _fresh_start()
    assert ota.status()["state"] == "idle" and ota.status()["last_result"] is None


def test_a_working_answer_stays_on_file_while_the_update_runs(station):
    _queue_update()
    _answer(station, "working")
    assert ota.status()["state"] == "updating"
    assert (station / "result.xml").is_file()
    _fresh_start()                                              # the update restarted the station while it ran
    assert ota.status()["state"] == "updating"
    _answer(station, "done")
    assert ota.status()["last_result"] == "ok"


def test_an_answer_that_changed_after_it_was_read_is_left_on_file(station, monkeypatch):
    _answer(station, "done")
    _fresh_start()
    real = ota._read_answer
    reads = []

    def newer_on_second_read():
        reads.append(1)
        if len(reads) == 2:                                     # the root service wrote a new answer in between
            _answer(station, "working")
        return real()
    monkeypatch.setattr(ota, "_read_answer", newer_on_second_read)
    assert ota.status()["last_result"] == "ok"
    assert statexml.loads((station / "result.xml").read_bytes(), "result")["state"] == "working"
