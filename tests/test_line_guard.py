"""tools/line_guard.py keeps a line that would stall GitHub's runner out of the PC Sync check's output."""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]  # the checkout under test
GUARD = REPO / "tools" / "line_guard.py"    # the wrapper the workflow runs the tests through


def _guarded(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GUARD), sys.executable, "-c", code], capture_output=True, timeout=60)


def test_a_line_that_would_stall_the_runner_is_cut_and_fails_the_run():
    run = _guarded("print('before'); print('a' * 3_000_000); print('after')")
    assert run.returncode == 1
    assert max(len(line) for line in run.stdout.splitlines()) < 8000
    assert b"before" in run.stdout and b"after" in run.stdout and b"::error::output line(s) 2 " in run.stdout


def test_a_healthy_run_passes_unchanged_with_its_own_exit_code():
    run = _guarded("import sys; print('out'); print('err', file=sys.stderr); sys.exit(5)")
    assert run.returncode == 5
    assert sorted(run.stdout.split()) == [b"err", b"out"]


def test_the_pc_sync_check_runs_its_tests_through_the_guard():
    flow = (REPO / ".github/workflows/pc-sync.yml").read_text(encoding="utf-8")
    assert "run: python tools/line_guard.py pytest -n 16 " in flow
    assert flow.count("'tools/line_guard.py'") == 2  # a change to the guard runs the check, on a push and on a pull request
