"""Printer Care service-time lifetime evidence, independent of stores and clocks."""
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from uuid import UUID

import pytest


HOUR = 3600  # Convert synthetic meter offsets to seconds.
SERVICE = datetime(2026, 12, 10, 10, tzinfo=UTC).timestamp()  # Effective service time.
ENTRY = SERVICE + 5 * HOUR  # The operator records the work five hours later.


@pytest.fixture
def request_facts():
    from spoolwarden.printer_care_baseline import Service

    return Service("P", UUID(int=1), UUID(int=2), "operator", "payload", "hours", SERVICE)


def reading(offset, total, source="A"):
    from spoolwarden.printer_care_baseline import LifetimeReading

    return LifetimeReading("P", "hours", SERVICE + offset * HOUR, total, source)


def resolve(service, history, *, at=ENTRY, previous=None):
    from spoolwarden.printer_care_baseline import resolve_baseline

    return resolve_baseline(service, history, scheduled_at=SERVICE - 20 * HOUR, recorded_at=at, previous=previous)


@pytest.mark.parametrize("transition", ["continuous", "reset-before", "switch-before", "reset-after", "switch-after"])
def test_service_time_survives_meter_transitions(request_facts, transition):
    # These are owner-confirmed lifetime totals. A reset to raw 5 after 15 means 20.
    before = [reading(-6, 15)] if transition in ("reset-before", "switch-before") else []
    source = "A"
    if transition == "switch-before":
        before.append(reading(-5, 15, "B"))
        source = "B"
    after = [reading(5, 25, source)]
    if transition == "switch-after":
        after = [reading(1, 20, "B"), reading(5, 24, "B")]
    elif transition == "reset-after":
        after = [reading(4, 24), reading(5, 25)]
    history = [*before, reading(0, 20, source), *after]
    result = resolve(request_facts, history)
    assert (result.baseline, result.meter_source) == (20, source)
    assert result.service.serviced_at == SERVICE and result.recorded_at == ENTRY
    due_at = result.baseline + 10
    assert due_at == 30
    assert due_at - history[-1].total == (6 if transition == "switch-after" else 5)
    assert [(max(0, due_at - h), h >= due_at) for h in (25, 29, 30, 31)] == [
        (5, False), (1, False), (0, True), (0, True)
    ]


@pytest.mark.parametrize("timeline", [
    [(5, 25)], [(-2, 18), (5, 25)], [(-2, 18), (1, 21), (5, 25)],
    [(-1, 21), (1, 21, "B"), (5, 25, "B")], [(-1, 19), (1, 24), (5, 25)], [],
], ids=["missing", "gap", "reset", "replacement", "contradiction", "first-late"])
def test_unknown_never_uses_later_meter(request_facts, timeline):
    history = [reading(*row) for row in timeline]
    first = resolve(request_facts, history)
    assert first.baseline is None and first.meter_source is None
    history.append(reading(6, 26))
    assert resolve(request_facts, history, at=ENTRY + HOUR).baseline is None
    # A later correction is a separate decision. Replay cannot rewrite the original.
    assert resolve(request_facts, [reading(0, 20)], at=ENTRY + HOUR, previous=first) is first


@pytest.mark.parametrize("conflict", [
    (0, 21), (0, 20, "B"), (-1, 21), (1, 19), (6, 26),
])
def test_contradictions_do_not_depend_on_input_order(request_facts, conflict):
    samples = [reading(0, 20), reading(*conflict)]
    assert resolve(request_facts, samples).baseline is None
    assert resolve(request_facts, reversed(samples)).baseline is None


@pytest.mark.parametrize("changes", [
    {"printer": "Q"}, {"unit": "grams"}, {"source": ""}, {"source": " "},
    {"total": True}, {"total": float("nan")}, {"total": float("inf")},
    {"total": -1}, {"total": "20"}, {"at": True}, {"at": float("nan")},
])
def test_invalid_evidence_cannot_supply_a_baseline(request_facts, changes):
    assert resolve(request_facts, [replace(reading(0, 20), **changes)]).baseline is None


