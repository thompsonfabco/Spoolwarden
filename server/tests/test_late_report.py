"""A test that runs long is named with its threads' stacks, and the process survives it."""
import os
import subprocess
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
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


def test_the_server_tests_use_it_and_not_the_option_that_crashes(request):
    options = tomllib.loads((HERE.parent / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]
    assert "faulthandler_timeout" not in options
    assert "from late_report import" in (HERE / "conftest.py").read_text(encoding="utf-8")
