#!/usr/bin/env python3
"""The W window of the rename sweep: move the server package and the Android packages, and rewrite what names them.

  python tools/rename/move_package.py [--root DIR] [--dry-run [--keep-diff]] [--skip-guard] [--no-sync-get]

What one run does on a checkout (the plan's section 6.3), acting only on files from `git ls-files`:
  1. Moves, with `git mv`: server/<old package> -> server/spoolwarden and, in each of the five Android source sets
     (main, test, androidTest, debug, release), the old package folder under java/ -> the spoolwarden one.
  2. Rewrites the package name in Python imports, dotted strings, monkeypatch targets, `-m` texts, logger names, paths
     and shell/CI/doc references; the Android package in Kotlin, ProGuard, the build namespace and the token generators.
     The Kotlin applicationId, the stored event ids of the helper and the stub-dist schema path stay (KEEP_SPANS).
  3. AndroidManifest.xml: MainActivity loses MAIN/LAUNCHER, an activity-alias with the old name takes it.
  4. Renames the allow-list files named after moved sources, rewrites their lines, re-sorts them (and
     tests/absent_references_exceptions.txt).
  5. `tools/sign_release.py sync-get` (get.sh carries the rewritten release.py).
  6. tests/old_names.txt: globs and areas rewritten, PENDING lines written, `PATHS | on`, COUNT lines regenerated with
     `tools/check_old_names.py --baseline`; then the guard runs and every tracked old-name path that no KEEP, BRIDGE or
     PENDING line covers is listed (exit 1).
It is idempotent: a second run changes nothing. A directory under server/ or android/app/src/ that no rule covers fails
the run before anything is written. `--dry-run` works on a throwaway copy of the tracked files (the working tree is not
touched), prints a summary, and writes the unified diff and the summary to a temporary folder that is removed when the
run ends unless `--keep-diff` is given. `--skip-guard` leaves the guard files alone (port_branch.py uses it).

Temporary folders: one run folder `w-move-*` under the system temp folder holds the run's tree copy and diff, and a `pid`
file with the owner's process id. At start the script removes `w-move-*` folders whose `pid` file names a process that
is no longer running (a run that was killed hard); a folder without a `pid` file is never touched. A `--keep-diff`
folder is moved out to `w-move-kept-*`, which has no `pid` file and stays until you delete it.

Recovery: a real run that stops after it began writing (a guard failure, a git or sync-get error) is not rolled back,
and nothing is committed. On the window checkout run `git reset --hard && git clean -fd`, then run the script again.
The summary of such a run says so.

Exit status: 0 done and the guard has nothing to say; 1 the guard lists problems (uncovered paths first); 2 the run
could not start (unknown directory, bad tree, git failure).
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent  # the checkout this script belongs to (default --root)
OLD_NAME = "filament_kit"  # the old Python package and server folder name
OLD_ANDROID = "filamentkit"  # the old Android package leaf
NEW_NAME = "spoolwarden"  # the new package and folder name
OLD_SERVER_DIR = f"server/{OLD_NAME}/"  # repository-relative folder of the old server package
NEW_SERVER_DIR = f"server/{NEW_NAME}/"  # repository-relative folder of the new server package
ANDROID_SETS = ("main", "test", "androidTest", "debug", "release")  # the Android source sets the script moves
MANIFEST = "android/app/src/main/AndroidManifest.xml"  # the manifest that gets the activity-alias
ANDROID_SET_DIRS = ("java", "res", "assets")  # folders allowed inside a source set; only java/ holds a package
ANDROID_OLD_PATH = "com/thompsonfabco/filamentkit"  # old package as a path
ANDROID_NEW_PATH = "com/thompsonfabco/spoolwarden"  # new package as a path
ANDROID_OLD_DOTTED = "com.thompsonfabco.filamentkit"  # old package, dotted
ANDROID_NEW_DOTTED = "com.thompsonfabco.spoolwarden"  # new package, dotted
ANDROID_OLD_FLAT = "com__thompsonfabco__filamentkit"  # old package as an allow-list file name part
ANDROID_NEW_FLAT = "com__thompsonfabco__spoolwarden"  # new package as an allow-list file name part
ALIAS_ROW = "R15"  # the guard row that owns the activity-alias line
SERVER_KNOWN_DIRS = (OLD_NAME, NEW_NAME, "tests")  # folders under server/ the script has a rule for
GUARD_FILE = "tests/old_names.txt"  # the guard's data file
GUARD_TOOL = "tools/check_old_names.py"  # the guard's tool (also holds the baseline area list)
EXCEPTIONS_FILE = "tests/absent_references_exceptions.txt"  # keyed by source path, re-sorted after the rewrite
ALLOWLIST_DIR = "tests/allowlists/"  # one folder per list, one file per source file
SIGN_TOOL = "tools/sign_release.py"  # holds `sync-get`
GET_SH = "get.sh"  # carries a copy of release.py
GIT_IDENTITY = ("-c", "user.name=rename-move", "-c", "user.email=rename-move@localhost", "-c", "commit.gpgsign=false")  # throwaway identity for temp repos
CMD_TEST = "server/tests/test_spoolwarden_command.py"  # pins the two console scripts in pyproject.toml, which move to the stub dist
CMD_TEST_OLD = re.compile(  # the old test body, exactly (either line ending)
    r'def test_the_python_package_has_both_console_scripts\(\):\r?\n'
    r'    text = _text\("server/pyproject\.toml"\)\r?\n'
    r'    assert re\.search\(r\'\^spoolwarden = "' + OLD_NAME + r'\\.cli:main"\', text, re\.M\)\r?\n'
    r'    assert re\.search\(r\'\^filament-kit = "' + OLD_NAME + r'\\.cli:main"\', text, re\.M\)\r?\n')
CMD_TEST_NEW = (  # what the test says once the program dist declares no scripts and the stub owns both
    'def test_the_python_package_has_both_console_scripts():\n'
    '    text = _text("server/pyproject.toml")\n'
    '    assert "[project.scripts]" not in text and re.search(r\'^name = "spoolwarden"\', text, re.M)\n'
    '    release = _text("tools/make_release.sh")\n'
    '    assert \'--script "$OLD_DIST=$pkg.cli:main"\' in release and \'--script "$prog_dist=$pkg.cli:main"\' in release\n'
    '    assert "OLD_DIST=filament-kit" in release\n')
RUN_PREFIX = "w-move-"  # name start of this script's temporary run folders (and of the kept diff folder)
PID_FILE = "pid"  # file in a run folder holding the owner's process id
KEPT_PREFIX = "w-move-kept-"  # a kept diff folder: no pid file, so never removed automatically
RECOVERY = "recover: run `git reset --hard && git clean -fd` on this checkout (nothing is committed), then run the script again"  # said after a half-finished real run
MERGED_WPS = ("A2", "A3", "A4", "B0", "B1", "B2", "B3", "B4", "B5", "B6")  # packages already on main before T0: the real run sets their lists to merged
PYPROJECT = "server/pyproject.toml"  # the program's dist: renamed, and its console scripts move to the stub dist
WP_DIR = "tests/rename_wp/"  # ownership lists; PENDING lines need one per package
WP_STUB = "STATE | open\n# the full list is frozen when the package starts\n"  # a new ownership list for a package that has not started
BRIDGE_ALIAS = f"BRIDGE | {MANIFEST} | {ANDROID_OLD_DOTTED}.MainActivity | 1 | {ALIAS_ROW} | never"  # the guard line for the activity-alias
PENDING_RULES = (  # (glob, package): section-4 paths left to later packages (plan 6.3)
    ("pc-sync/fksync/**", "C6"),
    ("pc-sync/fksync.spec", "C6"),
    ("pc-sync/installer/filament-kit-sync.iss", "C6"),
    ("tools/testenv_plugin/fk_*.py", "C7"),
    ("printer-pack/fkpack.py", "D3"),
    ("printer-pack/tests/test_fkpack*", "D3"),
)
EXEMPT_GLOBS = (  # files whose text the script never rewrites (compared on the pre-move path)
    "release-notes/*", "server/tests/data/v0.3.0/*", f"server/{OLD_NAME}/_vendor/*", "tests/rename_wp/*",
    "tests/test_old_names.py", "tests/test_check_old_names.py", "tools/rename/*", "tests/test_rename_move.py",
    "tools/make_stub_dist.py", "server/tests/test_make_stub_dist*.py",
)
KEEP_SPANS = (  # (glob on the pre-move path, regex of text to leave alone, why)
    (f"server/{OLD_NAME}/helper/tx.py", rf'"{OLD_NAME}\.helper"', "K13 stored event id"),
    (f"server/{OLD_NAME}/helper/server.py", rf'"{OLD_NAME}\.helper"', "K13 stored event id"),
    ("server/tests/test_enterprise_rc1_audit_capture.py", rf'"{OLD_NAME}\.helper"', "K13 stored event id"),
    ("*", rf"(?<![A-Za-z0-9_./\\-]){OLD_NAME}/enterprise/store/schema\.xml", "stub dist schema member"),
    (f"android/app/src/test/java/{ANDROID_OLD_PATH}/SmokeTest.kt",
     rf'(?<="){re.escape(ANDROID_OLD_DOTTED)}(?=", BuildConfig\.APPLICATION_ID)', "the test pins the application id (K1)"),
    ("server/tests/test_stub_dist.py", rf'"{OLD_NAME}"(?=, "{NEW_NAME}")', "the generator takes the old name as an argument"),
    ("server/tests/test_stub_dist.py", rf"(?<=is still `){OLD_NAME}(?=`)", "the docstring names the program as it was before the move"),
    ("install/install.sh", rf"(?m)^[ \t]*from {OLD_NAME} import config$", "runs in the venv before pip: the new program first, the old one when it is not there"),
    ("install/install.sh", rf"site-packages/{OLD_NAME}/library_data", "looks into the old venv before pip for the bundled library"),
    ("install/uninstall.sh", rf"from {OLD_NAME}\.enterprise\.store import remote as store_remote", "runs in whatever venv is installed: the new program first, the old one when it is not there"),
    ("tools/make_release.sh", rf"(?m)^OLD_PKG={OLD_NAME}$", "names the stub package"),
    ("tools/make_release.sh", rf"(?<= / ){OLD_NAME}(?= until the package move)", "comment about the stub package"),
    ("server/tests/test_readme.py", rf'"{ANDROID_OLD_PATH}"', "K19 allowed old name"),
    ("android/app/build.gradle.kts", rf'(?<=applicationId = "){re.escape(ANDROID_OLD_DOTTED)}', "K1 application id"),
    (f"android/app/src/androidTest/java/{ANDROID_OLD_PATH}/LocalNetworkDeniedTest.kt",
     rf"(?<=pm revoke ){re.escape(ANDROID_OLD_DOTTED)}", "adb takes the application id"),
    (f"android/app/src/test/java/{ANDROID_OLD_PATH}/update/UpdateTextsTest.kt",
     rf"(?<=Existing package ){re.escape(ANDROID_OLD_DOTTED)}", "Android's message names the application id"),
)
TRY_BOTH_FILES = ("install/install.sh", "install/uninstall.sh")  # files whose kept old-name import runs before the new program is installed
TRY_BOTH_LINE = re.compile(rf"(?m)^([ \t]*)from {OLD_NAME}((?:\.[A-Za-z_.]+)? import [^\r\n]*)(\r?\n)")  # the kept old-name import line
PY_TOKEN = re.compile(rf"(?<![A-Za-z0-9_]){OLD_NAME}(?![A-Za-z0-9_-])")  # the package as a whole word (not a wheel name, not a longer identifier)
ANDROID_PATH = re.compile(re.escape(ANDROID_OLD_PATH) + r"(?![A-Za-z0-9_])")  # the package as a path
ANDROID_DOTTED = re.compile(re.escape(ANDROID_OLD_DOTTED) + r"(?![A-Za-z0-9_])")  # the package, dotted
ANDROID_DOTTED_GLOBS = ("android/app/src/*.kt", "android/app/proguard-rules.pro", "android/app/build.gradle.kts",
                        "tokens/*.py")  # files where the dotted package is rewritten
MAIN_FILTER = re.compile(r'[ \t]*<intent-filter>\s*<action android:name="android\.intent\.action\.MAIN" />\s*'
                         r'<category android:name="android\.intent\.category\.LAUNCHER" />\s*</intent-filter>[ \t]*\r?\n')  # the launcher filter of MainActivity
README_TEST = "server/tests/test_readme.py"  # its ALLOWED_REPO_PATHS tuple must list the new package literals
README_PAIR = re.compile(rf'("{re.escape(ANDROID_OLD_DOTTED)}", "{re.escape(ANDROID_OLD_PATH)}",)(?! "{re.escape(ANDROID_NEW_DOTTED)}")')  # the old pair, not yet followed by the new one
ALIAS_NAME = f'android:name="{ANDROID_OLD_DOTTED}.MainActivity"'  # marks that the alias is already written
SENTINEL = "\x00K{}\x00"  # placeholder for a protected span (text files hold no NUL)


def pid_alive(pid: int) -> bool:
    """Whether a process with this id is running (never sends a signal on Windows: os.kill would end it)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def make_run_dir(prefix: str) -> Path:
    """A new run folder under the system temp folder, with the owner's pid recorded in it."""
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    (folder / PID_FILE).write_text(str(os.getpid()), encoding="ascii")
    return folder


