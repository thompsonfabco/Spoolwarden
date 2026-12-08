"""Fixture tests for tools/rename/move_package.py and tools/rename/port_branch.py (the W package move).

Each test builds a small git repository in a temporary folder (a fake server package, an Android set, an allow-list, a
guard file, copies of the guard and release-signing tools) and runs the scripts on it."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent  # repository root
RENAME_DIR = REPO_ROOT / "tools" / "rename"  # folder holding the two scripts
MOVE_SCRIPT = RENAME_DIR / "move_package.py"  # the W script
PORT_SCRIPT = RENAME_DIR / "port_branch.py"  # the branch-porting script
if str(RENAME_DIR) not in sys.path:
    sys.path.insert(0, str(RENAME_DIR))

import move_package as mp  # noqa: E402  # in-process runs (cleanup tests)

OLD = "filament_kit"  # the old package name as the fixture spells it
OLD_AND = "filamentkit"  # the old Android package leaf
OLD_DOT = mp.ANDROID_OLD_DOTTED  # the old Android package, dotted
NEW_DOT = mp.ANDROID_NEW_DOTTED  # the new Android package, dotted
OLD_SL = mp.ANDROID_OLD_PATH  # the old Android package as a path
NEW_SL = mp.ANDROID_NEW_PATH  # the new Android package as a path
OLD_FLAT = mp.ANDROID_OLD_FLAT  # the old Android package in an allow-list file name
NEW_FLAT = mp.ANDROID_NEW_FLAT  # the new Android package in an allow-list file name
ANDROID_MAIN = f"android/app/src/main/java/{OLD_SL}"  # fixture main source folder
MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <application android:label="x">
        <activity
            android:name=".MainActivity"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <data android:scheme="spoolwarden" android:host="spools" />
            </intent-filter>
        </activity>
    </application>
</manifest>
"""  # a manifest with the launcher filter on MainActivity
GUARD = f"""# fixture guard file
ROW | K1
ROW | K13
ROW | K20
ROW | {mp.ALIAS_ROW}
PATHS | off
KEEP | server/pyproject.toml | ^filament-kit =  | 1 | K20 | console script
KEEP | android/app/build.gradle.kts | applicationId = "{re.escape(OLD_DOT)}" | 1 | K1 | app identity
KEEP | server/{OLD}/helper/tx.py | "{OLD}\\.helper" | 1 | K13 | stored audit event ids
OWNS | W | N1 |
COUNT | N1 | server/{OLD}/ | 99
COUNT | N1 |  | 99
"""  # a guard file with a K1 and a K13 line
RELEASE_PY = f'"""release (see {OLD}.updates)."""\nPUBKEY = ""\n'  # fixture release.py, embedded in get.sh
GET_SH = "#!/bin/sh\ncat > \"$tmp/fk_release.py\" <<'FK_RELEASE_PY'\n" + RELEASE_PY + "FK_RELEASE_PY\necho done\n"  # get.sh carrying release.py
FILES = {  # fixture path -> text
    "server/pyproject.toml": (f'[project]\nname = "filament-kit"\ndynamic = ["version"]\n\n[project.scripts]\nspoolwarden = "{OLD}.cli:main"\n'
                              f'filament-kit = "{OLD}.cli:main"\n\n[tool.setuptools.package-data]\n{OLD} = ["x"]\n'),
    "tools/make_release.sh": f"# the dist: filament-kit / {OLD} until the package move\nOLD_PKG={OLD}\nls server/{OLD}/x\n",
    "install/install.sh": (f"SAVED=$(python -c \"\nfrom {OLD} import config\n\")\nfor d in \"$VENV\"/lib/site-packages/{OLD}/library_data; do :; done\n"
                           f"python -I -c 'from {OLD} import modules'\npython -I -m {OLD}.firstrun\n"),
    "install/uninstall.sh": f"    from {OLD}.enterprise.store import remote as store_remote\n",
    f"server/{OLD}/__init__.py": '__version__ = "1"\n',
    f"server/{OLD}/__main__.py": f'"""Run: python -m {OLD}"""\n',
    f"server/{OLD}/mod.py": (f'import logging\nfrom {OLD} import config\nimport {OLD}.util\nLIMIT = 5\n'
                             f'log = logging.getLogger("{OLD}.mod")\nNAME = "{OLD}.alerts"\nWHEEL = "{OLD}-1-py3-none-any.whl"\n'
                             f'SCHEMA = "{OLD}/enterprise/store/schema.xml"\n'),
    f"server/{OLD}/config.py": "X = 1\n",
    f"server/{OLD}/util.py": "Y = 2\n",
    f"server/{OLD}/helper/tx.py": f'from {OLD} import config\nEVENT = {{"id": "{OLD}.helper"}}\n',
    f"server/{OLD}/release.py": RELEASE_PY,
    "server/tests/test_mod.py": f'def test_x(monkeypatch):\n    monkeypatch.setattr("{OLD}.mod.LIMIT", 1)\n    # python -m {OLD}.firstrun\n',
    "get.sh": GET_SH,
    "android/app/build.gradle.kts": (f'android {{\n    namespace = "{OLD_DOT}"\n    defaultConfig {{\n'
                                     f'        applicationId = "{OLD_DOT}"\n    }}\n}}\n'),
    "android/app/proguard-rules.pro": f"-keep class {OLD_DOT}.** {{ *; }}\n",
    "android/app/src/main/AndroidManifest.xml": MANIFEST,
    "android/app/src/main/res/values/strings.xml": "<resources/>\n",
    f"{ANDROID_MAIN}/MainActivity.kt": f"package {OLD_DOT}\n\nimport {OLD_DOT}.net.Api\n",
    f"{ANDROID_MAIN}/net/Api.kt": f"package {OLD_DOT}.net\n",
    f"android/app/src/test/java/{OLD_SL}/SmokeTest.kt": (
        f'package {OLD_DOT}\n\nclass SmokeTest {{ val id = assertEquals("{OLD_DOT}", BuildConfig.APPLICATION_ID) }}\n'),
    f"android/app/src/androidTest/java/{OLD_SL}/EndToEndTest.kt": f"package {OLD_DOT}\n",
    f"android/app/src/debug/java/{OLD_SL}/DebugTools.kt": f"package {OLD_DOT}\n",
    f"android/app/src/release/java/{OLD_SL}/ReleaseTools.kt": f"package {OLD_DOT}\n",
    f"tests/allowlists/strings/server__{OLD}__mod.py.txt": (f'server/{OLD}/mod.py | "{OLD}.mod" | a logger name\n'
                                                           f'server/{OLD}/mod.py | "{OLD}.alerts" | a logger name\n'),
    f"tests/allowlists/strings/android__app__src__main__java__{OLD_FLAT}__MainActivity.kt.txt": (
        f"{ANDROID_MAIN}/MainActivity.kt | Hello | a greeting\n"),
    "tests/allowlists/strings/README.md": "The format.\n",
    "tests/absent_references_exceptions.txt": (f"server/tests/test_mod.py | x | 1 | a reason\n"
                                               f"{ANDROID_MAIN}/MainActivity.kt | y | 1 | a reason\n"),
    "tests/old_names.txt": GUARD,
    "server/tests/test_readme.py": f'ALLOWED_REPO_PATHS = ("a", "{OLD_DOT}", "{OLD_SL}",\n                      "b")\n',
}  # the fixture repository's files
TOOL_COPIES = ("tools/check_old_names.py", "tools/sign_release.py")  # real tools copied into the fixture


