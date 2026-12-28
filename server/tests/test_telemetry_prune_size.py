"""The daily clean-up of the sensor history in files, at full size: it keeps the pages and writes a small index."""
from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode, operational_state, telemetry, telemetry_history, telemetry_pages, watch
from spoolwarden import telemetry_projection_pages as projections
from spoolwarden.plugins.environment_monitoring import observations as obs
from spoolwarden.telemetry_history import TelemetryHistory

SOURCE = "station:station1"  # the sample source of every row here
EPOCH = "0" * 36  # the delivery epoch of the seeded cursor
TAG = "v0.8.2"  # the release that must read the pruned history after going back
PAGE = telemetry_pages.PAGE  # rows in one page file
ROOT = Path(__file__).resolve().parents[2]  # the repository, or the test stage
MIB = 1 << 20  # the size a pruned index stays under
needs_sigkill = pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")  # killed writers

# The writer of one prune that is killed: argv = history file, where, the test's datastore record.
KILLED = """
import os, signal, sys
from pathlib import Path
from spoolwarden import datastore_mode, operational_state, telemetry_pages
from test_telemetry_prune_size import _history
path, when = Path(sys.argv[1]), sys.argv[2]
datastore_mode.record_path = lambda: Path(sys.argv[3])
write, unlink, removed = operational_state.write, telemetry_pages.safe_fs.unlink, []
def die():
    os.kill(os.getpid(), signal.SIGKILL)
def writing(target, data):
    if target == path and when == "before":
        die()
    write(target, data)
    if target == path and when == "after":
        die()
def unlinking(target, **kw):
    existed = target.exists()
    unlink(target, **kw)
    removed.extend([target] if existed else [])
    if when == "between" and removed:
        die()
operational_state.write, telemetry_pages.safe_fs.unlink = writing, unlinking
_history(path).prune()
"""


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    for name, folder in (("STATE", tmp_path), ("ETC", tmp_path / "etc")):
        monkeypatch.setenv(f"FK_{name}", str(folder))


def _history(path, **kw):
    registry = telemetry.build_registry((telemetry.MetricSpec(obs.METRIC, "%", 0, 100),))
    return TelemetryHistory(registry, path=path, **kw)


def _rows(count, *, first=0, age=3600.0, location="Cabinet"):
    """`count` rows as `record_observation` stores them, numbered from `first`, `age` seconds old."""
    at = time.time() - age
    binding = {"device": "station1", "model": "AHT20", "firmware": "1.2", "location": location, "revision": 1,
               "epoch": EPOCH, "effective_at": "2000-01-01T00:00:00+00:00",
               "calibration": {"temperature_offset_c": 0, "humidity_offset_pct": 0, "min_c": 0, "max_c": 60,
                               "min_rh": 0, "max_rh": 100}}
    sample = {"sequence": 0, "epoch": EPOCH, "quality": "valid", "temperature_c": 20, "humidity_pct": 50,
              "sample_age_s": 4, "firmware": "1.2"}
    metadata = obs.normalize(binding, sample, received=at)
    metadata.update(policy_authority="a" * 64, policy_revision=1)  # added by the Hub before it records
    return [{"metric": obs.METRIC, "source": SOURCE, "value": 50.0, "at": at + n / 1000,
             "observation": {**metadata, "received_at": at, "epoch": EPOCH, "sequence": n}}
            for n in range(first, first + count)]


def _expired(count, *, first=0):
    return _rows(count, first=first, age=40 * 86400)


def _paged(path, rows, **kw):
    """The history as appends leave it: full pages and a short tail."""
    telemetry_pages.publish(path, [], rows, 20000, **kw)


def _one_file(path, rows, **extra):
    """The history as 0.8.2's clean-up left it: every row in the index."""
    operational_state.write(path, {"version": 1, "samples": rows, **extra})


def _stored(path, pages=telemetry_pages):
    refs, tail = pages.unpack(json.loads(path.read_bytes()))
    return [row for ref in refs for row in pages.read_page(path, ref)] + tail


def _numbers(rows):
    return [row["observation"]["sequence"] for row in rows]


def _seen(history):
    """The sequence numbers a reader of the sensor page gets."""
    return [o["sequence"] for o in history.observations(obs.METRIC, SOURCE, limit=10000)]


def _files(path):
    return {p.name: p.read_bytes() for p in path.parent.glob(path.name + "*")}


def _named(path):
    refs, _ = telemetry_pages.unpack(json.loads(path.read_bytes()))
    return {telemetry_pages.page_path(path, slot).name for slot, _ in refs}


def _page_files(path):
    return {name for name in _files(path) if ".page-" in name}


