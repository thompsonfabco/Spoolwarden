"""RTA-X0041 (station half, follow-ups): what the station shows of the root service's answer to its update request.

Three faults around the request file station-ota/request.xml and the answer in result.xml beside it:
- a restart asked for while an update request waits replaced that request, so the update was lost;
- an answer the root service writes for a request it refused (no `action`) left the station "queued" for ever;
- the last answer on file was shown again after every start of the station, so an error from long ago came back.
Now a restart asked for while an update request waits is added to that request: the root service does the update,
restarts the station whatever the update's outcome (also when the update is stopped by a signal), then writes its
answer, so a station that the install restarted in between cannot take and remove the answer before the last restart. A refusal newer than the request ends it
as an error (a refusal found at a fresh start cannot be tied to an update and is not shown), and an answer that was
shown once is not shown again after the next start."""
from __future__ import annotations

import os
import signal
import sys
import time

import pytest

from spoolwarden import hostlayout, updates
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
    assert request["action"] == "update" and request["restart_after"] is True
    assert ota.status()["state"] == "queued"


def _boom(cfg):
    raise RuntimeError("disk full")


@pytest.mark.parametrize("outcome,rc,state", [
    (lambda cfg: 0, 0, "done"),          # no update available, or one applied: the command line answers 0 either way
    (lambda cfg: 1, 1, "error"),         # a failed update, or another job busy (`update` answers 1 for both)
    (_boom, 1, "error"),                 # anything the update raises
    (lambda cfg: sys.exit(143), 1, "error"),    # SIGTERM through the update's own handler, or the unit's time limit
])
def test_the_restart_asked_for_while_an_update_waited_happens_after_every_outcome(station, monkeypatch, outcome, rc,
                                                                                  state):
    monkeypatch.setattr(updates, "update", outcome)
    ran = []

    def run(cmd):
        answer = statexml.loads((station / "result.xml").read_bytes(), "result")
        ran.append((cmd, answer["state"]))                      # still "working": the answer comes after it
        return 0
    monkeypatch.setattr(ota_apply, "_run", run)
    _queue_update()
    assert ota.trigger_restart()[0] == 202
    assert ota_apply.main() == rc
    assert ran == [(["systemctl", "restart", hostlayout.STATION_UNIT], "working")]
    answer = statexml.loads((station / "result.xml").read_bytes(), "result")
    assert answer["action"] == "update" and answer["state"] == state


def test_a_station_the_install_restarted_cannot_take_the_answer_before_the_last_restart(station, monkeypatch):
    def install_restarts_the_station(cfg):
        _fresh_start()                                          # the install stopped and started the station
        assert ota.status()["state"] == "updating"
        return 0
    monkeypatch.setattr(updates, "update", install_restarts_the_station)

    def restart(cmd):
        assert ota.status()["state"] == "updating"              # the station polls before it is restarted again
        _fresh_start()
        return 0
    monkeypatch.setattr(ota_apply, "_run", restart)
    _queue_update()
    ota.trigger_restart()
    assert ota_apply.main() == 0
    s = ota.status()                                            # the station after the last restart
    assert s["state"] == "idle" and s["last_result"] == "ok"


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or sys.platform == "win32", reason="POSIX signals")
def test_a_sigterm_during_the_restart_neither_loops_nor_loses_the_answer(station, monkeypatch):
    monkeypatch.setattr(updates, "update", lambda cfg: 0)
    ran = []

    def restart(cmd):
        ran.append(cmd)
        os.kill(os.getpid(), signal.SIGTERM)                    # the stop reaches the root service mid-restart
        return 0
    monkeypatch.setattr(ota_apply, "_run", restart)

    def stop(signum, frame):                                    # as the update's handler: a stop raises SystemExit
        raise SystemExit(128 + signum)
    before = signal.signal(signal.SIGTERM, stop)
    try:
        _queue_update()
        ota.trigger_restart()
        assert ota_apply.main() == 0
        assert ran == [["systemctl", "restart", hostlayout.STATION_UNIT]]
        assert statexml.loads((station / "result.xml").read_bytes(), "result")["state"] == "done"
        assert signal.getsignal(signal.SIGTERM) is stop             # put back as it was
    finally:
        signal.signal(signal.SIGTERM, before)


def test_the_restart_happens_when_the_update_finds_a_printer_busy(station, monkeypatch):
    monkeypatch.setattr(updates, "_require_root", lambda: True)
    monkeypatch.setattr(updates, "_installed", lambda: True)

    def busy(cfg):
        raise updates.Busy("p1")
    monkeypatch.setattr(updates, "settings", busy)
    ran = []
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: ran.append(cmd) or 0)
    _queue_update()
    ota.trigger_restart()
    assert ota_apply.main() == 1
    assert ran == [["systemctl", "restart", hostlayout.STATION_UNIT]]


def test_an_update_asked_for_while_a_restart_waits_keeps_the_restart(station):
    assert ota.trigger_restart()[0] == 202
    _queue_update()
    request = statexml.loads((station / "request.xml").read_bytes(), "request")
    assert request["action"] == "update" and request["restart_after"] is True


def test_the_waiting_request_is_read_from_the_file_so_a_station_restart_loses_nothing(station):
    _queue_update()
    _fresh_start()                                              # the station's process started again meanwhile
    assert ota.trigger_restart()[0] == 202
    request = statexml.loads((station / "request.xml").read_bytes(), "request")
    assert request["action"] == "update" and request["restart_after"] is True


def test_an_update_alone_does_not_restart_the_station(station, monkeypatch):
    monkeypatch.setattr(updates, "update", lambda cfg: 0)
    ran = []
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: ran.append(cmd) or 0)
    _queue_update()
    assert ota_apply.main() == 0 and ran == []


def test_a_restart_that_fails_after_the_update_is_answered_as_an_error(station, monkeypatch):
    monkeypatch.setattr(updates, "update", lambda cfg: 0)
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: 5)
    _queue_update()
    ota.trigger_restart()
    assert ota_apply.main() == 1
    answer = statexml.loads((station / "result.xml").read_bytes(), "result")
    assert answer["action"] == "update" and answer["state"] == "error" and "restart" in answer["error"]


def test_a_refused_restart_is_not_shown_as_a_failed_update_after_the_next_start(station):
    _answer(station, "error", action=None, error="the request could not be removed, so it was not done")
    _fresh_start()
    s = ota.status()
    assert s["state"] == "idle" and s["error"] is None and s["last_result"] is None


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
