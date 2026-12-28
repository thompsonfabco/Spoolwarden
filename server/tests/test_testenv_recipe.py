"""tools/testenv.sh on a small tree of its own: what its exit code and FLAKY lines say must be true."""
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("xdist")
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("flock"), reason="the recipe is a Linux script")

REPO = Path(__file__).resolve().parents[2]

# Fails under xdist, passes without it: what "fails only in the crowd" means here, without a real race.
FLAKE = """
import os
def test_flake():
    assert not os.environ.get("PYTEST_XDIST_WORKER")
"""
REAL = """
def test_real():
    assert False
"""
GOOD = """
def test_good():
    pass
"""


@pytest.fixture
def recipe(tmp_path):
    root = tmp_path / "tree"
    for part in ("server/tests", "pc-sync/tests", "tools"):
        (root / part).mkdir(parents=True)
    (root / "server/pyproject.toml").write_text('[project]\nname = "s"\n')
    (root / "pc-sync/pyproject.toml").write_text('[project]\nname = "p"\n')
    shutil.copy(REPO / "tools/testenv.sh", root / "tools/testenv.sh")
    shutil.copytree(REPO / "tools/testenv_plugin", root / "tools/testenv_plugin")
    # The recipe's own venv is this test's Python: nothing to build, nothing downloaded.
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    python = venv / "bin/python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(python.stat().st_mode | stat.S_IEXEC)
    (venv / ".done").touch()

    def run(tests, *args, extra_env=None):
        for name, text in tests.items():
            (root / "server/tests" / name).write_text(text)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "PYTHONPATH"))}
        env.update(SPOOLWARDEN_TEST_VENV=str(venv), HOME=str(tmp_path), SPOOLWARDEN_TESTENV_CACHE=str(tmp_path / "cache"),
                   SPOOLWARDEN_TESTENV_MIN_FREE_MIB="0", SPOOLWARDEN_TESTENV_MIN_FREE_INODES="0")
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", str(root / "tools/testenv.sh"), "--only", "server", "--workers", "2", *args],
            capture_output=True, text=True, env=env, timeout=120,
        )

    return run


def _flaky(result):
    return [line for line in result.stdout.splitlines() if line.startswith("FLAKY ")]


def test_a_test_that_passes_alone_passes_the_suite_and_is_named(recipe):
    r = recipe({"test_a.py": FLAKE, "test_b.py": GOOD})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _flaky(r) == ["FLAKY tests/test_a.py::test_flake"]
    assert "1 passed only alone" in r.stdout


def test_a_flake_is_named_beside_a_real_failure(recipe):
    r = recipe({"test_a.py": FLAKE, "test_b.py": REAL})
    assert r.returncode == 1, r.stdout + r.stderr
    assert _flaky(r) == ["FLAKY tests/test_a.py::test_flake"]


def test_a_real_failure_is_not_retried_away_when_the_crash_limit_stopped_the_run(recipe):
    crash = """
import os
def test_crash():
    if os.environ.get("PYTEST_XDIST_WORKER"):
        os._exit(1)
"""
    tests = {"test_a.py": crash, **{f"test_n{i}.py": GOOD for i in range(12)}, "test_z.py": REAL}
    r = recipe(tests, "--workers", "1", "--", "--max-worker-restart=0")
    assert r.returncode == 1, r.stdout + r.stderr
    assert _flaky(r) == []
    assert "stopped early" in r.stdout


def test_a_test_that_only_skips_alone_did_not_pass(recipe):
    skip_alone = """
import os, pytest
def test_it():
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        pytest.skip("alone")
    assert False
"""
    r = recipe({"test_a.py": skip_alone})
    assert r.returncode == 1, r.stdout + r.stderr
    assert _flaky(r) == []


def test_a_flake_that_logged_an_error_still_gets_its_second_try(recipe):
    logged = """
import logging, os
def test_logged():
    logging.getLogger("x").error("boom")
    assert not os.environ.get("PYTEST_XDIST_WORKER")
"""
    r = recipe({"test_a.py": logged})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _flaky(r) == ["FLAKY tests/test_a.py::test_logged"]


