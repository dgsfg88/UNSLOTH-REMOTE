#Requires -Version 5.1
<#
.SYNOPSIS
    Uninstall Unsloth Remote from this checkout (Windows, no admin required).

.DESCRIPTION
    Stops the documented service/process first (the UnslothRemote Task Scheduler
    task when present, then any matching Unsloth Remote process), then removes
    the virtual environment and unregisters the task. It KEEPS config.yaml,
    secrets/, data/ and logs/ unless -Purge is passed; purge requires typing
    PURGE (or -Yes for non-interactive use).

.PARAMETER VenvDir
    Virtual environment directory (default: .venv, relative to the repository root).

.PARAMETER TaskName
    Task Scheduler task name created by scripts\autostart-install.ps1
    (default: UnslothRemote).

.PARAMETER Purge
    Also remove data/, logs/, secrets/ and config.yaml. Requires confirmation.

.PARAMETER Yes
    Confirm -Purge without an interactive prompt (automation).

.PARAMETER DryRun
    Print the plan without changing anything.

.PARAMETER Help
    Show this help and exit.

.EXAMPLE
    .\scripts\uninstall.ps1

.EXAMPLE
    .\scripts\uninstall.ps1 -DryRun

.EXAMPLE
    .\scripts\uninstall.ps1 -Purge
#>
[CmdletBinding()]
param(
    [string]$VenvDir = ".venv",
    [string]$TaskName = "UnslothRemote",
    [switch]$Purge,
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\uninstall.ps1 [options]

Options:
  -VenvDir DIR      Virtual environment directory (default: .venv)
  -TaskName NAME    Scheduled task name (default: UnslothRemote)
  -Purge            Also remove data/, logs/, secrets/ and config.yaml
                    (requires typing PURGE, or -Yes for automation)
  -Yes              Confirm -Purge without an interactive prompt
  -DryRun           Print the plan; change nothing
  -Help             Show this help

Stops the scheduled task/process first, then removes the virtual environment and
unregisters the task. Keeps config.yaml, secrets/, data/, logs/ and the checkout
unless -Purge is passed. No admin rights are required.
"@
    exit 0
}

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path

function Write-Step {
    param([string]$Message)
    Write-Host "[uninstall] $Message" -ForegroundColor Cyan
}

function Write-Note {
    param([string]$Message)
    Write-Host "            $Message"
}

function Write-Problem {
    param([string]$Message)
    Write-Host "[uninstall] $Message" -ForegroundColor Yellow
}

function Stop-Uninstall {
    param([string]$Message)
    Write-Host ""
    Write-Host "[uninstall] FAILED: $Message" -ForegroundColor Red
    Write-Host "[uninstall] Nothing was removed." -ForegroundColor Red
    exit 1
}

function Resolve-RepoPath {
    param([string]$Path)
    if ([System.IO.Path]::IsPathRooted($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $Path))
}

$VenvPath = Resolve-RepoPath $VenvDir

