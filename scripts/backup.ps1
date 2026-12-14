#Requires -Version 5.1
<#
.SYNOPSIS
    Backup Unsloth Remote state (Windows).

.DESCRIPTION
    Creates a timestamped directory under data\backups\ops\ (git-ignored) with:
      - a consistent SQLite snapshot via sqlite3.Connection.backup (never a raw
        copy of a WAL database),
      - the media directory (data\media by default),
      - config.yaml (when present),
      - manifest.json with sha256, size and timestamps, plus the DB integrity check.
    secrets/ is NEVER included in a backup.

.PARAMETER OutputDir
    Backup parent directory (default: data/backups/ops).

.PARAMETER DbPath
    SQLite database file (default: data/unsloth_remote.db).

.PARAMETER MediaDir
    Media directory (default: data/media).

.PARAMETER ConfigPath
    Configuration file (default: config.yaml).

.PARAMETER VenvDir
    Virtual environment directory (default: .venv).

.PARAMETER DryRun
    Print the plan without changing anything.

.PARAMETER Help
    Show this help and exit.

.NOTES
    Relative paths are resolved against the repository root. If you changed
    database.path, media.root or app.data_dir in config.yaml, pass the matching
    paths explicitly. Secrets are never included; back up secrets/ separately.
#>
[CmdletBinding()]
param(
    [string]$OutputDir = "data/backups/ops",
    [string]$DbPath = "data/unsloth_remote.db",
    [string]$MediaDir = "data/media",
    [string]$ConfigPath = "config.yaml",
    [string]$VenvDir = ".venv",
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\backup.ps1 [options]

Options:
  -OutputDir DIR    Backup parent directory (default: data/backups/ops)
  -DbPath PATH      SQLite database file (default: data/unsloth_remote.db)
  -MediaDir DIR     Media directory (default: data/media)
  -ConfigPath PATH  Configuration file (default: config.yaml)
  -VenvDir DIR      Virtual environment directory (default: .venv)
  -DryRun           Print the plan; change nothing
  -Help             Show this help

Creates a timestamped directory with a consistent SQLite snapshot
(sqlite3.Connection.backup), media, config.yaml and manifest.json (sha256/size/
timestamps, DB integrity check). secrets/ is never included. Relative paths are
resolved against the repository root.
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

if (-not (Test-Path -LiteralPath $HelperPath -PathType Leaf)) {
    Write-Host "[backup] FAILED: helper script missing: $HelperPath" -ForegroundColor Red
    exit 1
}

$VenvPath = Resolve-RepoPath $VenvDir
$HelperPython = Find-HelperPython -VenvPath $VenvPath
if ($null -eq $HelperPython) {
    Write-Host "[backup] FAILED: no Python 3.11+ interpreter found" -ForegroundColor Red
    exit 1
}

$helperArgs = @(
    "backup", "--root", $RepoRoot,
    "--output-dir", $OutputDir,
    "--db", $DbPath,
    "--media", $MediaDir,
    "--config", $ConfigPath
)
if ($DryRun) {
    $helperArgs += "--dry-run"
}

& $HelperPython $HelperPath @helperArgs
exit $LASTEXITCODE
