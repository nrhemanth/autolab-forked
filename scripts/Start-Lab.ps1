# Starts Temporal, the Mara worker and the dashboard natively (no Docker).
# Reuses any of them that are already running.
param(
    # Start Temporal and the worker only.
    [switch]$NoDashboard
)

. "$PSScriptRoot\LabCommon.ps1"
$Host.UI.RawUI.WindowTitle = 'Mara Start-Lab'

Write-Host 'Mara lab start' -ForegroundColor Cyan

Write-Step 'Checking this PC'
if (-not (Test-Path -LiteralPath $TemporalExe -PathType Leaf)) {
    Stop-Lab-WithError "Temporal not found: $TemporalExe. Copy temporal.exe into bin\, put the temporal CLI on PATH, or set MARA_TEMPORAL_EXE."
}
Write-Ok "Temporal ($TemporalExe)"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Stop-Lab-WithError 'uv is not on PATH. Install uv or open a terminal where uv works.'
}
Write-Ok 'uv'
# Tsubame (the Tsuru PL station) is optional: its driver comes from a sibling ..\Tsuru checkout and is installed
# here only when that folder exists. Without it the worker starts with Tsubame left out (see its device table).
$tsuruDir = Join-Path (Split-Path -Parent $RepoDir) 'Tsuru'
if (Test-Path -LiteralPath $tsuruDir) {
    Write-Note "Tsuru checkout found - installing its driver"
    Push-Location $RepoDir
    & uv sync --extra hardware --inexact | Out-Null
    & uv pip install -e $tsuruDir | Out-Null
    $tsuruCode = $LASTEXITCODE
    Pop-Location
    if ($tsuruCode -ne 0) { Stop-Lab-WithError "Installing the Tsuru driver from $tsuruDir failed (uv pip install -e)." }
    Write-Ok 'Tsuru driver'
} else {
    Write-Caution "No Tsuru checkout at $tsuruDir - the worker runs without Tsubame (the PL station)."
}
if (Test-Path -LiteralPath (Join-Path $RepoDir '.env') -PathType Leaf) {
    Write-Ok '.env'
} else {
    Write-Caution 'No .env in the repo root. The worker will use its built-in defaults and has no DATALAB_API_KEY.'
}

Write-Step 'Temporal'
if (Test-LocalPort $TemporalPort) {
    if (@(Get-TemporalProcess).Count -gt 0) {
        Write-Ok "Already running on $TemporalAddress - reusing it"
    } else {
        # Most likely another lab's Temporal (e.g. CuspAI's) on the same PC.
        $owner = Get-PortOwnerCommandLine $TemporalPort
        if (-not $owner) { $owner = '(unknown process)' }
        Stop-Lab-WithError "Port $TemporalPort is already used by something other than this repo's Temporal: $owner. Stop it first; Mara workflows must not go into another lab's database."
    }
} else {
    if (Test-Path -LiteralPath $TemporalDb -PathType Leaf) {
        Write-Note "Using existing database $TemporalDb"
    } else {
        Write-Caution "No temporal.db yet - Temporal will create $TemporalDb (expected on the first start only)."
    }
    Open-LabWindow 'Temporal'
    Write-Note 'Starting...'
    $deadline = (Get-Date).AddSeconds(60)
    while (-not (Test-LocalPort $TemporalPort)) {
        if ((Get-Date) -gt $deadline) { Stop-Lab-WithError 'Temporal did not start within 60 s. See the "Mara Temporal" tab.' }
        Start-Sleep -Milliseconds 500
    }
    Write-Ok "Running on $TemporalAddress | UI $TemporalUiUrl"
}

Write-Step 'Worker'
if (@(Get-WorkerProcess).Count -gt 0) {
    Write-Ok 'Already running - reusing it'
} else {
    if (Test-Path -LiteralPath $WorkerLog) { Remove-Item -LiteralPath $WorkerLog -Force }
    Open-LabWindow 'Worker'
    Write-Note 'Starting (connects to whatever is on: Dobot, hotplates, Tsuru if installed; the first start can take a minute while uv sets up the environment)...'
    $deadline = (Get-Date).AddSeconds(180)
    $ready = $false
    while (-not $ready) {
        if ((Get-Date) -gt $deadline) { Stop-Lab-WithError "The worker did not report '$WorkerReadyText' within 3 minutes. See the ""Mara Worker"" tab." }
        Start-Sleep -Seconds 1
        $log = ''
        try { $log = (Get-Content -LiteralPath $WorkerLog -Raw -ErrorAction Stop) } catch { continue }
        if ($log -match '=== worker exited') { Stop-Lab-WithError 'The worker exited during start-up (often a device that is off or on the wrong port). See the "Mara Worker" tab and logs\worker.log.' }
        $ready = $log -match [regex]::Escape($WorkerReadyText)
    }
    $skips = [regex]::Match($log, '\[Skip flags\][^\r\n]*').Value
    if ($skips) { Write-Note $skips }
    Write-Ok 'Worker running'
}

if (-not $NoDashboard) {
    Write-Step 'Dashboard'
    if (@(Get-DashboardProcess).Count -gt 0) {
        Write-Ok "Already running - $DashboardUrl"
    } elseif (Test-LocalPort $DashboardPort) {
        Write-Caution "Port $DashboardPort is in use by another program, so the dashboard was not started."
    } else {
        Open-LabWindow 'Dashboard'
        Write-Note 'Starting...'
        $deadline = (Get-Date).AddSeconds(90)
        while (-not (Test-LocalPort $DashboardPort)) {
            if ((Get-Date) -gt $deadline) { Stop-Lab-WithError 'The dashboard did not start within 90 s. See the "Mara Dashboard" tab.' }
            Start-Sleep -Milliseconds 500
        }
        Write-Ok "Running - $DashboardUrl"
    }
}

Write-Host ''
Write-Host 'Ready.' -ForegroundColor Green
Write-Host "  Temporal UI: $TemporalUiUrl"
if (-not $NoDashboard) { Write-Host "  Dashboard:   $DashboardUrl" }
Write-Host '  CLI starters (batch_starter, two_step_starter, ...) work from any terminal in this folder.'
Write-Host '  When finished: Stop-Lab stops the dashboard, the worker and Temporal.'
Write-Host ''
Read-Host 'Press Enter to close this window (the lab keeps running)' | Out-Null
