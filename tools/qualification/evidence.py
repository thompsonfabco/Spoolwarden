"""Opt-in adapters over independently retained bytes. Never select or run tests.

The reviewer authenticates the complete inventory, scope, identities, exits,
approval, coverage and exposure separately. Keep the originals even on error.
A malformed delivery must stay in intake for explicit incomplete disposition,
never be dropped or replaced with a new observation.
"""
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime

from .measurement import Result, validate
from .qualification import Review, Run, Stream


def _require(condition, why):
    if not condition:
        raise ValueError(why)


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items), "duplicate field")
    return result


def _invalid(value):
    raise ValueError(value)


def _record(raw):
    value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid)
    _require(type(value) is dict, "expected object")
    return value


@dataclass(frozen=True)
class Attempt:
    """One independently indexed invocation. Include every nodes-*.jsonl file."""

    # Unique attempt identifier from the independent invocation inventory.
    invocation: str
    # Process exit status retained separately from the observer reports.
    exit_code: int
    # Original plugin output for checking phase order against worker records.
    outcomes: bytes
    # Observer filenames paired with their raw controller or worker records.
    nodes: tuple[tuple[str, bytes], ...]


def _read_nodes(nodes, workers):
    distributed = workers != ("main",)
    roles = ("main", *workers) if distributed else workers
    _require(workers and len(set(roles)) == len(roles) and
             (not distributed or all(re.fullmatch(r"gw[0-9]+", w) for w in workers)), "workers")
    owners = set()
    pids = set()
    collections = {}
    phases = {}
    for filename, data in nodes:
        name = re.fullmatch(r"nodes-([1-9][0-9]*)-[a-f0-9]{32}\.jsonl", filename)
        _require(name and name[1] not in pids and data.endswith(b"\n"), "node framing")
        pids.add(name[1])
        rows = [_record(line.decode("ascii")) for line in data[:-1].split(b"\n")]
        head, *events, tail = rows
        role = "main" if head["worker"] is None else head["worker"]
        _require(role in roles and role not in owners and head["event"] == "start"
                 and head["worker_process"] is (role != "main")
                 and head["worker"] == (None if role == "main" else role)
                 and type(head["version"]) is int and head["version"] == 1
                 and type(head["pid"]) is int and str(head["pid"]) == name[1], "node identity")
        owners.add(role)
        last = 0
        for i, event in enumerate(rows, 1):
            _require(type(event["seq"]) is int and event["seq"] == i
                     and type(event["ns"]) is int and event["ns"] >= last, "node order")
            last = event["ns"]
        _require(tail["event"] == "finish" and type(tail["status"]) is int
                 and tail["status"] == 0 and tail["stopped"] is False
                 and tail["failed_early"] is False, "unclean footer")
        controller = distributed and role == "main"
        for event in events:
            kind = event["event"]
            if kind in ("local_collection", "remote_collection"):
                remote = kind == "remote_collection"
                owner = event["worker"] if remote else role
                key = role, owner
                ids = event["ids"]
                _require(key not in collections and type(ids) is list
                         and all(type(node) is str and node for node in ids)
                         and (not remote or (controller and owner in workers))
                         and (not controller or remote or not ids), "collection")
                collections[key] = tuple(ids)
                phases[key] = []
                continue
            _require(kind == "phase", "collector, interruption or unknown event")
            origin = event["origin"]
            owner = origin if controller else role
            key = role, owner
            seconds = event["seconds"]
            _require(owner in workers and key in collections
                     and (controller or origin is None or (distributed and origin == role))
                     and type(seconds) in (float, int) and math.isfinite(seconds) and seconds >= 0
                     and type(event["expected_marker"]) is bool and type(event["node"]) is str
                     and event["phase"] in ("setup", "call", "teardown")
                     and event["outcome"] in ("passed", "failed", "skipped"), "phase")
            phases[key].append((event["node"], event["phase"], event["outcome"],
                                event["expected_marker"], seconds))

    _require(owners == set(roles), "missing observer")

    def stream(role, worker):
        key = role, worker
        return Stream(worker, collections[key], tuple(p[:4] for p in phases[key]))

    local = tuple(stream(w, w) for w in workers)
    if not distributed:
        return local, ()
    for worker in workers:
        _require(phases[worker, worker] == phases["main", worker], "mirror drift")
    return local, tuple(stream("main", w) for w in workers)