def test_only_trusted_lifetime_records_and_exact_duplicates(request_facts):
    assert resolve(request_facts, [{"at": SERVICE, "reading": 20, "source": "A"}]).baseline is None
    zero = reading(0, 0)
    assert resolve(request_facts, [zero, zero]).baseline == 0
    sample = replace(reading(0, 12.5), unit="grams")
    assert resolve(replace(request_facts, unit="grams"), [sample]).baseline == 12.5


@pytest.mark.parametrize("when", [SERVICE - 20 * HOUR - 1, ENTRY + 1, False, float("nan")])
def test_valid_service_window_required(request_facts, when):
    with pytest.raises(ValueError):
        resolve(replace(request_facts, serviced_at=when), [])


@pytest.mark.parametrize("change", [
    {"actor": "other"}, {"fingerprint": "edited"}, {"schedule": UUID(int=3)},
    {"printer": "Q"}, {"unit": "grams"}, {"serviced_at": SERVICE + 1}, {"completion": UUID(int=4)},
])
def test_replay_binds_the_original_request(request_facts, change):
    first = resolve(request_facts, [reading(0, 20)])
    assert resolve(request_facts, [reading(11, 31)], at=ENTRY + 6 * HOUR, previous=first) is first
    with pytest.raises(ValueError):
        resolve(replace(request_facts, **change), [], previous=first)
    with pytest.raises(FrozenInstanceError):
        first.baseline = 31


@pytest.mark.parametrize("count", [1023, 1024, 1025])
def test_history_bounds_include_repeated_records(request_facts, count):
    sample = reading(0, 20)
    result = resolve(request_facts, (sample for _ in range(count)))
    expected = (20, "A") if count <= 1024 else (None, None)
    assert (result.baseline, result.meter_source) == expected


def test_history_overflow_never_accepts_a_prefix(request_facts):
    def samples():
        for second in range(1025):
            yield replace(reading(0, 20), at=SERVICE + second)
        pytest.fail("The resolver read past the first excess observation.")

    result = resolve(request_facts, samples())
    assert result.baseline is result.meter_source is None


@pytest.mark.parametrize("source", [" A", "A ", "A\nB", "A\x00B", "A" * 101])
def test_history_rejects_ambiguous_provenance(request_facts, source):
    result = resolve(request_facts, [reading(0, 20, source)])
    assert result.baseline is result.meter_source is None


@pytest.mark.parametrize("replacement", ["source", "total", "printer", "unit"])
def test_history_conflict_away_from_service(request_facts, replacement):
    after = reading(2, 22)
    changes = {"source": "B", "total": 21, "printer": "Q", "unit": "grams"}
    other = replace(after, **{replacement: changes[replacement]})
    rows = (reading(0, 20), after, other)
    for order in (rows, reversed(rows)):
        result = resolve(request_facts, order)
        assert result.baseline is result.meter_source is None


def test_history_unordered_exact_lookup_and_replay(request_facts):
    sample = reading(0, 20, "Mètre " + "A" * 94)
    rows = (reading(5, 25, "B"), sample, reading(-1, 19), sample, reading(1, 20, "B"))
    first = resolve(request_facts, rows)
    assert (first.baseline, first.meter_source) == (20, sample.source)
    assert resolve(request_facts, reversed(rows)) == first
    assert resolve(request_facts, iter(rows), previous=first) is first


def test_history_unknown_replay_skips_new_evidence(request_facts):
    first = resolve(request_facts, [reading(5, 25)])

    def unavailable():
        pytest.fail("Replay must not consult a replacement history.")
        yield

    assert resolve(request_facts, unavailable(), previous=first) is first
    assert first.baseline is first.meter_source is None


def test_serialization_round_trip_and_unresolved_replay(request_facts):
    import json
    from spoolwarden.printer_care_baseline import append_reading, history_record, restore_history

    original = (reading(-20, 0), reading(5, 25, "B"))
    unresolved = resolve(request_facts, original)
    payload = history_record("P", "hours", reversed(original))
    restored = restore_history("P", "hours", json.loads(json.dumps(payload)))
    assert restored == original
    updated = append_reading(restored, reading(0, 20))
    assert resolve(request_facts, updated).baseline == 20
    assert resolve(request_facts, updated, previous=unresolved) is unresolved
    assert unresolved.baseline is None
    payload["readings"].clear()
    assert restored == original


