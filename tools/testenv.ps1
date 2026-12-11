# The test recipe on Windows, where the PC sync's DPAPI and file lock are real: the same idea as tools/testenv.sh.
#
#   powershell -ExecutionPolicy Bypass -File tools\testenv.ps1 [-Only pc-sync,server] [-Workers auto] [-AuditWorkers 8] [-PytestArgs a,b]
#
# The default is pc-sync, which is what Windows proves and what the Windows workflows run. The server runs on Linux; it can be added
# with -Only pc-sync,server, where its golden build needs the Python CI uses (3.12). -Only tests runs the design checks of the
# root tests/ folder (the token files' equality and contrast; on Linux they are in testenv.sh's "other" suite).
#
# The server is two runs, as in testenv.sh: everything but the tests marked browser_audit on -Workers, then those (Node + Chrome) on
# -AuditWorkers (default SPOOLWARDEN_TESTENV_AUDIT_WORKERS, else 8). A browser that times out starting DevTools fails its test, so a count
# set too high shows as errors, never as a pass. Every test of a browser lane file (tools/testenv_plugin/sw_lanes.py: test_hub_*.py,
# test_alerts_ui.py and the others named there) carries that mark, so none of them runs in the -Workers run. The one command:
# testenv.ps1 -Only server
# Every parallel run hands out tests with --dist=worksteal, as testenv.sh does: an idle worker takes queued tests from a busy one.
# -PytestArgs go to every pytest run after the recipe's own, separated by commas as -Only is (-PytestArgs "-k,test_x"). Every run
# passes --durations=60 first, so its 60 slowest test phases are listed; a --durations of your own comes later and wins. Each run
# writes a junit XML (<suite>.xml, server-audit.xml) to SPOOLWARDEN_TESTENV_RESULTS, by default results\ in the run folder under
# %LOCALAPPDATA%\filament-kit, which is kept when the rest of the run folder goes; the summary's last line names it. Each run
# prints its clock time at start and at end.
# Enterprise PostgreSQL store tests skip on Windows unless SPOOLWARDEN_PG_BIN (or the old FK_PG_BIN) points to a local PostgreSQL 16-18 bin folder.
#
# It reuses a venv under %LOCALAPPDATA%\filament-kit while server\pyproject.toml, pc-sync\pyproject.toml and the Python version
# stay the same, and the program under test is always this tree's (PYTHONPATH). Exit code non-zero if a suite failed.
param(
    [string[]]$Only = @("pc-sync"),
    [string]$Workers = "auto",
    [string]$AuditWorkers = $(if ($env:SPOOLWARDEN_TESTENV_AUDIT_WORKERS) { $env:SPOOLWARDEN_TESTENV_AUDIT_WORKERS } else { "8" }),
    [string[]]$PytestArgs = @()
)
# The harness's settings were renamed; a runner or runbook that still sets an old name would get the defaults silently.
$OldPrefix = 'FK'                           # the prefix the harness settings had before the rename
Get-ChildItem Env: | Where-Object { $_.Name -match "^$($OldPrefix)_(TESTENV_|TEST_RAMDIR$|TEST_ROOT$|TEST_VENV$|SUITE_TIMEOUT$|PG_CLONE_|E2E_)" } | ForEach-Object {
    Write-Warning "$($_.Name) is an old name and is ignored; set SPOOLWARDEN_$($_.Name.Substring($OldPrefix.Length + 1)) instead"
}

$ErrorActionPreference = "Stop"
# powershell -File hands "pc-sync,server" over as one string
$Only = @($Only | ForEach-Object { $_ -split "," })
$PytestArgs = @($PytestArgs | ForEach-Object { $_ -split "," } | Where-Object { $_ -ne "" })
$root = Split-Path -Parent $PSScriptRoot
$cache = Join-Path $env:LOCALAPPDATA "filament-kit"
New-Item -ItemType Directory -Force $cache | Out-Null

