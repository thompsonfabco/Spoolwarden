"""Interrupted legacy usage copies. Only the rollback file and this printer's queue are faulted."""
import builtins
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from spoolwarden.bridge import usage
from spoolwarden.profiles import statexml

SERIAL = "0948ZZ0A0000003"  # the printer whose usage log is drained


def row(index):
    return dict(id=f"{index:032x}", at=f"2026-11-01T0{index}:00:00Z", job="part", grams=12.5)


P, A, B, C, D = map(row, range(5))  # usage records: P is taken in before the test, the others arrive later
UNDO = {"undo": A["id"], "at": "2026-11-01T03:20:00Z"}  # the log line that undoes A
FAILED = {"undo_failed": A["id"], "at": "2026-11-01T03:30:00Z"}  # the log line that says that undo failed
GROUP = [A, B, UNDO, FAILED, C]  # the lines that are waiting to be taken in, in log order


def encode(*records):
    return b"".join(map(usage._line, records))


PREFIX = encode(P)  # the old log's bytes already taken in
PART = PREFIX + encode(A, B)  # the log with two more records
FULL = PREFIX + encode(*GROUP)  # the log with the whole group
CHANGED = FULL.replace(b"12.5", b"13.5", 2)  # FULL with other weights in the same length, for a log replaced or rewritten underneath


def marker(raw):
    return [len(raw), hashlib.sha256(raw).hexdigest()]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "_dir", lambda _: tmp_path)
    folder = tmp_path / usage.DIR
    folder.mkdir()
    (tmp_path / usage.FILE).write_bytes(PREFIX)
    usage._save(folder / "2026-11.xml", {"entries": [P], "undone": []})
    usage._write_marker(SERIAL, PREFIX)
    return tmp_path


def seed(root, raw):
    (root / usage.FILE).write_bytes(raw)
    folder = root / usage.DIR
    usage._save(folder / "2026-11.xml", {"entries": [P, A, B, C], "undone": []})
    (folder / usage.DRAINING).write_bytes(encode(*GROUP))
    (folder / usage.PENDING).write_bytes(encode(D))


def run(root, fault="clean"):
    result = subprocess.run([sys.executable, "-B", __file__, str(root), fault],
                            env=dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, (
                                os.environ.get("PYTHONPATH"), str(Path(usage.__file__).resolve().parents[2]))))),
                            text=True, capture_output=True, check=True, timeout=30)
    trace = json.loads(result.stdout)
    print(fault, trace, flush=True)
    return trace


def child(root, fault):
    usage._dir = lambda _: root
    log = root / usage.FILE
    folder = root / usage.DIR
    trace = []
    sync, write, unlink, mark = os.fsync, usage._write_atomic, Path.unlink, usage._mark

    def identity():
        return [log.stat().st_ino, *marker(log.read_bytes())]

    class FaultyReader:
        def __init__(self, file):
            self.file = file

        def __getattr__(self, key):
            return getattr(self.file, key)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.file.close()

        def seek(self, *args):
            if fault == "seek":
                trace.append(["seek"])
                raise OSError("seek")
            return self.file.seek(*args)

        def read(self, n=-1):
            left = len(encode(P, A)) - self.file.tell()
            if left <= 0:
                trace.append([fault])
                if fault == "read":
                    raise OSError("read")
                if fault == "eof":
                    return b""
            elif fault in ("read", "eof", "short"):
                n = min(n, left) if n >= 0 else left
            return self.file.read(n)

    def opened(path, mode, *args, **kw):
        file = builtins.open(path, mode, *args, **kw)
        if path == log and mode == "rb" and fault in ("seek", "read", "eof", "short"):
            return FaultyReader(file)
        return file

    def synchronize(fd):
        if not os.path.samestat(os.fstat(fd), log.stat()):
            return sync(fd)
        if fault in ("sync", "read_sync") or (fault == "last" and log.read_bytes() == FULL):
            trace.append(["failed", identity()])
            raise OSError("sync refused")
        sync(fd)
        trace.append(["sync", identity()])
        if fault in ("replace", "overwrite") and log.read_bytes() == FULL:
            if fault == "replace":
                other = root / "replacement"
                other.write_bytes(CHANGED)
                try:
                    other.replace(log)
                except OSError as exc:
                    trace.append(["replace-refused", getattr(exc, "winerror", None), identity()])
                    raise
            else:
                log.write_bytes(CHANGED)
            trace.append(["swap", identity()])

    def publish(path, *args, **kw):
        if path == folder / usage.MIGRATED and fault == "marker":
            trace.append(["marker failure"])
            raise OSError("publication refused")
        write(path, *args, **kw)
        if path == folder / usage.MIGRATED:
            trace.append(["publish", identity(), usage._taken(SERIAL)])

    def retire(path, *args, **kw):
        if path == folder / usage.DRAINING:
            trace.append(["unlink", identity(), usage._taken(SERIAL)])
            if fault == "unlink":
                raise OSError("unlink refused")
        return unlink(path, *args, **kw)

    def transition(serial, eid, at, undone):
        trace.append(["mark", eid, at, undone])
        mark(serial, eid, at, undone)

    usage.open = opened
    os.fsync, usage._write_atomic, Path.unlink, usage._mark = synchronize, publish, retire, transition
    if fault in ("read_sync", "read_only"):
        usage.entries(SERIAL, 10000)
        ok = not statexml.problems()
    else:
        ok = drain(trace)
    print(json.dumps(dict(ok=ok, trace=trace, note=bool(statexml.problems()), marker=usage._taken(SERIAL),
                          current=identity(), xml=usage._load(folder / "2026-11.xml"))))


