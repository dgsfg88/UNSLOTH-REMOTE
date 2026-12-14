#Requires -Version 5.1
<#
.SYNOPSIS
    Remove the Unsloth Remote Task Scheduler task (Windows, no admin).

.DESCRIPTION
    Stops the scheduled task (when running) and unregisters it. Idempotent: safe
    to run when the task is not installed. It does not remove data/, secrets/,
    logs/ or config.yaml; use scripts\uninstall.ps1 for the full removal.

.PARAMETER TaskName
    Task Scheduler task name (default: UnslothRemote).

.PARAMETER DryRun
    Print the plan without changing anything.

.PARAMETER Help
    Show this help and exit.

.EXAMPLE
    .\scripts\autostart-uninstall.ps1
#>
[CmdletBinding()]
param(
    [string]$TaskName = "UnslothRemote",
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\autostart-uninstall.ps1 [options]

Options:
  -TaskName NAME    Task Scheduler task name (default: UnslothRemote)
  -DryRun           Print the plan without changing anything
  -Help             Show this help

Stops the scheduled task when running and unregisters it (idempotent). Does not
remove data/, secrets/, logs/ or config.yaml; use scripts\uninstall.ps1 for the
full removal.
"@
    exit 0
}

function Write-Step {
    param([string]$Message)
    Write-Host "[autostart] $Message" -ForegroundColor Cyan
}

if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {
    Write-Host "[autostart] ScheduledTasks PowerShell module is not available."
    exit 0
}

$task = $null
try {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
}
catch {
    $task = $null
}

if ($null -eq $task) {
    Write-Step "scheduled task '$TaskName' is not installed"
    exit 0
}

Write-Step "task: $TaskName (state: $($task.State))"

if ($DryRun) {
    Write-Step "[dry-run] would stop scheduled task '$TaskName' when running"
    Write-Step "[dry-run] would unregister scheduled task '$TaskName'"
    Write-Step "[dry-run] no change made"
    exit 0
}

if ($task.State -eq "Running") {
    try {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        Start-Sleep -Seconds 2
        Write-Step "stopped: $TaskName"
    }
    catch {
        Write-Host "[autostart] WARNING: could not stop task '$TaskName': $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

try {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
    Write-Step "removed scheduled task: $TaskName"
}
catch {
    Write-Host "[autostart] FAILED: could not unregister task '$TaskName': $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}

Write-Step "Done. Data, secrets, logs and config.yaml were not touched."
exit 0
