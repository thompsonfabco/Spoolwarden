# Shared scratch parents and lock files outlive every invocation.

function Open-TestenvLock([string]$Path, [int]$WaitSeconds = 0) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try {
            return [IO.File]::Open($Path, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        } catch {
            $code = $_.Exception.GetBaseException().HResult -band 0xffff
            if ($code -notin @(32, 33)) { throw } # sharing/lock violation, not permission or disk errors
            if ($clock.Elapsed.TotalSeconds -ge $WaitSeconds) {
                throw "Another test run holds $Path"
            }
            Start-Sleep -Milliseconds 200
        }
    }
}

function Test-TestenvDevDrive {
    try {
        if (-not (Test-Path -LiteralPath 'T:\' -PathType Container -ErrorAction Stop)) { return $false }
        $output = & cmd.exe /d /c 'fsutil devdrv query T: 2>nul'
        if ($LASTEXITCODE -eq 0) {
            return [bool]($output -match 'is a (trusted )?developer volume')
        }
    } catch {
        # The runner may not have permission to query volume information.
    }
    Write-Warning 'Cannot query T: as a Dev Drive; using the local cache.'
    return $false
}

function New-TestenvScratchDirectory([string]$Path) {
    # A full GUID names the run; never adopt a pre-existing directory.
    if (Test-Path -LiteralPath $Path) { throw "Test run directory already exists: $Path" }
    New-Item -ItemType Directory -Path $Path -ErrorAction Stop | Out-Null
    try {
        $null = [IO.Directory]::CreateDirectory((Join-Path $Path 'temp'))
    } catch {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
        throw
    }
    return $Path
}

function New-TestenvScratch([string]$Keep, [string]$RunName, [string]$TestRoot, [string]$RamRoot,
                            [string]$DevRoot = 'T:\fk') {
    $chosen = if ($TestRoot) { $TestRoot } elseif ($RamRoot) { $RamRoot } else { '' }
    $automatic = -not $chosen
    if ($automatic -and (Test-TestenvDevDrive)) { $chosen = $DevRoot }
    if ($chosen -and $chosen -ne 'off') {
        try {
            if ($automatic) {
                $null = [IO.Directory]::CreateDirectory($chosen)
            }
            $directory = Get-Item -LiteralPath $chosen -ErrorAction Stop
            if (-not $directory.PSIsContainer) { throw 'not a directory' }
            if ($automatic -and ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'automatic test root is a reparse point'
            }
            return (New-TestenvScratchDirectory (Join-Path $directory.FullName $RunName))
        } catch {
            Write-Warning "Cannot use test root '$chosen': $_; using the local cache."
        }
    }
    return (New-TestenvScratchDirectory (Join-Path $Keep 'work'))
}

function Test-TestenvPathWithin([string]$Path, [string]$Parent) {
    $a = [IO.Path]::GetFullPath($Path).TrimEnd([char[]]@('\', '/'))
    $b = [IO.Path]::GetFullPath($Parent).TrimEnd([char[]]@('\', '/'))
    return ($a.Equals($b, [StringComparison]::OrdinalIgnoreCase) -or
            $a.StartsWith($b + '\', [StringComparison]::OrdinalIgnoreCase))
}

function Remove-TestenvScratch([string]$Path) {
    if (-not $Path) { return $true }
    try {
        if (-not (Test-Path -LiteralPath $Path -ErrorAction Stop)) { return $true }
        # Do not remove cluster data if a PostgreSQL worker could not complete teardown.
        if (Get-ChildItem -LiteralPath (Join-Path $Path 'temp') -Directory -Filter 'fkpg-*' -ErrorAction Stop) {
            Write-Warning "PostgreSQL scratch remains; retained for investigation: $Path"
            return $false
        }
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
        return $true
    } catch {
        Write-Warning "Test scratch cleanup failed; retained at '$Path': $_"
        return $false
    }
}
