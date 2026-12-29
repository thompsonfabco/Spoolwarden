"""Exercise the actual Windows PowerShell recipe with real Python and pytest in a disposable tree."""
import concurrent.futures
import csv
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import venv
import xml.etree.ElementTree as ET

import pytest

# This recipe invokes the native Windows PowerShell executable.
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell recipe")
REPO = Path(__file__).resolve().parents[1]  # Source tree for the recipe and its dependency manifests.

# The real inner pytest case checks the recipe's scratch placement and optionally waits for another invocation.
GOOD = '''
import os
from pathlib import Path
import tempfile
import time

def test_scratch(tmp_path):
    temp = Path(os.environ["TEMP"])
    assert Path(os.environ["TMP"]) == temp
    assert Path(tempfile.gettempdir()) == temp
    assert tmp_path.is_relative_to(temp.parent)
    (temp / "scratch-sentinel").write_text("scratch")
    if os.environ.get("SW_TEST_BARRIER"):
        barrier = Path(os.environ["SW_TEST_BARRIER"])
        (barrier / "ready").touch()
        deadline = time.monotonic() + 120
        while not (barrier / "release").exists():
            assert time.monotonic() < deadline, "test barrier timed out"
            time.sleep(0.1)
'''


def cache_root(env):
    # Preseed the directory named by the recipe without duplicating its legacy cache name.
    script = (REPO / "tools/testenv.ps1").read_text(encoding="utf-8")
    name = re.search(r'^\$cache = Join-Path \$env:LOCALAPPDATA "([\w-]+)"', script, re.MULTILINE)
    assert name is not None
    return Path(env["LOCALAPPDATA"]) / name[1]


