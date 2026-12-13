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
# passes --durations=60 first, so its 60 slowest test phases are listed; a --durations of your own comes later and wins.
# The recipe owns --basetemp and --junitxml; select the roots with the environment settings below. Each run
# writes a junit XML (<suite>.xml, server-audit.xml) to SPOOLWARDEN_TESTENV_RESULTS, by default results\ in the run folder under
# %LOCALAPPDATA%\filament-kit, separate from the scratch directory. Relative result paths are relative to the invocation
# directory. Use a fresh explicit results folder for each run; existing XML and concurrent writers are refused. Each run
# prints its clock time at start and at end.
# SPOOLWARDEN_TEST_ROOT takes an existing scratch folder or "off" for the cache. Otherwise use SPOOLWARDEN_TEST_RAMDIR,
# then a trusted Dev Drive at T:\fk when confirmed. Scratch allocation failures fall back to the cache.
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
# The suite name also becomes a directory and report filename; it must not escape either root.
if (-not $Only.Count) { throw "At least one test suite is required" }
foreach ($suite in $Only) {
    if ($suite -notmatch '^[A-Za-z0-9][A-Za-z0-9_-]*$' -or -not (Test-Path -LiteralPath (Join-Path $root $suite) -PathType Container)) {
        throw "Unknown test suite: $suite"
    }
}
if (@($Only | Group-Object).Count -ne $Only.Count) { throw "Duplicate test suites are not supported" }
if ($PytestArgs -match '^(--basetemp|--junit-?xml)(=|$)' -or $PytestArgs -contains '--') {
    throw "Use SPOOLWARDEN_TEST_ROOT and SPOOLWARDEN_TESTENV_RESULTS, not pytest's scratch/report options"
}
$cache = Join-Path $env:LOCALAPPDATA "filament-kit"
New-Item -ItemType Directory -Force $cache | Out-Null

$python = @(if (Get-Command py -ErrorAction SilentlyContinue) { @("py", "-3") } else { "python" })      # @() keeps the one-element case an array
$pyExe = $python[0]
$pyArgs = @($python | Select-Object -Skip 1)
$version = & $pyExe @pyArgs --version
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^Python 3\.') { throw "Could not run Python 3: $pyExe" }
$text = (Get-Content -Raw (Join-Path $root "server\pyproject.toml")) + (Get-Content -Raw (Join-Path $root "server\spoolwarden\enterprise-requirements.txt")) + (Get-Content -Raw (Join-Path $root "pc-sync\pyproject.toml")) + $version
$sha = [System.Security.Cryptography.SHA256]::Create()
$hash = -join ($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text)) | Select-Object -First 8 | ForEach-Object { $_.ToString("x2") })
$venv = Join-Path $cache "venv-$hash"
$env:PIP_CACHE_DIR = Join-Path $cache "pip"