def clean_stale(prefix: str) -> list[Path]:
    """Remove run folders of this prefix whose recorded owner is gone; anything without a readable pid file stays."""
    removed: list[Path] = []
    for folder in Path(tempfile.gettempdir()).glob(prefix + "*"):
        pid_file = folder / PID_FILE
        try:
            pid = int(pid_file.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            continue
        if folder.is_dir() and not pid_alive(pid):
            remove_tree(folder)
            removed.append(folder)
    return removed


class MoveError(Exception):
    """The run cannot start or cannot continue; the message says why."""


@dataclass
class Plan:
    """Everything the run will do, worked out before anything is written."""

    moves: dict[str, str] = field(default_factory=dict)  # old path -> new path of each moved tracked file
    renames: dict[str, str] = field(default_factory=dict)  # old -> new path of each renamed allow-list file
    contents: dict[str, str] = field(default_factory=dict)  # new path -> new text of each rewritten file
    replaced: Counter = field(default_factory=Counter)  # rule -> number of replacements
    files_per_rule: Counter = field(default_factory=Counter)  # rule -> number of files it changed
    merged: list[str] = field(default_factory=list)  # packages whose ownership list this run sets to merged
    notes: list[str] = field(default_factory=list)  # things to tell the operator that are not failures
    created: list[str] = field(default_factory=list)  # ownership lists the run creates (new files)
    problems: list[str] = field(default_factory=list)  # reasons the run must not start


class Cleanup:
    """Runs registered undo actions once, in reverse order, on normal exit, on an exception and on a signal."""

    def __init__(self) -> None:
        self.actions: list = []  # callables, run last-in first-out
        self.saved: dict = {}  # signal number -> handler before ours

    def add(self, action) -> None:
        """Register `action()` to run at the end."""
        self.actions.append(action)

    def remove_tree(self, path: Path) -> None:
        """Register removal of a folder (read-only files included)."""
        self.add(lambda: remove_tree(path))

    def run(self) -> list[str]:
        """Run every action; return the failures (a failed action never stops the rest)."""
        failures: list[str] = []
        while self.actions:
            action = self.actions.pop()
            try:
                action()
            except Exception as exc:  # noqa: BLE001  # cleanup must go on past one failure
                failures.append(f"cleanup: {exc}")
        return failures

    def __enter__(self) -> "Cleanup":
        def raise_exit(signum, _frame):
            raise SystemExit(128 + signum)

        for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
            number = getattr(signal, name, None)
            if number is not None:
                try:
                    self.saved[number] = signal.signal(number, raise_exit)
                except (ValueError, OSError):
                    pass  # not the main thread, or the signal is not settable here
        return self

    def __exit__(self, *_exc) -> None:
        for failure in self.run():
            print(failure, file=sys.stderr)
        for number, handler in self.saved.items():
            signal.signal(number, handler)


def remove_tree(path: Path) -> None:
    """Delete a folder tree, clearing read-only bits (git object files) when needed."""
    def clear(func, target, _info):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=clear)


