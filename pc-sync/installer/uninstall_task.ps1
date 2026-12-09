<#
.SYNOPSIS
Removes the scheduled task "Spoolwarden sync", and "filament-kit sync" of a release from before the rename (run by
the uninstaller). Nothing to do when they are gone.
#>
$ErrorActionPreference = 'Stop'

foreach ($TaskName in @('Spoolwarden sync', 'filament-kit sync')) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $task) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "Removed scheduled task '$TaskName'."
    } else {
        Write-Output "Scheduled task '$TaskName' is not registered."
    }
}
exit 0
