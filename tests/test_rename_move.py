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
ANDROID_MAIN = f"android/app/src/main/java/com/thompsonfabco/{OLD_AND}"  # fixture main source folder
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
PATHS | off
KEEP | android/app/build.gradle.kts | applicationId = "com\\.thompsonfabco\\.{OLD_AND}" | 1 | K1 | app identity
KEEP | server/{OLD}/helper/tx.py | "{OLD}\\.helper" | 1 | K13 | stored audit event ids
OWNS | W | N1 |
COUNT | N1 | server/{OLD}/ | 99
COUNT | N1 |  | 99
"""  # a guard file with a K1 and a K13 line
RELEASE_PY = f'"""release (see {OLD}.updates)."""\nPUBKEY = ""\n'  # fixture release.py, embedded in get.sh
GET_SH = "#!/bin/sh\ncat > \"$tmp/fk_release.py\" <<'FK_RELEASE_PY'\n" + RELEASE_PY + "FK_RELEASE_PY\necho done\n"  # get.sh carrying release.py
FILES = {  # fixture path -> text
    "server/pyproject.toml": f'[tool.setuptools.package-data]\n{OLD} = ["x"]\nspoolwarden = "{OLD}.cli:main"\n',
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
    "android/app/build.gradle.kts": (f'android {{\n    namespace = "com.thompsonfabco.{OLD_AND}"\n    defaultConfig {{\n'
                                     f'        applicationId = "com.thompsonfabco.{OLD_AND}"\n    }}\n}}\n'),
    "android/app/proguard-rules.pro": f"-keep class com.thompsonfabco.{OLD_AND}.** {{ *; }}\n",
    "android/app/src/main/AndroidManifest.xml": MANIFEST,
    "android/app/src/main/res/values/strings.xml": "<resources/>\n",
    f"{ANDROID_MAIN}/MainActivity.kt": f"package com.thompsonfabco.{OLD_AND}\n\nimport com.thompsonfabco.{OLD_AND}.net.Api\n",
    f"{ANDROID_MAIN}/net/Api.kt": f"package com.thompsonfabco.{OLD_AND}.net\n",
    f"android/app/src/test/java/com/thompsonfabco/{OLD_AND}/SmokeTest.kt": (
        f'package com.thompsonfabco.{OLD_AND}\n\nclass SmokeTest {{ val id = assertEquals("com.thompsonfabco.{OLD_AND}", BuildConfig.APPLICATION_ID) }}\n'),
    f"android/app/src/androidTest/java/com/thompsonfabco/{OLD_AND}/EndToEndTest.kt": f"package com.thompsonfabco.{OLD_AND}\n",
    f"android/app/src/debug/java/com/thompsonfabco/{OLD_AND}/DebugTools.kt": f"package com.thompsonfabco.{OLD_AND}\n",
    f"android/app/src/release/java/com/thompsonfabco/{OLD_AND}/ReleaseTools.kt": f"package com.thompsonfabco.{OLD_AND}\n",
    f"tests/allowlists/strings/server__{OLD}__mod.py.txt": (f'server/{OLD}/mod.py | "{OLD}.mod" | a logger name\n'
                                                           f'server/{OLD}/mod.py | "{OLD}.alerts" | a logger name\n'),
    f"tests/allowlists/strings/android__app__src__main__java__com__thompsonfabco__{OLD_AND}__MainActivity.kt.txt": (
        f"{ANDROID_MAIN}/MainActivity.kt | Hello | a greeting\n"),
    "tests/allowlists/strings/README.md": "The format.\n",
    "tests/absent_references_exceptions.txt": (f"server/tests/test_mod.py | x | 1 | a reason\n"
                                               f"{ANDROID_MAIN}/MainActivity.kt | y | 1 | a reason\n"),
    "tests/old_names.txt": GUARD,
    "server/tests/test_readme.py": f'ALLOWED_REPO_PATHS = ("a", "com.thompsonfabco.{OLD_AND}", "com/thompsonfabco/{OLD_AND}",\n                      "b")\n',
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
    assert 'spoolwarden = "spoolwarden.cli:main"' in read(repo, "server/pyproject.toml")
    for source_set in ("main", "test", "androidTest", "debug", "release"):
        assert (repo / f"android/app/src/{source_set}/java/com/thompsonfabco/spoolwarden").is_dir()
        assert not (repo / f"android/app/src/{source_set}/java/com/thompsonfabco/{OLD_AND}").exists()
    assert "package com.thompsonfabco.spoolwarden\n" in read(repo, f"android/app/src/main/java/com/thompsonfabco/spoolwarden/MainActivity.kt")
    assert f'namespace = "com.thompsonfabco.spoolwarden"' in read(repo, "android/app/build.gradle.kts")
    assert f'applicationId = "com.thompsonfabco.{OLD_AND}"' in read(repo, "android/app/build.gradle.kts")
    assert f'"com.thompsonfabco.{OLD_AND}", BuildConfig.APPLICATION_ID' in read(repo, f"android/app/src/test/java/com/thompsonfabco/spoolwarden/SmokeTest.kt")
    assert "com.thompsonfabco.spoolwarden.**" in read(repo, "android/app/proguard-rules.pro")
    manifest = read(repo, "android/app/src/main/AndroidManifest.xml")
    alias = manifest[manifest.index("<activity-alias"):]
    assert f'android:name="com.thompsonfabco.{OLD_AND}.MainActivity"' in alias and "intent.category.LAUNCHER" in alias
    assert "intent.category.LAUNCHER" not in manifest[:manifest.index("<activity-alias")] and 'android:scheme="spoolwarden"' in manifest
    assert "(see spoolwarden.updates)" in read(repo, "get.sh")  # sync-get carried the rewritten release.py
    allow = repo / "tests/allowlists/strings"
    assert (allow / "server__spoolwarden__mod.py.txt").is_file() and not (allow / f"server__{OLD}__mod.py.txt").exists()
    assert (allow / "android__app__src__main__java__com__thompsonfabco__spoolwarden__MainActivity.kt.txt").is_file()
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
    assert f'"com.thompsonfabco.{OLD_AND}", "com/thompsonfabco/{OLD_AND}", "com.thompsonfabco.spoolwarden", "com/thompsonfabco/spoolwarden",' in text
    assert text.count("com.thompsonfabco.spoolwarden") == 1  # a second run adds nothing (test_a_second_run_is_a_no_op)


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