def test_serialization_empty_and_duplicate_grams():
    from spoolwarden.printer_care_baseline import append_reading, history_record, restore_history

    row = replace(reading(0, 12.5, "測定"), unit="grams")
    assert restore_history("P", "grams", history_record("P", "grams", [])) == ()
    data = history_record("P", "grams", [row])
    data["readings"] *= 2
    assert restore_history("P", "grams", data) == (row,)
    assert append_reading((row,), row) == (row,)


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 1.0}, {"version": 2}, {"unexpected": None},
    {"printer": "other"}, {"unit": "grams"}, {"readings": None}, {"readings": ()},
    {"readings": [None]}, {"readings": [{}]},
])
def test_serialization_invalid_container(change):
    from spoolwarden.printer_care_baseline import history_record, restore_history

    with pytest.raises(ValueError):
        restore_history("P", "hours", {**history_record("P", "hours", []), **change})


@pytest.mark.parametrize("change", [
    {"at": False}, {"at": float("nan")}, {"total": float("inf")}, {"total": -1},
    {"source": " B"}, {"source": "A" * 101}, {"source": None}, {"extra": 0},
    {"at": SERVICE, "total": 21}, {"at": SERVICE, "source": "B"}, {"total": 19},
])
def test_serialization_corrupt_reading(change):
    from spoolwarden.printer_care_baseline import history_record, restore_history

    payload = history_record("P", "hours", [reading(0, 20), reading(5, 25)])
    payload["readings"][1].update(change)
    with pytest.raises(ValueError):
        restore_history("P", "hours", payload)


@pytest.mark.parametrize("bad", [
    replace(reading(1, 21), printer="Q"), replace(reading(1, 21), unit="grams"),
    reading(1, 19), reading(0, 20, "other"), reading(0, 21),
])
def test_serialization_append_refuses_conflict(bad):
    from spoolwarden.printer_care_baseline import append_reading, history_record

    rows = [reading(0, 20)]
    with pytest.raises(ValueError):
        append_reading(rows, bad)
    with pytest.raises(ValueError):
        history_record("P", "hours", [*rows, bad])
    assert rows == [reading(0, 20)]


def test_serialization_full_history_preserves_prior_evidence():
    from spoolwarden.printer_care_baseline import append_reading, history_record, restore_history

    rows = tuple(reading(i, i) for i in range(1024))
    data = history_record("P", "hours", rows)
    assert restore_history("P", "hours", data) == rows
    assert append_reading(rows, rows[0]) == rows
    with pytest.raises(ValueError):
        append_reading(rows, reading(1024, 1024))
    data["readings"].append(data["readings"][0])
    with pytest.raises(ValueError):
        restore_history("P", "hours", data)
    assert rows[0] == reading(0, 0)


def cycle(offset, total, source="A"):
    return replace(reading(offset, total, source), unit="cycles")


def cycle_service(request_facts, rows, *, offset=0, current=None, previous=None):
    from spoolwarden.printer_care_baseline import resolve_baseline

    service = replace(request_facts, unit="cycles", serviced_at=SERVICE + offset * HOUR)
    return resolve_baseline(service, rows, scheduled_at=SERVICE - 20 * HOUR, recorded_at=ENTRY,
                            current=current, previous=previous)


@pytest.mark.parametrize("offset,total,source", [
    (-2, 100, "A"), (-1, 103, "A"), (0, 103, "A"), (1, 105, "A"), (2, 105, "B"), (3, 107, "B"),
])
def test_cycle_lifetime_after_reset_and_replacement(request_facts, offset, total, source):
    from spoolwarden.printer_care_baseline import history_record, restore_history

    # Accepted lifetime totals. Raw A resets to 2 and B starts at 900.
    rows = (cycle(-2, 100), cycle(-1, 103), cycle(0, 103),
            cycle(1, 105), cycle(2, 105, "B"), cycle(3, 107, "B"))
    saved = history_record("P", "cycles", reversed(rows))
    restored = restore_history("P", "cycles", saved)
    assert restored == rows
    result = cycle_service(request_facts, restored, offset=offset, current=rows[-1])
    assert (result.baseline, result.meter_source) == (total, source)
    assert type(result.baseline) is int


