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
# -PytestArgs go to every pytest run, separated by commas as -Only is (-PytestArgs "-k,test_x"). Scratch and JUnit paths are fixed. Every run
# passes --durations=60 first, so its 60 slowest test phases are listed; a --durations of your own comes later and wins. Each run
# writes JUnit XML and a console log to an invocation-specific results\ folder under %LOCALAPPDATA%\filament-kit.
# SPOOLWARDEN_TESTENV_RESULTS additionally receives copies under the usual suite names, exclusively locked during the run.
# The summary names the retained evidence. Each run prints its clock time at start and at end.
# Scratch selection: SPOOLWARDEN_TEST_ROOT (off disables relocation), SPOOLWARDEN_TEST_RAMDIR, detected T:\fk, then local cache.
# The shared scratch parent is never removed; only this invocation's work directory is removed.
# Enterprise PostgreSQL store tests skip on Windows unless SPOOLWARDEN_PG_BIN (or the old FK_PG_BIN) points to a local PostgreSQL 16-18 bin folder.
#
# It reuses a venv under %LOCALAPPDATA%\filament-kit while server\pyproject.toml, pc-sync\pyproject.toml and the Python version
# stay the same, and the program under test is always this tree's (PYTHONPATH). SPOOLWARDEN_TEST_VENV may name an existing
# Windows venv to use without building or deleting it. Exit code non-zero if a suite or scratch cleanup failed.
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
. (Join-Path $PSScriptRoot "testenv_windows_paths.ps1")
# powershell -File hands "pc-sync,server" over as one string
$Only = @($Only | ForEach-Object { $_ -split "," } | ForEach-Object { $_.ToLowerInvariant() })
$PytestArgs = @($PytestArgs | ForEach-Object { $_ -split "," } | Where-Object { $_ -ne "" })
if ($Only.Count -eq 0 -or ($Only | Where-Object { $_ -notin @("pc-sync", "server", "tests") }) -or @($Only | Select-Object -Unique).Count -ne $Only.Count) {
    throw "-Only must select pc-sync, server, or tests, without duplicates"
}
$root = Split-Path -Parent $PSScriptRoot
$cache = Join-Path $env:LOCALAPPDATA "filament-kit"
New-Item -ItemType Directory -Force $cache | Out-Null

