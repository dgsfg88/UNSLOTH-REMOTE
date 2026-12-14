#Requires -Version 5.1
<#
.SYNOPSIS
    Health check for Unsloth Remote (Windows).

.DESCRIPTION
    Checks: process/scheduled task state, loopback gateway TCP port, Studio
    GET /api/health, SQLite database file presence, and recent ERROR/CRITICAL
    log entries in logs/app.jsonl. Never prints secrets or configuration values.

    Exit codes:
      0  healthy
      1  degraded (one or more checks did not pass)
      2  check failed (bad usage or required tool missing)

.PARAMETER VenvDir
    Virtual environment directory (default: .venv, relative to the repository root).

.PARAMETER GatewayPort
    Loopback gateway port to probe (default: 8790).

.PARAMETER StudioUrl
    Studio health URL (default: http://127.0.0.1:8888/api/health).

.PARAMETER DbPath
    SQLite database file, relative to the repository root
    (default: data/unsloth_remote.db).

.PARAMETER LogPath
    JSON log file, relative to the repository root (default: logs/app.jsonl).

.PARAMETER WindowMinutes
    Recent-error window in minutes (default: 60).

.PARAMETER TimeoutSeconds
    Network probe timeout in seconds (default: 3).

.PARAMETER TaskName
    Scheduled task name to inspect (default: UnslothRemote).

.PARAMETER Help
    Show this help and exit.

.EXAMPLE
    .\scripts\healthcheck.ps1

.EXAMPLE
    .\scripts\healthcheck.ps1 -GatewayPort 8790 -WindowMinutes 120
#>
[CmdletBinding()]
param(
    [string]$VenvDir = ".venv",
    [int]$GatewayPort = 8790,
    [string]$StudioUrl = "http://127.0.0.1:8888/api/health",
    [string]$DbPath = "data/unsloth_remote.db",
    [string]$LogPath = "logs/app.jsonl",
    [int]$WindowMinutes = 60,
    [int]$TimeoutSeconds = 3,
    [string]$TaskName = "UnslothRemote",
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\healthcheck.ps1 [options]

Options:
  -VenvDir DIR          Virtual environment directory (default: .venv)
  -GatewayPort N        Loopback gateway port to probe (default: 8790)
  -StudioUrl URL        Studio health URL (default: http://127.0.0.1:8888/api/health)
  -DbPath PATH          SQLite database file (default: data/unsloth_remote.db)
  -LogPath PATH         JSON log file (default: logs/app.jsonl)
  -WindowMinutes N      Recent-error window in minutes (default: 60)
  -TimeoutSeconds S     Network probe timeout in seconds (default: 3)
  -TaskName NAME        Scheduled task name (default: UnslothRemote)
  -Help                 Show this help

Checks process/service state, gateway port, Studio /api/health, database presence
and recent ERROR/CRITICAL log entries. Exit codes: 0 healthy, 1 degraded,
2 check failed. No secret value is printed.
"@
    exit 0
}

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$HelperPath = Join-Path $PSScriptRoot "ops_helper.py"

function Resolve-RepoPath {
    param([string]$Path)
    if ([System.IO.Path]::IsPathRooted($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $Path))
}

function Find-HelperPython {
    param([string]$VenvPath)
    $candidates = @(
        (Join-Path $VenvPath "Scripts\python.exe"),
        (Join-Path $VenvPath "bin/python")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            & $candidate -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            if ($null -eq $LASTEXITCODE -or $LASTEXITCODE -eq 0) {
                return $candidate
            }
        }
    }
    foreach ($name in @("python", "py", "python3")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($null -eq $command) { continue }
        $prefix = @()
        if ($name -eq "py") { $prefix = @("-3") }
        try {
            & $command.Source @prefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            if ($null -eq $LASTEXITCODE -or $LASTEXITCODE -eq 0) {
                return $command.Source
            }
        }
        catch {
            continue
        }
    }
    return $null
}

function Invoke-Helper {
    param([string[]]$Arguments)
    $output = & $script:HelperPython $HelperPath @Arguments 2>&1
    $code = $LASTEXITCODE
    return [pscustomobject]@{
        Output   = (($output | Out-String).Trim())
        ExitCode = $code
    }
}

function Get-AppProcesses {
    param([string]$VenvPath)
    $found = @()
    $processes = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    foreach ($process in @($processes)) {
        if ($null -eq $process) { continue }
        if ($process.ProcessId -eq $PID) { continue }
        $commandLine = [string]$process.CommandLine
        if ([string]::IsNullOrWhiteSpace($commandLine)) { continue }
        $isApp = $false
        if ($commandLine -match "unsloth_remote\.main") {
            $isApp = $true
        }
        elseif ($commandLine -match "unsloth-remote(\.exe)?") {
            if ($commandLine -match [regex]::Escape($VenvPath)) {
                $isApp = $true
            }
        }
        if ($isApp) {
            $found += $process
        }
    }
    return $found
}

if (-not (Test-Path -LiteralPath $HelperPath -PathType Leaf)) {
    Write-Host "[failed] helper script missing: $HelperPath"
    exit 2
}

$VenvPath = Resolve-RepoPath $VenvDir
$HelperPython = Find-HelperPython -VenvPath $VenvPath
if ($null -eq $HelperPython) {
    Write-Host "[failed] no Python 3.11+ interpreter found for the health probes"
    exit 2
}

$degraded = $false

function Write-Pass {
    param([string]$Message)
    Write-Host "[ok] $Message"
}

function Write-Degraded {
    param([string]$Message)
    Write-Host "[degraded] $Message"
    $script:degraded = $true
}

Write-Host "[healthcheck] repository $RepoRoot"

# 1. Installation / process / service state
$venvPython = Join-Path $VenvPath "Scripts\python.exe"
if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
    Write-Pass "installation: virtual environment present"
}
else {
    Write-Degraded "installation: virtual environment missing ($VenvPath)"
}