def sh(cwd: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run a command in `cwd`, text output, no check."""
    return subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=env)


def git(cwd: Path, *args: str) -> str:
    """Run git in `cwd`, failing the test on a non-zero exit; return stdout."""
    done = sh(cwd, "git", *args)
    assert done.returncode == 0, done.stderr
    return done.stdout


def make_repo(path: Path, extra: dict[str, str] | None = None) -> Path:
    """Build the fixture repository in `path` and commit it on `main`."""
    path.mkdir(parents=True)
    files = {**FILES, **(extra or {})}
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    for name in TOOL_COPIES:
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / name, path / name)
    git(path, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@localhost"), ("core.autocrlf", "false"), ("commit.gpgsign", "false")):
        git(path, "config", key, value)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "fixture")
    return path


def snapshot(path: Path) -> dict[str, str]:
    """File path -> digest of every file outside .git."""
    out = {}
    for item in sorted(path.rglob("*")):
        if item.is_file() and ".git" not in item.relative_to(path).parts:
            out[item.relative_to(path).as_posix()] = hashlib.sha256(item.read_bytes()).hexdigest()
    return out


def move(repo: Path, *flags: str) -> subprocess.CompletedProcess:
    """Run the W script on `repo`."""
    return sh(repo, sys.executable, str(MOVE_SCRIPT), "--root", str(repo), *flags)


def read(repo: Path, name: str) -> str:
    """A fixture file's text."""
    return (repo / name).read_text(encoding="utf-8")


def test_dry_run_changes_nothing(tmp_path):
    repo = make_repo(tmp_path / "repo")
    before = snapshot(repo)
    done = move(repo, "--dry-run", "--keep-diff")
    assert done.returncode == 0, done.stdout + done.stderr
    assert snapshot(repo) == before and git(repo, "status", "--porcelain") == ""
    folder = Path(re.search(r"diff and summary in (.+?)(?: \(|$)", done.stdout, re.M).group(1))
    try:
        diff = (folder / "w-move.diff").read_text(encoding="utf-8")
        assert "server/spoolwarden/mod.py" in diff
        assert "files moved" in (folder / "summary.txt").read_text(encoding="utf-8")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_dry_run_without_keep_diff_removes_its_folder(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = {**os.environ, "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch)}
    done = sh(repo, sys.executable, str(MOVE_SCRIPT), "--root", str(repo), "--dry-run", env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "files moved" in done.stdout and list(scratch.iterdir()) == []


def test_run_moves_and_rewrites(tmp_path):
    repo = make_repo(tmp_path / "repo")
    done = move(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert git(repo, "ls-files", f"server/{OLD}") == "" and (repo / "server/spoolwarden/mod.py").is_file()
    mod = read(repo, "server/spoolwarden/mod.py")
    assert "from spoolwarden import config" in mod and "import spoolwarden.util" in mod and 'getLogger("spoolwarden.mod")' in mod
    assert f'"{OLD}-1-py3-none-any.whl"' in mod and f'"{OLD}/enterprise/store/schema.xml"' in mod  # wheel name and stub schema stay
    assert "spoolwarden.mod.LIMIT" in read(repo, "server/tests/test_mod.py") and "-m spoolwarden.firstrun" in read(repo, "server/tests/test_mod.py")
    assert "[project.scripts]" not in read(repo, "server/pyproject.toml")  # the stub dist owns the scripts
    for source_set in ("main", "test", "androidTest", "debug", "release"):
        assert (repo / f"android/app/src/{source_set}/java/{NEW_SL}").is_dir()
        assert not (repo / f"android/app/src/{source_set}/java/{OLD_SL}").exists()
    assert f"package {NEW_DOT}\n" in read(repo, f"android/app/src/main/java/{NEW_SL}/MainActivity.kt")
    assert f'namespace = "{NEW_DOT}"' in read(repo, "android/app/build.gradle.kts")
    assert f'applicationId = "{OLD_DOT}"' in read(repo, "android/app/build.gradle.kts")
    assert f'"{OLD_DOT}", BuildConfig.APPLICATION_ID' in read(repo, f"android/app/src/test/java/{NEW_SL}/SmokeTest.kt")
    assert f"{NEW_DOT}.**" in read(repo, "android/app/proguard-rules.pro")
    manifest = read(repo, "android/app/src/main/AndroidManifest.xml")
    alias = manifest[manifest.index("<activity-alias"):]
    assert f'android:name="{OLD_DOT}.MainActivity"' in alias and "intent.category.LAUNCHER" in alias
    assert "intent.category.LAUNCHER" not in manifest[:manifest.index("<activity-alias")] and 'android:scheme="spoolwarden"' in manifest
    assert "(see spoolwarden.updates)" in read(repo, "get.sh")  # sync-get carried the rewritten release.py
    allow = repo / "tests/allowlists/strings"
    assert (allow / "server__spoolwarden__mod.py.txt").is_file() and not (allow / f"server__{OLD}__mod.py.txt").exists()
    assert (allow / f"android__app__src__main__java__{NEW_FLAT}__MainActivity.kt.txt").is_file()
    lines = read(repo, "tests/allowlists/strings/server__spoolwarden__mod.py.txt").splitlines()
    assert lines == sorted(lines) and all(line.startswith("server/spoolwarden/mod.py") for line in lines)
    assert "server/tests/test_mod.py" in read(repo, "tests/absent_references_exceptions.txt")
    guard = read(repo, "tests/old_names.txt")
    assert "PATHS | on" in guard and f"KEEP | server/spoolwarden/helper/tx.py | " in guard and "COUNT | N1 | server/spoolwarden/ |" in guard
    assert f'"{OLD}\\.helper"' in guard  # the K13 regex is not a path and stays


def test_readme_test_allows_the_new_package_literals(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    text = read(repo, "server/tests/test_readme.py")
    assert f'"{OLD_DOT}", "{OLD_SL}", "{NEW_DOT}", "{NEW_SL}",' in text
    assert text.count(NEW_DOT) == 1  # a second run adds nothing (test_a_second_run_is_a_no_op)


def test_the_program_dist_is_renamed_and_loses_its_scripts(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    text = read(repo, "server/pyproject.toml")
    assert 'name = "spoolwarden"' in text and "[project.scripts]" not in text and "filament-kit =" not in text
    assert "[tool.setuptools.package-data]" in text and "\n\n\n" not in text
    assert "K20 | console script" not in read(repo, "tests/old_names.txt")


def test_make_release_keeps_the_stub_package_name(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    text = read(repo, "tools/make_release.sh")
    assert f"OLD_PKG={OLD}\n" in text and f"/ {OLD} until the package move" in text and "ls server/spoolwarden/x" in text


def test_code_that_runs_before_pip_tries_the_new_name_and_falls_back_to_the_old(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    text = read(repo, "install/install.sh")
    assert f"\ntry:\n    from spoolwarden import config\nexcept ImportError:\n    from {OLD} import config\n" in text
    assert f"site-packages/{OLD}/library_data" in text  # looks into the old venv, before the new wheels are in
    assert "from spoolwarden import modules" in text and "-m spoolwarden.firstrun" in text  # after pip
    assert ("    try:\n        from spoolwarden.enterprise.store import remote as store_remote\n    except ImportError:\n"
            f"        from {OLD}.enterprise.store import remote as store_remote\n") in read(repo, "install/uninstall.sh")
    git(repo, "add", "-A")
    before = snapshot(repo)
    assert move(repo).returncode == 0 and snapshot(repo) == before  # a second run wraps nothing again


def test_the_real_tree_path_of_the_stub_dist_test_moves_but_its_stub_arguments_stay(tmp_path):
    test = (f'"""Until the package move the program is still `{OLD}`."""\n'
            f'REAL_PKG = ROOT / "server" / "{OLD}"\n'
            f'files = gen.build_files(REAL_PKG, "{OLD}", "spoolwarden", "enterprise/store/schema.xml")\n'
            f'assert files["{OLD}/enterprise/store/schema.xml"]\n')
    repo = make_repo(tmp_path / "repo", {"server/tests/test_stub_dist.py": test})
    assert move(repo).returncode == 0
    text = read(repo, "server/tests/test_stub_dist.py")
    assert 'REAL_PKG = ROOT / "server" / "spoolwarden"' in text
    assert f'build_files(REAL_PKG, "{OLD}", "spoolwarden", "enterprise/store/schema.xml")' in text
    assert f'files["{OLD}/enterprise/store/schema.xml"]' in text and f"is still `{OLD}`" in text


def test_the_alias_gets_one_guard_line(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    guard = read(repo, "tests/old_names.txt")
    assert guard.count(f"| {mp.ALIAS_ROW} | never") == 1 and f"AndroidManifest.xml | {OLD_DOT}.MainActivity" in guard


def test_missing_ownership_lists_are_created_once(tmp_path):
    repo = make_repo(tmp_path / "repo", {"pc-sync/fksync/a.py": "x = 1\n"})
    done = move(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert read(repo, "tests/rename_wp/C6.files").startswith("STATE | open\n#")
    assert "PENDING | pc-sync/fksync/** | C6" in read(repo, "tests/old_names.txt")
    before = snapshot(repo)
    assert move(repo).returncode == 0 and snapshot(repo) == before


CMD_TEST_FIXTURE = (  # the console-script test as the repository has it before the move
    'import re\n\n\ndef test_the_python_package_has_both_console_scripts():\n    text = _text("server/pyproject.toml")\n'
    f"    assert re.search(r'^spoolwarden = \"{OLD}\\.cli:main\"', text, re.M)\n"
    f"    assert re.search(r'^filament-kit = \"{OLD}\\.cli:main\"', text, re.M)\n\n\ndef test_other():\n    from {OLD} import apply\n")


def test_the_console_script_test_is_rewritten_once(tmp_path):
    repo = make_repo(tmp_path / "repo", {"server/tests/test_spoolwarden_command.py": CMD_TEST_FIXTURE})
    done = move(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    text = read(repo, "server/tests/test_spoolwarden_command.py")
    assert '"[project.scripts]" not in text' in text and 'OLD_DIST=filament-kit" in release' in text
    assert "--script \"$OLD_DIST=$pkg.cli:main\"" in text and "from spoolwarden import apply" in text
    assert "spoolwarden = \"" not in text
    before = snapshot(repo)
    assert move(repo).returncode == 0 and snapshot(repo) == before


def test_a_missing_console_script_test_body_is_a_problem(tmp_path):
    repo = make_repo(tmp_path / "repo", {"server/tests/test_spoolwarden_command.py": "def test_other():\n    pass\n"})
    before = snapshot(repo)
    done = move(repo)
    assert done.returncode == 2 and "console-script test body" in done.stderr
    assert snapshot(repo) == before


def test_k13_event_id_is_kept(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    tx = read(repo, "server/spoolwarden/helper/tx.py")
    assert f'"id": "{OLD}.helper"' in tx and "from spoolwarden import config" in tx


def test_a_second_run_is_a_no_op(tmp_path):
    repo = make_repo(tmp_path / "repo")
    assert move(repo).returncode == 0
    git(repo, "add", "-A")
    before, staged = snapshot(repo), git(repo, "diff", "--cached", "--stat")
    done = move(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "files moved: 0" in done.stdout and "files rewritten: 0" in done.stdout
    assert snapshot(repo) == before and git(repo, "diff", "--stat") == "" and git(repo, "diff", "--cached", "--stat") == staged


@pytest.mark.parametrize("extra", ["server/extras/thing.py", "android/app/src/staging/java/Thing.kt",
                                   "android/app/src/main/kotlin/Thing.kt", "android/app/src/main/java/org/other/Thing.kt"])
def test_an_unknown_directory_fails_before_writing(tmp_path, extra):
    repo = make_repo(tmp_path / "repo", {extra: "x\n"})
    before = snapshot(repo)
    done = move(repo)
    assert done.returncode == 2 and extra in done.stderr
    assert snapshot(repo) == before and git(repo, "status", "--porcelain") == ""


def test_an_uncovered_old_path_fails(tmp_path):
    repo = make_repo(tmp_path / "repo", {f"docs/{OLD.replace('_', '-')}-notes.md": "notes\n"})
    done = move(repo)
    assert done.returncode == 1
    assert f"path docs/{OLD.replace('_', '-')}-notes.md" in done.stdout


@pytest.mark.parametrize("failure", [RuntimeError("boom"), SystemExit(143)])
def test_cleanup_happens_on_an_exception_or_a_signal(tmp_path, monkeypatch, failure):
    repo = make_repo(tmp_path / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    def explode(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(mp, "write_contents", explode)
    with pytest.raises(type(failure)):
        mp.main(["--root", str(repo), "--dry-run", "--keep-diff"])
    assert list(scratch.iterdir()) == []
    assert git(repo, "status", "--porcelain") == ""


def commit_all(repo: Path, message: str) -> None:
    """Stage and commit everything in `repo`."""
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def make_feature_and_w_commit(repo: Path, conflict: bool) -> None:
    """A branch `feature` with a one-line change made before the move, and the W commit on main."""
    git(repo, "checkout", "-q", "-b", "feature")
    path = repo / f"server/{OLD}/mod.py"
    path.write_text(path.read_text(encoding="utf-8").replace("LIMIT = 5", "LIMIT = 6"), encoding="utf-8")
    commit_all(repo, "feature: raise the limit")
    git(repo, "checkout", "-q", "main")
    assert move(repo).returncode == 0
    commit_all(repo, "refactor: move the package")
    if conflict:
        moved = repo / "server/spoolwarden/mod.py"
        moved.write_text(moved.read_text(encoding="utf-8").replace("LIMIT = 5", "LIMIT = 7"), encoding="utf-8")
        commit_all(repo, "fix: a different limit")


def run_port(repo: Path, scratch: Path) -> subprocess.CompletedProcess:
    """Run port_branch.py for `feature` with its temporary folders under `scratch`."""
    env = {**os.environ, "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch)}
    return sh(repo, sys.executable, str(PORT_SCRIPT), "feature", "--repo", str(repo), env=env)


def test_port_branch_carries_a_one_line_change_across_the_move(tmp_path):
    repo = make_repo(tmp_path / "repo")
    make_feature_and_w_commit(repo, conflict=False)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    done = run_port(repo, scratch)
    assert done.returncode == 0, done.stdout + done.stderr
    ported = git(repo, "show", "feature-ported:server/spoolwarden/mod.py")
    assert "LIMIT = 6" in ported and "from spoolwarden import config" in ported
    assert git(repo, "diff", "--stat", "main", "feature-ported").count("|") == 1  # only the one file differs from the W commit
    assert len(git(repo, "worktree", "list").strip().splitlines()) == 1
    assert sorted(git(repo, "branch", "--format=%(refname:short)").split()) == ["feature", "feature-ported", "main"]
    assert list(scratch.iterdir()) == []


def test_port_branch_cleans_up_after_a_conflict(tmp_path):
    repo = make_repo(tmp_path / "repo")
    make_feature_and_w_commit(repo, conflict=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    done = run_port(repo, scratch)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "server/spoolwarden/mod.py" in done.stdout
    assert len(git(repo, "worktree", "list").strip().splitlines()) == 1
    assert sorted(git(repo, "branch", "--format=%(refname:short)").split()) == ["feature", "main"]
    assert list(scratch.iterdir()) == []


def dead_pid() -> int:
    """The id of a process that has ended."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def make_run_folder(parent: Path, name: str, pid: int | None) -> Path:
    """A fake run folder under `parent`, with a pid file when `pid` is given."""
    folder = parent / name
    folder.mkdir()
    (folder / "leftover.txt").write_text("x", encoding="utf-8")
    if pid is not None:
        (folder / "pid").write_text(str(pid), encoding="ascii")
    return folder


def scratch_env(scratch: Path) -> dict:
    """An environment whose temporary folder is `scratch`."""
    return {**os.environ, "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch)}


def test_a_run_removes_stale_folders_of_its_own_prefix_only(tmp_path):
    repo = make_repo(tmp_path / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    stale = make_run_folder(scratch, "w-move-stale", dead_pid())
    live = make_run_folder(scratch, "w-move-live", os.getpid())
    no_pid = make_run_folder(scratch, "w-move-nopid", None)
    other_prefix = make_run_folder(scratch, "w-port-stale", dead_pid())
    unrelated = make_run_folder(scratch, "other-stale", dead_pid())
    done = sh(repo, sys.executable, str(MOVE_SCRIPT), "--root", str(repo), "--dry-run", env=scratch_env(scratch))
    assert done.returncode == 0, done.stdout + done.stderr
    assert not stale.exists()
    assert live.exists() and no_pid.exists() and other_prefix.exists() and unrelated.exists()


def test_a_port_removes_stale_port_folders_only(tmp_path):
    repo = make_repo(tmp_path / "repo")
    make_feature_and_w_commit(repo, conflict=False)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    stale = make_run_folder(scratch, "w-port-stale", dead_pid())
    live = make_run_folder(scratch, "w-port-live", os.getpid())
    move_folder = make_run_folder(scratch, "w-move-stale", dead_pid())
    assert run_port(repo, scratch).returncode == 0
    assert not stale.exists() and live.exists() and move_folder.exists()


def commit_feature_edit(repo: Path, edit) -> None:
    """On a new branch `feature` apply `edit(repo)`, commit, and go back to main."""
    git(repo, "checkout", "-q", "-b", "feature")
    edit(repo)
    commit_all(repo, "feature: change the guard")
    git(repo, "checkout", "-q", "main")


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf-guard", "crlf-guard"])
def test_port_branch_carries_guard_line_changes(tmp_path, eol):
    repo = make_repo(tmp_path / "repo")

    def edit(path: Path) -> None:
        guard = path / "tests/old_names.txt"
        text = guard.read_bytes().decode("utf-8")
        text = text.replace("COUNT | N1 |  | 99", "COUNT | N1 |  | 120")
        text = text.replace(f'KEEP | android/app/build.gradle.kts | applicationId = "{re.escape(OLD_DOT)}" | 1 | K1 | app identity\n', "")
        text = text.replace("OWNS | W | N1 |", f'KEEP | server/{OLD}/helper/tx.py | "{OLD}\\.helper" | 2 | K13 | a second id\nOWNS | W | N1 |')
        guard.write_bytes(text.replace("\n", eol).encode("utf-8"))  # the branch's guard file has its own line endings
        (path / f"server/{OLD}/util.py").write_text("Y = 3\n", encoding="utf-8")

    commit_feature_edit(repo, edit)
    assert move(repo).returncode == 0
    commit_all(repo, "refactor: move the package")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    done = run_port(repo, scratch)
    assert done.returncode == 0, done.stdout + done.stderr
    guard = git(repo, "show", "feature-ported:tests/old_names.txt")
    assert f'KEEP | server/spoolwarden/helper/tx.py | "{OLD}\\.helper" | 2 | K13 | a second id' in guard
    assert "K1 | app identity" not in guard and "COUNT | N1 |  | 120" not in guard
    assert guard.count("PATHS |") == 1  # only the changed lines are carried, not the whole file
    assert "Y = 3" in git(repo, "show", "feature-ported:server/spoolwarden/util.py")
    assert "replace the branch: git branch -f feature feature-ported" in done.stdout
    assert list(scratch.iterdir()) == [] and len(git(repo, "worktree", "list").strip().splitlines()) == 1


def test_carrying_guard_lines_keeps_the_line_endings_of_the_file():
    import port_branch as pb
    text = "# guard\r\nROW | K1\r\nPATHS | on\r\nKEEP | a | b | 1 | K1 | x\r\nKEEP | e | f | 1 | K1 | z\r\nCOUNT | N1 |  | 99\r\n"
    out = pb.carry_guard_lines(text, ["KEEP | a | b | 1 | K1 | x"], ["KEEP | c | d | 1 | K1 | y"])
    assert out == "# guard\r\nROW | K1\r\nPATHS | on\r\nKEEP | e | f | 1 | K1 | z\r\nKEEP | c | d | 1 | K1 | y\r\nCOUNT | N1 |  | 99\r\n"
    assert pb.carry_guard_lines(text.replace("\r\n", "\n"), [], ["KEEP | c | d | 1 | K1 | y"]).count("\r") == 0


def test_port_branch_reports_a_change_to_the_guard_tool(tmp_path):
    repo = make_repo(tmp_path / "repo")
    commit_feature_edit(repo, lambda path: (path / "tools/check_old_names.py").write_text(
        (path / "tools/check_old_names.py").read_text(encoding="utf-8") + "\n# a change\n", encoding="utf-8"))
    assert move(repo).returncode == 0
    commit_all(repo, "refactor: move the package")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    done = run_port(repo, scratch)
    assert done.returncode == 1 and "the lead ports it by hand" in done.stdout
    assert sorted(git(repo, "branch", "--format=%(refname:short)").split()) == ["feature", "main"]
    assert list(scratch.iterdir()) == [] and len(git(repo, "worktree", "list").strip().splitlines()) == 1


def test_port_branch_says_so_when_the_branch_is_missing(tmp_path):
    repo = make_repo(tmp_path / "repo")
    done = sh(repo, sys.executable, str(PORT_SCRIPT), "no-such-branch", "--repo", str(repo))
    assert done.returncode == 2 and "no such branch or commit: no-such-branch" in done.stderr


def test_the_real_run_sets_the_package_lists_to_merged(tmp_path):
    lists = {f"tests/rename_wp/{wp}.files": f"STATE | open\nserver/{OLD}/mod.py\n" for wp in ("A2", "B1", "B6")}
    repo = make_repo(tmp_path / "repo", {**lists, "tests/rename_wp/C9.files": "STATE | open\nx\n"})
    done = move(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "ownership lists set to merged: A2, B1, B6" in done.stdout
    for wp in ("A2", "B1", "B6"):
        assert read(repo, f"tests/rename_wp/{wp}.files") == f"STATE | merged\nserver/{OLD}/mod.py\n"  # paths stay as frozen
    assert read(repo, "tests/rename_wp/C9.files").startswith("STATE | open")
    before = snapshot(repo)
    again = move(repo)
    assert again.returncode == 0 and snapshot(repo) == before and "none (already merged" in again.stdout


def test_a_pending_line_for_a_merged_package_is_reported(tmp_path):
    repo = make_repo(tmp_path / "repo", {"pc-sync/fksync/a.py": "x = 1\n", "tests/rename_wp/B1.files": "STATE | open\na\n",
                                         "tests/old_names.txt": GUARD + "PENDING | pc-sync/fksync/** | B1\n"})
    done = move(repo)
    assert done.returncode == 1 and "names package B1, which is set to merged" in done.stdout


def test_a_failed_real_run_says_how_to_recover_and_a_dry_run_does_not(tmp_path):
    repo = make_repo(tmp_path / "repo", {f"docs/{OLD.replace('_', '-')}-notes.md": "notes\n"})
    done = move(repo)
    assert done.returncode == 1 and "git reset --hard && git clean -fd" in done.stdout
    fresh = make_repo(tmp_path / "fresh", {f"docs/{OLD.replace('_', '-')}-notes.md": "notes\n"})
    assert "git reset --hard" not in move(fresh, "--dry-run").stdout
    assert "git reset --hard && git clean -fd" in sh(repo, sys.executable, str(MOVE_SCRIPT), "--help").stdout
