"""Legacy usage import, including reads while the conversion cannot finish."""
import csv
import hashlib
import io
import json
import subprocess
import sys

import pytest

from spoolwarden import csv_io, datastore_mode as dm
from spoolwarden.bridge import registry, usage
from spoolwarden.profiles import statexml

SERIAL = "0948ZZ0A0000001"  # the printer whose old log is imported
PEER = "0948ZZ0A0000002"  # a second printer, which the first one's failure must not stop
A = {"id": "a" * 32, "at": "2026-10-10T10:00:00Z", "grams": 12.5, "job": "sample"}  # a usage record
B = {**A, "id": "b" * 32}  # another in the same month
C = {**A, "id": "c" * 32, "at": "2026-11-10T10:00:00Z"}  # one in the next month, so that the import writes two month files
UNDO = {"undo": A["id"], "at": C["at"]}  # the log line that undoes A
FAILED = {"undo_failed": A["id"], "at": C["at"]}  # the log line that says that undo failed


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(statexml, "_unreadable", {})
    monkeypatch.setattr(registry, "load", lambda: {SERIAL: registry.Printer(SERIAL, "One")})
    path = usage._dir(SERIAL) / usage.FILE
    path.parent.mkdir(parents=True)
    return path


def lines(*rows):
    return b"".join(usage._line(row) for row in rows)


def reopened():
    script = ("import json; from spoolwarden.bridge import usage; "
              f"print(json.dumps(usage.entries('{SERIAL}', days=10000)))")
    return json.loads(subprocess.check_output([sys.executable, "-c", script], timeout=20))


@pytest.mark.parametrize("stop", ["none", "lock", "month", "marker"])
def test_repeated_import_and_reopen(log, monkeypatch, stop):
    raw = lines(A, A, B, C, C, UNDO, FAILED, UNDO, FAILED)
    log.write_bytes(raw)
    save = usage._save

    def refuse(*args):
        raise OSError("conversion interrupted")

    def save_october(path, data):
        if path.name == "2026-11.xml":
            refuse()
        save(path, data)

    with monkeypatch.context() as fault:
        if stop == "lock":
            fault.setattr(usage, "_flocked", refuse)
        elif stop == "month":
            fault.setattr(usage, "_save", save_october)
        elif stop == "marker":
            fault.setattr(usage, "_write_marker", refuse)
        first = usage.entries(SERIAL, days=10000)
        if stop != "none":
            assert usage._taken(SERIAL) is None
    again = reopened()
    assert log.read_bytes() == raw
    assert usage._taken(SERIAL) == (len(raw), hashlib.sha256(raw).hexdigest())
    assert [r["id"] for r in first] == [C["id"], B["id"], A["id"]]
    assert again == first and not any(r["undone"] for r in again)
    assert [len(usage._load(p)["entries"]) for p in usage._month_files(SERIAL)] == [2, 1]


@pytest.mark.parametrize("change", [{"grams": 8}, {"at": C["at"]}, {"job": "other"}])
@pytest.mark.parametrize("prior", [False, True])
def test_conflict_pauses_whole_suffix_only_for_one_printer(log, change, prior):
    if prior:
        log.write_bytes(lines(A))
        assert len(usage.entries(SERIAL, days=10000)) == 1
    folder = log.parent / usage.DIR
    folder.mkdir(exist_ok=True)
    (folder / usage.PENDING).write_bytes(lines(B))
    raw = lines(A, {**C, "at": "2026-09-02T00:00:00Z"}, UNDO, {**A, **change})
    log.write_bytes(raw)

    def snapshot():
        return {p.name: p.read_bytes() for p in folder.iterdir() if p.name != ".lock"}

    original = snapshot()
    first = usage.entries(SERIAL, days=10000)
    second = reopened()
    peer = usage._dir(PEER) / usage.FILE
    peer.parent.mkdir(parents=True)
    peer.write_bytes(lines({**A, "grams": 9}))
    assert [r["grams"] for r in usage.entries(PEER, days=10000)] == [9]
    assert log.read_bytes() == raw and snapshot() == original
    assert first == second and not any(r["undone"] for r in first)
    assert [r["id"] for r in first] == ([B["id"], A["id"]] if prior else [B["id"]])
    assert any("conflict" in p and "usage.jsonl" in p for p in statexml.problems())


@pytest.mark.parametrize("boundary", ["marker", "lock"])
def test_old_month_repeat_and_ordered_undo_in_fallback(log, monkeypatch, boundary):
    log.write_bytes(lines(A, UNDO))
    assert usage.entries(SERIAL, days=10000)[0]["undone"]
    log.write_bytes(lines(A, UNDO, A, B, FAILED, UNDO, FAILED))
    def refuse(*args):
        raise OSError(boundary)

    with monkeypatch.context() as fault:
        fault.setattr(usage, "_write_marker" if boundary == "marker" else "_flocked", refuse)
        first = usage.entries(SERIAL, days=10000)
    assert first == reopened()
    assert [r["id"] for r in first] == [B["id"], A["id"]]
    assert not any(r["undone"] for r in first)