$task = $null
if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    }
    catch {
        $task = $null
    }
}
$processes = @(Get-AppProcesses -VenvPath $VenvPath)
if ($null -ne $task -and $task.State -eq "Running") {
    Write-Pass "process: scheduled task $TaskName is running"
}
elseif ($processes.Count -gt 0) {
    Write-Pass "process: running (pid count: $($processes.Count))"
}
else {
    Write-Degraded "process: not running (scheduled task inactive and no matching process)"
}

# 2. Loopback gateway port
$probe = Invoke-Helper -Arguments @(
    "probe-gateway", "--host", "127.0.0.1", "--port", "$GatewayPort",
    "--timeout", "$TimeoutSeconds"
)
if ($probe.ExitCode -eq 0 -and $probe.Output -eq "reachable") {
    Write-Pass "gateway: 127.0.0.1:$GatewayPort reachable"
}
else {
    Write-Degraded "gateway: 127.0.0.1:$GatewayPort not reachable"
}

# 3. Studio /api/health
$studioProbe = Invoke-Helper -Arguments @("probe-http", "--url", $StudioUrl, "--timeout", "$TimeoutSeconds")
if ($studioProbe.ExitCode -eq 0) {
    Write-Pass "studio: $StudioUrl ($($studioProbe.Output))"
}
else {
    Write-Degraded "studio: $StudioUrl unhealthy ($($studioProbe.Output))"
}

# 4. Database file presence
$dbAbs = Resolve-RepoPath $DbPath
$dbOk = $false
if (Test-Path -LiteralPath $dbAbs -PathType Leaf) {
    $item = Get-Item -LiteralPath $dbAbs
    if ($item.Length -gt 0) { $dbOk = $true }
}
if ($dbOk) {
    Write-Pass "database: present ($DbPath)"
}
else {
    Write-Degraded "database: missing or empty ($DbPath)"
}

# 5. Recent log errors
$logResult = Invoke-Helper -Arguments @(
    "count-errors", "--root", $RepoRoot, "--log", $LogPath,
    "--window-minutes", "$WindowMinutes"
)
if ($logResult.ExitCode -ne 0) {
    Write-Degraded "logs: log file not found ($LogPath)"
}
else {
    $state = ""
    $errors = "unknown"
    foreach ($line in ($logResult.Output -split "`r?`n")) {
        if ($line -like "state=*") { $state = $line.Substring(6) }
        elseif ($line -like "errors=*") { $errors = $line.Substring(7) }
    }
    if ($state -eq "present" -and $errors -eq "0") {
        Write-Pass "logs: 0 ERROR/CRITICAL entries in last ${WindowMinutes}m ($LogPath)"
    }
    elseif ($state -eq "present") {
        Write-Degraded "logs: $errors ERROR/CRITICAL entries in last ${WindowMinutes}m ($LogPath)"
    }
    else {
        Write-Degraded "logs: log file not found ($LogPath)"
    }
}

Write-Host ""
if ($degraded) {
    Write-Host "[healthcheck] result: degraded"
    exit 1
}
Write-Host "[healthcheck] result: healthy"
exit 0
