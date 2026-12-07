"""The old-name guard: the repository's old names (filament-kit and its short forms) stay within tests/old_names.txt.

The rules, the data file's format and the hit model are in tools/check_old_names.py. This runs the same check on the
repository: no network, a few seconds."""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent  # repository root for importing tools/
TOOLS_DIR = REPO_ROOT / "tools"  # directory containing check_old_names.py
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_old_names as con  # noqa: E402  # the guard's implementation


def test_old_names_stay_within_the_guard_file():
    guard = con.read_guard(REPO_ROOT, None)
    result = con.scan(REPO_ROOT, guard, {wp: state for wp, (state, _) in con.read_wp_files(REPO_ROOT, None).items()})
    assert not result.problems, "old names outside tests/old_names.txt:\n" + "\n".join(result.problems)


def test_no_two_open_packages_list_the_same_file(capsys):
    assert con.main(["--wp-files"], root=REPO_ROOT) == 0, capsys.readouterr().out
