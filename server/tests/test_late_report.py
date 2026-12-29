"""A test that runs long is named with its threads' stacks, and the process survives it."""
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import late_report

HERE = Path(__file__).resolve().parent     # the folder of the server tests (late_report.py is imported from it)
# Threads that run Python all the time: what the crashing option could not bear
CHURN = '''
import threading, time, pytest
def deep(n, v):
    return deep(n - 1, [v] * (n % 7 + 1)) if n else len([x for x in (g for g in (v, v))])
@pytest.mark.parametrize("n", range(12))
def test_churn(n):
    end = time.monotonic() + 0.6
    def busy():
        while time.monotonic() < end:
            deep(60, n)
    threads = [threading.Thread(target=busy, name="busy") for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
'''


def test_a_long_test_is_named_and_the_process_survives(tmp_path):
    (tmp_path / "test_churn.py").write_text(CHURN)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "conftest.py").write_text("import late_report\nfrom late_report import *\nlate_report.LIMIT = 0.2\n")
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "faulthandler_timeout=0"],
                          cwd=tmp_path, capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": str(HERE), "PYTEST_ADDOPTS": ""})
    assert done.returncode == 0, done.stdout[-500:] + done.stderr[-500:]
    assert done.stderr.count("has run for over 0.2 s") == 12 and "Thread busy" in done.stderr and "in deep" in done.stderr


# Two tests that run 1.5 s without work: the case of the xdist workers
SLEEP = '''
import time
import pytest
@pytest.mark.parametrize("n", range(2))
def test_sleeps(n):
    time.sleep(1.5)
'''
# A call that keeps the interpreter lock for 3 s: no Python thread can report it
HOLD = '''
import ctypes, sys
def hold():
    (ctypes.PyDLL("kernel32").Sleep(3000) if sys.platform == "win32" else ctypes.PyDLL(None).usleep(3_000_000))
def test_holds_the_lock():
    hold()
'''
# A test that ends the process with a segmentation fault
CRASH = '''
import faulthandler
def test_crash():
    faulthandler._sigsegv()
'''


def _run(tmp_path, source, *args, limit="0.2", grace="1.0", env=None):
    """pytest in a folder of its own with `source` as its one test file: the finished process. `limit` None leaves the
    limit to the module (default or environment); `env` adds environment variables."""
    (tmp_path / "test_case.py").write_text(source)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    pin = f"late_report.LIMIT = {limit}\n" if limit is not None else ""
    (tmp_path / "conftest.py").write_text(f"import late_report\nfrom late_report import *\n{pin}late_report.GRACE = {grace}\n")
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "faulthandler_timeout=0", *args],
                          cwd=tmp_path, capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": str(HERE), "PYTEST_ADDOPTS": "", **(env or {})})


def test_workers_of_xdist_report_to_the_real_stderr(tmp_path):
    """execnet's Windows worker points fd 2 at NUL: the report must go where the run's stderr really is."""
    done = _run(tmp_path, SLEEP, "-n", "2")
    assert done.returncode == 0, done.stdout[-500:] + done.stderr[-500:]
    assert done.stderr.count("has run for over 0.2 s") == 2


def test_the_limit_can_be_set_by_the_environment(tmp_path):
    done = _run(tmp_path, SLEEP, limit=None, env={late_report.LIMIT_ENV: "0.3"})
    assert done.returncode == 0, done.stdout[-500:] + done.stderr[-500:]
    assert "has run for over 0.3 s" in done.stderr


@pytest.mark.parametrize("raw, want", [(None, 300.0), ("", 300.0), ("240", 240.0), ("0.5", 0.5), ("0", 300.0), ("-5", 300.0),
                                       ("abc", 300.0), ("nan", 300.0), ("inf", 300.0)])
def test_a_missing_or_bad_limit_keeps_the_default(raw, want):
    assert late_report._limit(raw) == want


def test_a_test_that_holds_the_lock_is_still_named(tmp_path):
    done = _run(tmp_path, HOLD)
    assert done.returncode == 0, done.stdout[-500:] + done.stderr[-500:]
    assert "Timeout (" in done.stderr and "in hold" in done.stderr


def test_a_crash_keeps_its_stack(tmp_path):
    done = _run(tmp_path, CRASH)
    assert done.returncode != 0
    assert "fatal" in done.stderr.lower() and "in test_crash" in done.stderr


def test_the_server_tests_use_it_and_not_the_option_that_crashes(request):
    options = tomllib.loads((HERE.parent / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]
    assert "faulthandler_timeout" not in options
    assert "from late_report import" in (HERE / "conftest.py").read_text(encoding="utf-8")