def test_a_parameter_with_spaces_and_a_dash_keeps_its_id(recipe):
    param = """
import os, pytest
@pytest.mark.parametrize("v", ["a - b"])
def test_p(v):
    assert not os.environ.get("PYTEST_XDIST_WORKER")
"""
    r = recipe({"test_a.py": param})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _flaky(r) == ["FLAKY tests/test_a.py::test_p[a - b]"]


def test_a_collection_error_gets_no_second_try(recipe):
    r = recipe({"test_a.py": "import no_such_module_here\n", "test_b.py": GOOD})
    assert r.returncode != 0, r.stdout + r.stderr
    assert _flaky(r) == []


def test_a_run_that_ended_early_with_a_zero_exit_did_not_pass(recipe):
    early = """
import pytest
def test_early():
    pytest.exit("enough", returncode=0)
"""
    r = recipe({"test_a.py": early, "test_z.py": REAL}, "--workers", "0")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "stopped early" in r.stdout


def test_the_plugin_sets_off_no_warning(recipe):
    r = recipe({"test_a.py": GOOD})
    assert r.returncode == 0 and "old-style" not in r.stdout + r.stderr


@pytest.mark.parametrize("only", ["servr", "server,pcsync", "", "server pc-sync", ",", ",,", " ", "SERVER"])
def test_a_suite_name_it_does_not_know_is_refused(only, tmp_path):
    r = subprocess.run(["bash", str(REPO / "tools/testenv.sh"), "--only", only], capture_output=True, text=True,
                       env={**os.environ, "HOME": str(tmp_path)}, timeout=30)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--only" in r.stderr


AUDIT_FILE = "# browser_audit: a file the recipe sees as holding audits, and no test in it\n"


def test_an_audit_group_with_nothing_selected_fails_without_a_selector(recipe):
    r = recipe({"test_a.py": GOOD, "test_audit.py": AUDIT_FILE})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "no audit test matched" not in r.stdout


def test_an_audit_group_with_nothing_selected_is_accepted_with_a_selector(recipe):
    r = recipe({"test_a.py": GOOD, "test_audit.py": AUDIT_FILE}, "--", "-k", "test_good")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no audit test matched your selector" in r.stdout


def test_disk_reserve_fails_before_tests_start(recipe):
    r = recipe({"test_a.py": GOOD}, extra_env={"SPOOLWARDEN_TESTENV_MIN_FREE_MIB": "1000000000000000"})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "insufficient test storage" in r.stderr
    assert "server start" not in r.stdout


def test_negative_storage_reserve_is_invalid(recipe):
    r = recipe({"test_a.py": GOOD}, extra_env={"SPOOLWARDEN_TESTENV_MIN_FREE_INODES": "-1"})
    assert r.returncode == 2
    assert "invalid test storage reserve" in r.stderr


DAY = 24 * 3600  # seconds in a day, for back-dating folders the recipe prunes by age


def _age(path, days):
    then = time.time() - days * DAY
    os.utime(path, (then, then))


