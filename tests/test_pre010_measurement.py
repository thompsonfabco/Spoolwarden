"""Independent synthetic arithmetic and custody controls. No register enrollment."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from math import inf

import pytest

from tools.qualification.measurement import Request, Result, assess, blocks, bounds, compare, draws, ranks, validate


def cohort(days=2):
    """Every day is a complete matched challenge, with stable quantiles across days."""
    rows, results = [], []
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for day in range(days):
        for code in ("O", "K"):
            pair = f"{day}-{code}"
            for arm, seconds in zip("ABCD", (200, 180, 160, 140)):
                key = pair + arm
                rows.append(Request(key, pair, arm, "Sync", code, "normal", start + timedelta(days=day),
                                    (), pair, "both-platforms", "owner", "reviewer", "synthetic"))
                results.append(Result(key, "journal-" + key, "success", key, 10, 1, 1 + 10 * seconds,
                                      True, "review-" + key, "both-platforms", True, True, end_clock=key))
    return rows, results


def test_equal_weights_and_exact_upper_boundary():
    assert ranks("Sync", {"O": list(range(1, 31)), "K": list(range(31, 61))}) == (Fraction(61, 2), 57)
    assert ranks("Sync", {"O": [1, 2, 3], "K": [4, 5, 6]}) == (Fraction(7, 2), 6)


def test_unequal_intake_does_not_change_class_shares():
    assert ranks("Sync", {"O": [10], "K": [20] * 19}) == (15, 20)
    assert ranks("Inventory", {"O": [1] * 80, "C": [3], "D": [2], "B": [9]}) == (Fraction(5, 2), 9)
    assert ranks("Print", {"O": [1], "I": [3], "D": [2]}) is None
    assert ranks("Sync", {"O": [1], "K": [inf]}) == (inf, inf)


def test_outage_bounds_never_fill_missing_register_values():
    item = cohort()[1][0]
    lost = replace(item, outcome="incomplete", end=None, end_clock="")
    assert bounds(lost) == (0, inf)
    assert bounds(replace(lost, last_wait=26)) == (Fraction(5, 2), inf)
    assert lost.end is None
    assert bounds(replace(item, outcome="failure", end=3, bracket=(1, 4))) == (Fraction(1, 10), Fraction(2, 5))


@pytest.mark.parametrize("bad", [
    dict(end=None), dict(end_clock="different"), dict(frequency=0), dict(start=True), dict(end=0),
    dict(last_wait=3000), dict(end=144002), dict(outcome="incomplete"), dict(bracket=(2001, 2100)),
])
def test_reject_partial_or_mixed_clocks(bad):
    with pytest.raises(ValueError):
        bounds(replace(cohort()[1][0], **bad))


@pytest.mark.parametrize("fault", ["request", "pair", "result", "journal", "missing", "bundle", "reviewer", "class"])
def test_validate_against_independent_intake(fault):
    rows, results = cohort()
    if fault == "request":
        rows.append(rows[0])
    elif fault == "pair":
        rows[4] = replace(rows[4], paired_id=rows[0].paired_id)
    elif fault == "result":
        results.append(results[0])
    elif fault == "journal":
        results[1] = replace(results[1], journal=results[0].journal)
    elif fault == "missing":
        results.pop()
    elif fault == "bundle":
        results[0] = replace(results[0], coverage="linux-only")
    elif fault == "reviewer":
        rows[0] = replace(rows[0], reviewer="OWNER")
    else:
        rows[0] = replace(rows[0], primary="D")
    with pytest.raises(ValueError):
        validate(rows, results)


def test_global_transitive_blocks_keep_blank_links_separate():
    rows, _ = cohort(5)
    a, b, c, d, e = (rows[i] for i in (0, 1, 8, 16, 24))
    b = replace(b, incidents=("event",))
    c = replace(c, incidents=("event",), load="peak", primary="O", pilot="Print")
    d = replace(d, paired_id=c.paired_id, arm="B")
    e = replace(e, paired_id="", incidents=("",))
    f = replace(rows[32], paired_id="", incidents=("",))
    assert blocks([f, e, d, c, b, a]) == ((a.request_id, b.request_id, c.request_id, d.request_id),
                                           (e.request_id,), (f.request_id,))


def test_connected_draws_and_exact_paired_decision():
    rows, results = cohort()
    decision, views = assess(rows, results, "Sync", "normal", "synthetic", independent_clearance=True)
    view = views["all", False]
    assert decision == "supported"
    assert view["effective"]["A"] == 2
    assert view["weights"]["D"] == {0: Fraction(1, 2), 1: Fraction(1, 2)}
    assert view["intervals"]["B", "median"] == (-20, -20)
    assert view["intervals"]["absolute", "p95"] == (140, 140)
    assert view["percent"]["D", "median"] == -30
    assert len(view["draws"]) == 10000 and view["draws"] == tuple(draws(2))
    assert all(v["draws"] == view["draws"] for v in views.values())
    assert set(view["draws"]) == {(0, 0), (0, 1), (1, 0), (1, 1)}


def test_missing_stratum_is_unbounded_without_redrawing():
    rows, results = cohort()
    rows = rows[:4] + rows[12:]
    results = results[:4] + results[12:]
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert not view["supported"] and view["adverse"]["D", "median"] == -60
    assert view["intervals"]["D", "median"] == (-60, inf)
    assert view["intervals"]["absolute", "p95"] == (140, inf)
    assert len(view["draws"]) == 10000


def test_missing_tail_and_unmatched_inputs_remain_visible():
    rows, results = cohort()
    results[3] = replace(results[3], outcome="incomplete", end=None, end_clock="", last_wait=1001)
    rows[0] = replace(rows[0], match="different")
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["lower"]["D"][1] == 140 and view["upper"]["D"][1] == inf
    assert view["denominators"]["D", "O"]["incomplete"] == 1
    assert set(view["unmatched"]) == {row.request_id for row in rows[:4]}
    assert not view["supported"]


def test_single_block_cannot_establish_a_gain():
    rows, results = cohort(1)
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["effective"]["C"] == 1 and not view["supported"]
    assert view["leave_out"][0]["B", "median"] == inf


def test_actionable_failure_stays_in_intent_but_entire_pair_leaves_success_subset():
    rows, results = cohort()
    results[3] = replace(results[3], outcome="failure", end=11, verified_load=False)
    intent = compare(rows, results, "Sync", "normal", "synthetic")
    paired = compare(rows, results, "Sync", "normal", "synthetic", subset="successful_pairs")
    assert intent["counts"]["D", "O", "failure"] == 1 and not intent["supported"]
    assert paired["counts"]["A", "O", "success"] == 1
    assert paired["counts"]["D", "O", "failure"] == 0


def test_known_bracket_and_missing_observation_are_separate():
    rows, results = cohort()
    results[0] = replace(results[0], bracket=(1900, 2010))
    results[3] = replace(results[3], outcome="incomplete", end=None, end_clock="")
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["observed"]["A"] == (200, 200)
    assert view["observed"]["D"] is None
    assert view["raw"]["D", "O"][0] == ("0-OD", None)
    assert view["differences"]["0-O", "B"] == -20
    assert ("0-O", "D") not in view["differences"]
    assert view["upper"]["A"][1] == 201


def test_multiplicity_recomputes_class_counts():
    rows, results = cohort(3)
    for i in range(0, len(rows), 4):
        results[i] = replace(results[i], end=1 + 10 * (200 + i // 8 * 10))
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["observed"]["A"] == (210, 220)
    assert view["adverse"]["B", "median"] == -30
    assert view["intervals"]["B", "median"] == (-40, -20)
    assert view["leave_out"][0]["B", "median"] == -35


def test_missing_arm_and_early_failure_cannot_supply_support():
    rows, results = cohort()
    view = compare(rows[:-1], results[:-1], "Sync", "normal", "synthetic")
    assert not view["supported"] and rows[-2].request_id in view["unmatched"]
    for i in range(3, len(results), 4):
        results[i] = replace(results[i], outcome="failure", end=2)
    decision, views = assess(rows, results, "Sync", "normal", "synthetic", independent_clearance=True)
    assert decision == "unresolved"
    assert views["successful_pairs", True]["intervals"]["D", "p95"] == (inf, inf)


def test_upper_endpoint_cannot_create_an_observed_tail_block():
    rows, results = cohort()
    results[3] = replace(results[3], end=1411)
    results[11] = replace(results[11], bracket=(1400, 1410))
    decision, views = assess(rows, results, "Sync", "normal", "synthetic", independent_clearance=True)
    assert decision == "unresolved" and len(views) == 6
    for view in views.values():
        assert view["observed"]["D"][1] == 141
        assert view["tails"]["observed"]["D"] == {0}
        assert view["tails"]["upper"]["D"] == {0, 1}
        assert view["possible_single"]["D"] == {0}
        assert not view["supported"]


@pytest.mark.parametrize("both", [False, True])
def test_uncertainty_can_collapse_tied_maxima_even_with_two_lower_tails(both):
    rows, results = cohort()
    results[3] = replace(results[3], end=1411, bracket=(1400, 1410) if both else None)
    results[11] = replace(results[11], end=1411, bracket=(1400, 1410))
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["tails"]["observed"]["D"] == view["tails"]["upper"]["D"] == {0, 1}
    assert view["tails"]["lower"]["D"] == ({0, 1} if both else {0})
    assert view["possible_single"]["D"] == ({0, 1} if both else {0})
    assert not view["supported"]


def test_exact_ties_need_separate_incident_blocks():
    rows, results = cohort()
    for i in (3, 11):
        results[i] = replace(results[i], end=1411)
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["supported"] and view["tail"]["D"] == {0, 1}
    for i in (3, 11):
        rows[i] = replace(rows[i], incidents=("shared",))
    joined = compare(rows, results, "Sync", "normal", "synthetic")
    assert not joined["supported"] and joined["tail"]["D"] == {0}


def test_observed_and_adverse_differences_use_their_own_baselines():
    rows, results = cohort()
    for i in range(0, len(rows), 4):
        results[i] = replace(results[i], bracket=(1900, 2010))
    view = compare(rows, results, "Sync", "normal", "synthetic")
    for metric in ("median", "p95"):
        assert view["observed_seconds"]["B", metric] == -20
        assert view["observed_percent"]["B", metric] == -10
        assert view["adverse"]["B", metric] == -10
        assert view["adverse_percent"]["B", metric] == Fraction(-100, 19)


def test_missing_upper_witness_and_zero_reference():
    rows, results = cohort()
    for i in range(0, len(rows), 4):
        results[i] = replace(results[i], end=1)
    results[3] = replace(results[3], end=None, end_clock="", outcome="incomplete")
    view = compare(rows, results, "Sync", "normal", "synthetic")
    assert view["upper"]["D"][1] == inf and not view["tails"]["upper"]["D"]
    assert not view["tail"]["D"] and not view["supported"]
    assert ("D", "p95") not in view["observed_seconds"]
    assert view["observed_seconds"]["B", "median"] == 180
    assert not view["observed_percent"] and not view["adverse_percent"]
