"""Tests from the checkout's root and from server/ can be named in one run (outside_ids.py)."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]  # the repository, where the mixed run starts
INSIDE = "server/tests/test_outside_ids.py"  # any test file under the rootdir; with "::" the leak does not show
OUTSIDE = "tests/test_update_migration.py"  # a root test file with fixtures, one of them autouse


def test_nothing_to_do():
    pass


def test_a_root_file_does_not_give_its_fixtures_to_the_server_tests():
    said = subprocess.run([sys.executable, "-m", "pytest", OUTSIDE, INSIDE, "--setup-plan", "-n0", "-p",
                           "no:cacheprovider", "-k", "nothing_to_do"], cwd=ROOT, capture_output=True, text=True,
                          timeout=240)
    assert said.returncode == 0, said.stdout + said.stderr
    assert "test_nothing_to_do" in said.stdout and "_host_facts" not in said.stdout, said.stdout
