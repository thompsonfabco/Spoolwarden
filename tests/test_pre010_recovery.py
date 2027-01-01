"""Independent recovery examples. Only the initial findings reflect retained evidence."""
from dataclasses import replace

import pytest

from tools.recovery.recovery import Failure, Probe, Verification, decide


@pytest.fixture
def group():
    """The joined N7 guard found 2,001 lines against 1,999. Model downstream edges."""
    return dict(
        revision="931a757433a0e35000f4ba2ef141359642df99c3",
        changes=("policy", "shutdown", "consumer", "client"),
        graph={"policy": (), "shutdown": (), "consumer": ("shutdown",), "client": ("consumer",)},
        failures=(Failure("names.stdout", "product", "N7-review", ("shutdown",), "shutdown"),),
        bounded=True,
    )


def targeted(group):
    return Probe("probe-one", "names.stdout", group["revision"], ("shutdown",), "same_failure")


def verified(group, action="rebuild", changes=("policy",)):
    return Verification(group["revision"], "fresh-tree", action, changes, ("names.stdout",),
                        "independent-check", True, True, True, "shutdown" if action == "reverse" else "")


def test_windows_observer_and_watch_are_distinct():
    original = "5508219bfe9ee2746689545d3e09115dbdb34845"
    abort = Failure("gw6-exit-3", "infrastructure", "observer-review", ("observer",))
    watch = Failure("gw11-watch-413", affected=("watch",))
    retry = Probe("later-green", watch.event, original, ("watch",), "pass")
    inputs = dict(revision=original, changes=("observer", "watch"), bounded=True,
                  graph={"observer": (), "watch": ()})
    result = decide(**inputs, failures=(abort, watch), probes=(retry,), budget=1)
    assert result.action == "hold_unresolved"
    assert result.failures == (abort, watch) and result.probes == (retry,)
    assert result.remaining == 0 and result.blocked == {"observer", "watch"}
    assert decide(**inputs, failures=(abort,)).action == "repair_infrastructure_and_reassess"


def test_isolated_survivor_needs_fresh_verification(group):
    assert decide(**group).action == "hold_group"
    group["probes"] = (targeted(group),)
    pending = decide(**group)
    assert pending.action == "rebuild_and_verify"
    assert pending.survivors == {"policy"} and pending.blocked == set(group["changes"])
    proof = verified(group)
    done = decide(**group, verification=proof)
    assert done.action == "verified_survivors_for_review"
    assert done.blocked == {"shutdown", "consumer", "client"}
    assert done.original == group["revision"] and done.verification == proof
    assert done.failures == group["failures"]


@pytest.mark.parametrize("field,value", [
    ("revision", ""), ("original", "another"), ("independent", False), ("complete", False),
    ("passed", False), ("changes", ("policy", "client")), ("action", "reverse"),
    ("events", ("unknown",)), ("receipt", "probe-one"),
])
def test_no_reuse_of_group_or_partial_proof(group, field, value):
    proof = replace(verified(group), **{field: value})
    result = decide(**group, probes=(targeted(group),), verification=proof)
    assert result.action == "hold_unverified_rebuild"
    assert result.blocked == set(group["changes"])


def test_interaction_or_green_retry_does_not_isolate(group):
    probe = targeted(group)
    for attempt in (replace(probe, changes=("policy", "shutdown")), replace(probe, outcome="pass")):
        result = decide(**group, probes=(attempt,))
        assert result.action == "hold_group" and not result.survivors
    group["failures"] = (replace(group["failures"][0], culprit=""),)
    assert decide(**group, probes=(probe,)).action == "hold_group"


@pytest.mark.parametrize("fault", [
    dict(changes=("policy",)), dict(event="unknown"), dict(revision="other"),
    dict(outcome="incomplete"), dict(outcome="different_failure"), dict(receipt="names.stdout"),
])
def test_conflicting_diagnostic_blocks_entire_group(group, fault):
    probe = replace(targeted(group), **fault)
    assert decide(**group, probes=(probe,)).action == "hold_conflicting_evidence"


def test_duplicate_and_excess_attempts_stay_visible(group):
    attempts = (targeted(group),) * 2
    assert decide(**group, probes=attempts).action == "hold_conflicting_evidence"
    result = decide(**group, probes=attempts, budget=1)
    assert result.action == "hold_retry_limit" and result.probes == attempts
    with pytest.raises(ValueError):
        decide(**group, budget=-1)


@pytest.fixture
def nightly(group):
    group.update(nightly=True, safe_to_reverse=True, branch_permits=True,
                 failures=(replace(group["failures"][0], confirmed_nightly=True),))
    return group


def test_reversal_only_for_confirmed_safe_nightly(nightly):
    assert decide(**nightly).action == "reverse"
    proof = verified(nightly, "reverse", ("shutdown", "consumer", "client"))
    recovered = decide(**nightly, verification=proof)
    assert recovered.action == "verified_return_for_correction"
    assert recovered.blocked == {"shutdown", "consumer", "client"}
    for invalid in (replace(proof, revision=nightly["revision"]), replace(proof, passed=False),
                    replace(proof, changes=("shutdown",)), replace(proof, action="forward_repair")):
        assert decide(**nightly, verification=invalid).action == "hold_unverified_recovery"