def test_disputed_pending_entry_survives_fallback_and_next_append(log, monkeypatch):
    usage._pend(SERIAL, A)
    raw = lines(B, {**A, "grams": 8})
    log.write_bytes(raw)

    def refuse(serial):
        raise usage.LockTimeout("busy")

    with monkeypatch.context() as fault:
        fault.setattr(usage, "_flocked", refuse)
        assert [r["grams"] for r in usage.entries(SERIAL, days=10000)] == [12.5]
    usage._write_line(SERIAL, C)
    assert log.read_bytes() == raw and usage._taken(SERIAL) is None
    assert usage._month_files(SERIAL) == []
    assert (log.parent / usage.DIR / usage.PENDING).read_bytes() == lines(A, C)
    assert [r["id"] for r in reopened()] == [C["id"], A["id"]]


def test_historical_repeat_counted_once_without_rewriting_xml(log):
    folder = log.parent / usage.DIR
    folder.mkdir()
    month = folder / "2026-10.xml"
    usage._save(month, {"entries": [A, B, A], "undone": []})
    original = month.read_bytes()
    months = usage.entries(SERIAL, days=10000, by="month")["months"]
    report = csv_io.export_csv("usage", printer=SERIAL, days=10000)
    rows = list(csv.DictReader(io.StringIO(report.lstrip("\ufeff"))))
    assert month.read_bytes() == original
    assert [(m["prints"], m["grams"]) for m in months] == [(2, 25)]
    assert len(rows) == 2 and sum(float(r["grams"]) for r in rows) == 25


@pytest.mark.parametrize("mode", [dm.HOME, pytest.param(dm.LEGACY_SPLIT, marks=pytest.mark.datastore_legacy_split)])
@pytest.mark.parametrize("case", [
    "quantity", "month", "month-reversed", "existing-different", "existing-other-month",
    "existing-exact", "operations",
])
def test_import_batch_decision(log, mode, case):
    """An ambiguous suffix cannot publish a marker, even for its undisputed last row."""
    assert dm.read_mode().mode == mode
    a = dict(id="a"*32, at="2026-11-13T12:00:00Z", job="first", grams=12.5, spool_id=7, slot="A1", observe=False)
    b = dict(a, id="b"*32, job="second", grams=4.25, at="2026-12-14T11:00:00Z")
    other = dict(a, grams=8.0)
    dec = dict(a, at="2026-12-13T12:00:00Z")
    ops = [{"undo": a["id"], "at": "2026-12-14T12:00:00Z"},
           {"undo_failed": a["id"], "at": "2026-12-14T12:00:01Z"},
           {"undo": b["id"], "at": "2026-12-14T12:00:02Z"}]
    raw = lines(*{"quantity": [a, other, b], "month": [a, dec, b], "month-reversed": [dec, a, b],
                  "existing-exact": [a, a, b], "existing-different": [other, b],
                  "existing-other-month": [dec, b], "operations": [a, b, *ops]}[case])
    log.write_bytes(raw)
    folder = log.parent / usage.DIR
    prior = case.startswith("existing")
    if prior:
        usage._save(folder / "2026-11.xml", dict(entries=[a], undone=[]))
    peer = usage._dir(PEER) / usage.DIR / "2026-11.xml"
    usage._save(peer, dict(entries=[other], undone=[]))
    peer_bytes = peer.read_bytes()

    def evidence():
        return {p.name: p.read_bytes() for p in folder.glob("*") if p.name != ".lock"}

    original = evidence()
    assert usage._taken(SERIAL) is None
    accepted = case in ("existing-exact", "operations")
    expected = [dict(a, undone=False)] if prior or accepted else []
    if accepted:
        expected.insert(0, dict(b, undone=case == "operations"))
    rows = usage.entries(SERIAL, days=10000)
    saved = evidence()
    assert rows == reopened() == expected
    assert evidence() == saved and log.read_bytes() == raw
    assert usage.entries(PEER, days=10000) == [dict(other, undone=False)]
    assert peer.read_bytes() == peer_bytes
    if accepted:
        assert usage._taken(SERIAL) == (len(raw), hashlib.sha256(raw).hexdigest())
        assert usage._load(folder / "2026-11.xml") == dict(entries=[a], undone=[])
        marks = [dict(entry=b["id"], at=ops[2]["at"])] if case == "operations" else []
        assert usage._load(folder / "2026-12.xml") == dict(entries=[b], undone=marks)
    else:
        assert saved == original and usage._taken(SERIAL) is None
        assert any("conflict" in problem and "usage.jsonl" in problem for problem in statexml.problems())
    monthly = usage.entries(SERIAL, days=10000, by="month")["months"]
    table = list(csv.DictReader(io.StringIO(csv_io.export_csv("usage", printer=SERIAL, days=10000).lstrip("\ufeff"))))
    assert [(r["job"], float(r["grams"]), r["undone"]) for r in table] == [
        (r["job"], r["grams"], "yes" if r["undone"] else "no") for r in expected]
    assert [(m["month"], m["grams"], m["prints"]) for m in monthly] == [
        (r["at"][:7], r["grams"], 1) for r in expected if not r["undone"]]
    assert evidence() == saved and log.read_bytes() == raw and peer.read_bytes() == peer_bytes