def git(root: Path, *args: str, check: bool = True, data: bytes | None = None) -> subprocess.CompletedProcess:
    """Run git in `root`; raise MoveError on a non-zero exit when `check`."""
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, input=data)
    if check and done.returncode != 0:
        raise MoveError(f"git {' '.join(args[:3])} failed: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done


def tracked_files(root: Path) -> list[str]:
    """`git ls-files` of `root`, files that exist on disk only."""
    out = git(root, "ls-files", "-z").stdout.decode("utf-8")
    return [name for name in out.split("\0") if name and (root / name).is_file()]


def to_old(path: str) -> str:
    """The pre-move form of a path (the form the KEEP and exempt lists are written in)."""
    if path.startswith(NEW_SERVER_DIR):
        return OLD_SERVER_DIR + path[len(NEW_SERVER_DIR):]
    return path.replace(f"/{ANDROID_NEW_PATH}/", f"/{ANDROID_OLD_PATH}/", 1) if path.startswith("android/app/src/") else path


def classify(path: str) -> tuple[str, str]:
    """Return ("move", new path), ("stay", "") or ("unknown", why) for one tracked path."""
    parts = path.split("/")
    if parts[0] == "server" and len(parts) > 2:
        if parts[1] == OLD_NAME:
            return "move", NEW_SERVER_DIR + "/".join(parts[2:])
        if parts[1] in SERVER_KNOWN_DIRS:
            return "stay", ""
        return "unknown", f"{path}: no rule for the folder server/{parts[1]}/"
    if path.startswith("android/app/src/") and len(parts) > 4:
        source_set = parts[3]  # a file directly in android/app/src/ would be parts[3] with no more parts
        if source_set not in ANDROID_SETS:
            return "unknown", f"{path}: no rule for the source set android/app/src/{source_set}/"
        if len(parts) == 5:
            return "stay", ""  # AndroidManifest.xml and the like, directly in the source set
        if parts[4] not in ANDROID_SET_DIRS:
            return "unknown", f"{path}: no rule for the folder android/app/src/{source_set}/{parts[4]}/"
        if parts[4] == "java":
            package = "/".join(parts[5:8])
            if package == ANDROID_OLD_PATH:
                return "move", "/".join(parts[:5]) + f"/{ANDROID_NEW_PATH}/" + "/".join(parts[8:])
            if package != ANDROID_NEW_PATH:
                return "unknown", f"{path}: no rule for this package folder under java/"
    return "stay", ""


def matches(path: str, globs) -> bool:
    """Whether the pre-move form of `path` matches any glob."""
    old = to_old(path)
    return any(fnmatch.fnmatchcase(old, glob) for glob in globs)


def protect(text: str, old_path: str, spans: list[str]) -> str:
    """Replace each KEEP_SPANS match for this file by a sentinel; the texts go to `spans`."""
    for glob, regex, _why in KEEP_SPANS:
        if not fnmatch.fnmatchcase(old_path, glob):
            continue

        def stash(match):
            spans.append(match.group(0))
            return SENTINEL.format(len(spans) - 1)

        text = re.sub(regex, stash, text)
    return text


def restore(text: str, spans: list[str]) -> str:
    """Put the protected spans back."""
    for number, span in enumerate(spans):
        text = text.replace(SENTINEL.format(number), span)
    return text


def rewrite_text(old_path: str, text: str, counts: Counter) -> str:
    """Apply the package rules to one file's text; `counts` gets one entry per rule that changed something."""
    spans: list[str] = []
    out = protect(text, old_path, spans)
    out, n = ANDROID_PATH.subn(ANDROID_NEW_PATH, out)
    counts["android-path"] += n
    out, n = PY_TOKEN.subn(NEW_NAME, out)
    counts["python-package"] += n
    if any(fnmatch.fnmatchcase(old_path, glob) for glob in ANDROID_DOTTED_GLOBS):
        out, n = ANDROID_DOTTED.subn(ANDROID_NEW_DOTTED, out)
        counts["android-package"] += n
    return restore(out, spans)


def rewrite_try_both(text: str, counts: Counter) -> str:
    """Turn each kept old-name import into: try the new package, fall back to the old one on ImportError."""
    def wrap(match):
        previous = text[:match.start()].rstrip("\r\n").rsplit("\n", 1)[-1].strip()
        if previous == "except ImportError:":
            return match.group(0)  # already the fallback of a try-both block
        indent, rest, eol = match.group(1), match.group(2), match.group(3)
        counts["try-both-import"] += 1
        return (f"{indent}try:{eol}{indent}    from {NEW_NAME}{rest}{eol}{indent}except ImportError:{eol}"
                f"{indent}    from {OLD_NAME}{rest}{eol}")

    return TRY_BOTH_LINE.sub(wrap, text)


def rewrite_manifest(text: str, problems: list[str]) -> tuple[str, int]:
    """Move MAIN/LAUNCHER from MainActivity to an activity-alias with the old name; return (text, 1 when changed)."""
    if ALIAS_NAME in text:
        return text, 0
    for activity in re.finditer(r"<activity\s.*?</activity>", text, re.S):
        block = activity.group(0)
        if 'android:name=".MainActivity"' not in block and f'android:name="{ANDROID_NEW_DOTTED}.MainActivity"' not in block:
            continue
        stripped, n = MAIN_FILTER.subn("", block, count=1)
        if n != 1:
            problems.append(f"{MANIFEST}: MainActivity has no MAIN/LAUNCHER filter to move")
            return text, 0
        eol = "\r\n" if "\r\n" in text else "\n"
        line_start = text.rfind("\n", 0, activity.start()) + 1
        indent = text[line_start:activity.start()]
        inner = indent + "    "
        alias = eol.join([
            f"{indent}<!-- Old launcher entry: shortcuts and notification taps made before the package moved still resolve. -->",
            f"{indent}<activity-alias",
            f'{inner}{ALIAS_NAME}',
            f'{inner}android:exported="true"',
            f'{inner}android:targetActivity="{ANDROID_NEW_DOTTED}.MainActivity">',
            f"{inner}<intent-filter>",
            f'{inner}    <action android:name="android.intent.action.MAIN" />',
            f'{inner}    <category android:name="android.intent.category.LAUNCHER" />',
            f"{inner}</intent-filter>",
            f"{indent}</activity-alias>",
        ])
        return text[:activity.start()] + stripped + eol + alias + text[activity.end():], 1
    problems.append(f"{MANIFEST}: no MainActivity element found")
    return text, 0


def rewrite_pyproject(text: str, counts: Counter) -> str:
    """The program's dist is named `spoolwarden`; its [project.scripts] table goes (the stub dist owns both scripts)."""
    text, n = re.subn(r'(?ms)(^\[project\]\r?\n.*?^)name = "filament-kit"', r'\1name = "spoolwarden"', text, count=1)
    counts["pyproject-name"] += n
    text, n = re.subn(r"(?m)^\[project\.scripts\]\r?\n(?:(?!\[)[^\n]*\n)*", "", text)
    counts["pyproject-scripts"] += n
    return text


def rewrite_cmd_test(text: str, counts: Counter, problems: list[str]) -> str:
    """Replace the old console-script test body; a text that has the new body already is left alone."""
    new = CMD_TEST_NEW.replace("\n", "\r\n") if "\r\n" in text else CMD_TEST_NEW
    text, n = CMD_TEST_OLD.subn(lambda _m: new, text, count=1)
    counts["console-script-test"] += n
    if n == 0 and CMD_TEST_NEW not in text.replace("\r\n", "\n"):
        problems.append(f"{CMD_TEST}: neither the old nor the new console-script test body was found")
    return text


def rewrite_glob(text: str) -> str:
    """Rewrite the moved folders inside a guard glob or area."""
    return text.replace(f"server/{OLD_NAME}", f"server/{NEW_NAME}").replace(ANDROID_OLD_PATH, ANDROID_NEW_PATH)


def rewrite_guard_line(line: str) -> str:
    """One guard line as the move rewrites it: globs and areas follow the moved folders (KEEP, BRIDGE, OWNS, COUNT, PENDING)."""
    kind = line.split("|", 1)[0].strip()
    if kind in ("KEEP", "BRIDGE"):
        parts = line.split(" | ", 5)
        if len(parts) == 6:
            parts[1] = rewrite_glob(parts[1])
            return " | ".join(parts)
        return line
    return rewrite_glob(line) if kind in ("OWNS", "COUNT", "PENDING") else line


def rewrite_guard(text: str, final_paths: list[str], alias: bool, counts: Counter) -> str:
    """The guard file: globs and areas follow the move, PATHS goes on, PENDING lines are written."""
    out: list[str] = []
    present = {line.split("|")[1].strip() for line in text.split("\n") if line.startswith("PENDING |") and line.count("|") >= 2}
    for line in text.split("\n"):
        kind = line.split("|", 1)[0].strip()
        if kind in ("KEEP", "BRIDGE"):
            parts = line.split(" | ", 5)
            if len(parts) == 6 and parts[1] == PYPROJECT and parts[2].startswith("^filament-kit ="):
                counts["guard-dropped"] += 1  # the console script entry is gone from pyproject.toml (K20 stays on install/spoolwarden-cli.sh)
                continue
        new = "PATHS | on" if kind == "PATHS" else rewrite_guard_line(line)
        if new != line:
            counts["guard-lines"] += 1
        out.append(new)
        if kind == "PATHS":
            for glob, package in PENDING_RULES:
                if glob not in present and any(fnmatch.fnmatchcase(path, glob) for path in final_paths):
                    out.append(f"PENDING | {glob} | {package}")
                    counts["guard-pending"] += 1
    has_alias = any(line.startswith("BRIDGE |") and f" | {MANIFEST} | " in line and f" | {ALIAS_ROW} | " in line for line in out)
    if alias and not has_alias and any(line.strip() == f"ROW | {ALIAS_ROW}" for line in out):
        last = max((i for i, line in enumerate(out) if line.startswith("BRIDGE |")), default=None)
        if last is None:
            last = next(i for i, line in enumerate(out) if line.startswith("PATHS |"))
        out.insert(last + 1, BRIDGE_ALIAS)
        counts["guard-bridge"] += 1
    return "\n".join(out)


def sort_allowlist(text: str, counts: Counter) -> str:
    """Sort an allow-list file's lines the way tests/allowlist_files.py checks them; drop a line listed twice."""
    lines = text.split("\n")
    tail = lines.pop() if lines and lines[-1] == "" else None
    unique = sorted(set(lines))
    counts["allowlist-duplicates"] += len(lines) - len(unique)
    return "\n".join(unique) + ("\n" if tail is not None else "")


def sort_exceptions(text: str) -> str:
    """Stable sort of the exceptions file by its path column."""
    lines = text.split("\n")
    tail = lines.pop() if lines and lines[-1] == "" else None
    lines.sort(key=lambda line: line.split(" | ")[0])
    return "\n".join(lines) + ("\n" if tail is not None else "")


def read_text(path: Path) -> str | None:
    """A tracked file's text, or None when it is binary or not UTF-8."""
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def build_plan(root: Path, guard: bool = True) -> Plan:
    """Work out the moves and every rewritten text; nothing is written."""
    plan = Plan()
    files = tracked_files(root)
    present = set(files)
    for path in files:
        kind, target = classify(path)
        if kind == "unknown":
            plan.problems.append(target)
        elif kind == "move":
            if target in present:
                plan.problems.append(f"{path}: the target {target} is already tracked")
            plan.moves[path] = target
    if plan.problems:
        return plan
    final = [plan.moves.get(path, path) for path in files]
    final_set = set(final)
    allow_sources = {to_old(path).replace("/", "__") + ".txt": to_old(path) for path in final}
    for path in files:
        if path.startswith(ALLOWLIST_DIR) and path.count("/") == 3:
            name = path.rsplit("/", 1)[1]
            renamed = name
            for old, new in ((f"server__{OLD_NAME}__", f"server__{NEW_NAME}__"),
                             (f"{ANDROID_OLD_FLAT}__", f"{ANDROID_NEW_FLAT}__")):
                renamed = renamed.replace(old, new, 1) if old in name else renamed
            if renamed != name:
                target = path.rsplit("/", 1)[0] + "/" + renamed
                if target in final_set:
                    plan.problems.append(f"{path}: the target {target} is already tracked")
                plan.renames[path] = target
    if plan.problems:
        return plan
    for path in files:
        new_path = plan.renames.get(path, plan.moves.get(path, path))
        old_path = to_old(path)
        text = read_text(root / path)
        if text is None:
            continue
        counts: Counter = Counter()
        original = text  # compared with the result: the console-script test is rewritten before the generic rules
        if path == GUARD_FILE:
            continue  # handled below, once the manifest's final text is known
        elif path == GUARD_TOOL:
            if not guard:
                continue
            result = text.replace(f'"server/{OLD_NAME}/', f'"server/{NEW_NAME}/')
            counts["guard-tool-areas"] += text.count(f'"server/{OLD_NAME}/')
        elif matches(path, EXEMPT_GLOBS):
            continue
        else:
            if path == CMD_TEST:
                text = rewrite_cmd_test(text, counts, plan.problems)
            if OLD_NAME not in text and OLD_ANDROID not in text and path not in (MANIFEST, PYPROJECT, CMD_TEST):
                continue
            source = old_path
            if path.startswith(ALLOWLIST_DIR):
                source = allow_sources.get(path.rsplit("/", 1)[1], old_path)
            result = rewrite_text(source, text, counts)
            if path in TRY_BOTH_FILES:
                result = rewrite_try_both(result, counts)
            if path == README_TEST:
                result, n = README_PAIR.subn(lambda m: m.group(1) + f' "{ANDROID_NEW_DOTTED}", "{ANDROID_NEW_PATH}",', result)
                counts["readme-allowed-paths"] += n
            if path == PYPROJECT:
                result = rewrite_pyproject(result, counts)
            if path == MANIFEST:
                result, n = rewrite_manifest(result, plan.problems)
                counts["manifest-alias"] += n
            if path.startswith(ALLOWLIST_DIR) and path.count("/") == 3 and result != text:
                result = sort_allowlist(result, counts)
            if path == EXCEPTIONS_FILE and result != text:
                result = sort_exceptions(result)
        if result != original:
            plan.contents[new_path] = result
            for rule, n in counts.items():
                plan.replaced[rule] += n
                plan.files_per_rule[rule] += 1
    if guard and GUARD_FILE in present:
        plan_guard(root, plan, final)
    return plan


def plan_guard(root: Path, plan: Plan, final: list[str]) -> None:
    """The guard file's new text, and an ownership list for each package a PENDING line names that has none."""
    text = read_text(root / GUARD_FILE)
    manifest = plan.contents.get(MANIFEST)
    if manifest is None and (root / MANIFEST).is_file():
        manifest = read_text(root / MANIFEST)
    counts: Counter = Counter()
    result = rewrite_guard(text, final, bool(manifest) and ALIAS_NAME in manifest, counts)
    if result != text:
        plan.contents[GUARD_FILE] = result
    for rule, n in counts.items():
        plan.replaced[rule] += n
        plan.files_per_rule[rule] += 1
    for wp in MERGED_WPS:
        path = f"{WP_DIR}{wp}.files"
        if path not in final:
            continue
        current = read_text(root / path)
        first, _, rest = current.partition("\n")
        if first.rstrip("\r") != "STATE | merged":
            plan.contents[path] = "STATE | merged" + ("\r" if first.endswith("\r") else "") + "\n" * (1 if "\n" in current else 0) + rest
            plan.merged.append(wp)
            plan.replaced["wp-list-merged"] += 1
            plan.files_per_rule["wp-list-merged"] += 1
    for line in result.split("\n"):
        parts = [part.strip() for part in line.split("|")]
        if parts[0] == "PENDING" and len(parts) == 3 and parts[2] in MERGED_WPS:
            plan.notes.append(f"PENDING line {parts[1]} names package {parts[2]}, which is set to merged: the guard will fail on it")
        wp_file = f"{WP_DIR}{parts[2]}.files" if parts[0] == "PENDING" and len(parts) == 3 else None
        if wp_file and wp_file not in final and wp_file not in plan.contents:
            plan.contents[wp_file] = WP_STUB
            plan.created.append(wp_file)
            plan.replaced["wp-list-created"] += 1
            plan.files_per_rule["wp-list-created"] += 1


def apply_moves(root: Path, plan: Plan) -> None:
    """`git mv` the moved files (grouped by folder) and the renamed allow-list files."""
    groups: dict[tuple[str, str], list[str]] = {}
    for old, new in plan.moves.items():
        groups.setdefault((old.rsplit("/", 1)[0], new.rsplit("/", 1)[0]), []).append(old)
    for (_old_dir, new_dir), names in sorted(groups.items()):
        (root / new_dir).mkdir(parents=True, exist_ok=True)
        for start in range(0, len(names), 100):
            git(root, "mv", *names[start:start + 100], new_dir + "/")
    for old, new in sorted(plan.renames.items()):
        git(root, "mv", old, new)
    for old_dir in sorted({old.rsplit("/", 1)[0] for old in plan.moves}, key=len, reverse=True):
        folder = root / old_dir
        while folder != root and folder.is_dir() and not any(folder.iterdir()):  # leave only folders that are now empty
            folder.rmdir()
            folder = folder.parent


def write_contents(root: Path, plan: Plan) -> None:
    """Write every rewritten text (bytes, so line endings and a BOM stay as they were)."""
    for path, text in plan.contents.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(text.encode("utf-8"))
    for start in range(0, len(plan.created), 100):
        git(root, "add", "--", *plan.created[start:start + 100])


def run_tool(root: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a Python tool of the checkout with the current interpreter."""
    return subprocess.run([sys.executable, *args], cwd=root, capture_output=True, text=True, encoding="utf-8")


def sync_get(root: Path, summary: list[str]) -> None:
    """Run `sign_release.py sync-get` so get.sh carries the rewritten release.py."""
    if not (root / SIGN_TOOL).is_file() or not (root / GET_SH).is_file():
        summary.append("sync-get: skipped (no tools/sign_release.py or get.sh)")
        return
    before = (root / GET_SH).read_bytes()
    done = run_tool(root, SIGN_TOOL, "--root", str(root), "sync-get")
    if done.returncode != 0:
        raise MoveError(f"sync-get failed: {done.stderr.strip() or done.stdout.strip()}")
    summary.append(f"sync-get: get.sh {'rewritten' if (root / GET_SH).read_bytes() != before else 'already current'}")


def guard_phase(root: Path, summary: list[str]) -> list[str]:
    """Regenerate the COUNT baseline, run the guard, return its problem lines (uncovered paths first)."""
    if not (root / GUARD_TOOL).is_file() or not (root / GUARD_FILE).is_file():
        summary.append("guard: skipped (no tools/check_old_names.py or tests/old_names.txt)")
        return []
    done = run_tool(root, GUARD_TOOL, "--baseline")
    if done.returncode != 0:
        raise MoveError(f"--baseline failed: {done.stderr.strip() or done.stdout.strip()}")
    done = run_tool(root, GUARD_TOOL)
    if done.returncode == 2:
        raise MoveError(f"the guard cannot run: {done.stderr.strip()}")
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    uncovered = [line for line in lines if line.startswith("path ")]
    summary.append(f"guard: baseline regenerated; {len(uncovered)} uncovered path(s), {len(lines) - len(uncovered)} other problem(s)")
    return uncovered + [line for line in lines if not line.startswith("path ")]


def run(root: Path, guard: bool = True, sync: bool = True, recover: bool = False) -> tuple[int, list[str], Plan]:
    """Do the whole move on `root`. Return (exit status, summary lines, plan). `recover`: say how to undo a half-done run."""
    summary: list[str] = []
    plan = build_plan(root, guard)
    if plan.problems:
        raise MoveError("the move cannot start:\n  " + "\n  ".join(plan.problems))
    try:
        apply_moves(root, plan)
        write_contents(root, plan)
        summary.append(f"files moved: {len(plan.moves)} (server {sum(1 for p in plan.moves if p.startswith('server/'))}, "
                       f"android {sum(1 for p in plan.moves if p.startswith('android/'))})")
        summary.append(f"allow-list files renamed: {len(plan.renames)}")
        summary.append(f"files rewritten: {len(plan.contents)}")
        for rule in sorted(plan.replaced):
            summary.append(f"  rule {rule}: {plan.replaced[rule]} replacement(s) in {plan.files_per_rule[rule]} file(s)")
        if guard:
            summary.append(f"ownership lists set to merged: {', '.join(plan.merged) or 'none (already merged or absent)'}")
        summary += [f"note: {note}" for note in plan.notes]
        if sync:
            sync_get(root, summary)
        problems: list[str] = []
        if guard:
            problems = guard_phase(root, summary)
    except MoveError as exc:
        if recover:
            raise MoveError(f"{exc}\n{RECOVERY}") from exc
        raise
    status = 1 if problems or plan.notes else 0
    return status, summary + [f"  {line}" for line in problems] + ([RECOVERY] if recover and status else []), plan


def dry_copy(root: Path, base: Path) -> Path:
    """A throwaway repository in `base` holding the tracked files of `root` as they are on disk."""
    base.mkdir()
    for name in tracked_files(root):
        target = base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, target)
    git(base, "init", "-q")
    for key, value in (("core.autocrlf", "false"), ("core.safecrlf", "false"), ("core.filemode", "false")):
        git(base, "config", key, value)
    git(base, "add", "-A")
    git(base, *GIT_IDENTITY, "commit", "-q", "-m", "tree")
    return base


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description="The W package move.", epilog=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(ROOT), help="the checkout to change (default: the one holding this script)")
    parser.add_argument("--dry-run", action="store_true", help="work on a copy; write a diff and a summary to a temporary folder")
    parser.add_argument("--keep-diff", action="store_true", help="with --dry-run: keep the diff folder")
    parser.add_argument("--skip-guard", action="store_true", help="leave tests/old_names.txt and the baseline alone")
    parser.add_argument("--no-sync-get", action="store_true", help="do not run sign_release.py sync-get")
    args = parser.parse_args(argv)
    if args.keep_diff and not args.dry_run:
        parser.error("--keep-diff needs --dry-run")
    root = Path(args.root).resolve()
    try:
        with Cleanup() as cleanup:
            clean_stale(RUN_PREFIX)
            target = root
            diff_dir = None
            if args.dry_run:
                run_dir = make_run_dir(RUN_PREFIX)
                cleanup.remove_tree(run_dir)
                diff_dir = run_dir / "diff"
                diff_dir.mkdir()
                target = dry_copy(root, run_dir / "tree")
            status, summary, plan = run(target, guard=not args.skip_guard, sync=not args.no_sync_get, recover=not args.dry_run)
            if diff_dir is not None:
                git(target, "add", "-A")
                diff = git(target, "diff", "--cached", "-M", "--binary", "HEAD").stdout
                (diff_dir / "w-move.diff").write_bytes(diff)
                (diff_dir / "summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
                where = diff_dir
                if args.keep_diff:
                    where = Path(tempfile.mkdtemp(prefix=KEPT_PREFIX))
                    for item in diff_dir.iterdir():
                        shutil.move(str(item), str(where / item.name))
                summary.append(f"dry run: diff and summary in {where}" + ("" if args.keep_diff else " (removed when this run ends; use --keep-diff)"))
            print("\n".join(summary))
            return status
    except MoveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