@pytest.mark.parametrize("fault", ["controls", "unsafe", "uncertain", "unconfirmed", "multiple"])
def test_bounded_forward_path(nightly, fault):
    failure = nightly["failures"][0]
    if fault == "controls":
        nightly["branch_permits"] = False
    elif fault == "unsafe":
        nightly["safe_to_reverse"] = False
    elif fault == "uncertain":
        nightly["failures"] = (replace(failure, culprit=""),)
    elif fault == "unconfirmed":
        nightly["failures"] = (replace(failure, confirmed_nightly=False),)
    else:
        second = replace(failure, event="second", culprit="client", affected=("client",))
        nightly["failures"] += (second,)
    advice = decide(**nightly)
    assert advice.action == "forward_repair"
    assert advice.blocked == {"shutdown", "consumer", "client"}
    proof = verified(nightly, "forward_repair", ("shutdown", "consumer", "client"))
    proof = replace(proof, events=tuple(f.event for f in nightly["failures"]))
    assert decide(**nightly, verification=proof).action == "verified_return_for_correction"


@pytest.mark.parametrize("fault", ["unknown", "missing", "cycle", "unbounded"])
def test_unknown_impact_freezes_integration(nightly, fault):
    if fault == "unknown":
        nightly["graph"]["client"] = ("unknown",)
    elif fault == "missing":
        del nightly["graph"]["policy"]
    elif fault == "cycle":
        nightly["graph"]["shutdown"] = ("client",)
    else:
        nightly["bounded"] = False
    result = decide(**nightly)
    assert result.action == "freeze_integration" and not result.survivors


def test_conflicting_impact_or_recycled_diagnosis(nightly):
    proof = verified(nightly, "reverse", ("shutdown", "consumer", "client"))
    reused = replace(proof, receipt="N7-review")
    assert decide(**nightly, verification=reused).action == "hold_unverified_recovery"
    nightly["failures"] = (replace(nightly["failures"][0], affected=("policy",)),)
    assert decide(**nightly).action == "freeze_integration"


@pytest.mark.parametrize("compound", ["excess", "infrastructure", "unresolved", "duplicate", "mixed"])
def test_contradiction_freezes_before_triage(nightly, compound):
    nightly["graph"]["outside"] = ("client",)
    nightly["failures"] = (replace(nightly["failures"][0], affected=("policy",)),)
    attempts = ()
    if compound == "excess":
        attempts = (targeted(nightly),)
        nightly["budget"] = 0
    if compound == "infrastructure":
        nightly["failures"] += (Failure("abort", "infrastructure", "review", ("policy",)),)
    if compound in ("unresolved", "mixed"):
        nightly["failures"] += (Failure("watch", affected=("consumer",)),)
    if compound in ("duplicate", "mixed"):
        attempts = (targeted(nightly),) * 2
    result = decide(**nightly, probes=attempts)
    assert result.action == "freeze_integration"
    assert result.blocked == set(nightly["graph"]) and not result.survivors
    assert result.probes == attempts and result.failures == nightly["failures"]
    assert result.remaining == 0


def test_same_coverage_cannot_prove_a_different_reversal(nightly):
    first = replace(nightly["failures"][0], affected=("shutdown", "consumer"))
    nightly["failures"] = (first,)
    proof = verified(nightly, "reverse", ("shutdown", "consumer", "client"))
    assert decide(**nightly, verification=proof).action == "verified_return_for_correction"
    nightly["failures"] = (replace(first, culprit="consumer", diagnosis="new-review"),)
    stale = decide(**nightly, verification=proof)
    assert stale.action == "hold_unverified_recovery" and stale.blocked == set(proof.changes)
    fresh = replace(proof, reversed_change="consumer", receipt="new-check", revision="new-tree")
    assert decide(**nightly, verification=fresh).action == "verified_return_for_correction"


@pytest.mark.parametrize("change", [
    dict(reversed_change=""), dict(reversed_change="client"), dict(original="other"),
    dict(action="forward_repair"), dict(changes=("shutdown",)),
])
def test_reversal_requires_identity_and_coverage(nightly, change):
    proof = verified(nightly, "reverse", ("shutdown", "consumer", "client"))
    result = decide(**nightly, verification=replace(proof, **change))
    assert result.action == "hold_unverified_recovery"


def test_reversal_fields_cannot_leak_into_other_actions(group):
    proof = replace(verified(group), reversed_change="shutdown")
    assert decide(**group, probes=(targeted(group),), verification=proof).action == "hold_unverified_rebuild"
    repair = replace(proof, action="forward_repair", changes=("shutdown", "consumer", "client"))
    assert decide(**group, nightly=True, verification=repair).action == "hold_unverified_recovery"
