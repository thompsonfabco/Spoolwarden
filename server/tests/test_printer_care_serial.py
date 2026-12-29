"""Prospective HOME owner assertions. No live printers or combined T02 tree."""
import json
from datetime import datetime, timezone
from uuid import UUID

import pytest

from spoolwarden import analytics, demo, enterprise, operational_state as storage
from spoolwarden import printer_care as care, printer_observations as obs
from spoolwarden.printer_care_baseline import LifetimeReading, history_record, restore_history

P = "fixture-P"  # serial of the printer under care
S, C = (str(UUID(int=i)) for i in (1, 2))  # the schedule's id and its completion's id (the ids of requests 1 and 2)
H = 3600  # seconds in an hour
SERVICE = int(datetime(2026,12,10,10,tzinfo=timezone.utc).timestamp())  # when the service was done
START = SERVICE - 20*H  # when the schedule was made, before the service
ENTRY = SERVICE + 5*H  # when the completion is entered, after the service


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr(care, "_path", lambda pid: tmp_path/"care"/(pid+".json"))
    monkeypatch.setattr(obs, "_path", lambda pid: tmp_path/"obs"/(pid+".json"))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(enterprise, "is_enabled", lambda: False)
    monkeypatch.setattr(analytics, "_collect_entries", lambda *a, **kw: [])
    return care._path(P)


def put(key, now, action, actor="owner", **fields):
    request = dict(id=str(UUID(int=key)), action=action, **fields)
    return care.apply(P, "fixture", actor, request, now=now)


def meter(key, at, reading, source="A", unit="hours"):
    return put(key, at, "meter", unit=unit, reading=reading, source=source)


def schedule(unit="hours"):
    put(1, START, "schedule", task="Inspect", guidance="Check", every=10, unit=unit)


def task(view):
    row, = view["schedules"]
    return row


def private(view):
    assert set(view) == {"printer","schedules","completions","downtime","failures","meters",
                         "capability","capability_history"}
    for key in ("meter_history","history_status","receipts","usage_ids"):
        assert key not in json.dumps(view)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("unit", ["hours","grams"])
def test_service_time(owner, explicit, unit):
    schedule(unit)
    meter(3, SERVICE, 20, unit=unit)
    meter(4, ENTRY-1, 25, unit=unit)
    fields = {"schedule": S}
    if explicit:
        fields["serviced_at"] = SERVICE
    view = put(2, ENTRY, "complete", **fields)
    private(view)
    row, = view["completions"]
    baseline = 20 if explicit else 25
    assert (row["id"],row["at"],row["serviced_at"],row["baseline"],row["meter_source"]) == (
        C, ENTRY, SERVICE if explicit else ENTRY, baseline, "A")
    assert task(view)["remaining"] == (5 if explicit else 10)
    for value in (29,30,31):
        current = meter(value, ENTRY+value*H, value, unit=unit)
        assert task(current)["remaining"] == max(0,baseline+10-value)
        assert task(current)["due"] is (value >= baseline+10)
    original = owner.read_bytes()
    when = ENTRY+40*H
    replay = put(2, when, "complete", **fields)
    assert replay["completions"] == [row]
    private(replay)
    for change in ({"actor":"other"}, {"notes":"changed"}, {"serviced_at":ENTRY-2}):
        with pytest.raises(ValueError):
            put(2, when, "complete", **(fields | change))
    assert owner.read_bytes() == original


@pytest.mark.parametrize("change", ["reset","replacement"])
def test_lifetime_source(owner, change):
    schedule()
    meter(3, SERVICE, 20)
    if change=="reset":
        meter(4, ENTRY-1, 5)
    else:
        meter(4, ENTRY-2, 90, "B")
        meter(5, ENTRY-1, 95, "B")
    view=put(2, ENTRY, "complete", schedule=S, serviced_at=SERVICE)
    assert view["meters"]["hours"]["total"]==25
    assert view["completions"][0]["meter_source"]=="A"
    assert task(view)["remaining"]==5
    history=restore_history(P,"hours",json.loads(owner.read_bytes())["meter_history"]["hours"])
    assert history[0]==LifetimeReading(P,"hours",SERVICE,20,"A")
    assert history[-1].total==25