def test_a_killed_runs_temp_folder_is_pruned_but_not_a_live_ones(recipe, tmp_path):
    import fcntl                                   # POSIX only, like the recipe
    tmp = tmp_path / "t"
    tmp.mkdir()
    dead, live, fresh, other, unmarked, unmarked2 = (tmp / f"sw-run.{n}" for n in ("AAAAAA", "BBBBBB", "CCCCCC", "not-a-run", "DDDDDD", "EEEEEE"))
    for d in (dead, live, fresh, other, unmarked, unmarked2):
        (d / "x").mkdir(parents=True)
    for d in (dead, live):
        (d / ".lease").touch()
    for d in (dead, live, other, unmarked, unmarked2):
        _age(d, 3)
    with open(live / ".lease") as held:         # a run still going holds its lease
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = recipe({"test_a.py": GOOD}, extra_env={"TMPDIR": str(tmp)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert not dead.exists()
    assert live.exists() and fresh.exists() and other.exists()
    assert unmarked.exists() and unmarked2.exists()      # no lease: nothing shows whether a run uses it, whatever its age
    assert r.stderr.count("note: kept ") == 1 and "kept 2 old sw-run.* folder(s) without a lease" in r.stderr
    assert sorted(p.name for p in tmp.iterdir()) == sorted(p.name for p in (live, fresh, other, unmarked, unmarked2))  # its own one went too


def test_a_killed_pool_busy_tests_folder_is_pruned_but_not_one_in_use(recipe, tmp_path):
    import fcntl                                   # POSIX only, like the recipe
    disk = tmp_path / "disk"                       # stands for the folder on the disk that the test writes to
    dead, live, fresh, unmarked, other = (disk / f"sw-poolbusy-{n}" for n in ("aaaa_111", "bbbb2222", "cccc3333", "dddd4444", "x"))
    for d in (dead, live, fresh, unmarked, other):
        (d / "sw_disk").mkdir(parents=True)
    for d in (dead, live, fresh, other):
        (d / ".lease").touch()
    for d in (dead, live, unmarked, other):
        _age(d, 3)
    with open(live / ".lease") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = recipe({"test_a.py": GOOD}, extra_env={"SPOOLWARDEN_TEST_DISK": str(disk)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(p.name for p in disk.iterdir()) == sorted(p.name for p in (live, fresh, unmarked, other))


def test_a_venv_no_run_used_for_two_weeks_is_pruned(recipe, tmp_path):
    cache = tmp_path / "cache"
    stale, used, odd = cache / ("venv-" + "a" * 16), cache / ("venv-" + "b" * 16), cache / "venv-mine"
    for v in (stale, used, odd):
        v.mkdir(parents=True)
        (v / ".done").touch()
        _age(v / ".done", 20)
    (used / ".used").touch()                       # a run used it lately
    r = recipe({"test_a.py": GOOD})
    assert r.returncode == 0, r.stdout + r.stderr
    assert not stale.exists()
    assert used.exists() and odd.exists()


def test_an_old_venv_in_use_is_never_pruned(recipe, tmp_path):
    import fcntl                                   # POSIX only, like the recipe
    cache = tmp_path / "cache"
    locked, running = cache / ("venv-" + "c" * 16), cache / ("venv-" + "d" * 16)
    for v in (locked, running):
        (v / "bin").mkdir(parents=True)
        (v / ".done").touch()
        _age(v / ".done", 20)
    # a tool on the box running from it without the recipe: a process whose command line names its python
    proc = subprocess.Popen(["bash", "-c", f'exec -a "{running}/bin/python" sleep 60'])
    try:
        with open(locked / ".done") as held:       # another run holds it shared for its whole run
            fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
            r = recipe({"test_a.py": GOOD})
    finally:
        proc.kill()
        proc.wait()
    assert r.returncode == 0, r.stdout + r.stderr
    assert locked.exists() and running.exists()


def test_an_old_harness_setting_is_named_not_silently_ignored(recipe):
    r = recipe({"test_a.py": GOOD}, extra_env={"FK_TESTENV_OTHER_WORKERS": "3", "FK_PG_BIN": "/nowhere"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "warning: FK_TESTENV_OTHER_WORKERS is an old name and is ignored; set SPOOLWARDEN_TESTENV_OTHER_WORKERS" in r.stderr
    assert "FK_PG_BIN is an old name" not in r.stderr   # still read, after the new name


def test_the_cleanup_trap_is_set_before_the_runs_temp_folder_is_made():
    text = (REPO / "tools/testenv.sh").read_text(encoding="utf-8")
    assert text.index("trap cleanup EXIT") < text.index("mktemp -d -t sw-run.XXXXXX")
    assert text.index('exec 7>"$RUN_TMP/.lease"') < text.index("export TMPDIR=$RUN_TMP")


def test_the_windows_recipe_names_old_settings_too():
    text = (REPO / "tools/testenv.ps1").read_text(encoding="utf-8")
    assert "is an old name and is ignored; set SPOOLWARDEN_" in text
