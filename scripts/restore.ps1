#Requires -Version 5.1
<#
.SYNOPSIS
    Restore Unsloth Remote state from a backup (Windows).

.DESCRIPTION
    Refuses to run while Unsloth Remote is active (scheduled task or matching
    process). Requires explicit confirmation (typing RESTORE) unless -Yes is
    passed. Verifies manifest checksums and the SQLite integrity check before
    touching any file. Saves the current database and config.yaml as pre-restore
    copies. Never prints secret values (secrets/ is not part of a backup).

.PARAMETER BackupDir
    Backup directory created by scripts\backup.ps1 (e.g. data\backups\ops\ops-20261214-120000).
    Relative paths are resolved against the repository root.

.PARAMETER DbPath
    SQLite database file (default: data/unsloth_remote.db).

.PARAMETER MediaDir
    Media directory (default: data/media).

.PARAMETER ConfigPath
    Configuration file (default: config.yaml).

.PARAMETER VenvDir
    Virtual environment directory (default: .venv).

.PARAMETER TaskName
    Scheduled task name checked for an active service (default: UnslothRemote).

.PARAMETER Yes
    Confirm restore without the interactive RESTORE prompt (automation).

.PARAMETER DryRun
    Verify the backup and print the plan; change nothing.

.PARAMETER Help
    Show this help and exit.

.EXAMPLE
    .\scripts\restore.ps1 -BackupDir data\backups\ops\ops-20261214-120000 -DryRun
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$BackupDir = "",
    [string]$DbPath = "data/unsloth_remote.db",
    [string]$MediaDir = "data/media",
    [string]$ConfigPath = "config.yaml",
    [string]$VenvDir = ".venv",
    [string]$TaskName = "UnslothRemote",
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\restore.ps1 -BackupDir DIR [options]

Options:
  -BackupDir DIR    Backup directory created by scripts\backup.ps1 (required)
  -DbPath PATH      SQLite database file (default: data/unsloth_remote.db)
  -MediaDir DIR     Media directory (default: data/media)
  -ConfigPath PATH  Configuration file (default: config.yaml)
  -VenvDir DIR      Virtual environment directory (default: .venv)
  -TaskName NAME    Scheduled task name checked for active state (default: UnslothRemote)
  -Yes              Confirm restore without the interactive RESTORE prompt
  -DryRun           Verify the backup and print the plan; change nothing
  -Help             Show this help

Refuses while the task/process is active. Verifies manifest sha256 values and
SQLite integrity before writing, saves pre-restore copies of the database and
config.yaml, restores media over matching paths and never prints secret values.
"@
    exit 0
}

if ([string]::IsNullOrWhiteSpace($BackupDir)) {
    Write-Host "[restore] FAILED: BACKUP_DIR is required" -ForegroundColor Red
    Write-Host "[restore] Usage: .\scripts\restore.ps1 -BackupDir <dir> [-DryRun] [-Yes]"
    exit 2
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
    Write-Host "[restore] FAILED: helper script missing: $HelperPath" -ForegroundColor Red
    exit 1
}

$VenvPath = Resolve-RepoPath $VenvDir
$BackupAbs = Resolve-RepoPath $BackupDir
$HelperPython = Find-HelperPython -VenvPath $VenvPath
if ($null -eq $HelperPython) {
    Write-Host "[restore] FAILED: no Python 3.11+ interpreter found" -ForegroundColor Red
    exit 1
}

# Refuse while the application is active.
$taskActive = $false
if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        if ($task.State -eq "Running") { $taskActive = $true }
    }
    catch {
        $taskActive = $false
    }
}
if ($taskActive) {
    Write-Host "[restore] FAILED: scheduled task '$TaskName' is running." -ForegroundColor Red
    Write-Host "[restore] Stop it first: Stop-ScheduledTask -TaskName $TaskName. Nothing was changed." -ForegroundColor Red
    exit 1
}
$processes = @(Get-AppProcesses -VenvPath $VenvPath)
if ($processes.Count -gt 0) {
    $pids = ($processes | ForEach-Object { $_.ProcessId }) -join " "
    Write-Host "[restore] FAILED: Unsloth Remote appears to be running (pid(s): $pids)." -ForegroundColor Red
    Write-Host "[restore] Stop it first (service or Ctrl+C). Nothing was changed." -ForegroundColor Red
    exit 1
}

$helperArgs = @(
    "restore", $BackupAbs,
    "--root", $RepoRoot,
    "--db", $DbPath,
    "--media", $MediaDir,
    "--config", $ConfigPath
)

if ($DryRun) {
    Write-Host "[restore] dry-run: verifying backup and printing the plan (no changes)"
    & $HelperPython $HelperPath @helperArgs --dry-run
    exit $LASTEXITCODE
}

if (-not $Yes) {
    Write-Host ""
    Write-Host "[restore] This will restore the database, media files and config.yaml from:"
    Write-Host "          $BackupAbs"
    Write-Host "[restore] The current database and config.yaml are saved as pre-restore copies first."
    $answer = Read-Host "[restore] Type RESTORE to continue"
    if ($answer -cne "RESTORE") {
        Write-Host ""
        Write-Host "[restore] restore was not confirmed; nothing was changed." -ForegroundColor Red
        exit 1
    }
}

& $HelperPython $HelperPath @helperArgs --yes
exit $LASTEXITCODE