def _prunes_once(history, path, monkeypatch):
    """The watch loop's own round: it sets its mark, so the next round leaves the history alone."""
    monkeypatch.setattr(config, "load", lambda: {})
    loop = watch.Loop(devices=lambda: [], clock=lambda: 1000.0)
    loop.telemetry = history
    loop._prune()
    assert loop._last_prune == 1000.0
    before = path.stat().st_mtime_ns
    loop._prune()
    assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize("location", ["L" * 120, "\u0416" * 40], ids=("latin120", "cyrillic40"))
def test_a_full_history_with_long_names_is_pruned(tmp_path, monkeypatch, location):
    path = tmp_path / "history.json"
    rows = _rows(10000, location=location)
    _paged(path, rows)
    assert len(json.dumps(rows, separators=(",", ":"))) > operational_state.MAX_BYTES
    history = _history(path)
    _prunes_once(history, path, monkeypatch)
    assert _stored(path) == rows
    assert path.stat().st_size < MIB
    assert _seen(history) == list(range(10000))


def test_an_old_one_file_index_close_to_the_limit_is_pruned(tmp_path, monkeypatch):
    path = tmp_path / "history.json"
    rows = _rows(10000, location="Cabinet")
    size = len(json.dumps(rows[-1], separators=(",", ":"))) + 1
    spare = (operational_state.MAX_BYTES - 4096) // len(rows) - size
    for row in rows:
        row["observation"]["location"] += "x" * spare
    _one_file(path, rows)
    assert operational_state.MAX_BYTES - 64 * 1024 < path.stat().st_size <= operational_state.MAX_BYTES
    history = _history(path)
    _prunes_once(history, path, monkeypatch)
    assert _stored(path) == rows and path.stat().st_size < MIB
    assert history.record(obs.METRIC, SOURCE, 51) == 1
    assert _stored(path)[:-1] == rows[1:] and _stored(path)[-1]["value"] == 51.0


def test_expired_rows_and_their_pages_are_removed(tmp_path):
    path = tmp_path / "history.json"
    rows = (_expired(2 * PAGE + 100) + _rows(PAGE - 100, first=2 * PAGE + 100) + _rows(PAGE, first=3 * PAGE)
            + _expired(5, first=4 * PAGE) + _rows(5, first=4 * PAGE + 5))
    _paged(path, rows)
    telemetry_pages.page_path(path, 80).write_text("[]")  # no index names it
    history = _history(path)
    history.prune()
    kept = [n for n in range(2 * PAGE + 100, 4 * PAGE)] + list(range(4 * PAGE + 5, 4 * PAGE + 10))
    assert _numbers(_stored(path)) == kept
    assert _seen(history) == kept
    assert len(history.read(obs.METRIC, limit=10000)) == len(kept)
    assert _page_files(path) == _named(path) and len(_named(path)) == 2


def test_later_dated_readings_do_not_keep_expired_pages(tmp_path):
    path = tmp_path / "history.json"
    ahead = _rows(1, age=-86400)
    _paged(path, ahead + _expired(3 * PAGE - 1, first=1) + _rows(PAGE, first=3 * PAGE))
    history = _history(path)
    history.prune()
    assert _seen(history) == [0, *range(3 * PAGE, 4 * PAGE)]
    assert _page_files(path) == _named(path) and len(_named(path)) == 2


def test_nothing_left_is_an_empty_one_file_index(tmp_path):
    path = tmp_path / "history.json"
    cursors = {SOURCE: [EPOCH, 7]}
    _paged(path, _expired(PAGE + 3), cursors=cursors)
    _history(path).prune()
    assert json.loads(path.read_bytes()) == {"version": 1, "samples": [], "observation_cursors": cursors}
    assert _page_files(path) == set()


@needs_sigkill
@pytest.mark.parametrize("version, when", [(2, "before"), (2, "after"), (2, "between"), (1, "before"), (1, "after")])
def test_a_killed_prune_loses_nothing(tmp_path, version, when):
    path = tmp_path / "history.json"
    rows = _expired(2 * PAGE) + _rows(PAGE + 9, first=2 * PAGE)
    last = 3 * PAGE + 8
    cursors = {SOURCE: [EPOCH, last]}
    if version == 2:
        _paged(path, rows, cursors=cursors)
    else:
        _one_file(path, rows, observation_cursors=cursors)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (ROOT / "server", ROOT / "server" / "tests",
                                                               ROOT / "tools" / "testenv_plugin"))))
    child = subprocess.run([sys.executable, "-c", KILLED, str(path), when, str(datastore_mode.record_path())], env=env, timeout=120)
    assert child.returncode == -signal.SIGKILL
    history, kept = _history(path), list(range(2 * PAGE, last + 1))
    assert _seen(history) == kept
    assert history.record_observation(obs.METRIC, SOURCE, 50, {}, epoch=EPOCH, sequence=last) == 0
    history.prune()
    assert _numbers(_stored(path)) == kept
    assert _page_files(path) == _named(path)


