"""A later refusal must not replay a printer event that was already delivered."""
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm, event_sink, watch
from spoolwarden.inventory_client import InventoryError


@pytest.fixture(params=["direct", "native"])
def refusal(request):
    denied = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    if request.param == "native":
        return InventoryError("maintenance", 503, dm.refusal_fields(denied))
    return denied


@pytest.fixture
def watcher(monkeypatch):
    monkeypatch.setattr(watch.registry, "load", lambda: {})
    monkeypatch.setattr(event_sink, "runs", Mock(current=Mock(return_value="run-1")))
    sink = Mock()
    sink.is_raised.return_value = False
    return watch.Watcher(sink=sink, clock=lambda: 100.0)


@pytest.mark.parametrize("initial, state, kind", [
    ("PAUSE", "RUNNING", "print.resumed"),
    ("RUNNING", "FINISH", "print.finished"),
    ("RUNNING", "FAILED", "print.failed"),
    ("RUNNING", "RUNNING", "printer.error"),
])
def test_second_write_refusal_retries_only_the_missing_error(watcher, refusal, initial, state, kind):
    watcher.on_report("p", {"gcode_state": initial}, True)
    watcher.sink.is_raised.return_value = initial == "PAUSE"
    # Keep the paused condition raised even after resume to expose an accidental transition replay.
    hms = {"A": "first", "B": "second"} if kind == "printer.error" else {"B": "second"}
    watcher.bambu_view = Mock(return_value={"state": state, "job": "part", "percent": 50,
                                            "hms": hms, "error": ""})
    watcher.sink.write.side_effect = [None, refusal, None]
    report = {"gcode_state": state}
    watcher.on_report("p", report, False)
    assert watcher._paused["report p"][0] == "migrating"
    assert watcher._p["p"].state == state
    watcher.on_report("p", report, False)
    watcher.on_report("p", report, False)
    assert not watcher._paused
    calls = watcher.sink.write.call_args_list
    assert [call.args[0] for call in calls] == [kind, "printer.error", "printer.error"]
    assert [call.args[3].get("code") for call in calls] == ["A" if kind == "printer.error" else None, "B", "B"]


@pytest.mark.parametrize("state, kind", [("FINISH", "print.finished"), ("FAILED", "print.failed")])
def test_terminal_event_is_committed_before_run_bookkeeping(watcher, refusal, state, kind):
    watcher.on_report("p", {"gcode_state": "RUNNING"}, True)
    # RunBook.end normally only updates memory. Inject a failure at that boundary.
    event_sink.runs.end.side_effect = refusal
    watcher.on_report("p", {"gcode_state": state}, False)
    assert watcher._paused["report p"][0] == "migrating"
    assert watcher._p["p"].state == state
    event_sink.runs.end.side_effect = None
    watcher.on_report("p", {"gcode_state": state}, False)
    assert not watcher._paused
    watcher.sink.write.assert_called_once()
    assert watcher.sink.write.call_args.args[0] == kind


def test_delayed_retry_keeps_completed_alerts_and_forgets_cleared_codes(watcher, refusal):
    report = {"gcode_state": "RUNNING"}
    obs = {"state": "RUNNING", "job": "part", "percent": 50, "hms": {"C": "old"}, "error": ""}
    watcher.bambu_view = Mock(return_value=obs)
    watcher.on_report("p", report, True)

    obs["hms"] = {"A": "first", "B": "second"}
    watcher.sink.write.side_effect = [None, refusal, None, None]
    watcher.on_report("p", report, False)
    assert watcher._p["p"].errors == {"A"}

    watcher._clock = lambda: 101.0 + watch.ERROR_REPEAT
    watcher.on_report("p", report, False)
    assert watcher._p["p"].errors == {"A", "B"}
    obs["hms"]["C"] = "returned"
    watcher.on_report("p", report, False)
    assert [call.args[3]["code"] for call in watcher.sink.write.call_args_list] == ["A", "B", "B", "C"]
    assert not watcher._paused
