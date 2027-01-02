"""Independent synthetic rosters for the shadow decision. No pilot approvals."""
from dataclasses import replace

import pytest

from tools.qualification.qualification import Review, Run, Scope, Stream, decide


def contract(name, providers=()):
    behaviors = ("success", "failure", "disabled", "compatibility", "isolation", "recovery")
    ids = tuple(f"{name}.py::test_{case}" for case in (*behaviors, "consumer"))
    return Scope(name, "source1", "deps1", "linux", "tests1", ids[:6], ids,
                 tuple(zip(behaviors, ids)), providers)


def proof(scope):
    phases = tuple((node, phase, "passed", False) for node in scope.broad
                   for phase in ("setup", "call", "teardown"))
    streams = (Stream("gw0", scope.broad, phases[:9]), Stream("gw1", scope.broad, phases[9:]))
    lines = ("collected\t7\n",) * 2 + tuple(
        f"{kind}\t{node}\n" for node in scope.broad for kind in ("other", "passed", "other"))
    run = Run(scope.name, 0, True, streams, streams, lines)
    return Review(scope, "author", "independent", True, 100, ("gw0", "gw1"), (run,))


@pytest.fixture
def inputs():
    scopes = (contract("client", ("adapter",)), contract("store"), contract("adapter", ("store",)),
              contract("other"))
    return dict(full=tuple(n for s in scopes for n in s.broad), scopes=scopes,
                proposed=tuple(n for s in scopes for n in s.required),
                reviews=tuple(map(proof, scopes)), now=99, bounded=True)


def change(inputs, **fields):
    first, *rest = inputs["reviews"]
    inputs["reviews"] = (replace(first, **fields), *rest)


def test_no_initial_qualification_and_full_reference_control(inputs):
    green = decide(**inputs)
    assert green.consistent and not green.suspended and green.required == set(inputs["proposed"])
    assert decide(**dict(inputs, proposed=inputs["full"])).required == set(inputs["full"])
    cold = decide(**dict(inputs, reviews=()))
    assert not cold.retained and cold.required == set(inputs["full"])
    assert len(cold.suspended) == 4


@pytest.mark.parametrize("field", ["source", "dependencies", "environment", "definitions"])
def test_changed_provider_suspends_transitive_consumers_only(inputs, field):
    client, store, adapter, other = inputs["scopes"]
    inputs["scopes"] = (client, replace(store, **{field: "changed"}), adapter, other)
    result = decide(**inputs)
    assert result.suspended == {"client", "store", "adapter"}
    assert result.retained == {"other"}
    assert result.required == set(inputs["full"]) - {other.broad[-1]}


@pytest.mark.parametrize("fault", [dict(expires=99), dict(approved=False), dict(reviewer=" AUTHOR "),
                                   dict(attempts=()), dict(workers=("gw0", "gw0"))])
def test_consumer_fault_keeps_provider(inputs, fault):
    change(inputs, **fault)
    assert decide(**inputs).suspended == {"client"}


@pytest.mark.parametrize("index", range(6))
def test_each_behavior_required_even_when_review_matches(inputs, index):
    client, *rest = inputs["scopes"]
    incomplete = replace(client, witnesses=client.witnesses[:index] + client.witnesses[index + 1:])
    inputs["scopes"] = (incomplete, *rest)
    change(inputs, scope=incomplete)
    assert decide(**inputs).suspended == {"client"}


def test_changed_required_coverage_invalidates_old_proof(inputs):
    client, *rest = inputs["scopes"]
    inputs["scopes"] = (replace(client, required=client.broad), *rest)
    inputs["proposed"] = inputs["full"]
    assert decide(**inputs).suspended == {"client"}


@pytest.mark.parametrize("fault", ["swap", "duplicate", "unknown", "cycle", "unbounded", "gap"])
def test_fail_consistency_even_with_green_evidence(inputs, fault):
    ids = inputs["proposed"]
    client, *rest = inputs["scopes"]
    if fault == "swap":
        inputs["proposed"] = (client.broad[-1], *ids[1:])
    elif fault == "duplicate":
        inputs["proposed"] += ids[:1]
    elif fault == "unknown":
        inputs["proposed"] += ("unknown",)
    elif fault == "cycle":
        inputs["scopes"] = (replace(client, providers=("client",)), *rest)
    elif fault == "unbounded":
        inputs["bounded"] = False
    else:
        inputs["full"] += ("unmapped",)
    result = decide(**inputs)
    assert not result.consistent and result.required == set(inputs["full"])
    if fault == "swap":
        assert result.missing == {ids[0]}
    else:
        assert not result.retained


def test_miss_survives_corrected_proposal_until_independent_clearance(inputs):
    result = decide(**inputs, prior_misses=("adapter",))
    assert not result.consistent and result.required == set(inputs["full"])
    assert result.suspended == {"adapter", "client"}


def test_invalid_full_roster_cannot_be_used_for_fallback(inputs):
    inputs["full"] *= 2
    with pytest.raises(ValueError):
        decide(**inputs)


@pytest.mark.parametrize("fault", ["duplicate", "split", "collection", "order", "absent",
                                   "mirror", "setup", "teardown", "skip", "no_call", "missing"])