@pytest.mark.parametrize("version", [1, 2])
def test_a_full_disk_at_the_index_write_changes_nothing(tmp_path, monkeypatch, version):
    path = tmp_path / "history.json"
    rows = _expired(PAGE) + _rows(PAGE + 9, first=PAGE)
    (_paged if version == 2 else _one_file)(path, rows)
    before, write = _files(path), operational_state.write

    def full(target, data):
        if target == path:
            raise OSError(errno.ENOSPC, "No space left on device")
        write(target, data)

    with monkeypatch.context() as patch:
        patch.setattr(operational_state, "write", full)
        with pytest.raises(OSError):
            _history(path).prune()
    after = _files(path)
    # a one-file index: the pages already written stay, named by no index, until the next clean-up
    assert {name: after[name] for name in before} == before and (version == 1 or after == before)
    _history(path).prune()
    assert _numbers(_stored(path)) == list(range(PAGE, 2 * PAGE + 9))
    assert _page_files(path) == _named(path)


def test_days_cursors_and_projection_pages_stay(tmp_path):
    path = tmp_path / "history.json"
    now = time.time()
    days, pages = {}, {}
    for day in (str(int(now // 86400)), str(int(now // 86400) - 40)):
        bucket = {"metric": obs.METRIC, "samples": 1, "valid": 1, "minimum": 50, "maximum": 50,
                  "first_received": now, "last_received": now}
        projections.append(path, day, SOURCE, bucket, _rows(1)[0]["observation"])
        days[day] = {SOURCE: bucket}
        pages[day] = projections._path(path, day, SOURCE, bucket["projection_copy"])
    today, old = days
    cursors = {SOURCE: [EPOCH, 3]}
    _paged(path, _expired(PAGE) + _rows(PAGE, first=PAGE), cursors=cursors, rollups=days)
    evidence = pages[today].read_bytes()
    _history(path).prune()
    index = json.loads(path.read_bytes())
    assert index["observation_days"] == {today: days[today]} and index["observation_cursors"] == cursors
    assert pages[today].read_bytes() == evidence and not pages[old].exists()


@pytest.mark.parametrize("version", [1, 2])
def test_the_largest_capacity_is_pruned(tmp_path, version):
    path = tmp_path / "history.json"
    if version == 2:
        rows = _rows(20000, location="L" * 120)
        _paged(path, rows)
    else:
        rows = [{"metric": obs.METRIC, "source": SOURCE, "value": 50.0, "at": time.time() - 3600, "n": n}
                for n in range(20000)]
        _one_file(path, rows)
    _history(path, capacity=20000).prune()
    assert _stored(path) == rows and path.stat().st_size < MIB


def _v082_pages(tmp_path):
    """v0.8.2's `telemetry_pages`, from SPOOLWARDEN_V082_TREE (a tree of the tag), else from the tag itself."""
    name = "server/spoolwarden/telemetry_pages.py"
    given = os.environ.get("SPOOLWARDEN_V082_TREE")
    if given:
        source = (Path(given) / name).read_text(encoding="utf-8")
    else:
        git = shutil.which("git")
        got = git and subprocess.run([git, "-C", str(ROOT), "show", f"{TAG}:{name}"], capture_output=True)
        if not got or got.returncode:
            pytest.skip(f"no tag {TAG} and no SPOOLWARDEN_V082_TREE")
        source = got.stdout.decode("utf-8")
    module = types.ModuleType("spoolwarden.telemetry_pages_v082")
    module.__package__ = "spoolwarden"
    exec(compile(source, name, "exec"), module.__dict__)
    return module


@pytest.mark.parametrize("version", [1, 2])
def test_the_release_before_reads_the_result(tmp_path, version):
    old = _v082_pages(tmp_path)
    path = tmp_path / "history.json"
    rows = _expired(PAGE + 7) + _rows(2 * PAGE, first=PAGE + 7)
    (_paged if version == 2 else _one_file)(path, rows)
    _history(path).prune()
    assert _numbers(_stored(path, old)) == list(range(PAGE + 7, 3 * PAGE + 7))


@pytest.mark.parametrize("version", [1, 2])
def test_a_second_prune_changes_nothing(tmp_path, version):
    path = tmp_path / "history.json"
    rows = _expired(PAGE + 7) + _rows(2 * PAGE, first=PAGE + 7)
    (_paged if version == 2 else _one_file)(path, rows)
    _history(path).prune()
    first = _files(path)
    _history(path).prune()
    assert _files(path) == first
