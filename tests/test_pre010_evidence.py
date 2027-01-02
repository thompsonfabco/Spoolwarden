"""Synthetic retained records following Print server.outcomes and DeliveryClock."""
import json
from dataclasses import replace
from datetime import datetime, timezone
from fractions import Fraction
from math import inf

import pytest

from tools.qualification.evidence import Attempt, collect_result, collect_review
from tools.qualification.measurement import Request, bounds
from tools.qualification.qualification import BEHAVIORS, Scope, decide

# Mandatory Print case used as the shared behavior witness.
NODE = "tests/test_print_management_external_runs.py::test_watch_poll_observes_only_when_enabled"
# Ordered collection including the extra case required on fallback.
IDS = (NODE, "tests/test_print_management_external_runs.py::test_usage_reader_batches_and_filters_invalid_evidence")
# Print scope binding the proposal and full collection to the same inputs.
SCOPE = Scope("print", "tree", "lock", "linux", "fixtures", IDS[:1], IDS,
              tuple((kind, NODE) for kind in sorted(BEHAVIORS)))
# Expected plugin transcript for two passing cases in collection order.
PLUGIN = ("collected\t2\n" + "".join(f"other\t{x}\npassed\t{x}\nother\t{x}\n" for x in IDS)).encode()


def observer(pid, worker=None, controller=False, duration=0.1):
    events = [dict(event="start", version=1, pid=pid, worker_process=worker is not None, worker=worker)]
    if controller:
        events.append(dict(event="remote_collection", worker="gw0", ids=IDS))
    else:
        events.append(dict(event="local_collection", ids=IDS))
    for node in IDS:
        for phase in ("setup", "call", "teardown"):
            events.append(dict(event="phase", node=node, phase=phase, outcome="passed",
                               origin="gw0" if controller else None, expected_marker=False, seconds=duration))
    events.append(dict(event="finish", status=0, stopped=False, failed_early=False))
    data = "".join(json.dumps(dict(item, seq=i, ns=100 + i)) + "\n" for i, item in enumerate(events, 1))
    return f"nodes-{pid}-{'a' * 32}.jsonl", data.encode()


# Clean serial attempt used as the control for damaged evidence.
GOOD = Attempt("serial", 0, PLUGIN, (observer(12),))


def decision(*attempts, workers=("main",), now=9, inventory=None, current=SCOPE):
    proof = collect_review(SCOPE, attempts, workers=workers, expires=10, approved=True,
                           inventory=inventory if inventory is not None else tuple(a.invocation for a in attempts),
                           builder="W4", reviewer="R4")
    assert len(proof.attempts) == len(attempts)
    return decide(IDS, (current,), IDS[:1], (proof,), now=now, bounded=True)


def test_scope_and_exclusive_expiry():
    assert decision(GOOD).retained == {"print"}
    assert decision(GOOD, now=10).required == set(IDS)
    assert decision(GOOD, current=replace(SCOPE, environment="windows")).suspended == {"print"}
    assert decision(GOOD, inventory=("earlier", "serial")).suspended == {"print"}


@pytest.mark.parametrize("bad", [
    replace(GOOD, nodes=()),
    replace(GOOD, exit_code=1),
    replace(GOOD, outcomes=PLUGIN[:-1]),
    replace(GOOD, outcomes=PLUGIN.replace(b"passed", b"failed", 1)),
    replace(GOOD, outcomes=b"collect-error\tmodule\n" + PLUGIN),
    replace(GOOD, nodes=(observer(12), observer(13))),
    *(replace(GOOD, nodes=((observer(12)[0], observer(12)[1].replace(a, b, 1)),))
      for a, b in [(b'"seq": 1', b'"seq": 1, "seq": 1'), (b'"seq": 2', b'"seq": 4'),
                   (b'"expected_marker": false', b'"expected_marker": true'),
                   (b'"stopped": false', b'"stopped": true'), (b'"passed"', b'"skipped"'),
                   (b'"finish"', b'"interrupt"'), (b'"phase"', b'"collector"')]),
])
def test_retry_cannot_erase_bad_evidence(bad):
    assert decision(bad, replace(GOOD, invocation="retry")).suspended == {"print"}