@pytest.fixture
def recipe(tmp_path):
    # Reuse the actual pytest/xdist packages from the test runner; no pip downloads in warm-cache tests.
    import xdist

    root = tmp_path / "tree"
    for part in ("server/spoolwarden", "pc-sync/tests", "tools/testenv_plugin"):
        (root / part).mkdir(parents=True)
    inputs = [('[project]\nname = "s"\n', "server/pyproject.toml"),
              ("# empty fixture requirements\n", "server/spoolwarden/enterprise-requirements.txt"),
              ('[project]\nname = "p"\n', "pc-sync/pyproject.toml")]
    for text, path in inputs:
        (root / path).write_bytes(text.encode("utf-8"))
    shutil.copyfile(REPO / "tools/testenv.ps1", root / "tools/testenv.ps1")
    (root / "pc-sync/tests/test_contract.py").write_text(GOOD, encoding="utf-8")

    # Deliberately use a PATH with python.exe and no py.exe (MR-AT-X0370).
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("SPOOLWARDEN_", "FK_", "PYTEST_", "PYTHON"))}
    env.update(LOCALAPPDATA=str(tmp_path / "local"), SPOOLWARDEN_TEST_ROOT="off",
               PATH=os.pathsep.join([str(Path(sys.executable).parent), str(Path(os.environ["SystemRoot"]) / "System32")]))
    assert shutil.which("py", path=env["PATH"]) is None, "fixture requires Python-only PATH"
    python = shutil.which("python", path=env["PATH"])
    assert python is not None
    version = subprocess.check_output([python, "--version"], text=True, env=env).strip()
    key = hashlib.sha256(("".join(text for text, _ in inputs) + version).encode()).hexdigest()[:16]
    cache = cache_root(env)
    cached_venv = cache / f"venv-{key}"
    venv.EnvBuilder(with_pip=False).create(cached_venv)
    site = cached_venv / "Lib/site-packages"
    site.mkdir(exist_ok=True)
    package_dirs = {str(Path(module.__file__).parent.parent) for module in (pytest, xdist)}
    (site / "fixture-packages.pth").write_text("\n".join(sorted(package_dirs)) + "\n", encoding="utf-8")
    (cached_venv / ".done").touch()
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(ps), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(root / "tools/testenv.ps1"), "-Only", "pc-sync", "-Workers", "0"]

    def start(extra_env=None, args=(), *, restricted=False):
        prefix = [sys.executable, str(Path(__file__).resolve())] if restricted else []
        return subprocess.Popen(prefix + command + list(args), cwd=root, env={**env, **(extra_env or {})},
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")

    def run(extra_env=None, args=(), *, restricted=False):
        with start(extra_env, args, restricted=restricted) as proc:
            try:
                output, _ = proc.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            return proc.returncode, output

    return root, cache, cached_venv, start, run


def report(output):
    return Path([line.split(": ", 1)[1] for line in output.splitlines() if line.startswith("junit XML: ")][-1])


def scratch(output):
    return Path(next(line.split(": ", 1)[1] for line in output.splitlines() if line.startswith("==> test root: ")))


def assert_pass(result, parent):
    code, output = result
    assert code == 0, output
    run = scratch(output)
    assert run.parent == parent.resolve()
    # An unbroken 32-digit hex string is formatted as a code by the status CLI, corrupting displayed paths.
    assert not re.search(r"[a-f0-9]{32}", run.name, re.IGNORECASE)
    assert not run.exists()
    xml = ET.parse(report(output) / "pc-sync.xml")
    assert len(xml.findall(".//testcase")) == 1
    assert not xml.findall(".//failure") and not xml.findall(".//error")
    assert not xml.findall(".//skipped")
    return report(output)


@pytest.mark.parametrize("mode", ["explicit", "ram", "off", "missing", "file"])
def test_root_precedence_and_cleanup(recipe, tmp_path, mode):
    _, cache, _, _, run = recipe
    explicit = tmp_path / "explicit [scratch]"
    ram = tmp_path / "ram"
    explicit.mkdir()
    ram.mkdir()
    sentinel = explicit / "keep.txt"
    sentinel.write_text("untouched")
    bad_file = tmp_path / "not-a-directory"
    bad_file.touch()
    roots = {"explicit": str(explicit), "ram": "", "off": "off",
             "missing": str(tmp_path / "missing"), "file": str(bad_file)}
    expected = {"explicit": explicit, "ram": ram}.get(mode, cache)
    reports = assert_pass(run({"SPOOLWARDEN_TEST_ROOT": roots[mode], "SPOOLWARDEN_TEST_RAMDIR": str(ram)}), expected)
    assert reports.parent.parent == cache.resolve()
    assert sentinel.read_text() == "untouched"
    assert list(explicit.iterdir()) == [sentinel]
    assert list(ram.iterdir()) == []
    assert bad_file.is_file()


def test_auto_root_on_actual_windows_host(recipe):
    _, cache, _, _, run = recipe
    fsutil = Path(os.environ["SystemRoot"]) / "System32/fsutil.exe"
    probe = subprocess.run([str(fsutil), "devdrv", "query", "T:"], capture_output=True,
                           text=True, errors="replace", timeout=30)
    trusted = (probe.returncode == 0 and
               "This is a trusted developer volume." in [line.strip() for line in probe.stdout.splitlines()])
    # The test deliberately does not create/change the drive or elevate the process.
    # On a host where the trusted drive is detected, it must be usable for qualification.
    expected = Path(r"T:\fk") if trusted else cache
    assert_pass(run({"SPOOLWARDEN_TEST_ROOT": "", "SPOOLWARDEN_TEST_RAMDIR": ""}), expected)


def test_unwritable_selected_root_falls_back_without_acl_changes(recipe, tmp_path):
    _, cache, _, _, run = recipe
    denied = tmp_path / "denied"
    denied.mkdir()
    system = Path(os.environ["SystemRoot"]) / "System32"
    identity = subprocess.check_output([str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"], text=True)
    sid = next(csv.reader(identity.splitlines()))[-1]
    assert re.fullmatch(r"S-1-[0-9-]+", sid), identity
    icacls = str(system / "icacls.exe")
    ps = system / "WindowsPowerShell/v1.0/powershell.exe"
    quoted = str(denied).replace("'", "''")
    acl_command = [str(ps), "-NoProfile", "-Command", f"(Get-Acl -LiteralPath '{quoted}').Sddl"]
    saved = tmp_path / "original.acl"
    subprocess.run([icacls, denied.name, "/save", str(saved)], cwd=tmp_path, check=True, capture_output=True)
    try:
        # Deny only adding files/subdirectories to this disposable directory.
        subprocess.run([icacls, str(denied), "/deny", f"*{sid}:(WD,AD)"], check=True, capture_output=True)
        protected = subprocess.check_output(acl_command, text=True).strip()
        code, output = run({"SPOOLWARDEN_TEST_ROOT": str(denied)}, restricted=True)
        assert "write denied" in output and "falling back" in output, output
        assert_pass((code, output), cache)
        assert list(denied.iterdir()) == []
        # Compare across the launcher only. Editing the ACL can set its auto-inheritance control bit.
        assert subprocess.check_output(acl_command, text=True).strip() == protected
    finally:
        subprocess.run([icacls, str(tmp_path), "/restore", str(saved)], check=True, capture_output=True)
    # Confirm the original ability to create a directory has returned.
    (denied / "restored").mkdir()


def test_failed_pytest_retains_relative_results(recipe):
    root, cache, _, _, run = recipe
    (root / "pc-sync/tests/test_contract.py").write_text("def test_failure():\n    assert False, 'expected red'\n")
    result = root / "reports [literal]"
    result.mkdir()
    sentinel = result / "keep.txt"
    sentinel.write_text("existing report")
    code, output = run({"SPOOLWARDEN_TESTENV_RESULTS": result.name})
    assert code != 0, output
    assert report(output) == result.resolve()
    assert scratch(output).parent == cache.resolve() and not scratch(output).exists()
    assert ET.parse(result / "pc-sync.xml").find(".//failure") is not None
    assert sentinel.read_text() == "existing report"


def test_two_runs_share_scratch_parent_but_not_reports(recipe, tmp_path):
    _, _, _, start, run = recipe
    shared = tmp_path / "shared"
    shared.mkdir()
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    env = {"SPOOLWARDEN_TEST_ROOT": str(shared)}
    with start({**env, "SW_TEST_BARRIER": str(barrier)}) as first:
        try:
            deadline = time.monotonic() + 60
            while not (barrier / "ready").exists():
                assert first.poll() is None, "first harness exited before barrier"
                assert time.monotonic() < deadline, "first harness never reached barrier"
                time.sleep(0.1)
            owned = list(shared.iterdir())
            assert len(owned) == 1
            second = assert_pass(run(env), shared)
            assert list(shared.iterdir()) == owned
        finally:
            (barrier / "release").touch()
            try:
                output, _ = first.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                first.kill()
                first.communicate()
                raise
        assert assert_pass((first.returncode, output), shared) != second
    assert list(shared.iterdir()) == []


def test_explicit_report_dir_rejects_concurrent_writer(recipe, tmp_path):
    _, cache, _, start, run = recipe
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    results = tmp_path / "results"
    env = {"SPOOLWARDEN_TESTENV_RESULTS": str(results)}
    with start({**env, "SW_TEST_BARRIER": str(barrier)}) as first:
        try:
            deadline = time.monotonic() + 60
            while not (barrier / "ready").exists():
                assert first.poll() is None, "first harness exited before barrier"
                assert time.monotonic() < deadline, "first harness never reached barrier"
                time.sleep(0.1)
            code, output = run(env)
            assert code != 0 and "Cannot lock result directory" in output, output
        finally:
            (barrier / "release").touch()
            try:
                output, _ = first.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                first.kill()
                first.communicate()
                raise
        assert_pass((first.returncode, output), cache)


def test_existing_xml_is_not_overwritten_or_reused(recipe, tmp_path):
    _, cache, _, _, run = recipe
    results = tmp_path / "results"
    results.mkdir()
    old = results / "pc-sync.xml"
    old.write_bytes(b"prior run evidence")
    code, output = run({"SPOOLWARDEN_TESTENV_RESULTS": str(results)})
    assert code != 0 and "already contains XML" in output, output
    assert old.read_bytes() == b"prior run evidence"
    assert not list(cache.glob("work-*"))


def test_relative_scratch_root_is_resolved_before_suite_changes_directory(recipe):
    root, _, _, _, run = recipe
    scratch_root = root / "scratch [relative]"
    scratch_root.mkdir()
    assert_pass(run({"SPOOLWARDEN_TEST_ROOT": scratch_root.name}), scratch_root)


@pytest.mark.parametrize("option", ["--basetemp", "--junitxml", "--junit-xml"])
def test_harness_owns_destructive_and_report_paths(recipe, tmp_path, option):
    _, _, _, _, run = recipe
    target = tmp_path / "user-files"
    target.mkdir()
    sentinel = target / "keep.txt"
    sentinel.write_text("must not be removed")
    code, output = run(args=("-PytestArgs", f"{option}={target}"))
    assert code != 0 and "not pytest's scratch/report options" in output, output
    assert sentinel.read_text() == "must not be removed"


def test_venv_lock_waits_and_releases_before_tests(recipe, tmp_path):
    # Hold the *real* Windows share lock in a separate PowerShell process. No mocked lock or pytest.
    _, cache, cached_venv, start, _ = recipe
    lock_path = str(cached_venv) + ".lock"
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    quoted = lock_path.replace("'", "''")
    command = (f"$ErrorActionPreference='Stop'; $lock=[IO.File]::Open('{quoted}',"
               "'OpenOrCreate','ReadWrite','None'); Write-Output READY; "
               "try { [Console]::ReadLine() | Out-Null } finally { $lock.Dispose() }")
    with subprocess.Popen([str(ps), "-NoProfile", "-Command", command], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as holder:
        try:
            assert holder.stdout.readline().strip() == "READY"
            with start() as waiting:
                # The report directory is created only after acquiring/releasing the build lock.
                # A completed process while the lock is held would violate this boundary.
                try:
                    with pytest.raises(subprocess.TimeoutExpired):
                        waiting.wait(timeout=5)
                finally:
                    holder.communicate("release\n", timeout=10)
                try:
                    output, _ = waiting.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    waiting.kill()
                    waiting.communicate()
                    raise
                assert_pass((waiting.returncode, output), cache)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.communicate()


@pytest.mark.skipif(os.environ.get("SW_TESTENV_COLD_CACHE") != "1", reason="real cold build needs the package indexes")
def test_concurrent_real_cold_cache_build(tmp_path):
    # MR-AT-X0371: exercise the real dependency build and actual pytest, not a fake .done marker.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("SPOOLWARDEN_", "FK_", "PYTEST_", "PYTHON"))}
    env.update(LOCALAPPDATA=str(tmp_path / "local"), SPOOLWARDEN_TEST_ROOT="off",
               PATH=os.pathsep.join([str(Path(sys.executable).parent), str(Path(os.environ["SystemRoot"]) / "System32")]))
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(ps), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
               str(REPO / "tools/testenv.ps1"), "-Only", "pc-sync", "-Workers", "0",
               "-PytestArgs", "tests/test_treehash.py"]
    # Simulate residue from an interrupted prior construction (no completion marker).
    # The real cold builds must remove it under the lock and publish a single valid cache.
    python = shutil.which("python", path=env["PATH"])
    assert python is not None
    version = subprocess.check_output([python, "--version"], text=True, env=env).strip()
    inputs = ["server/pyproject.toml", "server/spoolwarden/enterprise-requirements.txt", "pc-sync/pyproject.toml"]
    # Read with PowerShell 5.1 itself: its Get-Content -Raw encoding/newline behavior defines the cache key.
    expression = " + ".join("(Get-Content -Raw -LiteralPath '" + str(REPO / name).replace("'", "''") + "')" for name in inputs)
    key_command = ("$ErrorActionPreference='Stop'; $text=" + expression + " + '" + version + "'; "
                   "$sha=[Security.Cryptography.SHA256]::Create(); "
                   "-join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($text)) | Select-Object -First 8 | ForEach-Object {$_.ToString('x2')})")
    key = subprocess.check_output([str(ps), "-NoProfile", "-Command", key_command], cwd=REPO, env=env, text=True).strip()
    incomplete = cache_root(env) / f"venv-{key}"
    incomplete.mkdir(parents=True)
    (incomplete / "interrupted-build").touch()

    def run():
        return subprocess.run(command, cwd=REPO, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace", timeout=1000)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run) for _ in range(2)]
        results = [job.result() for job in jobs]
    for result in results:
        assert result.returncode == 0, result.stdout
        assert not scratch(result.stdout).exists()
        xml = ET.parse(report(result.stdout) / "pc-sync.xml")
        assert len(xml.findall(".//testcase")) == 12
        assert not xml.findall(".//failure") and not xml.findall(".//error")
        assert not xml.findall(".//skipped")
    assert sum(result.stdout.count("==> building the test venv") for result in results) == 1
    assert report(results[0].stdout) != report(results[1].stdout)
    cache = cache_root(env)
    assert len(list(cache.glob("venv-*/.done"))) == 1
    assert (incomplete / ".done").is_file()
    assert not (incomplete / "interrupted-build").exists()


def _run_restricted():
    # Elevated SSH sessions can have backup/restore privileges enabled. Drop them only in this disposable
    # child and verify denial before invoking the recipe with the same token and environment.
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(wintypes.HANDLE(-1), 0x0020, ctypes.byref(token)):  # TOKEN_ADJUST_PRIVILEGES
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not api.AdjustTokenPrivileges(token, True, None, 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ctypes.windll.kernel32.CloseHandle(token)
    with pytest.raises(PermissionError):
        (Path(os.environ["SPOOLWARDEN_TEST_ROOT"]) / "write-check").mkdir()
    print("write denied", flush=True)
    return subprocess.call(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(_run_restricted())
