# Shared settings and helpers for the Mara launch scripts. Dot-source it:
#   . "$PSScriptRoot\LabCommon.ps1"
# Runs Temporal, the worker and the dashboard natively -- no Docker.
# Worker settings (DOBOT_IP, TSURU_PORT, MARA_SKIP_*, DATALAB_API_KEY, ...)
# belong in the repo's .env, which mara_system.worker loads itself.

$ErrorActionPreference = 'Stop'

$RepoDir = Split-Path -Parent $PSScriptRoot

function Get-LabSetting([string]$Name, [string]$Default) {
    $value = [Environment]::GetEnvironmentVariable($Name)
    if ($value) { return $value }
    return $Default
}

# Temporal binary: MARA_TEMPORAL_EXE, else bin\temporal.exe (not in git),
# else a `temporal` CLI on PATH.
function Resolve-TemporalExe {
    $configured = Get-LabSetting 'MARA_TEMPORAL_EXE' ''
    if ($configured) { return $configured }
    $local = Join-Path $RepoDir 'bin\temporal.exe'
    if (Test-Path -LiteralPath $local -PathType Leaf) { return $local }
    $onPath = Get-Command temporal -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    return $local
}

$TemporalExe = Resolve-TemporalExe
$TemporalDb = Join-Path $RepoDir 'temporal.db'
# mara_system's CLIs and worker connect to localhost:7233, so the port is fixed.
$TemporalPort = 7233
$TemporalAddress = "127.0.0.1:$TemporalPort"
$TemporalUiPort = 8233
$TemporalUiUrl = "http://127.0.0.1:$TemporalUiPort"

$DashboardPort = 8001
$DashboardUrl = "http://localhost:$DashboardPort"

$LogDir = Join-Path $RepoDir 'logs'
$WorkerLog = Join-Path $LogDir 'worker.log'
$WorkerReadyText = 'Mara workers started'

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "== $Text" -ForegroundColor Cyan
}
function Write-Ok([string]$Text) { Write-Host "   OK   $Text" -ForegroundColor Green }
function Write-Note([string]$Text) { Write-Host "   ..   $Text" }
function Write-Caution([string]$Text) { Write-Host "   !!   $Text" -ForegroundColor Yellow }
function Stop-Lab-WithError([string]$Text) {
    Write-Host ''
    Write-Host "STOPPED: $Text" -ForegroundColor Red
    Write-Host ''
    Read-Host 'Press Enter to close' | Out-Null
    exit 1
}

function Test-LocalPort([int]$Port, [int]$TimeoutMs = 500) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $attempt = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $attempt.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
        $client.EndConnect($attempt)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

# Command line of whatever process is listening on $Port, or $null.
function Get-PortOwnerCommandLine([int]$Port) {
    $listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $listener) { return $null }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($listener.OwningProcess)" -ErrorAction SilentlyContinue
    if ($process) { return $process.CommandLine }
    return $null
}

function Get-PythonProcess([string]$Module) {
    @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'uv.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$Module*" })
}
function Get-WorkerProcess { Get-PythonProcess 'mara_system.worker' }
function Get-DashboardProcess { Get-PythonProcess 'mara_system.cli.dashboard' }

# Only this repo's Temporal (started with this repo's temporal.db) -- never
# another lab's dev server that happens to be running on the same PC.
function Get-TemporalProcess {
    @(Get-CimInstance Win32_Process -Filter "Name = 'temporal.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*start-dev*' -and $_.CommandLine -like "*$TemporalDb*" })
}

# Number of Temporal workflows still running, or -1 if Temporal can't be asked.
function Get-RunningWorkflowCount {
    if (-not (Test-LocalPort $TemporalPort)) { return -1 }
    try {
        $out = & $TemporalExe workflow count --address $TemporalAddress -q "ExecutionStatus='Running'" 2>$null
        $match = [regex]::Match(($out -join "`n"), 'Total:\s*(\d+)')
        if ($match.Success) { return [int]$match.Groups[1].Value }
    } catch { }
    return -1
}

# Opens one role (Temporal, Worker, Dashboard) as a tab in a "Mara" Windows
# Terminal window, or as its own PowerShell window if Windows Terminal is absent.
function Open-LabWindow([string]$Role) {
    $script = Join-Path $PSScriptRoot 'Lab-Window.ps1'
    $wt = Get-Command wt.exe -ErrorAction SilentlyContinue
    if ($wt) {
        & $wt.Source -w Mara new-tab --title "Mara $Role" powershell.exe -NoProfile -NoExit -ExecutionPolicy Bypass -File $script -Role $Role
    } else {
        Start-Process powershell.exe -ArgumentList @('-NoProfile', '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', "`"$script`"", '-Role', $Role)
    }
}