def _run(attempt, workers):
    lines = ()
    try:
        text = attempt.outcomes.decode("utf-8").replace("\r\n", "\n")
        lines = tuple(text.splitlines(keepends=True))
        streams, mirrors = _read_nodes(attempt.nodes, workers)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        # A bad attempt must still veto qualification after a clean retry.
        return Run(attempt.invocation, attempt.exit_code, False, (), (), lines)
    return Run(attempt.invocation, attempt.exit_code, True, streams, mirrors, lines)


def collect_review(scope, attempts, *, inventory, workers, builder, reviewer, approved, expires):
    """Use the reviewed Scope, never the current proposal. decide checks expiry,
    worker ownership, phase triples, mirrors and the original plugin lines.
    """
    runs = tuple(_run(attempt, workers) for attempt in attempts)
    matched = tuple(run.invocation for run in runs) == inventory
    return Review(scope, builder, reviewer, approved is True and matched, expires, workers, runs)


# Required order of delivery receipts in each journal.
_EVENTS = ("enqueued", "admitted", "first_actionable_delivered")
# Nanoseconds per second for the normalized observer ticks.
_NS = 1_000_000_000


def _ns(value):
    _require(type(value) is str and re.fullmatch(r"[0-9]+", value), "nanoseconds")
    return int(value)


def _receipt(files, journal, event, mark, reviewer):
    address = journal["address"]
    sender, actor, disposition = {
        "enqueued": ("queue", "W1", "Accepted"),
        "admitted": ("admission", "Coordinator", "Released"),
        "first_actionable_delivered": ("reviewer", reviewer, None),
    }[event]
    leaf = journal["files"][event]
    _require(len(files[leaf]) <= 65536, "oversize receipt")
    raw = files[leaf].decode("utf-8")
    msg = _record(raw)
    note = f"evidence-{event}-{address}.txt"
    _require(mark["source_ref"] == leaf and mark["raw"] == raw
             and mark["message_id"] == msg["message_id"] == f"{address}-{event}"
             and all(msg[k] == journal[k] for k in ("request_id", "revision", "address", "scope_ref"))
             and msg["sender"] == sender and msg["actor"] == actor and msg["event"] == event
             and msg["attempt_id"] == "A1" and msg["complete"] is True
             and msg["evidence_ref"] == note, "receipt identity")
    if disposition is None:
        result = msg["result"]
        _require(result in ("success", "failure"), "unknown disposition")
        disposition = result.title()
        fields = ["summary"]
        if result == "success":
            _require(msg["all_required_reviewed"] is True and msg["combined_verdict_ref"] == note,
                     "missing verdict")
        else:
            fields.extend(("first_issue", "owner", "next_action"))
        _require(all(type(msg[k]) is str and msg[k].strip() for k in fields), "report details")
    header = "|".join((journal["request_id"], journal["revision"], journal["scope_ref"],
                       address, actor, "A1", disposition))
    first, _, body = files[note].decode("utf-8").partition("\n")
    _require(first.removesuffix("\r") == header and body.strip(), "evidence note")
    return msg