@pytest.mark.parametrize("producer", ["manual","refresh"])
def test_unknown_distinct_from_initial(owner, producer):
    schedule()
    put(6, START+1, "schedule", task="Initial", guidance="Check", every=10, unit="hours")
    before=put(2, ENTRY, "complete", schedule=S, serviced_at=SERVICE)
    assert before["completions"][0]["baseline"] is None
    if producer=="manual":
        meter(4,ENTRY+H,26)
    else:
        storage.write(obs._path(P),{"version":1,"busy_seconds":26*3600,"intervals":[]})
        care.refresh(P,ENTRY+H)
    view=care.view(P,now=ENTRY+2*H)
    completed,initial=sorted(view["schedules"],key=lambda x:x["id"])
    assert all(completed[k] is None for k in ("baseline","remaining","due"))
    assert initial["baseline"]==26
    assert view["completions"]==before["completions"]
    original=owner.read_bytes()
    put(2, ENTRY+3*H, "complete", schedule=S, serviced_at=SERVICE)
    assert owner.read_bytes()==original


def test_no_legacy_inference(owner):
    schedule()
    meter(3, ENTRY-1,25)
    state=json.loads(owner.read_bytes())
    state.pop("meter_history",None)
    storage.write(owner,state)
    view=put(2,ENTRY,"complete",schedule=S,serviced_at=SERVICE)
    row,=view["completions"]
    assert row["baseline"] is None and row["meter_source"] is None
    assert task(view)["due"] is None


def test_capacity_is_local(owner):
    schedule()
    meter(3, SERVICE,1023)
    state=json.loads(owner.read_bytes())
    rows=[LifetimeReading(P,"hours",SERVICE-1023+i,i,"A") for i in range(1024)]
    full=history_record(P,"hours",rows)
    state["meter_history"]={"hours":full}
    storage.write(owner,state)
    original=owner.read_bytes()
    with pytest.raises(ValueError,match="(?i)capacity|history|observations"):
        meter(4, ENTRY,1024)
    assert owner.read_bytes()==original
    private(meter(5,ENTRY,12,"scale","grams"))
    put(6,ENTRY+1,"downtime",start=START,end=START+1,reason="service")
    view=put(2,ENTRY+2,"complete",schedule=S,serviced_at=SERVICE)
    assert view["completions"][0]["baseline"]==1023
    reopened=json.loads(owner.read_bytes())
    assert reopened["meter_history"]["hours"]==full
    assert reopened["meters"]["hours"]==state["meters"]["hours"]
    assert reopened["meters"]["grams"]["total"]==12
    assert str(UUID(int=4)) not in reopened["receipts"]


@pytest.mark.parametrize("extra",[0,1])
def test_whole_record_limit(owner, extra):
    schedule()
    meter(3,SERVICE,20)
    old=json.loads(owner.read_bytes())
    fields=dict(schedule=S,serviced_at=SERVICE,notes="測")
    put(2,ENTRY,"complete",**fields)
    size=len(owner.read_bytes())
    # Recreate the independent preimage with an opaque, preserved extension.
    old["padding"]=""
    overhead=len(b',"padding":""')
    old["padding"]="x"*(storage.MAX_BYTES-size-overhead+extra)
    storage.write(owner,old)
    before=owner.read_bytes()
    if extra:
        with pytest.raises(ValueError,match="(?i)size|capacity|limit"):
            put(2,ENTRY,"complete",**fields)
        assert owner.read_bytes()==before
        assert C not in json.loads(before)["receipts"]
        return
    put(2,ENTRY,"complete",**fields)
    assert len(owner.read_bytes())==8*1024*1024
    assert care.view(P,now=ENTRY)["completions"][0]["id"]==C


