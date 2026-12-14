#Requires -Version 5.1
<#
.SYNOPSIS
    Install the Unsloth Remote Task Scheduler task for the current user (Windows, no admin).

.DESCRIPTION
    Registers a per-user Task Scheduler task (default name UnslothRemote) that
    starts at logon, runs from the repository with the configured virtual
    environment interpreter, uses least privilege (Interactive, Limited
    RunLevel), restarts on failure (5 attempts, 1 minute apart) and has no
    execution time limit. No administrator rights are requested; the task never
    runs as SYSTEM or Highest.

    If your Task Scheduler policy refuses non-elevated registration, the script
    fails clearly and points at scripts\autostart\unsloth-remote-task.xml.in for
    an XML import (schtasks /Create /XML) or your Startup folder.

.PARAMETER RepoRoot
    Repository root (default: parent of scripts\).

.PARAMETER VenvDir
    Virtual environment directory (default: .venv, relative to the repository root).

.PARAMETER TaskName
    Task Scheduler task name (default: UnslothRemote).

.PARAMETER NoStart
    Register the task but do not start it now.

.PARAMETER DryRun
    Print the plan without registering anything.

.PARAMETER Help
    Show this help and exit.

.EXAMPLE
    .\scripts\autostart-install.ps1 -DryRun

.EXAMPLE
    .\scripts\autostart-install.ps1
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = "",
    [string]$VenvDir = ".venv",
    [string]$TaskName = "UnslothRemote",
    [switch]$NoStart,
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\autostart-install.ps1 [options]

Options:
  -RepoRoot DIR     Repository root (default: parent of scripts\)
  -VenvDir DIR      Virtual environment directory (default: .venv)
  -TaskName NAME    Task Scheduler task name (default: UnslothRemote)
  -NoStart          Register the task but do not start it now
  -DryRun           Print the plan without registering anything
  -Help             Show this help

Registers a per-user Task Scheduler task that starts at logon from this
repository and venv (python -m unsloth_remote.main), Interactive and Limited
run level (no admin, never SYSTEM/Highest), restart on failure 5 times every
minute, no execution time limit. Logs: logs\app.jsonl. Remove with
.\scripts\autostart-uninstall.ps1.
"@
    exit 0
}

if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
}
else {
    if (-not (Test-Path -LiteralPath $RepoRoot -PathType Container)) {
        Write-Host "[autostart] FAILED: repository directory not found: $RepoRoot" -ForegroundColor Red
        exit 1
    }
    $RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
}

function Resolve-RepoPath {
    param([string]$Path)
    if ([System.IO.Path]::IsPathRooted($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $Path))
}

$VenvPath = Resolve-RepoPath $VenvDir
$VenvPython = Join-Path $VenvPath "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    Write-Host "[autostart] FAILED: virtual environment python not found: $VenvPython" -ForegroundColor Red
    Write-Host "[autostart] Run scripts\install.ps1 in '$RepoRoot' first." -ForegroundColor Red
    exit 1
}

$userId = $env:USERNAME
if (-not [string]::IsNullOrWhiteSpace($env:USERDOMAIN)) {
    $userId = "$env:USERDOMAIN\$env:USERNAME"
}

Write-Host "[autostart] Repository: $RepoRoot"
Write-Host "[autostart] Task name:  $TaskName"
Write-Host "[autostart] Command:    $VenvPython -m unsloth_remote.main"
Write-Host "[autostart] WorkingDir: $RepoRoot"
Write-Host "[autostart] Principal:  $userId (Interactive, Limited RunLevel)"
Write-Host "[autostart] Trigger:    At logon for $userId"
Write-Host "[autostart] Restart:    on failure, 5 attempts, 1 minute apart, no time limit"

if ($DryRun) {
    Write-Host "[autostart] [dry-run] would create logs directory: $(Join-Path $RepoRoot 'logs')"
    Write-Host "[autostart] [dry-run] would register scheduled task '$TaskName'"
    if (-not $NoStart) {
        Write-Host "[autostart] [dry-run] would start scheduled task '$TaskName'"
    }
    Write-Host "[autostart] [dry-run] no change made"
    exit 0
}

if (-not (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)) {
    Write-Host "[autostart] FAILED: the ScheduledTasks PowerShell module is not available." -ForegroundColor Red
    Write-Host "[autostart] Import scripts\autostart\unsloth-remote-task.xml.in manually instead." -ForegroundColor Red
    exit 1
}

$logsDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path -LiteralPath $logsDir -PathType Container)) {
    New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
    Write-Host "[autostart] created: $logsDir"
}

try {
    $action = New-ScheduledTaskAction -Execute $VenvPython -Argument "-m unsloth_remote.main" -WorkingDirectory $RepoRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -MultipleInstances IgnoreNew `
        -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
    # PT0S = no execution time limit; the bot is a long-running process.
    $settings.ExecutionTimeLimit = "PT0S"
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description "Unsloth Remote (Telegram bridge and loopback MCP gateway)" -Force | Out-Null
    Write-Host "[autostart] registered scheduled task: $TaskName"
}
catch {
    Write-Host "[autostart] FAILED: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "[autostart] If Task Scheduler refuses non-elevated registration on this machine," -ForegroundColor Red
    Write-Host "[autostart] import scripts\autostart\unsloth-remote-task.xml.in (see docs\OPERATIONS.md)." -ForegroundColor Red
    exit 1
}

if (-not $NoStart) {
    try {
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "[autostart] started scheduled task: $TaskName"
    }
    catch {
        Write-Host "[autostart] WARNING: task registered but could not be started: $($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host "[autostart] Check logs\app.jsonl and run: Start-ScheduledTask -TaskName $TaskName"
    }
}

Write-Host ""
Write-Host "[autostart] Useful commands:"
Write-Host "  status:  Get-ScheduledTask -TaskName $TaskName"
Write-Host "  stop:    Stop-ScheduledTask -TaskName $TaskName"
Write-Host "  start:   Start-ScheduledTask -TaskName $TaskName"
Write-Host "  app log: $(Join-Path $RepoRoot 'logs\app.jsonl')"
Write-Host "  health:  .\scripts\healthcheck.ps1"
Write-Host "  remove:  .\scripts\autostart-uninstall.ps1"
Write-Host ""
Write-Host "[autostart] Done."
exit 0
