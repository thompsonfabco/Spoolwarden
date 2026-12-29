"""Paired source fixtures for gap-aware exposure, policy revision and historical move attribution."""
from datetime import datetime, timezone

import pytest

from spoolwarden.plugins.environment_monitoring.projection import evaluate
from spoolwarden.plugins.environment_monitoring.review import drying_reminder


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def sample(at, rh, device="one", place="A", quality="valid"):
    return {"observed_at_estimate": at, "sequence": at, "quality": quality, "temperature_c": 20,
            "humidity_pct": rh, "receiver": device, "location": place, "epoch": device, "binding_revision": 1}


def policy():
    return {"material": "PLA", "variant": "", "effective_at": iso(0), "revision": 1,
            "warn_rh": 50, "clear_rh": 40, "max_gap_s": 120, "min_coverage_pct": 50,
            "door_rise_per_min": 4, "door_baseline_s": 120, "sustained_s": 90, "reminder_cooldown_days": 2}


def test_hysteresis_door_inference_and_gaps_are_duration_weighted():
    samples = [sample(60, 55), sample(120, 49), sample(180, 51), sample(240, 35),
               sample(300, 35), sample(540, 30), sample(600, 36)]
    result = evaluate(samples, [policy()], "PLA", "", 0, 600)
    assert len(result["excursions"]) == 1
    assert result["excursions"][0]["sustained"] and result["excursions"][0]["max_rh"] == 55
    assert result["observed_seconds"] == 300 and result["unknown_seconds"] == 300 and result["above_seconds"] == 180
    assert result["score"] == 20 and result["policy_revisions"] == [1]
    assert result["door_events"][-1]["status"] == "possible_opening"
    assert result == evaluate(samples, [policy()], "PLA", "", 0, 600)
    stale = evaluate(samples, [policy()], "PLA", "", 0, 1000)
    assert not stale["fresh"] and stale["score"] is None
    drying = [{"started_at": iso(530), "ended_at": iso(610), "dryer_location": "A"}]
    suppress = evaluate(samples, [policy()], "PLA", "", 0, 600, drying=drying)
    assert not any(row["at"] == iso(600) for row in suppress["door_events"])


@pytest.mark.parametrize("ended", ["9999-12-31T23:59:59-14:00", "not a time"])
def test_a_drying_session_with_an_unreadable_end_does_not_go_on(ended):
    samples = [sample(60, 55), sample(120, 49), sample(180, 51), sample(240, 35), sample(300, 35), sample(540, 30), sample(600, 36)]
    plain = evaluate(samples, [policy()], "PLA", "", 0, 600)
    running = {"started_at": iso(530), "ended_at": None, "dryer_location": "A"}
    assert evaluate(samples, [policy()], "PLA", "", 0, 600, drying=[running]) != plain
    assert evaluate(samples, [policy()], "PLA", "", 0, 600, drying=[{**running, "ended_at": ended}]) == plain


def test_spool_switches_at_move_time_and_duplicate_authorities_cannot_double_count():
    rows = [sample(t, h, d, place) for t in (60, 120, 180, 240) for d, place, h in (("one", "A", 52), ("two", "B", 30))]
    scope = {"movements": [(60, "A"), (150, "B")], "opened": 100}
    result = evaluate(rows, [policy()], "PLA", "", 60, 240, **scope)
    assert result["observed_seconds"] == 140 and result["above_seconds"] == 50 and result["unknown_seconds"] == 40
    duplicate = rows + [sample(t, 31, "third", "B") for t in (120, 180, 240)]
    ambiguous = evaluate(duplicate, [policy()], "PLA", "", 60, 240, **scope)
    assert ambiguous["observed_seconds"] == 50 and ambiguous["unknown_seconds"] == 130
    assert evaluate(rows, [policy()], "PLA", "", 60, 240, movements=[], opened=None)["score"] is None


def test_confirmed_drying_acknowledgement_and_archival():
    spool, p = {"id": 3}, policy()
    high = {"fresh": True, "score": 20, "excursions": [{"from": iso(100), "sustained": True}]}
    assert drying_reminder(spool, high, p, [], None, 300) == "inspect_spool"
    past = [{"state": "interrupted", "spool_ids": [3], "ended_at": iso(200)}]
    assert drying_reminder(spool, high, p, past, None, 300) == "inspect_spool"
    past[0]["state"] = "completed"
    assert drying_reminder(spool, high, p, past, None, 300) == "no_current_reminder"
    assert drying_reminder(spool, high, p, [], 250, 300) == "acknowledged"
    assert drying_reminder(spool, {**high, "fresh": False}, p, [], None, 300) == "unknown_exposure"
    assert drying_reminder({**spool, "archived": True}, high, p, [], None, 300) == "archived"


def test_trusted_switch_supersedes_inference_only_in_its_location_and_time_interval():
    time_series = [sample(10, 30), sample(70, 70)]
    thresholds = [{**policy(), "door_baseline_s": 120, "door_rise_per_min": 5}]
    transition = {"observed_at_estimate": 60, "location": "A", "transition": "opened", "reference": "switch A"}
    result = evaluate(time_series, thresholds, "PLA", "", 0, 75, contacts=[transition])
    assert [(e["status"], e["reference"]) for e in result["door_events"]] == [("reported_opened", "switch A")]
    other = evaluate(time_series, thresholds, "PLA", "", 0, 75, contacts=[{**transition, "location": "B"}])
    assert {e["status"] for e in other["door_events"]} == {"possible_opening", "reported_opened"}
    moved = evaluate(time_series, thresholds, "PLA", "", 0, 75, contacts=[transition], movements=[(0,"B")], opened=0)
    assert not moved["door_events"]


def test_drying_at_one_enclosure_never_suppresses_another():
    samples = [sample(t, rh, dev, place) for dev, place in (("one","A"),("two","B"))
               for t, rh in ((10,30),(70,70))]
    sessions = [{"started_at": iso(0), "ended_at": iso(80), "dryer_location": "A"},
                {"started_at": iso(0), "ended_at": iso(80)}]
    result = evaluate(samples, [policy()], "PLA", "", 0, 75, drying=sessions)
    assert [d["location"] for d in result["door_events"]] == ["B"]


def test_combined_bands_across_open_move_and_policy_transition():
    rows = [dict(sample(t, rh, place, place), temperature_c=temp)
            for place, temp, rh in (("A", 8, 20), ("B", 31, 51)) for t in (0, 60, 120, 180)]
    revisions = [policy(), {**policy(), "revision": 2, "effective_at": iso(40), "min_temp_c": 10, "max_temp_c": 30}]
    result = evaluate(rows, revisions, "PLA", "", 0, 180, movements=[(0, "A"), (100, "B")], opened=20)
    assert result["unknown_seconds"] == 20 and result["band_unknown_seconds"] == 40
    assert result["band_gaps"] == [{"from": iso(0), "to": iso(40)}]
    assert [(b["location"], b["receiver"], b["temp_band"], b["rh_band"], b["seconds"])
            for b in result["band_exposure"]] == [("A", "A", "low", "low", 60), ("B", "B", "high", "high", 80)]
    legacy = evaluate(rows, [policy()], "PLA", "", 0, 180, movements=[(0, "A")], opened=0)
    assert legacy["observed_seconds"] == 180 and legacy["band_unknown_seconds"] == 180 and not legacy["band_exposure"]