def test_controller_is_a_mirror():
    attempt = Attempt("distributed", 0, b"collected\t0\n" + PLUGIN,
                      (observer(12, controller=True), observer(13, "gw0")))
    assert decision(attempt, workers=("gw0",)).retained == {"print"}
    changed = replace(attempt, nodes=(attempt.nodes[0], observer(13, "gw0", duration=0.2)))
    assert decision(changed, workers=("gw0",)).suspended == {"print"}


# Synthetic delivery address shared by the receipt and evidence filenames.
ADDRESS = "a" * 32
# Synthetic revision binding the journal to each receipt.
REV = "b" * 40
# Print submission used to measure elapsed time on the observer clock.
REQUEST = Request("fgpPa", "", "A", "Print", "O", "peak", datetime(2026, 12, 31, tzinfo=timezone.utc),
                  (), "parent", "111", "submitter", "R4", "controlled")
# Receipt event that ends the wait for an actionable result.
END = "first_actionable_delivered"


def directory(outcome="success"):
    identity = dict(request_id="fgpPa", revision=REV, address=ADDRESS, scope_ref="fgpPa|W1|Coordinator|R4|A1")
    events = {"enqueued": ("queue", "W1", "Accepted"), "admitted": ("admission", "Coordinator", "Released"),
              END: ("report", "R4", outcome.title())}
    names = {k: f"{v[0]}-{ADDRESS}.json" for k, v in events.items()}
    journal = dict(identity, files=names, clock_id="clock", timeout_s=14400, poll_ms=100)
    files = {"request.json": json.dumps(journal).encode()}
    start = 536614156272500
    point = dict(utc="2026-12-31T00:00:00.0000000Z", clock_id="clock",
                 monotonic_ns=str(start), source_ref="request.json")
    marks = {}
    for i, event in enumerate([None, *events], 1):
        if outcome == "incomplete" and event == END:
            break
        elapsed = (0, 36400000000, 65400000000, 251436229900)[i-1]
        if event:
            prefix, actor, label = events[event]
            note = f"evidence-{event}-{ADDRESS}.txt"
            msg = dict(identity, message_id=f"{ADDRESS}-{event}", actor=actor, attempt_id="A1", event=event,
                       sender="reviewer" if event == END else prefix, complete=True, evidence_ref=note)
            if event == END:
                msg.update(result=outcome, summary="reviewed")
                if outcome == "success":
                    msg.update(all_required_reviewed=True, combined_verdict_ref=note)
                else:
                    msg.update(first_issue="dependency retrieval", owner="Coordinator", next_action="inspect XML")
            raw = json.dumps(msg)
            files[names[event]] = raw.encode()
            files[note] = f"fgpPa|{REV}|{identity['scope_ref']}|{ADDRESS}|{actor}|A1|{label}\r\nindex".encode()
            marks[event] = dict(raw=raw, source_ref=names[event], message_id=msg["message_id"], clock_id="clock",
                                monotonic_ns=str(start+elapsed), previous_scan_ns=str(start+elapsed-100000000))
        state = dict(journal=journal, sequence=i, submitted=point, observations=marks, folder="request-fgpPa",
                     status="observed" if event == END else "waiting", anomalies=[], partial_seen=[],
                     frequency=10000000, host_name="observer", missing=list(events)[len(marks):],
                     last_scan=point if i == 1 else dict(monotonic_ns=str(start+elapsed)),
                     scan_end=dict(monotonic_ns=str(start+elapsed)),
                     request_to_actionable_ms=251436.2299 if event == END else None)
        files[f"observation-{i:06d}.json"] = json.dumps(state).encode()
    return files


def result(files, coverage="111"):
    return collect_result(REQUEST, files, address=ADDRESS, revision=REV, manifest="fgpPa", started=True,
                          evidence="review-index", coverage=coverage, verified_load=False)


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_end_to_end_not_execution_time(outcome):
    row = result(directory(outcome))
    assert row.outcome == outcome and not row.verified_load
    assert bounds(row) == (Fraction("251.4362299"),) * 2