def drain(trace):
    with usage._flocked(SERIAL):
        try:
            ok = usage._drain(SERIAL)
        except OSError as exc:
            trace.append(["error", str(exc)])
            ok = False
    return ok


def proof(report):
    synced = None
    for event in report["trace"]:
        if event[0] == "sync":
            synced = event[1]
        if event[0] in ("publish", "unlink"):
            assert event[1] == synced and event[2] == synced[1:]


def recovered(root):
    folder = root / usage.DIR
    result = run(root)
    idle = run(root)
    assert result["ok"] and idle["ok"] and not idle["trace"]
    assert (root / usage.FILE).read_bytes() == FULL + encode(D)
    assert result["marker"] == idle["marker"] == marker(FULL + encode(D))
    assert result["xml"] == idle["xml"] == {"entries": [P, A, B, C, D], "undone": []}
    assert not any((folder / name).exists() for name in (usage.DRAINING, usage.PENDING))
    proof(result)
    return result


@pytest.mark.parametrize("fault", ["seek", "read", "eof", "short"])
def test_comparison(root, fault):
    seed(root, PART)
    report = run(root, fault)
    assert [fault] in report["trace"]
    if fault != "short":
        assert not report["ok"] and report["note"]
        assert (root / usage.FILE).read_bytes() == PART
        assert (root / usage.DIR / usage.DRAINING).read_bytes() == encode(*GROUP)
        assert (root / usage.DIR / usage.PENDING).read_bytes() == encode(D)
        assert report["marker"] == marker(PREFIX)
    proof(report)
    completed = recovered(root)
    transitions = [e for e in (report if report["ok"] else completed)["trace"] if e[0] == "mark"]
    assert transitions == [["mark", A["id"], UNDO["at"], True], ["mark", A["id"], FAILED["at"], False]]


