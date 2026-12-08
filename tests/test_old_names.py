"""The old-name guard: the repository's old names (filament-kit and its short forms) and its Spoolman names stay within
tests/old_names.txt.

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


def test_the_native_install_rows_and_n7_baseline_are_present():
    guard = con.read_guard(REPO_ROOT, None)
    assert {f"S{n}" for n in range(1, 11)} <= guard.rows
    assert any(name == "N7" for name, _ in guard.counts), "class N7 has no COUNT line"
    for area in guard.areas("S"):  # every N7 area has a COUNT line, so the area is visible in the file
        assert ("N7", area) in guard.counts, f"N7 area {area!r} has no COUNT line"


def test_n7_owns_lines_name_files_their_package_owns():
    lists = con.read_wp_files(REPO_ROOT, None)
    guard = con.read_guard(REPO_ROOT, None)
    for wp, name, area in guard.owns:
        if name != "N7":
            continue
        assert wp in lists, f"OWNS {wp} N7 {area}: no tests/rename_wp/{wp}.files"
        paths = lists[wp][1]
        assert area in paths or (area.endswith("/") and any(p.startswith(area) for p in paths)), \
            f"OWNS {wp} N7 {area}: {wp}.files lists nothing there"
