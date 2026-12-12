"""Execute the Windows recipe on disposable trees without a Dev Drive or network dependency.

Extend the sample suite for end-to-end harness behavior; use the path helpers
for deterministic hardware-probe and filesystem failure cases.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

# Only Windows can exercise this PowerShell recipe and its filesystem locks.
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell harness")
# Locate the production harness rather than a test-only copy.
TOOLS = Path(__file__).resolve().parents[2] / "tools"
# Avoid machine-local profiles or interactive prompts in subprocesses.
PS_ARGS = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]


@pytest.fixture(scope="module")
def recipe_venv(tmp_path_factory):
    prefix = Path(sys.prefix)
    if (prefix / "Scripts" / "python.exe").is_file():
        return prefix
    # Direct invocations outside a virtual environment can reuse installed test dependencies.
    path = tmp_path_factory.mktemp("recipe-venv")
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(path)],
                   check=True, timeout=90)
    return path


@pytest.fixture
def recipe(tmp_path, recipe_venv):
    tree = tmp_path / "tree"
    (tree / "tools").mkdir(parents=True)
    for name in ("testenv.ps1", "testenv_windows_paths.ps1"):
        shutil.copy2(TOOLS / name, tree / "tools" / name)
    tests = tree / "pc-sync" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_sample.py").write_text(
        "import os, tempfile\n"
        "from pathlib import Path\n"
        "def test_sample(tmp_path):\n"
        "    temp = Path(tempfile.gettempdir()).resolve()\n"
        "    assert all(Path(os.environ[k]).resolve() == temp for k in ('TEMP', 'TMP', 'TMPDIR'))\n"
        "    assert temp.parent == tmp_path.parent.parent.resolve()\n"
        "    assert os.environ.get('TESTENV_SAMPLE_FAIL') != '1', 'EVIDENCE_SENTINEL'\n",
        encoding="utf-8",
    )
    local, explicit, ram, inherited = (tmp_path / n for n in ("harness-local", "explicit root", "ram", "inherited"))
    for path in (local, explicit, ram, inherited):
        path.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "SPOOLWARDEN_TEST", "FK_TEST")) and k != "PYTHONPATH"}
    env.update(LOCALAPPDATA=str(local), SPOOLWARDEN_TEST_VENV=str(recipe_venv),
               SPOOLWARDEN_TEST_ROOT=str(explicit), SPOOLWARDEN_TEST_RAMDIR=str(ram), TMPDIR=str(inherited))
    return tree, local, explicit, ram, env


def invoke_recipe(recipe, *arguments, **overrides):
    tree, _, _, _, env = recipe
    return subprocess.run(
        [*PS_ARGS, "-File", str(tree / "tools" / "testenv.ps1"), "-Workers", "0", *arguments],
        cwd=tree, env={**env, **overrides}, capture_output=True, text=True, errors="replace", timeout=90,
    )


def read_announced_path(result, label):
    return Path(next(line[len(label):].strip() for line in result.stdout.splitlines() if line.startswith(label)))


@pytest.mark.parametrize("choice", ["explicit", "ram", "off", "missing", "file"])
def test_precedence_and_cleanup(recipe, choice):
    tree, local, explicit, ram, _ = recipe
    overrides = {}
    expected = explicit
    if choice == "ram":
        overrides["SPOOLWARDEN_TEST_ROOT"] = ""
        expected = ram
    elif choice == "off":
        overrides["SPOOLWARDEN_TEST_ROOT"] = "off"
        expected = None
    elif choice in ("missing", "file"):
        unavailable = tree / choice
        if choice == "file":
            unavailable.write_text("not a directory", encoding="utf-8")
        overrides["SPOOLWARDEN_TEST_ROOT"] = str(unavailable)
        expected = None
    result = invoke_recipe(recipe, **overrides)
    assert result.returncode == 0, result.stdout + result.stderr
    run = read_announced_path(result, "==> test root:")
    evidence = read_announced_path(result, "==> retained evidence:")
    if expected is None:
        assert run.parent.parent == local / "filament-kit"
        assert run.name == "work"
    else:
        assert run.parent == expected
    assert not run.exists()
    assert explicit.is_dir() and ram.is_dir()
    assert evidence.is_dir() and ET.parse(evidence / "pc-sync.xml").getroot() is not None
    assert (evidence / "pc-sync.log").stat().st_size > 0
    if choice in ("missing", "file"):
        assert "using the local cache" in result.stdout


def test_duplicate_suite_names_are_rejected(recipe):
    result = invoke_recipe(recipe, "-Only", "pc-sync,PC-SYNC")
    assert result.returncode != 0, result.stdout + result.stderr
    assert "without duplicates" in result.stderr


def test_failed_run_and_relative_results_preserve_evidence(recipe):
    tree, _, explicit, _, _ = recipe
    failed = invoke_recipe(recipe, TESTENV_SAMPLE_FAIL="1", SPOOLWARDEN_TESTENV_RESULTS="reports")
    assert failed.returncode == 1, failed.stdout + failed.stderr
    run = read_announced_path(failed, "==> test root:")
    first = read_announced_path(failed, "==> retained evidence:")
    assert run.parent == explicit and not run.exists()
    original = (first / "pc-sync.xml").read_bytes()
    assert b"EVIDENCE_SENTINEL" in original
    assert (tree / "reports" / "pc-sync.xml").read_bytes() == original
    passed = invoke_recipe(recipe, SPOOLWARDEN_TESTENV_RESULTS="reports")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    second = read_announced_path(passed, "==> retained evidence:")
    assert first != second
    assert (first / "pc-sync.xml").read_bytes() == original
    assert (tree / "reports" / "pc-sync.xml").read_bytes() == (second / "pc-sync.xml").read_bytes()
    assert (first / "pc-sync.log").stat().st_size > 0


def test_shared_parent_survives_and_locked_output_is_refused(tmp_path):
    # Stub only the hardware query; use real filesystem creation, cleanup and exclusive handles.
    command = r"""
