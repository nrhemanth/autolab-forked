# One window/tab of the lab: Temporal, Worker or Dashboard.
# Start-Lab.ps1 opens these; you rarely run it directly.
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Temporal', 'Worker', 'Dashboard')]
    [string]$Role
)

. "$PSScriptRoot\LabCommon.ps1"
$Host.UI.RawUI.WindowTitle = "Mara $Role"
# Native tools write progress to stderr; that is not a failure here.
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $RepoDir
$env:PYTHONUNBUFFERED = '1'

switch ($Role) {
    'Temporal' {
        Write-Host "Temporal dev server | UI $TemporalUiUrl | SDK $TemporalAddress"
        Write-Host "Database: $TemporalDb"
        Write-Host 'Keep this tab open while experiments run. Stop it with Stop-Lab.'
        Write-Host ''
        & $TemporalExe server start-dev --ip 127.0.0.1 --port $TemporalPort --ui-port $TemporalUiPort --db-filename $TemporalDb
        Write-Host ''
        Write-Host "Temporal stopped (exit code $LASTEXITCODE)." -ForegroundColor Yellow
    }
    'Worker' {
        New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
        "=== worker started $(Get-Date -Format o)" | Set-Content -LiteralPath $WorkerLog -Encoding UTF8
        Write-Host 'Mara worker (drives the real hardware). Keep this tab open while experiments run. Stop it with Stop-Lab.'
        Write-Host ''
        # Shown here and copied to logs\worker.log, which Start-Lab reads to
        # confirm the worker came up.
        & uv run --extra hardware python -m mara_system.worker 2>&1 | ForEach-Object {
            $line = "$_"
            Write-Host $line
            try { Add-Content -LiteralPath $WorkerLog -Value $line -Encoding UTF8 } catch { }
        }
        $message = "=== worker exited (code $LASTEXITCODE) $(Get-Date -Format o)"
        try { Add-Content -LiteralPath $WorkerLog -Value $message -Encoding UTF8 } catch { }
        Write-Host ''
        Write-Host $message -ForegroundColor Yellow
    }
    'Dashboard' {
        Write-Host "Mara dashboard | $DashboardUrl"
        Write-Host 'Keep this tab open to use the dashboard. Stop it with Stop-Lab.'
        Write-Host ''
        # Same --extra as the worker, so uv never re-syncs the shared .venv
        # out from under the running worker.
        & uv run --extra hardware python -m mara_system.cli.dashboard
        Write-Host ''
        Write-Host "Dashboard stopped (exit code $LASTEXITCODE)." -ForegroundColor Yellow
    }
}