@pytest.mark.parametrize("fault", ["sync", "marker", "unlink", "replace", "overwrite"])
def test_full_overlap_and_newer_queue(root, fault):
    seed(root, FULL)
    swapped = fault in ("replace", "overwrite")
    log = root / usage.FILE
    original = log.stat()
    blocked = False
    for attempt in range(2):
        report = run(root, fault)
        assert not report["ok"]
        refused = [e for e in report["trace"] if e[0] == "replace-refused"]
        if refused:
            event, = refused
            assert os.name == "nt" and fault == "replace" and event[1] in (5, 32)
            assert attempt == 0 or blocked
            assert report["note"] and report["trace"][-2:] == [["sync", event[2]], event]
            assert event[2] == [original.st_ino, *marker(FULL)]
            assert os.path.samestat(original, log.stat())
            assert (root / "replacement").read_bytes() == CHANGED
            assert not any(e[0] in ("publish", "unlink") for e in report["trace"])
            blocked = True
        elif fault == "replace":
            assert not blocked
            if attempt == 0:
                assert ["swap", report["current"]] in report["trace"]
                assert not os.path.samestat(original, log.stat())
        assert log.read_bytes() == (CHANGED if swapped and not blocked else FULL)
        assert report["marker"] == marker(FULL if fault == "unlink" else PREFIX)
        assert (root / usage.DIR / usage.DRAINING).read_bytes() == encode(*GROUP)
        assert (root / usage.DIR / usage.PENDING).read_bytes() == encode(D)
        proof(report)
    if blocked:
        # Both children have exited. Exercise actual closed-handle replacement
        # with the very file the OS would not install during the sync.
        other = root / "replacement"
        changed = other.stat()
        other.replace(log)
        assert not os.path.samestat(original, log.stat()) and os.path.samestat(changed, log.stat())
        assert log.read_bytes() == CHANGED
        conflict = run(root)
        assert not conflict["ok"] and conflict["note"]
        assert conflict["marker"] == marker(PREFIX) and log.read_bytes() == CHANGED
        assert (root / usage.DIR / usage.DRAINING).read_bytes() == encode(*GROUP)
        assert (root / usage.DIR / usage.PENDING).read_bytes() == encode(D)
        assert not any(e[0] in ("publish", "unlink") for e in conflict["trace"])
        other.write_bytes(FULL)
        other.replace(log)
        assert not os.path.samestat(changed, log.stat())
        result = recovered(root)
        assert [e for e in result["trace"] if e[0] == "mark"] == [
            ["mark", A["id"], UNDO["at"], True], ["mark", A["id"], FAILED["at"], False]]
    elif not swapped:
        recovered(root)


def test_real_same_length_change(root):
    original = (root / usage.FILE).stat().st_size
    (root / usage.FILE).write_bytes(encode(A))
    assert (root / usage.FILE).stat().st_size == original
    assert [r["id"] for r in usage.entries(SERIAL, 10000)] == [A["id"], P["id"]]
    assert list(usage._taken(SERIAL)) == marker(encode(A))


def test_visible_last_line_does_not_prove_sync(root):
    seed(root, PART)
    for fault in ("last", "read_only", "sync"):
        report = run(root, fault)
        if fault != "read_only":
            assert not report["ok"] and any(e[0] == "failed" for e in report["trace"])
        assert report["marker"] == marker(PREFIX)
        assert (root / usage.FILE).read_bytes() == FULL
        assert (root / usage.DIR / usage.DRAINING).read_bytes() == encode(*GROUP)
        assert (root / usage.DIR / usage.PENDING).read_bytes() == encode(D)
        proof(report)
    recovered(root)


def test_import_requires_current_sync_even_without_a_queue(root):
    (root / usage.FILE).write_bytes(PART)
    for _ in range(2):
        report = run(root, "read_sync")
        assert not report["ok"] and report["marker"] == marker(PREFIX)
        assert ["failed", report["current"]] in report["trace"]
    report = run(root, "read_only")
    assert report["marker"] == marker(PART)
    assert report["xml"]["entries"] == [P, A, B]
    proof(report)


def test_previously_marked_partial_queue_finishes_in_order(root):
    seed(root, PART)
    usage._write_marker(SERIAL, PART)
    (root / usage.FILE).write_bytes(PART + encode(UNDO))
    report = run(root, "read_only")
    assert report["marker"] == marker(PART)
    recovered(root)


@pytest.mark.parametrize("bad", [b"broken\n", encode({**B, "grams": 11.5}), encode(D)])
def test_never_join_disjoint_matches(root, bad):
    raw = PREFIX + encode(A) + bad + encode(B)
    seed(root, raw)
    report = run(root)
    assert not report["ok"] and report["note"]
    assert (root / usage.FILE).read_bytes() == raw
    assert report["marker"] == marker(PREFIX)
    assert (root / usage.DIR / usage.DRAINING).read_bytes() == encode(*GROUP)


def test_long_prefix_after_earlier_line(root):
    big = {**A, "job": "x" * 270000}
    group = [big, B, UNDO, FAILED, UNDO, FAILED, C]
    folder = root / usage.DIR
    original = PREFIX + encode(*group[:-1])
    (root / usage.FILE).write_bytes(original)
    (folder / usage.DRAINING).write_bytes(encode(*group))
    with usage._flocked(SERIAL):
        assert usage._drain(SERIAL)
    assert (root / usage.FILE).read_bytes() == original + encode(C)
    assert usage._load(folder / "2026-11.xml") == {"entries": [P, big, B, C], "undone": []}


if __name__ == "__main__":
    child(Path(sys.argv[1]), sys.argv[2])