def test_missing_delivery_is_not_a_timed_success():
    row = result(directory("incomplete"), "")
    assert row.end is None and bounds(row) == (Fraction("65.4"), inf)


@pytest.mark.parametrize("fault", ["clock", "sequence", "gap", "receipt", "note", "drift", "coverage", "partial"])
def test_mixed_custody_rejected(fault):
    files = directory()
    path = "observation-000004.json"
    state = json.loads(files[path])
    if fault == "clock":
        state["observations"][END]["clock_id"] = "replacement"
    if fault == "sequence":
        state["sequence"] = 5
    if fault == "gap":
        del files["observation-000002.json"]
    if fault == "receipt":
        files[f"report-{ADDRESS}.json"] += b" "
    if fault == "note":
        files[f"evidence-{END}-{ADDRESS}.txt"] = b"wrong\nnote"
    if fault == "drift":
        state["observations"]["admitted"]["monotonic_ns"] = "23"
    if fault == "partial":
        files["report.part"] = b""
    files[path] = json.dumps(state).encode()
    with pytest.raises(ValueError):
        result(files, "partial" if fault == "coverage" else "111")



def test_delivery_at_deadline_is_late():
    files = directory()
    path = "observation-000004.json"
    state = json.loads(files[path])
    deadline = int(state["submitted"]["monotonic_ns"]) + 14400 * 10**9
    for point in (state["last_scan"], state["scan_end"], state["observations"][END]):
        point["monotonic_ns"] = str(deadline)
    state["request_to_actionable_ms"] = 14400000
    files[path] = json.dumps(state).encode()
    with pytest.raises(ValueError, match="event order"):
        result(files)


def test_timeout_keeps_an_open_upper_bound():
    files = directory("incomplete")
    state = json.loads(files["observation-000003.json"])
    deadline = int(state["submitted"]["monotonic_ns"]) + 14400 * 10**9
    state.update(status="timeout", sequence=4, last_scan={"monotonic_ns": str(deadline-1)},
                 scan_end={"monotonic_ns": str(deadline)})
    files["observation-000004.json"] = json.dumps(state).encode()
    assert bounds(result(files, "")) == (Fraction(14400 * 10**9 - 1, 10**9), inf)


@pytest.mark.parametrize("sequence,field", [(1, "last_scan"), (1, "scan_end"), (2, "last_scan"), (4, "scan_end")])
def test_scan_clock_identity(sequence, field):
    files = directory()
    path = f"observation-{sequence:06d}.json"
    state = json.loads(files[path])
    scan = state[field]
    scan["clock_id"] = "clock"
    files[path] = json.dumps(state).encode()
    assert result(files).outcome == "success"
    for wrong in ("replacement", None):
        scan["clock_id"] = wrong
        files[path] = json.dumps(state).encode()
        with pytest.raises(ValueError, match="scan clock"):
            result(files)


def test_initial_scan_requires_clock():
    files = directory()
    path = "observation-000001.json"
    state = json.loads(files[path])
    del state["last_scan"]["clock_id"]
    files[path] = json.dumps(state).encode()
    with pytest.raises(ValueError, match="scan clock"):
        result(files)


def test_initial_scan_matches_submission():
    files = directory()
    path = "observation-000001.json"
    state = json.loads(files[path])
    state["last_scan"]["source_ref"] = "other.json"
    files[path] = json.dumps(state).encode()
    with pytest.raises(ValueError, match="submission"):
        result(files)


def test_observation_window_tracks_previous_scan():
    files = directory()
    path = "observation-000004.json"
    state = json.loads(files[path])
    mark = state["observations"][END]
    mark["observation_window_ms"] = 100
    files[path] = json.dumps(state).encode()
    assert result(files).outcome == "success"
    mark["previous_scan_ns"] = state["last_scan"]["monotonic_ns"]
    files[path] = json.dumps(state).encode()
    with pytest.raises(ValueError, match="observation window"):
        result(files)