@pytest.mark.parametrize("value", [0, 2**53 + 1, 2**53 + 2])
def test_cycle_exact_integer_round_trip(request_facts, value):
    import json
    from spoolwarden.printer_care_baseline import history_record, restore_history

    row = cycle(0, value)
    payload = json.loads(json.dumps(history_record("P", "cycles", [row, row])))
    restored = restore_history("P", "cycles", payload)
    assert restored == (row,) and type(restored[0].total) is int
    result = cycle_service(request_facts, restored)
    assert type(result.baseline) is int and result.baseline == value


@pytest.mark.parametrize("bad", [True, False, 1.0, 0.5, "1", -1, None, float("inf"), float("nan")])
def test_cycle_invalid_even_on_duplicate(request_facts, bad):
    from spoolwarden.printer_care_baseline import append_reading, history_record, restore_history

    first = cycle(0, 1)
    invalid = cycle(0, bad)
    assert cycle_service(request_facts, [first, invalid]).baseline is None
    with pytest.raises(ValueError):
        append_reading([first], invalid)
    with pytest.raises(ValueError):
        history_record("P", "cycles", [invalid])
    saved = history_record("P", "cycles", [first])
    saved["readings"].append({"at": SERVICE, "total": bad, "source": "A"})
    with pytest.raises(ValueError):
        restore_history("P", "cycles", saved)


@pytest.mark.parametrize("conflict", [
    cycle(0, 2**53), cycle(0, 2**53 + 1, "B"), cycle(1, 2**53), cycle(-1, 2**53 + 2),
    cycle(1, 2**53 + 2, " A"), reading(0, 2**53 + 1), replace(cycle(0, 2**53 + 1), printer="Q"),
])
def test_cycle_conflicting_evidence(request_facts, conflict):
    first = cycle(0, 2**53 + 1)
    for rows in ([first, conflict], [conflict, first]):
        result = cycle_service(request_facts, rows)
        assert result.baseline is result.meter_source is None


def test_cycle_current_only_for_immediate_service(request_facts):
    current = cycle(4, 107, "B")
    rows = [cycle(-1, 103), cycle(1, 105), current]
    result = cycle_service(request_facts, rows, offset=5, current=current)
    assert (result.baseline, result.meter_source) == (107, "B")
    assert cycle_service(request_facts, [], offset=5, current=cycle(4, 0)).baseline == 0
    assert cycle_service(request_facts, rows, offset=5).baseline is None
    missed = cycle_service(request_facts, rows, current=current)
    assert missed.baseline is missed.meter_source is None
    assert cycle_service(request_facts, [cycle(0, 103)], previous=missed) is missed
    assert cycle_service(request_facts, [], offset=5, previous=result) is result
    with pytest.raises(ValueError):
        cycle_service(replace(request_facts, actor="other"), [], previous=missed)


@pytest.mark.parametrize("current", [
    cycle(6, 110), cycle(4, 105.0), cycle(4, True), cycle(4, 104), cycle(2, 105),
    cycle(3, 105, "B"), cycle(4, 105, ""), reading(4, 105), replace(cycle(4, 105), printer="Q"),
])
def test_cycle_invalid_current(request_facts, current):
    result = cycle_service(request_facts, [cycle(3, 105)], offset=5, current=current)
    assert result.baseline is result.meter_source is None


def test_cycle_capacity(request_facts):
    from spoolwarden.printer_care_baseline import append_reading, history_record, restore_history

    rows = tuple(replace(cycle(0, i), at=SERVICE + i) for i in range(1024))
    assert restore_history("P", "cycles", history_record("P", "cycles", rows)) == rows
    assert append_reading(rows, rows[-1]) == rows
    assert cycle_service(request_facts, rows).baseline == 0
    assert cycle_service(request_facts, (*rows, rows[-1])).baseline is None
    with pytest.raises(ValueError):
        append_reading(rows, cycle(4, 1024))


def test_cycle_previous_backdate_stays_historical(request_facts):
    current = cycle(4, 107, "B")
    assert cycle_service(request_facts, [], offset=4, current=current).baseline is None
    assert cycle_service(request_facts, [cycle(0, 103)], current=current).baseline == 103
    assert cycle_service(request_facts, [cycle(0, 103)], current=cycle(4, 102)).baseline is None
    first = cycle_service(request_facts, [cycle(0, 103)], current=current)
    assert cycle_service(request_facts, [], current=cycle(6, 108), previous=first) is first