def test_failure_and_lost_ack(owner, monkeypatch):
    schedule()
    meter(3,SERVICE,20)
    before=owner.read_bytes()
    write=storage.write
    calls=[]
    def barrier(path,data):
        calls.append(path)
        if len(calls)==2:
            write(path,data)
        raise OSError("simulated publication boundary")
    monkeypatch.setattr(storage,"write",barrier)
    for i in range(2):
        with pytest.raises(OSError):
            put(2,ENTRY,"complete",schedule=S,serviced_at=SERVICE)
        if i==0:
            assert owner.read_bytes()==before
    committed=owner.read_bytes()
    assert C in json.loads(committed)["receipts"]
    assert len(put(2,ENTRY+H,"complete",schedule=S,serviced_at=SERVICE)["completions"])==1
    assert calls==[owner,owner] and owner.read_bytes()==committed


@pytest.mark.parametrize("variant", ["exact", "gap", "equal", "omitted"])
def test_fractional_service_time(owner, variant):
    schedule()
    earlier, later, at = SERVICE + 0.1, SERVICE + 0.6, SERVICE + 0.9
    meter(3, earlier, 20)
    meter(4, later, 25)
    selected = {"exact": earlier, "gap": SERVICE + 0.3, "equal": at, "omitted": at}[variant]
    fields = {"schedule": S}
    if variant != "omitted":
        fields["serviced_at"] = selected
    history = json.loads(owner.read_bytes())["meter_history"]
    view = put(2, at, "complete", **fields)
    row, = view["completions"]
    expected = {"exact": (20, "A", 5), "gap": (None, None, None),
                "equal": (25, "A", 10), "omitted": (25, "A", 10)}
    assert (row["serviced_at"], row["at"]) == (selected, at)
    assert (row["baseline"], row["meter_source"], task(view)["remaining"]) == expected[variant]
    assert task(view)["baseline"] == row["baseline"]
    assert task(view)["due"] is (None if variant == "gap" else False)
    assert json.loads(owner.read_bytes())["meter_history"] == history
    later_view = meter(5, at + 1, 26)
    assert task(later_view)["baseline"] == row["baseline"]
    original = owner.read_bytes()
    assert put(2, at + H, "complete", **fields)["completions"] == [row]
    with pytest.raises(ValueError):
        put(2, at + H, "complete", schedule=S, serviced_at=SERVICE + 0.2)
    assert owner.read_bytes() == original


@pytest.fixture
def usage_rows(owner, monkeypatch):
    rows = []
    monkeypatch.setattr(analytics, "_collect_entries", lambda *args, **kwargs: list(rows))
    return rows


def _watcher(hours):
    storage.write(obs._path(P), {"version": 1, "busy_seconds": hours * H, "intervals": []})


def _usage(key, grams, at=SERVICE):
    return P, "fixture", {"id": key, "grams": grams, "ended": at}


def _history(state, unit):
    return restore_history(P, unit, state["meter_history"][unit])


def test_idle_hours_and_consumed_usage_do_not_publish(owner, usage_rows, monkeypatch):
    schedule()
    _watcher(0)
    usage_rows.append(_usage("first", 0))
    care.refresh(P, SERVICE)
    original = owner.read_bytes()
    for unit in ("hours", "grams"):
        first, = _history(json.loads(original), unit)
        assert (first.at, first.total) == (SERVICE, 0)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "write", lambda *args: pytest.fail("idle refresh published"))
        for hours in (1, 1023, 1024, 1025):
            care.refresh(P, SERVICE + hours * H)
    assert owner.read_bytes() == original
    now = SERVICE + 1026 * H
    usage_rows.extend([_usage("second", 0, now), _usage("second", 0, now)])
    _watcher(1)
    care.refresh(P, now)
    after = json.loads(owner.read_bytes())
    assert after["usage_ids"] == {"first": SERVICE, "second": now}
    for unit, total in (("hours", 1), ("grams", 0)):
        before, current = _history(after, unit)
        assert (before.at, current.at, current.total) == (SERVICE, now, total)
    care.refresh(P, SERVICE + 90 * 86400 + 1)
    expired = json.loads(owner.read_bytes())
    assert expired["usage_ids"] == {"second": now}
    assert expired["meters"] == after["meters"]
    assert expired["meter_history"] == after["meter_history"]


