"""A refused printer observation breaks continuity only for that printer."""
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import config, datastore_mode as dm, demo, enterprise
from spoolwarden import operational_state as ops, printer_observations as obs
from spoolwarden.bridge import registry

# writes its own datastore record; Linux only
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Fixed HOME")]
T = 1700000000  # the watcher clock's start
A, B = "pc7-a", "pc7-b"  # two printers, so that one can be refused while the other goes on


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(root))
    assert config.paths().state == root
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / dm.RECORD_NAME)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(enterprise, "is_enabled", lambda: False)
    dm.record_path().write_bytes(dm.render(dm.Record(mode=dm.HOME)))
    dm.forget_cache()
    try:
        for pid in (A, B):
            assert obs._path(pid).is_relative_to(root)
            ops.write(obs._guarded_path(pid), dict(version=1, intervals=[], busy_seconds=0))
        yield root
    finally:
        dm.forget_cache()


def printers(order):
    return {pid: SimpleNamespace(configured=True, family="bambu") for pid in order}


@pytest.mark.parametrize("gap,window", [(g, w) for g in (119, 120, 121)
                          for w in ("before", "late")] + [(120, "continuous")])
def test_poll_continuity(home, monkeypatch, gap, window):
    from spoolwarden import watch, work_admission
    monkeypatch.setattr(registry, "load", lambda: printers((A, B)))
    monkeypatch.setattr(work_admission, "request_time", lambda: 0)
    monkeypatch.setattr(work_admission, "source", lambda pid, marked=False: {})
    sink = Mock()
    sink.conditions.return_value = []
    sink.is_raised.return_value = False
    watcher = watch.Watcher(sink, clock=lambda: t)
    watcher._thread = object()  # poll admission sentinel only, no thread
    monkeypatch.setattr(watcher, "_online", lambda pid, family: True)
    monkeypatch.setattr(watch, "time", SimpleNamespace(time=lambda: T+t))
    recorder = watcher._observations
    for pid in (A, B):
        watcher._p[pid] = watch._Printer()
    path = obs._path(A)
    sealed = dm.seal_path(path)
    original = path.read_bytes()
    read = ops.read
    observations = []

    def seal():
        with sealed.open("x") as f:
            f.write("pc7b")

    def observe_read(p, *args, **kwargs):
        data = read(p, *args, **kwargs)
        if p == path and t == 60:
            observations.append(t)
            if window == "late" and len(observations) == 1:
                seal()
        return data

    monkeypatch.setattr(ops, "read", observe_read)
    control = window == "continuous"
    times = (0, 120, 180) if control else (0, 60, gap, gap + 60)
    results = []
    for t in times:
        for p in watcher._p.values():
            p.state, p.observed_at = "RUNNING", t
        if t == 60 and window == "before":
            seal()
        watcher.poll()
        assert watcher._observations is recorder
        if t == 60:
            assert watcher._paused["observation " + A][0] == "sealed_source"
            assert observations == ([60] if window == "late" else [])
            assert path.read_bytes() == original
            assert sealed.read_text() == "pc7b"
            sealed.unlink()
        else:
            assert "observation " + A not in watcher._paused
        assert "observation " + B not in watcher._paused
        rows = tuple(read(obs._guarded_path(pid), {}) for pid in (A, B))
        results.append(tuple(row["busy_seconds"] for row in rows))
    if control:
        assert results == [(0, 0), (120, 120), (180, 180)]
        assert rows[0]["intervals"] == [[T, T + 180, "busy"]]
    else:
        assert [row[1] for row in results] == [0, 60, 60 if gap == 119 else gap, gap + 60]
        assert [row[0] for row in results] == [0, 0, 0, 60]
        assert rows[0]["intervals"] == [[T + gap, T + gap + 60, "busy"]]
    assert rows[1]["intervals"] == [[T, T + times[-1], "busy"]]
