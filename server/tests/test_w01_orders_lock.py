"""Two imports at once must both be kept: the orders file is read, merged and saved under one lock."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import orders_import

SERVER_DIR = Path(__file__).resolve().parents[1]  # put on a child's PYTHONPATH so it imports this tree
MEET_S = 3.0  # how long one import waits inside the merge for the other; with the lock it always runs out

MODES = [  # the two datastore modes that keep orders in a file; the mark picks the fixture's record
    pytest.param("home", id="home"),
    pytest.param("legacy_split", id="legacy_split", marks=pytest.mark.datastore_legacy_split),
]

# A child import: it reports ready, waits for the go file, then pauses between its load and its save until the
# other child has loaded too (or MEET_S passes).
CHILD = """
import json, sys, time
from pathlib import Path
from spoolwarden import orders_import

folder, tag, other, meet_s = Path(sys.argv[1]), sys.argv[2], sys.argv[3], float(sys.argv[4])
real = orders_import._merge

def wait_for(path, seconds):
    end = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < end:
        time.sleep(0.02)

def merge(existing, parsed):
    (folder / ("loaded-" + tag)).touch()
    wait_for(folder / ("loaded-" + other), meet_s)
    return real(existing, parsed)

orders_import._merge = merge
(folder / ("ready-" + tag)).touch()
wait_for(folder / "go", 60)
orders_import.import_orders(json.dumps([{"order_id": tag, "weight_g": 1000}]), fmt="json")
"""


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    return tmp_path


def _raw(tag: str) -> str:
    return json.dumps([{"order_id": tag, "weight_g": 1000}])


def _stored_ids() -> set[str]:
    return {row["id"] for row in orders_import.load_orders()}


def _expected_ids() -> set[str]:
    return {orders_import.parse_orders(_raw(tag), fmt="json")[0]["id"] for tag in ("A", "B")}


@pytest.mark.parametrize("mode", MODES)
def test_two_threads_importing_at_once_keep_both_orders(state_env, monkeypatch, mode):
    real = orders_import._merge  # the merge being slowed down
    meet = threading.Barrier(2)  # both threads meet here only if both loaded before either saved
    errors: list[BaseException] = []  # failures raised inside the import threads

    def merge(existing, parsed):
        try:
            meet.wait(MEET_S)
        except threading.BrokenBarrierError:
            pass
        return real(existing, parsed)

    def run(tag):
        try:
            orders_import.import_orders(_raw(tag), fmt="json")
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(orders_import, "_merge", merge)
    threads = [threading.Thread(target=run, args=(tag,)) for tag in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert _stored_ids() == _expected_ids()


@pytest.mark.skipif(os.name == "nt", reason="no fcntl on Windows: the lock covers threads only")
@pytest.mark.parametrize("mode", MODES)
def test_two_processes_importing_at_once_keep_both_orders(state_env, mode):
    env = dict(os.environ)  # carries the test folders and the test datastore record to the children
    env["PYTHONPATH"] = str(SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(state_env), tag, other, str(MEET_S)], env=env)
             for tag, other in (("A", "B"), ("B", "A"))]
    try:
        end = time.monotonic() + 60
        while not all((state_env / f"ready-{tag}").exists() for tag in ("A", "B")):
            assert time.monotonic() < end and all(p.poll() is None for p in procs), "a child did not start"
            time.sleep(0.02)
        (state_env / "go").touch()
        assert [p.wait(timeout=60) for p in procs] == [0, 0]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert _stored_ids() == _expected_ids()


def test_database_import_does_not_take_the_file_lock(state_env, monkeypatch):
    calls: list[bool] = []  # one entry per database import, holding its `replace` flag
    monkeypatch.setattr(orders_import, "_in_database", lambda: True)
    monkeypatch.setattr(orders_import, "_import_into_database",
                        lambda parsed, replace: calls.append(replace) or {"imported": len(parsed)})
    monkeypatch.setattr(orders_import, "_STORE_LOCK", None)  # entering it would raise
    assert orders_import.import_orders(_raw("A"), fmt="json") == {"imported": 1}
    assert calls == [False]
