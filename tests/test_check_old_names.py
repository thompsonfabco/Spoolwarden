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


# ---- the guard: classes, KEEP/BRIDGE/PENDING/COUNT/PATHS, ITSELF, tighten, baseline ----
def _write(root: Path, rel: str, text: str) -> None:
    """Write text to root/rel, creating folders."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _guard(root: Path, *lines: str) -> None:
    """Write tests/old_names.txt under root with the given lines; ROW lines for K1, H1 and R1 are always present."""
    _write(root, "tests/old_names.txt", "\n".join(["ROW | K1", "ROW | H1", "ROW | R1", *lines]) + "\n")


def _run(root: Path, capsys, *args: str) -> tuple[int, str]:
    """Run the tool on root; return (exit status, stdout)."""
    capsys.readouterr()
    code = con.main(list(args), root=root)
    return code, capsys.readouterr().out


# (class, a line that hits it, a line that does not)
CLASS_CASES = [  # one row per old-name form: a hit and a near miss
    ("N1", "see filament-kit here", "see filament here"),
    ("N1", "Filament_Kit", "filaments kit"),
    ("N1", "filamentkit1", "filamen tkit"),
    ("N2", "the fkit: link", "the fkits and xfkit"),
    ("N3", "import fksync", "import xfksync"),
    ("N3", "FKSYNC_SHOW_LINK=1", "XFKSYNC"),
    ("N4", "FK_STATE=1", "FK_1 and XFK_A"),
    ("N4", "a fk-calib-x job", "a fk-1 job"),
    ("N4", "fkPhase", "ofkPhase"),
    ("N5", "class KitApi:", "class KitApiX:"),
    ("N5", "KitWire()", "MyKitWire"),
    ("N6", "ask the kit about it", "the kitchen"),
    ("N6", "The Kit API is", "Kit APIs"),
]


def test_each_class_hits_and_does_not_hit(tmp_path, capsys):
    for name, hit, miss in CLASS_CASES:
        _guard(tmp_path)
        _write(tmp_path, "a/one.txt", hit + "\n")
        code, out = _run(tmp_path, capsys)
        assert code == 1 and f"COUNT {name} in ''" in out, (name, hit, out)
        _write(tmp_path, "a/one.txt", miss + "\n")
        assert _run(tmp_path, capsys) == (0, ""), (name, miss)


def test_underscore_fk_macro_hits_n4_and_test_fkpack_hits_n3(tmp_path, capsys):
    _guard(tmp_path)
    _write(tmp_path, "a/one.cfg", "[gcode_macro _FK_X]\n")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "COUNT N4 in ''" in out and "COUNT N3" not in out
    _write(tmp_path, "a/one.cfg", "")
    _write(tmp_path, "a/two.py", "def test_fkpack():\n")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "COUNT N3 in ''" in out and "COUNT N4" not in out


def test_lines_count_once_per_class_however_many_hits_they_hold(tmp_path, capsys):
    _guard(tmp_path, "COUNT | N1 |  | 1")
    _write(tmp_path, "a/one.txt", "filament-kit filament-kit filament_kit\n")
    assert _run(tmp_path, capsys) == (0, "")


def test_release_notes_are_scanned(tmp_path, capsys):
    _guard(tmp_path)
    _write(tmp_path, "release-notes/next.md", "filament-kit\n")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "release-notes/next.md:1" in out


def test_skipped_folders_binary_and_suffixes_are_not_read(tmp_path, capsys):
    _guard(tmp_path)
    _write(tmp_path, "node_modules/x/a.js", "filament-kit\n")
    _write(tmp_path, "a/pic.png", "filament-kit\n")
    (tmp_path / "a" / "bin.dat").write_bytes(b"\0filament-kit")
    assert _run(tmp_path, capsys) == (0, "")


def test_the_guards_own_files_are_skipped(tmp_path, capsys):
    _guard(tmp_path, "# filament-kit FK_STATE in a comment")
    for rel in ("tests/test_old_names.py", "tests/test_check_old_names.py", "tools/check_old_names.py",
                "tests/rename_wp/X1.files"):
        _write(tmp_path, rel, "filament-kit FK_STATE fksync\n")
    _wp(tmp_path, "X1", "STATE | open", "filament-kit/a.py")
    assert _run(tmp_path, capsys) == (0, "")


def test_keep_takes_its_lines_and_fails_above_max(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "filament-kit\nother filament-kit\nunrelated\n")
    _guard(tmp_path, "KEEP | a/*.txt | filament-kit | 2 | K1 | stays")
    assert _run(tmp_path, capsys) == (0, "")
    _guard(tmp_path, "KEEP | a/*.txt | filament-kit | 1 | K1 | stays")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "takes 2 lines, more than its max 1" in out
    _write(tmp_path, "a/one.txt", "filament-kit\nother filament-kit\nFK_STATE\n")  # a line nobody takes
    _guard(tmp_path, "KEEP | a/*.txt | filament-kit | 2 | K1 | stays")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "COUNT N4" in out and "a/one.txt:3" in out


def test_a_kept_line_does_not_count_toward_count(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "filament-kit FK_STATE\n")
    _guard(tmp_path, "BRIDGE | a/one.txt | filament-kit | 1 | R1 | never")
    assert _run(tmp_path, capsys) == (0, "")


def test_keep_that_matches_nothing_fails(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "filament-kit\n")
    _guard(tmp_path, "COUNT | N1 |  | 1", "KEEP | b/*.txt | filament-kit | 0 | K1 | no such path")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "KEEP line matches nothing" in out
    _guard(tmp_path, "COUNT | N1 |  | 1", "KEEP | a/*.txt | never-there | 0 | K1 | no such text")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "KEEP line matches nothing" in out


def test_keep_regex_may_match_the_path_alone(tmp_path, capsys):
    _write(tmp_path, "install/filament-kit.service", "nothing here\n")
    _guard(tmp_path, "KEEP | install/filament-kit* | filament-kit | 0 | H1 | host layout")
    assert _run(tmp_path, capsys) == (0, "")


def test_regex_may_hold_a_bare_bar(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "beta filament-kit\n")
    _guard(tmp_path, "KEEP | a/one.txt | alpha|beta | 1 | K1 | either word")
    assert _run(tmp_path, capsys) == (0, "")


def test_count_exceeded_and_lowered(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "filament-kit\nfilament-kit\n")
    _guard(tmp_path, "COUNT | N1 |  | 1")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "2 lines, allowed 1" in out and "a/one.txt:1" in out
    _guard(tmp_path, "COUNT | N1 |  | 2")
    assert _run(tmp_path, capsys) == (0, "")
    _write(tmp_path, "a/one.txt", "filament-kit\n")  # fewer hits than allowed never fails
    assert _run(tmp_path, capsys) == (0, "")


def test_longest_prefix_area_wins(tmp_path, capsys):
    _guard(tmp_path, "COUNT | N1 | a/ | 0", "COUNT | N1 | a/b/ | 1")
    _write(tmp_path, "a/b/x.txt", "filament-kit\n")
    assert _run(tmp_path, capsys) == (0, "")
    _write(tmp_path, "a/c/y.txt", "filament-kit\n")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "COUNT N1 in 'a/'" in out and "a/c/y.txt:1" in out


def test_an_area_named_only_by_owns_is_still_an_area(tmp_path, capsys):
    _guard(tmp_path, "COUNT | N1 |  | 5", "OWNS | B0 | N1 | a/")
    _write(tmp_path, "a/x.txt", "filament-kit\n")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "COUNT N1 in 'a/'" in out


def test_pending_open_passes_and_merged_fails(tmp_path, capsys):
    _write(tmp_path, "pc-sync/fksync/a.py", "x = 1\n")
    _guard(tmp_path, "PENDING | pc-sync/fksync/* | C6")
    _wp(tmp_path, "C6", "STATE | open", "pc-sync/fksync/a.py")
    assert _run(tmp_path, capsys) == (0, "")
    _wp(tmp_path, "C6", "STATE | merged", "pc-sync/fksync/a.py")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "PENDING" in out and "merged" in out
    (tmp_path / "tests" / "rename_wp" / "C6.files").unlink()
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "unknown" in out


def test_pending_that_matches_nothing_fails(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "x\n")
    _guard(tmp_path, "PENDING | nothing/* | C6")
    _wp(tmp_path, "C6", "STATE | open", "a/one.txt")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "PENDING line matches nothing" in out


def test_paths_off_ignores_old_names_in_paths_and_on_checks_them(tmp_path, capsys):
    _write(tmp_path, "pc-sync/fksync/a.py", "x = 1\n")
    _write(tmp_path, "docs/filament-kit-guide.md", "x\n")
    _write(tmp_path, "docs/kit_api.md", "x\n")  # no path class matches
    _guard(tmp_path, "PATHS | off")
    assert _run(tmp_path, capsys) == (0, "")
    _guard(tmp_path, "PATHS | on")
    code, out = _run(tmp_path, capsys)
    assert code == 1 and "path docs/filament-kit-guide.md" in out and "kit_api" not in out
    assert "path pc-sync/fksync/a.py" in out
    _guard(tmp_path, "PATHS | on", "KEEP | docs/filament-kit-* | filament-kit | 0 | K1 | kept",
           "PENDING | pc-sync/fksync/* | C6")
    _wp(tmp_path, "C6", "STATE | open", "pc-sync/fksync/a.py")
    assert _run(tmp_path, capsys) == (0, "")


def test_malformed_guard_exits_2(tmp_path, capsys):
    for line in ("WHAT | x", "COUNT | N9 | a/ | 1", "COUNT | N1 | a/ | x", "KEEP | a | b | 1 | K1", "PATHS | maybe",
                 "KEEP | a | ( | 1 | K1 | bad regex", "KEEP | a | b | 1 | K9 | row not in the file",
                 "BRIDGE | a | b | 1 | K1 | a K row on a BRIDGE line", "COUNT | N1 | a/ | 1\nCOUNT | N1 | a/ | 2"):
        _guard(tmp_path, line)
        assert _run(tmp_path, capsys)[0] == 2, line


# ---- --tighten and --baseline ----
def _counts(root: Path) -> list[str]:
    """The COUNT lines of the guard file under root."""
    return [l for l in (root / "tests" / "old_names.txt").read_text(encoding="utf-8").splitlines() if l.startswith("COUNT")]


def test_tighten_lowers_and_never_raises(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "filament-kit\nFK_STATE\n")
    _guard(tmp_path, "KEEP | a/one.txt | FK_STATE | 1 | K1 | kept", "COUNT | N1 |  | 5", "COUNT | N2 |  | 3",
           "COUNT | N4 |  | 0")
    assert _run(tmp_path, capsys, "--tighten") == (0, "")
    assert sorted(_counts(tmp_path)) == ["COUNT | N1 |  | 1", "COUNT | N2 |  | 0", "COUNT | N4 |  | 0"]
    _write(tmp_path, "a/two.txt", "filament-kit\n")  # a new hit: tighten does not raise, the check fails
    assert _run(tmp_path, capsys, "--tighten") == (0, "")
    assert "COUNT | N1 |  | 1" in _counts(tmp_path)
    assert _run(tmp_path, capsys)[0] == 1
    assert "KEEP | a/one.txt | FK_STATE | 1 | K1 | kept" in (tmp_path / "tests" / "old_names.txt").read_text(encoding="utf-8")


def test_baseline_writes_counts_and_fit_keep_sets_max(tmp_path, capsys):
    _write(tmp_path, "server/a.txt", "filament-kit\nFK_STATE\nfilament-kit\n")
    _write(tmp_path, "get.sh", "FK_X\n")
    _guard(tmp_path, "KEEP | server/a.txt | FK_STATE | 9 | K1 | kept", "OWNS | B0 | N1 | server/")
    assert _run(tmp_path, capsys, "--baseline") == (0, "")
    text = (tmp_path / "tests" / "old_names.txt").read_text(encoding="utf-8")
    assert "KEEP | server/a.txt | FK_STATE | 9 | K1 | kept" in text and "OWNS | B0 | N1 | server/" in text
    assert "COUNT | N1 | server/ | 2" in text and "COUNT | N4 | get.sh | 1" in text
    assert "COUNT | N1 | tools/ | 0" in text  # every baseline area is named, hits or not
    assert _run(tmp_path, capsys) == (0, "")
    assert _run(tmp_path, capsys, "--baseline", "--fit-keep") == (0, "")
    assert "KEEP | server/a.txt | FK_STATE | 1 | K1 | kept" in (tmp_path / "tests" / "old_names.txt").read_text(encoding="utf-8")
    assert _run(tmp_path, capsys) == (0, "")


# ---- the file list: git ls-files in a checkout, a walk otherwise ----
def test_untracked_files_are_not_scanned_in_a_checkout(tmp_path, capsys):
    _git(tmp_path, "init", "-q")
    _guard(tmp_path)
    _write(tmp_path, "a/tracked.txt", "x\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "one")
    _write(tmp_path, "a/untracked.txt", "filament-kit\n")
    assert _run(tmp_path, capsys) == (0, "")
    _git(tmp_path, "add", "-A")
    assert _run(tmp_path, capsys)[0] == 1


# ---- the gate ----
GATE_BASE = (  # the guard file every gate fixture starts from
    "COUNT | N1 | server/ | 1", "COUNT | N1 | server/tests/ | 1", "COUNT | N4 | server/ | 1",
    "OWNS | B0 | N1 | server/", "OWNS | C6 | N1 | server/tests/", "OWNS | W | N1 |", "OWNS | W | N4 |",
)


def _gate_repo(root: Path, *lines: str) -> None:
    """A git repo whose tag `base` holds the guard file with GATE_BASE plus lines and one open package B0."""
    _git(root, "init", "-q")
    _guard(root, *GATE_BASE, *lines)
    _wp(root, "B0", "STATE | open", "a")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "tag", "base")


def _gate_edit(root: Path, old: str, new: str) -> None:
    """Replace one line of the guard file and commit it on top of the base."""
    path = root / "tests" / "old_names.txt"
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
    _git(root, "commit", "-q", "-am", "edit")


def test_gate_accepts_an_owned_raise_on_its_branch(tmp_path, capsys):
    _gate_repo(tmp_path)
    _gate_edit(tmp_path, "COUNT | N1 | server/ | 1", "COUNT | N1 | server/ | 4")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0") == (0, "")


def test_gate_refuses_the_same_raise_on_another_branch(tmp_path, capsys):
    _gate_repo(tmp_path)
    _gate_edit(tmp_path, "COUNT | N1 | server/ | 1", "COUNT | N1 | server/ | 4")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x")
    assert code == 1 and "raised 1 -> 4" in out


def test_gate_takes_the_branch_from_git_when_not_given(tmp_path, capsys):
    _gate_repo(tmp_path)
    _git(tmp_path, "checkout", "-q", "-b", "rename/B0")
    _gate_edit(tmp_path, "COUNT | N1 | server/ | 1", "COUNT | N1 | server/ | 4")
    assert _run(tmp_path, capsys, "--gate", "base") == (0, "")
    _git(tmp_path, "checkout", "-q", "-b", "other")
    assert _run(tmp_path, capsys, "--gate", "base")[0] == 1


def test_gate_refuses_an_unowned_class_or_area(tmp_path, capsys):
    _gate_repo(tmp_path, "COUNT | N2 | server/ | 0", "COUNT | N1 | android/ | 0")
    _gate_edit(tmp_path, "COUNT | N2 | server/ | 0", "COUNT | N2 | server/ | 2")  # B0 does not own N2
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")
    assert code == 1 and "COUNT N2" in out
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _gate_edit(tmp_path, "COUNT | N1 | android/ | 0", "COUNT | N1 | android/ | 2")  # nobody owns android/
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")
    assert code == 1 and "COUNT N1 in 'android/'" in out


def test_gate_owner_is_chosen_by_the_longest_prefix(tmp_path, capsys):
    _gate_repo(tmp_path)
    _gate_edit(tmp_path, "COUNT | N1 | server/tests/ | 1", "COUNT | N1 | server/tests/ | 9")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")  # B0 owns server/, C6 server/tests/
    assert code == 1 and "server/tests/" in out
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/C6") == (0, "")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/W") == (0, "")  # an empty area is every area


def test_gate_lets_any_branch_lower_counts(tmp_path, capsys):
    _gate_repo(tmp_path)
    _gate_edit(tmp_path, "COUNT | N1 | server/ | 1", "COUNT | N1 | server/ | 0")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x") == (0, "")


def test_gate_refuses_new_keep_lines_off_branch_and_unknown_rows(tmp_path, capsys):
    _gate_repo(tmp_path, "COUNT | N1 | a/ | 0")
    path = tmp_path / "tests" / "old_names.txt"
    _write(tmp_path, "a/one.txt", "x\n")
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("KEEP | a/one.txt | x | 1 | K1 | new\n")
    _git(tmp_path, "commit", "-q", "-am", "keep")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x")[0] == 1
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0") == (0, "")
    _git(tmp_path, "reset", "-q", "--hard", "base")
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("KEEP | a/one.txt | x | 1 | K9 | cites a row that is nowhere\n")
    _git(tmp_path, "commit", "-q", "-am", "bad")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")[0] == 2  # the file itself is malformed
    _git(tmp_path, "reset", "-q", "--hard", "base")
    with path.open("a", encoding="utf-8", newline="\n") as handle:  # a row added by the branch itself is not an existing row
        handle.write("ROW | K9\nKEEP | a/one.txt | x | 1 | K9 | row added by the same branch\n")
    _git(tmp_path, "commit", "-q", "-am", "own row")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")
    assert code == 1 and "no ROW of base" in out


def test_gate_refuses_new_pending_for_a_merged_package_and_a_paths_change(tmp_path, capsys):
    _gate_repo(tmp_path, "PATHS | off")
    _gate_edit(tmp_path, "PATHS | off", "PATHS | on")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x")[0] == 1
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")[0] == 1  # only rename/W may flip PATHS
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/W") == (0, "")
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _write(tmp_path, "a/one.txt", "x\n")
    _wp(tmp_path, "C6", "STATE | merged", "a/one.txt")
    path = tmp_path / "tests" / "old_names.txt"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("PENDING | a/* | C6\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "pending")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")
    assert code == 1 and "not open" in out


def test_gate_passes_when_the_base_has_no_guard_file(tmp_path, capsys):
    _git(tmp_path, "init", "-q")
    _wp(tmp_path, "B0", "STATE | open", "a")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "tag", "base")
    _guard(tmp_path, *GATE_BASE)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "guard")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x")
    assert code == 0 and "bootstrap" in out


def test_gate_unknown_base_exits_2(tmp_path, capsys):
    _gate_repo(tmp_path)
    assert _run(tmp_path, capsys, "--gate", "no-such-rev", "--branch", "rename/B0")[0] == 2


def test_gate_reads_the_checked_commit_not_the_working_tree(tmp_path, capsys):
    _gate_repo(tmp_path)
    _gate_edit(tmp_path, "COUNT | N1 | server/ | 1", "COUNT | N1 | server/ | 4")
    _guard(tmp_path, *GATE_BASE)  # the working tree is back to the base; the commit is not
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x")[0] == 1
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "feature/x", "--rev", "WORKTREE") == (0, "")


def _gate_append(root: Path, *lines: str) -> None:
    """Append lines to the guard file and commit them on top of the base."""
    with (root / "tests" / "old_names.txt").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "append")


def test_gate_lets_only_a4_and_w_change_owns_and_row_lines(tmp_path, capsys):
    _gate_repo(tmp_path)
    _gate_append(tmp_path, "OWNS | X | N1 |")  # an every-area grant
    for branch in ("feature/x", "rename/B0"):
        code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", branch)
        assert code == 1 and "OWNS or ROW lines changed" in out
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/A4") == (0, "")
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _gate_append(tmp_path, "ROW | K9")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")
    assert code == 1 and "OWNS or ROW lines changed" in out
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/A4") == (0, "")
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _gate_edit(tmp_path, "OWNS | B0 | N1 | server/", "OWNS | B0 | N1 | srv/")  # W's prefix rewrite
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/W") == (0, "")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")[0] == 1


def test_gate_checks_class_and_area_of_a_raised_or_new_keep_line(tmp_path, capsys):
    _write(tmp_path, "server/tests/a.txt", "filament-kit\n")
    _write(tmp_path, "server/tests/b.txt", "filament-kit\n")
    _gate_repo(tmp_path, "OWNS | E1 | N2 | server/", "KEEP | server/tests/a.txt | filament-kit | 1 | K1 | data")
    _gate_edit(tmp_path, "filament-kit | 1 | K1", "filament-kit | 2 | K1")  # a raised max is a changed line
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/E1")  # E1 owns N2, the line takes N1
    assert code == 1 and "takes N1 in 'server/tests/'" in out and "package E1 does not own it" in out
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/C6") == (0, "")  # C6 owns N1 there
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _gate_append(tmp_path, "KEEP | server/tests/b.txt | filament-kit | 1 | K1 | data")  # a new line
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/E1")[0] == 1
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/C6") == (0, "")
    _git(tmp_path, "reset", "-q", "--hard", "base")
def test_gate_lets_any_branch_lower_a_keep_max_but_not_raise_it(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "x\n")
    _gate_repo(tmp_path, "COUNT | N1 | a/ | 0", "KEEP | a/one.txt | x | 2 | K1 | data")
    _gate_edit(tmp_path, "x | 2 | K1", "x | 1 | K1")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "main") == (0, "")
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _gate_edit(tmp_path, "x | 2 | K1", "x | 3 | K1")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "main")
    assert code == 1 and "may only lower counts" in out


def test_gate_lets_a4_and_w_fix_keep_lines_without_an_owns_line(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "filament-kit xx\n")
    _gate_repo(tmp_path, "COUNT | N1 | a/ | 0", "KEEP | a/one.txt | x | 1 | K1 | old")
    _gate_edit(tmp_path, "KEEP | a/one.txt | x | 1 | K1 | old", "KEEP | a/one.txt | xx | 1 | K1 | corrected")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/A4") == (0, "")
    assert _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/W") == (0, "")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/B0")  # B0 owns nothing in a/
    assert code == 1 and "does not own it" in out


def test_gate_still_needs_a_row_and_a_match_from_a4(tmp_path, capsys):
    _write(tmp_path, "a/one.txt", "xx\n")
    _gate_repo(tmp_path, "COUNT | N1 | a/ | 0")
    _gate_append(tmp_path, "ROW | K9", "KEEP | a/one.txt | xx | 1 | K9 | a row the base does not have")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/A4")
    assert code == 1 and "no ROW of base" in out
    _git(tmp_path, "reset", "-q", "--hard", "base")
    _gate_append(tmp_path, "KEEP | a/one.txt | nomatch | 1 | K1 | matches nothing")
    code, out = _run(tmp_path, capsys, "--gate", "base", "--branch", "rename/A4")
    assert code == 1 and "matches nothing" in out