$env:PIP_CACHE_DIR = Join-Path $cache "pip"
if ($env:SPOOLWARDEN_TEST_VENV) {
    $venv = (Get-Item -LiteralPath $env:SPOOLWARDEN_TEST_VENV -ErrorAction Stop).FullName
    if (-not (Test-Path -LiteralPath (Join-Path $venv "Scripts\python.exe") -PathType Leaf)) {
        throw "SPOOLWARDEN_TEST_VENV must name an existing Windows virtual environment"
    }
} else {
    $python = if (Get-Command py -ErrorAction SilentlyContinue) { @("py", "-3") } else { @("python") }
    $pyExe = $python[0]
    $pyArgs = @($python | Select-Object -Skip 1)
    $version = & $pyExe @pyArgs --version
    if ($LASTEXITCODE -ne 0) { throw "could not identify Python" }
    $text = (Get-Content -Raw (Join-Path $root "server\pyproject.toml")) + (Get-Content -Raw (Join-Path $root "server\spoolwarden\enterprise-requirements.txt")) + (Get-Content -Raw (Join-Path $root "pc-sync\pyproject.toml")) + $version
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $hash = -join ($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text)) | Select-Object -First 8 | ForEach-Object { $_.ToString("x2") })
    $sha.Dispose()
    $venv = Join-Path $cache "venv-$hash"
    # Recheck .done while holding a lock shared by runs from every checkout.
    $buildLock = Open-TestenvLock (Join-Path $cache "venv-$hash.lock") 600
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $venv ".done"))) {
            Write-Host "==> building the test venv ($venv)"
            if (Test-Path -LiteralPath $venv) { Remove-Item -LiteralPath $venv -Recurse -Force }
            $src = Join-Path $cache ("src-" + [guid]::NewGuid().ToString("N"))
            New-Item -ItemType Directory $src | Out-Null
            try {
                Copy-Item -Recurse (Join-Path $root "server") $src
                Copy-Item -Recurse (Join-Path $root "pc-sync") $src
                & $pyExe @pyArgs -m venv $venv
                if ($LASTEXITCODE -ne 0) { throw "could not create the test venv" }
                & (Join-Path $venv "Scripts\python.exe") -m pip install -q --require-hashes --only-binary :all: -r "$src\server\spoolwarden\enterprise-requirements.txt"
                if ($LASTEXITCODE -ne 0) { throw "could not install enterprise requirements" }
                & (Join-Path $venv "Scripts\python.exe") -m pip install -q "$src\server[test,web,enterprise]" "$src\pc-sync[test]"
                if ($LASTEXITCODE -ne 0) { throw "could not build the test venv" }
                New-Item -ItemType File (Join-Path $venv ".done") | Out-Null
            } finally {
                Remove-Item -LiteralPath $src -Recurse -Force
            }
        }
    } finally {
        $buildLock.Dispose()
    }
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
$runName = "run-" + [guid]::NewGuid().ToString("N")
$keep = Join-Path $cache $runName
New-Item -ItemType Directory $keep | Out-Null
$run = $null
$results = Join-Path $keep "results"
$published = $null
$resultLock = $null
$oldTemp = @{ TEMP = $env:TEMP; TMP = $env:TMP; TMPDIR = $env:TMPDIR }
$summary = @()
$failed = $false
# Invoke-Pytest NAME PYTEST-ARGS...: one pytest run, with its junit XML, the 60 slowest phases and its clock times; its exit code
function Invoke-Pytest {
    $name = $args[0]
    $runArgs = @($args | Select-Object -Skip 1)
    Write-Host ("==> {0} start {1:HH:mm:ss}" -f $name, (Get-Date))
    # Preserve stdout and stderr without treating native stderr as a terminating PowerShell error.
    $oldPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $py -m pytest -q -rfEs -p no:cacheprovider --durations=60 @runArgs @PytestArgs "--junitxml=$results\$name.xml" "--basetemp=$run\$name" 2>&1 |
            Tee-Object -FilePath "$results\$name.log" -ErrorAction Stop | Out-Host
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $oldPreference
    }
    if (-not (Test-Path -LiteralPath "$results\$name.xml" -PathType Leaf)) {
        Write-Warning "Missing JUnit evidence for $name"
        if ($code -eq 0) { $code = 1 }
    }
    Write-Host ("==> {0} end {1:HH:mm:ss}, exit {2}" -f $name, (Get-Date), $code)
    return $code
}
try {
    New-Item -ItemType Directory $results | Out-Null
    $run = New-TestenvScratch $keep $runName $env:SPOOLWARDEN_TEST_ROOT $env:SPOOLWARDEN_TEST_RAMDIR
    $env:TEMP = Join-Path $run "temp"
    $env:TMP = $env:TEMP
    $env:TMPDIR = $env:TEMP
    Write-Host "==> test root: $run"
    Write-Host "==> retained evidence: $results"
    if ($env:SPOOLWARDEN_TESTENV_RESULTS) {
        # Resolve relative paths before changing into any suite directory.
        $published = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:SPOOLWARDEN_TESTENV_RESULTS)
        if (Test-TestenvPathWithin $published $run) {
            throw "SPOOLWARDEN_TESTENV_RESULTS must not be inside disposable test scratch"
        }
        if (-not (Test-TestenvPathWithin $published $results) -or -not (Test-TestenvPathWithin $results $published)) {
            $null = [IO.Directory]::CreateDirectory($published)
            $resultLock = Open-TestenvLock (Join-Path $published ".testenv.lock")
        } else {
            $published = $null
        }
    }
    foreach ($suite in $Only) {
        Write-Host "`n==> $suite"
        $started = Get-Date
        Push-Location (Join-Path $root $suite)
        try {
            if ($suite -eq "server") {
                $rc = Invoke-Pytest $suite -p sw_pg -n $Workers --dist=worksteal -m "not browser_audit"
                $audit = Invoke-Pytest "$suite-audit" -p sw_pg -n $AuditWorkers --dist=worksteal -m browser_audit
                if ($audit -ne 0) { $rc = $audit }
            } else {
                $rc = Invoke-Pytest $suite -n $Workers --dist=worksteal
            }
        } finally {
            Pop-Location
        }
        if ($rc -ne 0) { $failed = $true }
        $word = if ($rc -eq 0) { "ok" } else { "FAIL" }
        $summary += "{0,-5} {1,-8} {2,5}s" -f $word, $suite, [int]((Get-Date) - $started).TotalSeconds
    }
} finally {
    # Evidence was written outside scratch, even if pytest or setup terminates unexpectedly.
    try {
        if ($resultLock) {
            Get-ChildItem -LiteralPath $results -File | ForEach-Object {
                Copy-Item -LiteralPath $_.FullName -Destination $published -Force -ErrorAction Stop
            }
        }
    } finally {
        if ($resultLock) { $resultLock.Dispose() }
        foreach ($name in $oldTemp.Keys) {
            [Environment]::SetEnvironmentVariable($name, $oldTemp[$name], "Process")
        }
        if (-not (Remove-TestenvScratch $run)) { $failed = $true }
    }
}
Write-Host "`n==> summary"
$summary | ForEach-Object { Write-Host $_ }
Write-Host "console logs: $results"
if ($published) { Write-Host "results copy: $published" }
Write-Host "junit XML: $results"
if ($failed) { exit 1 }
exit 0
