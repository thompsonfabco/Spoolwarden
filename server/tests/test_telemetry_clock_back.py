"""Sensor history whose readings are dated later than the Hub's clock: it ran ahead and was then set back."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from spoolwarden import config, telemetry, telemetry_history, telemetry_ingress
from spoolwarden.api import context
from spoolwarden.inventory_identity import authority_id
from spoolwarden.plugins.environment_monitoring import hub
from spoolwarden.plugins.environment_monitoring import observations as obs
from spoolwarden.telemetry_history import TelemetryHistory

SOURCE = "station:station1"  # the sample source of the one test station
AHEAD = (20 * 60, 86400 - 60)  # how far the clock was ahead: 20 minutes and (nearly) a day


def configure(monkeypatch, tmp_path):
    for name, folder in (("STATE", tmp_path), ("ETC", tmp_path / "etc")):
        monkeypatch.setenv(f"FK_{name}", str(folder))
    cfg = config._with_inventory_urls({"inventory_backend": "native", "inventory_url": "http://127.0.0.1:7913",
                                       "modules": {"server": True, "environment_monitoring": True}}, {})
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(hub.pairing, "devices", lambda: [{"type": "station", "id": "station1", "name": "Bench"}])


@pytest.fixture
def store(monkeypatch, tmp_path):
    """Where the readings are kept: files here, PostgreSQL in the _pg module."""
    configure(monkeypatch, tmp_path)


def _history():
    return TelemetryHistory(telemetry.build_registry((telemetry.MetricSpec(obs.METRIC, "%", 0, 100),)))


def _sample(binding, sequence):
    return {"sequence": sequence, "epoch": binding["epoch"], "quality": "valid", "temperature_c": 20,
            "humidity_pct": 50, "sample_age_s": 4, "firmware": "1.2"}


@pytest.fixture(params=AHEAD, ids=("20min", "1day"))
def ahead(request, store, monkeypatch):
    """An enrolled sensor, and one observation and one plain sample taken while the clock was ahead."""
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    form = {"revision": 0, "location": "Cabinet", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
            "calibrated_at": (at - timedelta(days=1)).isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100}
    binding = obs.enroll("station1", "workshop", form, {"station1"}, now=at)
    later = time.time() + request.param
    with monkeypatch.context() as clock:
        clock.setattr(telemetry_history, "time", SimpleNamespace(time=lambda: later))
        metadata = obs.normalize(binding, _sample(binding, 1), received=later)
        assert _history().record_observation(obs.METRIC, SOURCE, 50, metadata, epoch=binding["epoch"], sequence=1,
                                             aggregate_value=50, retain_projection=True) == 1
        assert _history().record(obs.METRIC, "station:other", 40) == 1
    return binding, later


def _page(path, **params):
    async def unlocked(request, **kw):  # with the database, sign-in is on: the caller is unlocked
        return True

    page = SimpleNamespace(guard=lambda fn, **kw: fn, audit=lambda *a: None, _is_unlocked=unlocked)
    handlers = {(route, method): fn for route, fn, method in hub.routes(page)}
    return asyncio.run(handlers[path, "GET"](SimpleNamespace(state=SimpleNamespace(), query_params=params), {}))


def test_new_readings_are_taken(ahead):
    binding, _ = ahead
    ingress = telemetry_ingress.StationIngress(_history())
    assert ingress.record("station1", {"environment_observation": _sample(binding, 2)}) == 1
    assert _history().record(obs.METRIC, "station:other", 41) == 1
    assert [row["sequence"] for row in _history().observations(obs.METRIC, SOURCE)] == [1, 2]
    assert [row.value for row in _history().read(obs.METRIC, source="station:other")] == [40, 41]


def test_the_sensor_page_answers(ahead):
    data = _page("/environment/sensors", device="station1")
    assert [row["sequence"] for row in data["observations"]] == [1]
    assert sum(row["samples"] for row in data["daily"]) == 1


def test_the_review_page_answers(ahead):
    assert _page("/environment/review", authority=authority_id(config.load()), device="station1", material="PLA")


def test_the_monthly_summary_is_available(ahead):
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    history = TelemetryHistory(telemetry.build_registry((telemetry.MetricSpec(obs.METRIC, "%", 0, 100, analytics=True),)))
    assert history.monthly([month])[obs.METRIC]["available"] is True


def test_the_clean_up_runs_and_keeps_the_later_dated_readings(ahead):
    _, later = ahead
    _history().prune()
    rows = _history().read(obs.METRIC)
    assert [row.source for row in rows] == [SOURCE, "station:other"]
    assert [row.at for row in rows] == pytest.approx([later, later], abs=1e-3)  # the database keeps microseconds


def _start():
    context.build_context(SimpleNamespace(), enabled_modules=frozenset())


def test_a_start_removes_the_temp_files_a_cut_left(store, tmp_path):
    _history().record(obs.METRIC, SOURCE, 40)
    left = [tmp_path / (telemetry_history.FILE + name) for name in (".k3j_9xq0.tmp", ".page-00.0a1b2c3d4e5f.tmp")]
    other = tmp_path / "reads.json.k3j_9xq0.tmp"  # another store's file: not the history's to remove
    for path in (*left, other):
        path.write_bytes(b"{")
    _start()
    assert [path.exists() for path in (*left, other)] == [False, False, True]
    assert [row.value for row in _history().read(obs.METRIC)] == [40]


# A writer in its own process: holds the history's lock over a temp file, and renames it when told to.
WRITER = """
import os, sys
from pathlib import Path
from spoolwarden.telemetry_history import snapshot_lock
index, temp = Path(sys.argv[1]), Path(sys.argv[2])
with snapshot_lock(index):
    temp.write_bytes(b'{"version":1,"samples":[]}')
    print("held", flush=True)
    sys.stdin.readline()
    os.replace(temp, index)
"""


def test_a_start_leaves_the_temp_file_of_a_running_writer(store, tmp_path):
    index = tmp_path / telemetry_history.FILE
    temp = tmp_path / (telemetry_history.FILE + ".live0000.tmp")
    writer = subprocess.Popen([sys.executable, "-c", WRITER, str(index), str(temp)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    start = None  # the Hub's start, in a process of its own like the writer
    try:
        assert writer.stdout.readline().strip() == "held"
        start = subprocess.Popen([sys.executable, "-c",
                                  "from spoolwarden.telemetry_history import remove_left_files; remove_left_files()"])
        with pytest.raises(subprocess.TimeoutExpired):
            start.wait(3)
        assert temp.exists()
        writer.communicate("go\n", timeout=30)
        assert writer.returncode == 0 and start.wait(30) == 0 and index.exists()
    finally:
        for process in (writer, start):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
