"""Fixture tests for tools/check_old_names.py (the --wp-files ownership check)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent  # repository root for importing tools/
TOOLS_DIR = REPO_ROOT / "tools"  # directory containing check_old_names.py
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_old_names as con  # noqa: E402  # target module under test


def _wp(root: Path, name: str, *lines: str) -> None:
    """Write tests/rename_wp/<name>.files under root with the given lines."""
    folder = root / "tests" / "rename_wp"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.files").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_no_overlap_passes(tmp_path, capsys):
    _wp(tmp_path, "X1", "STATE | open", "a/one.py", "# note", "", "a/two.py")
    _wp(tmp_path, "X2", "STATE | open", "b/one.py", "other-repo:a/one.py")
    assert con.main(["--wp-files"], root=tmp_path) == 0
    assert capsys.readouterr().out == ""


def test_overlap_of_two_open_lists_fails(tmp_path, capsys):
    _wp(tmp_path, "X1", "STATE | open", "a/one.py", "a/two.py")
    _wp(tmp_path, "X2", "STATE | open", "a/two.py")
    assert con.main(["--wp-files"], root=tmp_path) == 1
    out = capsys.readouterr().out
    assert "a/two.py" in out and "X1" in out and "X2" in out
    assert "a/one.py" not in out


def test_overlap_with_merged_list_passes(tmp_path, capsys):
    _wp(tmp_path, "X1", "STATE | merged", "a/one.py")
    _wp(tmp_path, "X2", "STATE | open", "a/one.py")
    assert con.main(["--wp-files"], root=tmp_path) == 0
    assert capsys.readouterr().out == ""


def test_malformed_files_exit_2(tmp_path, capsys):
    for lines in (
        ("open", "a.py"),  # line 1 lacks the STATE key
        ("STATE | closed", "a.py"),  # unknown state
        ("STATE | open", "a.py", "a.py"),  # duplicate path
        ("STATE | open", "/abs/a.py"),  # absolute path
        ("STATE | open", "a\\b.py"),  # backslash path
    ):
        _wp(tmp_path, "X1", *lines)
        assert con.main(["--wp-files"], root=tmp_path) == 2, lines
        assert "X1.files" in capsys.readouterr().err


def _git(root: Path, *args: str) -> None:
    """Run git in root, failing the test on a non-zero exit."""
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def test_rev_reads_from_the_commit(tmp_path, capsys):
    _git(tmp_path, "init", "-q")
    _wp(tmp_path, "X1", "STATE | open", "a/one.py")
    _wp(tmp_path, "X2", "STATE | open", "a/one.py")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "overlap")
    _wp(tmp_path, "X2", "STATE | open", "b/one.py")  # working tree is clean of overlap, the commit is not
    assert con.main(["--wp-files"], root=tmp_path) == 0
    assert con.main(["--wp-files", "--rev", "HEAD"], root=tmp_path) == 1
    assert "a/one.py" in capsys.readouterr().out
    assert con.main(["--wp-files", "--rev", "no-such-rev"], root=tmp_path) == 2