$python = if (Get-Command py -ErrorAction SilentlyContinue) { @("py", "-3") } else { @("python") }
$pyExe = $python[0]
$pyArgs = @($python | Select-Object -Skip 1)
$version = & $pyExe @pyArgs --version
$text = (Get-Content -Raw (Join-Path $root "server\pyproject.toml")) + (Get-Content -Raw (Join-Path $root "server\spoolwarden\enterprise-requirements.txt")) + (Get-Content -Raw (Join-Path $root "pc-sync\pyproject.toml")) + $version
$sha = [System.Security.Cryptography.SHA256]::Create()
$hash = -join ($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text)) | Select-Object -First 8 | ForEach-Object { $_.ToString("x2") })
$venv = Join-Path $cache "venv-$hash"
$env:PIP_CACHE_DIR = Join-Path $cache "pip"

if (-not (Test-Path (Join-Path $venv ".done"))) {
    Write-Host "==> building the test venv ($venv)"
    if (Test-Path $venv) { Remove-Item -Recurse -Force $venv }
    # from a copy: pip leaves build\ in what it builds
    $src = Join-Path $cache ("src-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    New-Item -ItemType Directory $src | Out-Null
    Copy-Item -Recurse (Join-Path $root "server") $src
    Copy-Item -Recurse (Join-Path $root "pc-sync") $src
    & $pyExe @pyArgs -m venv $venv
    # the enterprise extra first, from the hashed file `modules apply` installs: the SAML and LDAP tests need it
    & (Join-Path $venv "Scripts\python.exe") -m pip install -q --require-hashes --only-binary :all: -r "$src\server\spoolwarden\enterprise-requirements.txt"
    $built = $LASTEXITCODE
    if ($built -eq 0) {
        & (Join-Path $venv "Scripts\python.exe") -m pip install -q "$src\server[test,web,enterprise]" "$src\pc-sync[test]"
        $built = $LASTEXITCODE
    }
    Remove-Item -Recurse -Force $src
    if ($built -ne 0) { Write-Error "could not build the test venv" }
    New-Item -ItemType File (Join-Path $venv ".done") | Out-Null
}

# Tests that run a shell script need Git's bash. A plain `bash` on Windows can be WSL's, which can't read these paths.
$git = Get-Command git -ErrorAction SilentlyContinue
if ($git) {
    $bin = Join-Path (Split-Path -Parent (Split-Path -Parent $git.Source)) "bin"
    if (Test-Path (Join-Path $bin "bash.exe")) { $env:PATH = "$bin;$env:PATH" }
}
$pgBinRaw = if ($env:SPOOLWARDEN_PG_BIN) { $env:SPOOLWARDEN_PG_BIN } else { $env:FK_PG_BIN }   # the new name first, then the old one
if ($pgBinRaw) {
    $pgBin = $pgBinRaw.Trim()
    if ($pgBin) {
        $pgLib = Join-Path (Split-Path -Parent $pgBin) "lib"
        if (Test-Path -PathType Container $pgLib) { $env:PATH = "$pgLib;$env:PATH" }
        $env:PATH = "$pgBin;$env:PATH"
    }
}
$env:PYTHONPATH = (Join-Path $root "server") + ";" + (Join-Path $root "pc-sync") + ";" + (Join-Path $root "tools\testenv_plugin")
$env:PYTHONDONTWRITEBYTECODE = "1"
$py = Join-Path $venv "Scripts\python.exe"
$runName = "run-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
$keep = Join-Path $cache $runName
New-Item -ItemType Directory $keep | Out-Null
$run = $keep
# The test root holds the run folder, every --basetemp and %TEMP%, where sw_pg makes each worker's throwaway PostgreSQL
# cluster; the junit XML stays under $cache so it outlives the run. It is SPOOLWARDEN_TEST_ROOT if set (an existing folder, or
# "off" for $cache), else SPOOLWARDEN_TEST_RAMDIR (a RAM disk, for example R:\), else T:\fk when T: is a Dev Drive: NTFS and its
# filter stack serialize small-file work across workers, a Dev Drive (ReFS) does not. Otherwise, or if the folder is missing: $cache.
$devRoot = "T:\fk"  # the default test root on a Dev Drive T:
$testRoot = if ($env:SPOOLWARDEN_TEST_ROOT) { $env:SPOOLWARDEN_TEST_ROOT } elseif ($env:SPOOLWARDEN_TEST_RAMDIR) { $env:SPOOLWARDEN_TEST_RAMDIR } else { "" }  # chosen test root; "" until a Dev Drive is found
if (-not $testRoot -and ((cmd /c "fsutil devdrv query T: 2>nul") -match "is a (trusted )?developer volume")) {
    New-Item -ItemType Directory -Force $devRoot | Out-Null
    $testRoot = $devRoot
}
if ($testRoot -and $testRoot -ne "off") {
    if (Test-Path -PathType Container $testRoot) {
        $run = Join-Path $testRoot $runName
        New-Item -ItemType Directory $run | Out-Null
        $env:TEMP = Join-Path $run "temp"
        $env:TMP = $env:TEMP
        New-Item -ItemType Directory $env:TEMP | Out-Null
    } else {
        Write-Host "note: the test root $testRoot does not exist; the run stays in $cache"
    }
}
Write-Host "==> test root: $run"
$results = if ($env:SPOOLWARDEN_TESTENV_RESULTS) { $env:SPOOLWARDEN_TESTENV_RESULTS } else { Join-Path $keep "results" }
New-Item -ItemType Directory -Force $results | Out-Null
$summary = @()
$failed = $false
# Invoke-Pytest NAME PYTEST-ARGS...: one pytest run, with its junit XML, the 60 slowest phases and its clock times; its exit code
function Invoke-Pytest {
    $name = $args[0]
    $runArgs = @($args | Select-Object -Skip 1)
    Write-Host ("==> {0} start {1:HH:mm:ss}" -f $name, (Get-Date))
    # Out-Host: pytest's lines go to the console as they come, not into the return value
    & $py -m pytest -q -rfEs -p no:cacheprovider --durations=60 "--junitxml=$results\$name.xml" @runArgs @PytestArgs | Out-Host
    $code = $LASTEXITCODE
    Write-Host ("==> {0} end {1:HH:mm:ss}, exit {2}" -f $name, (Get-Date), $code)
    return $code
}
foreach ($suite in $Only) {
    Write-Host "`n==> $suite"
    $started = Get-Date
    Push-Location (Join-Path $root $suite)
    try {
        if ($suite -eq "server") {
            $rc = Invoke-Pytest $suite -p sw_pg -n $Workers --dist=worksteal -m "not browser_audit" "--basetemp=$run\$suite"
            $audit = Invoke-Pytest "$suite-audit" -p sw_pg -n $AuditWorkers --dist=worksteal -m browser_audit "--basetemp=$run\$suite-audit"
            if ($audit -ne 0) { $rc = $audit }
        } else {
            $rc = Invoke-Pytest $suite -n $Workers --dist=worksteal "--basetemp=$run\$suite"
        }
    } finally {
        Pop-Location
    }
    if ($rc -ne 0) { $failed = $true }
    $word = if ($rc -eq 0) { "ok" } else { "FAIL" }
    $summary += "{0,-5} {1,-8} {2,5}s" -f $word, $suite, [int]((Get-Date) - $started).TotalSeconds
}
# the junit XML stays; the rest of the run folder goes
if ($run -ne $keep) { Remove-Item -Recurse -Force $run -ErrorAction SilentlyContinue }
# T:\fk goes too once no other run is using it
if ($testRoot -eq $devRoot -and -not (Get-ChildItem -Force $devRoot -ErrorAction SilentlyContinue)) { Remove-Item -Force $devRoot -ErrorAction SilentlyContinue }
$kept = Join-Path $keep "results"
Get-ChildItem -Force $keep | Where-Object { $_.FullName -ne $kept } | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
if (-not (Get-ChildItem -Force $keep)) { Remove-Item -Force $keep -ErrorAction SilentlyContinue }
Write-Host "`n==> summary"
$summary | ForEach-Object { Write-Host $_ }
Write-Host "junit XML: $results"
if ($failed) { exit 1 }
exit 0