def test_controller_and_local_evidence_are_both_required(inputs, fault):
    run = inputs["reviews"][0].attempts[0]
    left, right = run.streams
    ids = left.collection
    phases = list(left.phases)
    if fault == "duplicate":
        right = left
    elif fault == "split":
        right = replace(right, phases=tuple(phases[1:3]) + right.phases)
        del phases[1:3]
    elif fault == "collection":
        left = replace(left, collection=("wrong", *ids[1:]))
    elif fault == "order":
        left = replace(left, collection=ids[::-1])
    elif fault == "absent":
        left = replace(left, collection=())
    elif fault in ("setup", "teardown"):
        phases[0 if fault == "setup" else 2] = (ids[0], fault, "failed", False)
    elif fault == "skip":
        phases[1] = (ids[0], "call", "skipped", False)
    elif fault == "no_call":
        del phases[1]
    elif fault == "missing":
        del phases[:3]
    streams = (replace(left, phases=tuple(phases)), right)
    change(inputs, attempts=(replace(run, streams=streams, mirrors=streams[:1] if fault == "mirror" else streams),))
    assert decide(**inputs).suspended == {"client"}


@pytest.mark.parametrize("fault", ["exit", "interrupted", "collect-error", "failed", "no_count",
                                   "duplicate", "truncated", "other_id"])
def test_retry_does_not_remove_original_fault(inputs, fault):
    run = inputs["reviews"][0].attempts[0]
    lines = run.outcomes
    bad = {
        "exit": replace(run, exit_code=1),
        "interrupted": replace(run, complete=False),
        "collect-error": replace(run, outcomes=lines + ("collect-error\tfile\n",)),
        "failed": replace(run, outcomes=lines + ("failed\tcase\n",)),
        "no_count": replace(run, outcomes=lines[2:]),
        "duplicate": replace(run, outcomes=lines + lines[-3:]),
        "truncated": replace(run, outcomes=lines[:-1] + (lines[-1].rstrip(),)),
        "other_id": replace(run, outcomes=lines[:-3] + ("other\tx\n", "passed\tx\n", "other\tx\n")),
    }[fault]
    change(inputs, attempts=(bad, replace(run, invocation="retry")))
    assert decide(**inputs).suspended == {"client"}


def test_serial_has_no_controller_duplicates(inputs):
    run = inputs["reviews"][0].attempts[0]
    left, right = run.streams
    main = Stream("main", left.collection, left.phases + right.phases)
    serial = replace(run, streams=(main,), mirrors=(), outcomes=run.outcomes[1:])
    change(inputs, workers=("main",), attempts=(serial,))
    assert not decide(**inputs).suspended
    change(inputs, attempts=(serial, serial))
    assert not decide(**inputs).consistent


@pytest.mark.parametrize("fault", ["swap", "late_collection"])
def test_serial_projection_requires_collection_then_observed_order(inputs, fault):
    run = inputs["reviews"][0].attempts[0]
    left, right = run.streams
    main = Stream("main", left.collection, left.phases + right.phases)
    lines = run.outcomes[1:]
    if fault == "swap":
        lines = lines[:1] + lines[4:7] + lines[1:4] + lines[7:]
    else:
        lines = lines[1:] + lines[:1]
    serial = replace(run, streams=(main,), mirrors=(), outcomes=lines)
    change(inputs, workers=("main",), attempts=(serial,))
    assert decide(**inputs).suspended == {"client"}


def test_interleaved_workers_follow_execution_not_roster_order(inputs):
    run = inputs["reviews"][0].attempts[0]
    left, right = run.streams
    phases = left.phases
    left = replace(left, phases=phases[3:6] + phases[:3] + phases[6:])
    counts = ("collected\t0\n",) + run.outcomes[:2]
    events = run.outcomes[2:]
    first = events[3:6] + events[:3] + events[6:9]
    second = events[9:]
    combined = tuple(line for pair in zip(second, first) for line in pair) + second[len(first):]
    mixed = replace(run, streams=(left, right), mirrors=(right, left), outcomes=counts + combined)
    change(inputs, attempts=(mixed,))
    assert not decide(**inputs).suspended


def test_same_worker_swap_survives_clean_retry_as_a_fault(inputs):
    client, store, adapter, other = inputs["reviews"]
    original = store.attempts[0]
    lines = original.outcomes
    swapped = lines[:2] + lines[5:8] + lines[2:5] + lines[8:]
    bad = replace(original, outcomes=swapped)
    retry = replace(original, invocation="new-attempt")
    inputs["reviews"] = (client, replace(store, attempts=(bad, retry)), adapter, other)
    result = decide(**inputs)
    assert result.suspended == {"store", "adapter", "client"}
    assert result.retained == {"other"}
    assert result.required == set(inputs["full"]) - {other.scope.broad[-1]}


@pytest.mark.parametrize("fault", ["late_worker", "late_main", "duplicate_main", "duplicate_worker"])
def test_distributed_counts_are_a_prefix(inputs, fault):
    run = inputs["reviews"][0].attempts[0]
    lines = run.outcomes
    empty = ("collected\t0\n",)
    invalid = {
        "late_worker": lines[:1] + lines[2:5] + lines[1:2] + lines[5:],
        "late_main": lines + empty,
        "duplicate_main": empty + empty + lines,
        "duplicate_worker": lines[:1] + lines,
    }[fault]
    change(inputs, attempts=(replace(run, outcomes=invalid),))
    assert decide(**inputs).suspended == {"client"}


@pytest.mark.parametrize("side,marker", [
    ("both", True), ("local", True), ("mirror", True),
    ("both", None), ("mirror", 0), ("local", 0),
])
def test_passing_call_requires_explicit_unmarked_evidence(inputs, side, marker):
    run = inputs["reviews"][0].attempts[0]
    left, right = run.streams
    call = (*left.phases[1][:3], marker)
    changed = replace(left, phases=(left.phases[0], call, *left.phases[2:]))
    local = left if side == "mirror" else changed
    remote = left if side == "local" else changed
    bad = replace(run, streams=(local, right), mirrors=(remote, right))
    change(inputs, attempts=(bad,))
    assert decide(**inputs).suspended == {"client"}