function Get-AppProcesses {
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

function Get-AutostartTask {
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {
        return $null
    }
    try {
        return Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    }
    catch {
        return $null
    }
}

# ---------------------------------------------------------------------------
# 1. Plan (printed before any action)
# ---------------------------------------------------------------------------
Write-Step "Plan for $RepoRoot"

$task = Get-AutostartTask
if ($null -ne $task) {
    Write-Note "stop and unregister scheduled task: $TaskName (state: $($task.State))"
}

$processes = @(Get-AppProcesses)
if ($processes.Count -gt 0) {
    $pids = ($processes | ForEach-Object { $_.ProcessId }) -join " "
    Write-Note "stop running Unsloth Remote process id(s): $pids"
}
else {
    Write-Note "no running Unsloth Remote process found"
}

$venvPresent = $false
if (Test-Path -LiteralPath $VenvPath -PathType Container) {
    if (-not (Test-Path -LiteralPath (Join-Path $VenvPath "pyvenv.cfg") -PathType Leaf)) {
        Stop-Uninstall "'$VenvPath' exists but is not a virtual environment (no pyvenv.cfg); refusing to remove it."
    }
    if ($VenvPath -eq $RepoRoot) {
        Stop-Uninstall "refusing to remove unsafe virtual environment path: $VenvPath"
    }
    $venvPresent = $true
    Write-Note "remove virtual environment: $VenvPath"
}
else {
    Write-Note "virtual environment: $VenvPath (absent, nothing to remove)"
}

$purgeTargets = @()
if ($Purge) {
    foreach ($item in @("data", "logs", "secrets")) {
        $path = Join-Path $RepoRoot $item
        if (Test-Path -LiteralPath $path) {
            $purgeTargets += $path
            Write-Note "PURGE: remove directory $path"
        }
    }
    $configPath = Join-Path $RepoRoot "config.yaml"
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        $purgeTargets += $configPath
        Write-Note "PURGE: remove file $configPath"
    }
}
else {
    Write-Note "keep: config.yaml, secrets/, data/, logs/"
}
Write-Note "keep: repository checkout $RepoRoot (remove it yourself if desired)"

if ($DryRun) {
    Write-Step "[dry-run] no change made"
    exit 0
}

# ---------------------------------------------------------------------------
# 2. Purge confirmation (before any action)
# ---------------------------------------------------------------------------
if ($Purge -and -not $Yes) {
    Write-Host ""
    Write-Host "[uninstall] PURGE permanently deletes data/, logs/, secrets/ and config.yaml."
    $answer = Read-Host "[uninstall] Type PURGE to confirm"
    if ($answer -cne "PURGE") {
        Stop-Uninstall "purge was not confirmed; nothing was changed."
    }
}

# ---------------------------------------------------------------------------
# 3. Stop documented service and process
# ---------------------------------------------------------------------------
if ($null -ne $task) {
    if ($task.State -eq "Running") {
        Write-Step "Stopping scheduled task: $TaskName"
        try {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
            Start-Sleep -Seconds 2
        }
        catch {
            Write-Problem "could not stop task '$TaskName': $($_.Exception.Message)"
        }
    }
    Write-Step "Unregistering scheduled task: $TaskName"
    try {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        Write-Note "unregistered: $TaskName"
    }
    catch {
        Write-Problem "could not unregister task '$TaskName': $($_.Exception.Message)"
        Write-Note "You can remove it manually with: Unregister-ScheduledTask -TaskName $TaskName"
    }
}

$processes = @(Get-AppProcesses)
if ($processes.Count -gt 0) {
    $pids = ($processes | ForEach-Object { $_.ProcessId })
    Write-Step "Stopping Unsloth Remote process id(s): $($pids -join ' ')"
    foreach ($process in $processes) {
        try {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
        }
        catch {
            Write-Problem "could not stop process $($process.ProcessId): $($_.Exception.Message)"
        }
    }
    Start-Sleep -Seconds 2
}

# ---------------------------------------------------------------------------
# 4. Remove virtual environment (package) and optional purge targets
# ---------------------------------------------------------------------------
if ($venvPresent) {
    Write-Step "Removing virtual environment: $VenvPath"
    try {
        Remove-Item -LiteralPath $VenvPath -Recurse -Force -ErrorAction Stop
        Write-Note "removed: $VenvPath"
    }
    catch {
        Stop-Uninstall "could not remove '$VenvPath': $($_.Exception.Message). Close any process using it and run this script again."
    }
}

if ($Purge) {
    foreach ($path in $purgeTargets) {
        Write-Step "Purging: $path"
        try {
            Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop
        }
        catch {
            Stop-Uninstall "could not remove '$path': $($_.Exception.Message)"
        }
    }
}
else {
    Write-Step "Kept: config.yaml, secrets/, data/, logs/"
}

Write-Host ""
Write-Step "Keep: repository checkout $RepoRoot"
Write-Step "Done."
exit 0