def collect_result(request, files, *, revision, address, manifest, evidence, coverage,
                   started, verified_load, bracket=None):
    """Read one frozen DeliveryClock directory as {basename: bytes}.

    Require reviewed exposure, execution, coverage and any elapsed-ns sensitivity
    bounds from outside the clock. Observed ns are already scaled from Stopwatch.
    Supply the original request submission at Python datetime precision.
    """
    journal = _record(files["request.json"].decode("utf-8"))
    clock = journal["clock_id"]
    names = dict(zip(_EVENTS, (f"{prefix}-{address}.json" for prefix in ("queue", "admission", "report"))))
    _require(re.fullmatch(r"[a-f0-9]{32}", address) and re.fullmatch(r"[a-f0-9]{40}", revision)
             and journal["address"] == address and journal["revision"] == revision
             and journal["request_id"] == request.request_id and journal["files"] == names
             and journal["scope_ref"] == f"{manifest}|W1|Coordinator|{request.reviewer}|A1"
             and journal["timeout_s"] == 14400 and journal["poll_ms"] == 100, "binding")
    paths = sorted(k for k in files if k.startswith("observation-"))
    _require(paths and not any(k.endswith(".part") for k in files), "missing or partial journal")
    seen = {}
    prior_stop = 0
    last = 0
    for i, path in enumerate(paths, 1):
        state = _record(files[path].decode("utf-8"))
        # DeliveryClock starts with the submitted point. Later scans may omit
        # the identifier, but an explicit one must always match the journal.
        scan_start = state["last_scan"]
        scan_end = state.get("scan_end", scan_start)
        _require(type(scan_start) is dict and type(scan_end) is dict
                 and (i > 1 or "clock_id" in scan_start)
                 and scan_start.get("clock_id", clock) == clock
                 and scan_end.get("clock_id", clock) == clock, "scan clock")
        if i == 1:
            origin = state["submitted"]
            start = _ns(origin["monotonic_ns"])
            deadline = start + 14400 * _NS
            _require(origin["clock_id"] == clock and origin["source_ref"] == "request.json"
                     and origin["utc"].endswith("Z")
                     and datetime.fromisoformat(origin["utc"].replace("Z", "+00:00")) == request.submission
                     and scan_start == origin and not state["observations"], "submission")
            source = state["host_name"], state["frequency"], state["folder"]
            _require(source[0] and type(source[1]) is int and source[1] > 0 and source[2], "clock source")
            last = start
        marks = state["observations"]
        scan = _ns(scan_start["monotonic_ns"])
        stop = _ns(scan_end["monotonic_ns"])
        _require(path == f"observation-{i:06d}.json" and type(state["sequence"]) is int
                 and state["sequence"] == i and state["journal"] == journal and state["submitted"] == origin
                 and (state["host_name"], state["frequency"], state["folder"]) == source
                 and state["anomalies"] == [] and type(marks) is dict and max(last, prior_stop) <= scan <= stop
                 and set(marks) == set(_EVENTS[:len(marks)]) and state["missing"] == list(_EVENTS[len(marks):])
                 and all(marks.get(k) == v for k, v in seen.items())
                 and len(marks) <= len(seen) + 1, "observer discontinuity")
        if len(marks) > len(seen):
            event = _EVENTS[len(seen)]
            mark = marks[event]
            tick = _ns(mark["monotonic_ns"])
            previous = _ns(mark["previous_scan_ns"])
            _require(mark["clock_id"] == clock and last <= previous <= scan <= tick <= stop and tick < deadline,
                     "event order")
            if "observation_window_ms" in mark:
                width = mark["observation_window_ms"]
                _require(type(width) in (int, float) and width == (tick - previous) / 1_000_000,
                         "observation window")
            message = _receipt(files, journal, event, mark, request.reviewer)
        seen = marks
        last, prior_stop = scan, stop
        status = state["status"]
        _require(status != "waiting" or (stop < deadline and state["request_to_actionable_ms"] is None),
                 "expired or inconsistent wait")
        _require((status == "waiting" and len(seen) < 3) or
                 (i == len(paths) and ((status == "observed" and len(seen) == 3)
                                       or (status == "timeout" and len(seen) < 3 and stop >= deadline))),
                 "invalid or replaced endpoint")
    _require(state["partial_seen"] == [] and
             not any(k.startswith(("queue-", "admission-", "report-")) and k not in names.values() for k in files) and
             all((leaf in files) == (key in seen) for key, leaf in names.items()), "unreconciled receipts")
    delivered = status == "observed"
    outcome = message["result"] if delivered else "incomplete"
    if delivered:
        _require(state["request_to_actionable_ms"] == (tick - start) / 1_000_000, "duration mismatch")
    else:
        _require(state["request_to_actionable_ms"] is None, "spurious duration")
    result = Result(request.request_id, address, outcome, clock, _NS, start, tick if delivered else None,
                    verified_load, evidence, coverage, "admitted" in seen, started,
                    previous if delivered else min(last, deadline), bracket, clock if delivered else "")
    validate((request,), (result,))
    return result