# All processes sharing this cache use the same on-disk lock, including across login sessions.
# Hold it only while checking/building the venv; the suite itself runs without the lock.
$lockPath = "$venv.lock"
$lock = $null
$deadline = [DateTime]::UtcNow.AddMinutes(15)
while (-not $lock) {
    try {
        $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
    } catch {
        $reason = $_.Exception.GetBaseException()
        # Retry only Win32 sharing/lock violations, not permission, disk or other I/O errors.
        if ($reason -isnot [IO.IOException] -or ($reason.HResult -band 0xffff) -notin @(32, 33)) { throw }
        if ([DateTime]::UtcNow -ge $deadline) { throw "Timed out waiting for test venv lock: $lockPath" }
        Start-Sleep -Milliseconds 250
    }
}
try {
    if (-not (Test-Path -LiteralPath (Join-Path $venv '.done') -PathType Leaf)) {
        # Released launchers use only this named mutex. Coordinate with them on a cold cache,
        # then recheck the marker in case a released launcher finished while we waited.
        $mutex = New-Object System.Threading.Mutex($false, "Global\spoolwarden-testenv-$hash")
        $held = $false
        try {
            $remaining = $deadline - [DateTime]::UtcNow
            if ($remaining -gt [TimeSpan]::Zero) {
                try { $held = $mutex.WaitOne($remaining) }
                catch [System.Threading.AbandonedMutexException] { $held = $true }
            }
            if (-not $held) { throw "Timed out waiting for the test venv mutex: $venv" }
            if (-not (Test-Path -LiteralPath (Join-Path $venv '.done') -PathType Leaf)) {
                Write-Host "==> building the test venv ($venv)"
                if (Test-Path -LiteralPath $venv) { Remove-Item -LiteralPath $venv -Recurse -Force }
                # from a copy: pip leaves build\ in what it builds
                $src = Join-Path $cache ("src-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
                New-Item -ItemType Directory -Path $src | Out-Null
                try {
                    Copy-Item -Recurse -LiteralPath (Join-Path $root "server") -Destination $src
                    Copy-Item -Recurse -LiteralPath (Join-Path $root "pc-sync") -Destination $src
                    & $pyExe @pyArgs -m venv $venv
                    if ($LASTEXITCODE -ne 0) { throw "Could not create the test venv" }
                    # The SAML and LDAP tests need the hashed enterprise extra.
                    & (Join-Path $venv "Scripts\python.exe") -m pip install -q --require-hashes --only-binary :all: -r "$src\server\spoolwarden\enterprise-requirements.txt"
                    if ($LASTEXITCODE -ne 0) { throw "Could not install the enterprise test requirements" }
                    & (Join-Path $venv "Scripts\python.exe") -m pip install -q "$src\server[test,web,enterprise]" "$src\pc-sync[test]"
                    if ($LASTEXITCODE -ne 0) { throw "Could not install the test packages" }
                } finally {
                    Remove-Item -LiteralPath $src -Recurse -Force
                }
                New-Item -ItemType File -Path (Join-Path $venv '.done') | Out-Null
            }
        } finally {
            if ($held) { $mutex.ReleaseMutex() }
            $mutex.Dispose()
        }
    }
} finally {
    $lock.Dispose()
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
# The CLI groups unbroken 32-digit hex tokens for display. Keep scratch paths literal in diagnostics.
$runName = "run-" + [guid]::NewGuid().ToString("D")
$keep = Join-Path $cache $runName
$workName = $runName -replace '^run-', 'work-'
# Explicit root (including off) wins over RAMDIR; either setting disables auto-detection.
# Missing or unwritable selected roots fall straight back to the cache, never to a lower-priority override.
$devRoot = "T:\fk"
$testRoot = if ($env:SPOOLWARDEN_TEST_ROOT) { $env:SPOOLWARDEN_TEST_ROOT } elseif ($env:SPOOLWARDEN_TEST_RAMDIR) { $env:SPOOLWARDEN_TEST_RAMDIR } else { "" }
if (-not $testRoot) {
    try {
        $probe = & (Join-Path $env:SystemRoot "System32\fsutil.exe") devdrv query T: 2>$null
        # Only opt in automatically when trust is positively established. Localized or unknown output uses the cache.
        if ($LASTEXITCODE -eq 0 -and ($probe -match '^\s*This is a trusted developer volume\.?\s*$')) {
            New-Item -ItemType Directory -Force -Path $devRoot | Out-Null
            $item = Get-Item -LiteralPath $devRoot -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Automatic test root is a reparse point" }
            $testRoot = $devRoot
        } else {
            Write-Host "note: trusted Dev Drive T: not confirmed; using the cache (set SPOOLWARDEN_TEST_ROOT to override)"
        }
    } catch {
        Write-Warning "Dev Drive unavailable; using the cache: $_"
    }
}
if (-not $testRoot -or $testRoot -eq 'off') { $testRoot = $cache }
$run = $null
$resultsLock = $null
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$oldTmpDir = $env:TMPDIR  # Python checks TMPDIR before TEMP and TMP.
$summary = @()
$failed = $false
# Invoke-Pytest NAME PYTEST-ARGS...: one pytest run, with its junit XML, the 60 slowest phases and its clock times; its exit code
function Invoke-Pytest {
    $name = $args[0]
    $runArgs = @($args | Select-Object -Skip 1)
    Write-Host ("==> {0} start {1:HH:mm:ss}" -f $name, (Get-Date))
    # Out-Host: pytest's lines go to the console as they come, not into the return value
    & $py -m pytest -q -rfEs -p no:cacheprovider --durations=60 @runArgs @PytestArgs "--basetemp=$run\$name" "--junitxml=$results\$name.xml" | Out-Host
    $code = $LASTEXITCODE
    Write-Host ("==> {0} end {1:HH:mm:ss}, exit {2}" -f $name, (Get-Date), $code)
    return $code
}
try {
    # Resolve reports before changing location. Never remove any report directory in cleanup.
    if ($env:SPOOLWARDEN_TESTENV_RESULTS) {
        $provider = $null
        $drive = $null
        $results = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:SPOOLWARDEN_TESTENV_RESULTS, [ref]$provider, [ref]$drive)
        if ($provider.Name -ne 'FileSystem') { throw "Results must be a filesystem directory" }
        $results = [IO.Directory]::CreateDirectory($results).FullName
        # The lock file stays: unlinking a lock pathname between holders is unsafe.
        try {
            $resultsLock = [IO.File]::Open((Join-Path $results '.testenv-results.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
        } catch {
            throw "Cannot lock result directory '$results'; choose a writable, separate directory: $_"
        }
        # Never mistake XML from a prior invocation for evidence of this one.
        if (Get-ChildItem -LiteralPath $results -Filter "*.xml" -File -Force) {
            throw "Result directory already contains XML; choose a fresh directory: $results"
        }
    } else {
        New-Item -ItemType Directory -Path $keep | Out-Null
        $results = (New-Item -ItemType Directory -Path (Join-Path $keep 'results')).FullName
    }
    Write-Host "junit XML: $results"
    # Only a successful creation confers ownership of a scratch directory. Leave shared roots in place.
    foreach ($candidate in @($testRoot, $cache)) {
        try {
            $parent = Get-Item -LiteralPath $candidate -Force
            if ($parent.PSProvider.Name -ne 'FileSystem' -or -not $parent.PSIsContainer) { throw "Not a filesystem directory" }
            $run = (New-Item -ItemType Directory -Path (Join-Path $parent.FullName $workName)).FullName
            New-Item -ItemType Directory -Path (Join-Path $run 'temp') | Out-Null
            break
        } catch {
            # Do not delete a pre-existing directory if creation itself failed.
            if ($run) {
                [IO.Directory]::Delete($run, $true)
                $run = $null
            }
            if ($candidate -eq $cache) { throw }
            Write-Warning "Cannot use test root '$candidate'; falling back to '$cache': $_"
        }
    }
    $env:TEMP = Join-Path $run 'temp'
    $env:TMP = $env:TEMP
    $env:TMPDIR = $env:TEMP
    Write-Host "==> test root: $run"
    foreach ($suite in $Only) {
        Write-Host "`n==> $suite"
        $started = Get-Date
        Push-Location -LiteralPath (Join-Path $root $suite)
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
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:TMPDIR = $oldTmpDir
    try {
        if ($run) {
            # .NET recursive deletion does not descend through directory junctions.
            try { [IO.Directory]::Delete($run, $true) }
            catch [IO.DirectoryNotFoundException] { Write-Verbose "Scratch already gone: $run" }
            catch {
                Write-Warning "Could not remove scratch '$run': $_"
                $failed = $true
            }
        }
    } finally {
        if ($resultsLock) { $resultsLock.Dispose() }
    }
}
Write-Host "`n==> summary"
$summary | ForEach-Object { Write-Host $_ }
Write-Host "junit XML: $results"
if ($failed) { exit 1 }
exit 0