$ErrorActionPreference = 'Stop'
. $env:TEST_HELPER
function Test-TestenvDevDrive { return $true }
$dev = Join-Path $env:TEST_BASE 'dev'
$keepA = Join-Path $env:TEST_BASE 'keep-a'
$keepB = Join-Path $env:TEST_BASE 'keep-b'
$null = [IO.Directory]::CreateDirectory($keepA)
$null = [IO.Directory]::CreateDirectory($keepB)
$a = New-TestenvScratch $keepA 'run-a' '' '' $dev
$b = New-TestenvScratch $keepB 'run-b' '' '' $dev
if ((Split-Path $a -Parent) -ne $dev -or (Split-Path $b -Parent) -ne $dev) { throw 'auto selection failed' }
Set-Content -LiteralPath (Join-Path $b 'sentinel') -Value 'owned by B'
if (-not (Remove-TestenvScratch $a)) { throw 'A cleanup failed' }
if (-not (Test-Path -LiteralPath (Join-Path $b 'sentinel'))) { throw 'B was damaged' }
if (-not (Remove-TestenvScratch $b)) { throw 'B cleanup failed' }
if (-not (Test-Path -LiteralPath $dev -PathType Container)) { throw 'shared parent was removed' }
# A directory left by a failed PG teardown must not be recursively destroyed.
$c = New-TestenvScratch $keepA 'run-c' '' '' $dev
$pg = Join-Path $c 'temp\fkpg-gw0-stale'
$null = [IO.Directory]::CreateDirectory($pg)
if ((Remove-TestenvScratch $c) -or -not (Test-Path -LiteralPath $pg)) { throw 'PG data was deleted' }
# A failed auto-root creation must fall back without deleting an existing file.
$blocked = Join-Path $env:TEST_BASE 'blocked'
Set-Content -LiteralPath $blocked -Value 'keep'
$d = New-TestenvScratch $keepB 'run-d' '' '' $blocked
if ($d -ne (Join-Path $keepB 'work') -or (Get-Content -LiteralPath $blocked) -ne 'keep') { throw 'bad fallback' }
if (-not (Remove-TestenvScratch $d)) { throw 'fallback cleanup failed' }
function Test-TestenvDevDrive { return $false }
$unusedDev = Join-Path $env:TEST_BASE 'unused-dev'
$e = New-TestenvScratch $keepB 'run-e' '' '' $unusedDev
if ($e -ne (Join-Path $keepB 'work') -or (Test-Path -LiteralPath $unusedDev)) { throw 'failed probe did not fall back' }
if (-not (Remove-TestenvScratch $e)) { throw 'failed-probe cleanup failed' }
$lockPath = Join-Path $env:TEST_BASE 'results.lock'
$lock = Open-TestenvLock $lockPath
try {
    $refused = $false
    try {
        $other = Open-TestenvLock $lockPath
        $other.Dispose()
    } catch {
        if ($_ -notmatch 'Another test run holds') { throw }
        $refused = $true
    }
    if (-not $refused) { throw 'second writer obtained exclusive lock' }
} finally {
    $lock.Dispose()
}
$again = Open-TestenvLock $lockPath
$again.Dispose()
"""
    result = subprocess.run([*PS_ARGS, "-Command", command],
                            env={**os.environ, "TEST_HELPER": str(TOOLS / "testenv_windows_paths.ps1"),
                                 "TEST_BASE": str(tmp_path)}, capture_output=True,
                            text=True, errors="replace", timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
