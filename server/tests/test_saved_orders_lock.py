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
MEET_S = 3.0  # how long one import waits after its read for the other; with the lock it always runs out

# A child import: it reports ready, waits for the go file, then pauses between its read and its save until the
# other child has read too (or MEET_S passes).
CHILD = """
import json, sys, time
from pathlib import Path
from spoolwarden import orders_import

folder, tag, other, meet_s = Path(sys.argv[1]), sys.argv[2], sys.argv[3], float(sys.argv[4])
real = orders_import._read_orders

def wait_for(path, seconds):
    end = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < end:
        time.sleep(0.02)

def read():
    got = real()
    (folder / ("loaded-" + tag)).touch()
    wait_for(folder / ("loaded-" + other), meet_s)
    return got

orders_import._read_orders = read
(folder / ("ready-" + tag)).touch()
wait_for(folder / "go", 60)
orders_import.import_orders(json.dumps([{"order_id": tag, "weight_g": 1000}]), fmt="json")
"""


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    return tmp_path


def _raw(tag: str) -> str:
    return json.dumps([{"order_id": tag, "weight_g": 1000}])


def _stored_ids() -> set[str]:
    return {row["id"] for row in orders_import.load_orders()}


def _expected_ids() -> set[str]:
    return {orders_import.parse_orders(_raw(tag), fmt="json")[0]["id"] for tag in ("A", "B")}


def test_two_threads_importing_at_once_keep_both_orders(state_env, monkeypatch):
    real = orders_import._read_orders  # the read being slowed down
    meet = threading.Barrier(2)  # both threads meet here only if both read before either saved
    errors: list[BaseException] = []  # failures raised inside the import threads

    def read():
        got = real()
        try:
            meet.wait(MEET_S)
        except threading.BrokenBarrierError:
            pass
        return got

    def run(tag):
        try:
            orders_import.import_orders(_raw(tag), fmt="json")
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(orders_import, "_read_orders", read)
    threads = [threading.Thread(target=run, args=(tag,)) for tag in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    monkeypatch.setattr(orders_import, "_read_orders", real)
    assert _stored_ids() == _expected_ids()


@pytest.mark.skipif(os.name == "nt", reason="no fcntl on Windows: the lock covers threads only")
def test_two_processes_importing_at_once_keep_both_orders(state_env):
    env = dict(os.environ)  # carries the Hub folders to the children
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


@pytest.mark.skipif(os.name == "nt", reason="no fcntl on Windows: the lock covers threads only")
def test_eight_processes_importing_at_once_keep_every_order(state_env):
    tags = [f"P{n}" for n in range(8)]  # one order each
    env = dict(os.environ)  # carries the Hub folders to the children
    env["PYTHONPATH"] = str(SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    # "nobody" never reads, so each child holds what it read for the whole pause before it saves
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(state_env), tag, "nobody", "0.5"], env=env)
             for tag in tags]
    try:
        end = time.monotonic() + 60
        while not all((state_env / f"ready-{tag}").exists() for tag in tags):
            assert time.monotonic() < end and all(p.poll() is None for p in procs), "a child did not start"
            time.sleep(0.02)
        (state_env / "go").touch()
        assert [p.wait(timeout=60) for p in procs] == [0] * len(tags)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert _stored_ids() == {orders_import.parse_orders(_raw(tag), fmt="json")[0]["id"] for tag in tags}


# A child that replaces the damaged history, paused between its read and its save like CHILD
REPLACER = CHILD.replace('weight_g": 1000}]), fmt="json")',
                         'weight_g": 1000}]), fmt="json", replace=True, only_damaged=True)')


@pytest.mark.skipif(os.name == "nt", reason="no fcntl on Windows: the lock covers threads only")
def test_two_replaces_at_once_replace_only_once(state_env):
    orders_import.orders_path().write_bytes(b"damaged")
    env = dict(os.environ)  # carries the Hub folders to the children
    env["PYTHONPATH"] = str(SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    procs = [subprocess.Popen([sys.executable, "-c", REPLACER, str(state_env), tag, other, str(MEET_S)], env=env,
                              stderr=subprocess.PIPE, text=True) for tag, other in (("A", "B"), ("B", "A"))]
    try:
        end = time.monotonic() + 60
        while not all((state_env / f"ready-{tag}").exists() for tag in ("A", "B")):
            assert time.monotonic() < end and all(p.poll() is None for p in procs), "a child did not start"
            time.sleep(0.02)
        (state_env / "go").touch()
        errors = [p.communicate(timeout=60)[1] for p in procs]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert sorted(p.returncode for p in procs) == [0, 1]
    assert "readable again" in "".join(errors)
    assert len(_stored_ids()) == 1
    kept = list(orders_import.orders_path().parent.glob("orders.json.damaged-*"))
    assert [p.read_bytes() for p in kept] == [b"damaged"]