def test_manual_and_reset_zero_delta_are_evidence(owner):
    schedule()
    for i, (sample, source) in enumerate([(5, "A"), (5, "A"), (0, "A"), (0, "B")]):
        meter(10 + i, SERVICE + i, sample, source)
    rows = _history(json.loads(owner.read_bytes()), "hours")
    assert [(r.at, r.total, r.source) for r in rows] == [
        (SERVICE, 5, "A"), (SERVICE + 1, 5, "A"), (SERVICE + 2, 5, "A"), (SERVICE + 3, 5, "B")]


@pytest.mark.parametrize("full", ["hours", "grams"])
def test_independent_refresh_at_capacity(owner, usage_rows, full, caplog):
    schedule()
    _watcher(20)
    usage_rows.append(_usage("first", 12))
    care.refresh(P, SERVICE)
    data = json.loads(owner.read_bytes())
    tail, = _history(data, full)
    rows = [LifetimeReading(P, full, SERVICE - 1023 + i, i * tail.total / 1023, tail.source)
            for i in range(1024)]
    data["meter_history"][full] = history_record(P, full, rows)
    storage.write(owner, data)
    before = owner.read_bytes()
    caplog.clear()
    care.refresh(P, SERVICE + H)
    schedule()
    assert owner.read_bytes() == before
    assert not any(record.name == care.__name__ for record in caplog.records)
    _watcher(21)
    usage_rows.extend([_usage("new", 8), _usage("new", 8)])
    for tick in (ENTRY, ENTRY + H):
        care.refresh(P, tick)
        after = json.loads(owner.read_bytes())
        assert after["meters"][full] == data["meters"][full]
        assert after["meter_history"][full] == data["meter_history"][full]
        if full == "grams":
            assert after["usage_ids"] == data["usage_ids"] == {"first": SERVICE}
            assert after["meters"]["hours"]["total"] == 21
        else:
            assert after["meters"]["grams"]["total"] == 20
            assert after["usage_ids"] == {"first": SERVICE, "new": SERVICE}
        other = "grams" if full == "hours" else "hours"
        assert len(_history(after, other)) == 2
        assert _history(after, other)[-1].total == after["meters"][other]["total"]
    assert any(record.name == care.__name__ and full in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("unit", ["hours", "grams"])
@pytest.mark.parametrize("offset, reading, source", [
    (-0.25, 20, "A"),
    (-0.25, 0, "A"),
    (0, 25, "A"),  # Lifetime total matches, but the instrument reset to zero.
    (0, 0, "B"),
])
def test_conflicting_manual_sample_has_no_receipt(owner, unit, offset, reading, source):
    schedule(unit)
    meter(3, SERVICE - 1, 25, unit=unit)
    meter(4, SERVICE, 0, unit=unit)
    before = owner.read_bytes()
    with pytest.raises(ValueError):
        meter(5, SERVICE + offset, reading, source, unit)
    assert owner.read_bytes() == before
    assert str(UUID(int=5)) not in json.loads(before)["receipts"]
    row, = put(2, ENTRY, "complete", schedule=S, serviced_at=SERVICE + offset)["completions"]
    assert (row["baseline"], row["meter_source"]) == ((None, None) if offset else (25, "A"))


@pytest.mark.parametrize("unit", ["hours", "grams"])
def test_exact_manual_duplicate_only_adds_receipt(owner, unit):
    schedule(unit)
    meter(3, SERVICE - 1, 25, unit=unit)
    original = meter(4, SERVICE, 0, unit=unit)
    before = json.loads(owner.read_bytes())
    assert meter(5, SERVICE, 0, unit=unit) == original
    after = json.loads(owner.read_bytes())
    receipt = after["receipts"].pop(str(UUID(int=5)))
    assert receipt[:2] == ["meter", "owner"]
    assert after == before

    meter(6, SERVICE + 1, 0, unit=unit)
    current = meter(7, SERVICE + 2, 3, unit=unit)
    saved = owner.read_bytes()
    rows = _history(json.loads(saved), unit)
    assert [(row.at, row.total) for row in rows] == [
        (SERVICE - 1, 25), (SERVICE, 25), (SERVICE + 1, 25), (SERVICE + 2, 28)]
    for key in (4, 5):
        assert meter(key, ENTRY, 0, unit=unit) == current
        with pytest.raises(ValueError, match="already in use"):
            put(key, ENTRY, "meter", actor="other", unit=unit, reading=0, source="A")
        with pytest.raises(ValueError, match="already in use"):
            meter(key, ENTRY, 3, unit=unit)
        with pytest.raises(ValueError, match="already in use"):
            put(key, ENTRY, "complete", schedule=S)
    assert owner.read_bytes() == saved


def test_manual_duplicate_requires_valid_stored_reading(owner):
    schedule()
    meter(3, SERVICE, 0)
    data = json.loads(owner.read_bytes())
    data["meters"]["hours"]["reading"] = False  # Compares equal to zero in Python.
    storage.write(owner, data)
    before = owner.read_bytes()
    with pytest.raises(ValueError):
        meter(4, SERVICE, 0)
    assert owner.read_bytes() == before


@pytest.mark.parametrize("raw", [
    False, True, -1, "20", None, float("nan"), float("inf"), -float("inf"),
    pytest.param(10**400, id="oversized-integer"),
])
def test_invalid_previous_reading_blocks_forward_sample(owner, raw):
    schedule()
    meter(3, SERVICE, 20)
    state = json.loads(owner.read_bytes())
    state["meters"]["hours"]["reading"] = raw
    # Only the fixture can inject nonfinite values past the strict JSON writer.
    owner.write_bytes(json.dumps(state).encode())
    before = owner.read_bytes()
    with pytest.raises(ValueError, match="Number is outside"):
        meter(4, ENTRY, 21)
    assert owner.read_bytes() == before
    reopened = care.view(P, now=ENTRY)
    assert task(reopened)["remaining"] == 10
    assert task(reopened)["due"] is False
    assert str(UUID(int=4)) not in json.loads(before)["receipts"]


@pytest.mark.parametrize("unit,raw", [("grams", False), ("hours", -1), ("grams", "20")])
def test_refresh_preserves_refused_raw_and_advances_peer(owner, usage_rows, unit, raw):
    schedule(unit)
    _watcher(20)
    usage_rows.append(_usage("first", 20))
    care.refresh(P, SERVICE)
    state = json.loads(owner.read_bytes())
    state["meters"][unit]["reading"] = raw
    storage.write(owner, state)
    _watcher(21)
    usage_rows.extend([_usage("new", 1, ENTRY)] * 2)
    care.refresh(P, ENTRY)
    refused = json.loads(owner.read_bytes())
    peer = "hours" if unit == "grams" else "grams"
    assert refused["meters"][unit] == state["meters"][unit]
    assert refused["meter_history"][unit] == state["meter_history"][unit]
    assert refused["receipts"] == state["receipts"]
    assert refused["schedules"] == state["schedules"]
    assert refused["meters"][peer]["total"] == 21
    assert [r.total for r in _history(refused, peer)] == [20, 21]
    expected = {"first": SERVICE, "new": ENTRY}
    assert refused["usage_ids"] == ({"first": SERVICE} if unit == "grams" else expected)
    assert task(care.view(P, now=ENTRY))["due"] is False
    refused["meters"][unit]["reading"] = 20
    storage.write(owner, refused)
    care.refresh(P, ENTRY + 1)
    recovered = owner.read_bytes()
    after = json.loads(recovered)
    assert after["usage_ids"] == expected
    for name in ("hours", "grams"):
        assert [r.total for r in _history(after, name)] == [20, 21]
    assert task(care.view(P, now=ENTRY + 1))["remaining"] == 9
    care.refresh(P, ENTRY + 2)
    assert owner.read_bytes() == recovered


def test_automatic_raw_is_not_limited_by_manual_input_range(owner, usage_rows):
    schedule()
    _watcher(10**12 + 1)
    care.refresh(P, SERVICE)
    _watcher(10**12 + 2)
    care.refresh(P, ENTRY)
    assert care.view(P, now=ENTRY)["meters"]["hours"]["total"] == 10**12 + 2


@pytest.mark.parametrize(
    "reset, additions",
    [
        pytest.param(0, (1,), id="reset-zero"),
        pytest.param(2, (1, 3), id="reset-nonzero-two-ids"),
        pytest.param(0, (0,), id="unseen-zero"),
    ],
)
def test_usage_increment_after_manual_reset(owner, usage_rows, reset, additions):
    schedule("grams")
    meter(2, SERVICE, 20, "usage", "grams")
    meter(3, SERVICE + 1, reset, "usage", "grams")
    before = json.loads(owner.read_bytes())
    raw, total = reset, 20 + reset
    assert before["meters"]["grams"] == {
        "at": SERVICE + 1, "source": "usage", "reading": raw, "total": total}
    assert before["schedules"][S]["baseline"] == 20
    history = [(SERVICE, 20, "usage"), (SERVICE + 1, total, "usage")]
    assert [(r.at, r.total, r.source) for r in _history(before, "grams")] == history
    assert not before.get("usage_ids")

    # Keep an independent manual meter unchanged and exclude unrelated rows.
    meter(4, SERVICE + 2, 7, "counter-A", "hours")
    peer = json.loads(owner.read_bytes())
    _watcher(8)
    usage_rows.extend([
        ("other", "fixture", {"id": "foreign", "grams": 8, "ended": SERVICE}),
        (P, "fixture", {"id": "private", "grams": 8, "ended": SERVICE, "private": True}),
        (P, "fixture", {"id": "undone", "grams": 8, "ended": SERVICE, "undone": True}),
    ])
    consumed = {}
    for index, increment in enumerate(additions):
        stamp = SERVICE + 3 + index * 3
        now = stamp + 1
        key = f"line-{index}"
        usage_rows.extend([_usage(key, increment, stamp), _usage(key, increment, stamp)])
        consumed[key] = stamp
        raw += increment
        total += increment
        history.append((now, total, "usage"))

        care.refresh(P, now)
        saved = owner.read_bytes()
        state = json.loads(saved)
        reopened = care.view(P, now)
        care.refresh(P, now + 1)
        assert owner.read_bytes() == saved
        assert state["usage_ids"] == consumed
        assert state["receipts"] == peer["receipts"]
        assert state["meters"]["hours"] == peer["meters"]["hours"]
        assert state["meter_history"]["hours"] == peer["meter_history"]["hours"]
        assert reopened["meters"] == state["meters"]
        row = task(reopened)
        assert (row["baseline"], row["remaining"], row["due"]) == (20, 30 - total, False)
        assert state["meters"]["grams"] == {
            "at": now, "source": "usage", "reading": raw, "total": total}
        assert [(r.at, r.total, r.source) for r in _history(state, "grams")] == history


def test_usage_after_reset_refused_observation_leaves_id_eligible(owner, usage_rows):
    schedule("grams")
    meter(2, SERVICE, 20, "usage", "grams")
    meter(3, SERVICE + 1, 0, "usage", "grams")
    usage_rows.append(_usage("pending", 1, SERVICE + 1))
    saved = owner.read_bytes()
    care.refresh(P, SERVICE + 1)  # Same instant as the accepted reset.
    assert owner.read_bytes() == saved
    assert not json.loads(saved).get("usage_ids")
    care.refresh(P, SERVICE + 2)
    state = json.loads(owner.read_bytes())
    assert state["usage_ids"] == {"pending": SERVICE + 1}
    assert state["meters"]["grams"] == {
        "at": SERVICE + 2, "source": "usage", "reading": 1, "total": 21}
    assert task(care.view(P, SERVICE + 2))["remaining"] == 9
