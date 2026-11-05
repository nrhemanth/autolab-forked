# Stops the dashboard, the Mara worker and this repo's Temporal.
# Refuses to go ahead silently while a Temporal workflow is still running.
. "$PSScriptRoot\LabCommon.ps1"
$Host.UI.RawUI.WindowTitle = 'Mara Stop-Lab'

Write-Host 'Mara lab stop' -ForegroundColor Cyan

# @() keeps a single process an array (Windows PowerShell unwraps it).
$dashboards = @(Get-DashboardProcess)
$workers = @(Get-WorkerProcess)
$temporal = @(Get-TemporalProcess)
if ($dashboards.Count -eq 0 -and $workers.Count -eq 0 -and $temporal.Count -eq 0) {
    Write-Ok 'Nothing from this repo is running. Nothing to stop.'
    Read-Host 'Press Enter to close' | Out-Null
    exit 0
}

Write-Step 'Checking that nothing is still running'
$busy = $false
if ($temporal.Count -eq 0) {
    Write-Note "This repo's Temporal is not running, so there are no workflows to check."
} else {
    $running = Get-RunningWorkflowCount
    if ($running -lt 0) {
        Write-Caution 'Could not ask Temporal for running workflows.'
        $busy = $true
    } elseif ($running -gt 0) {
        Write-Caution "$running Temporal workflow(s) still running. See $TemporalUiUrl."
        Write-Caution 'Stopping the worker does not stop a robot mid-move or an OT-2 run already started.'
        $busy = $true
    } else {
        Write-Ok 'No running Temporal workflows'
    }
}

Write-Host ''
if ($busy) {
    $answer = Read-Host 'Something may still be running. Type STOP to stop anyway, or Enter to cancel'
    if ($answer -cne 'STOP') { Write-Host 'Cancelled. Nothing was stopped.'; Read-Host 'Press Enter to close' | Out-Null; exit 0 }
} else {
    $answer = Read-Host 'Stop the dashboard, the worker and Temporal? [y/N]'
    if ($answer -notmatch '^\s*[yY]') { Write-Host 'Cancelled. Nothing was stopped.'; Read-Host 'Press Enter to close' | Out-Null; exit 0 }
}

Write-Step 'Stopping'
# Dashboard and worker first, so neither is left polling a server that has gone.
foreach ($group in @(@{ Name = 'Dashboard'; Processes = $dashboards }, @{ Name = 'Worker'; Processes = $workers }, @{ Name = 'Temporal'; Processes = $temporal })) {
    foreach ($process in $group.Processes) {
        try { Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop; Write-Ok "$($group.Name) process $($process.ProcessId) stopped" }
        catch { Write-Caution "$($group.Name) process $($process.ProcessId): $($_.Exception.Message)" }
    }
}

Write-Host ''
Write-Host 'Done. You can close the Mara tabs. temporal.db is kept for the next start.' -ForegroundColor Green
Read-Host 'Press Enter to close' | Out-Null
