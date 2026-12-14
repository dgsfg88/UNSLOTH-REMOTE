#Requires -Version 5.1
<#
.SYNOPSIS
    Update an existing Unsloth Remote installation (Windows).

.DESCRIPTION
    Reinstalls the package from the current checkout into the existing virtual
    environment and runs `pip check`. It preserves config.yaml, secrets/, data/
    and logs/ and never deletes data. It does not run git: update the checkout
    first, then run this script.

.PARAMETER VenvDir
    Virtual environment directory (default: .venv, relative to the repository root).

.PARAMETER RuntimeOnly
    Install runtime dependencies only (no pytest/ruff/mypy).

.PARAMETER DryRun
    Print the actions without changing anything.

.PARAMETER Help
    Show this help and exit.

.EXAMPLE
    .\scripts\update.ps1

.EXAMPLE
    .\scripts\update.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$VenvDir = ".venv",
    [switch]$RuntimeOnly,
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\update.ps1 [options]

Options:
  -VenvDir DIR      Virtual environment directory (default: .venv)
  -RuntimeOnly      Install runtime dependencies only (no pytest/ruff/mypy)
  -DryRun           Print the actions; change nothing
  -Help             Show this help

Reinstalls the package from this checkout into the existing virtual environment
and runs pip check. Preserves config.yaml, secrets/, data/ and logs/.
It does not run git: update the checkout first, then run this script.
"@
    exit 0
}

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path

function Write-Step {
    param([string]$Message)
    Write-Host "[update] $Message" -ForegroundColor Cyan
}

function Write-Note {
    param([string]$Message)
    Write-Host "         $Message"
}

function Stop-Update {
    param([string]$Message)
    Write-Host ""
    Write-Host "[update] FAILED: $Message" -ForegroundColor Red
    Write-Host "[update] Nothing was deleted; fix the cause and run this script again." -ForegroundColor Red
    exit 1
}

function Resolve-RepoPath {
    param([string]$Path)
    if ([System.IO.Path]::IsPathRooted($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $Path))
}

if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot "pyproject.toml") -PathType Leaf)) {
    Stop-Update "pyproject.toml is missing from '$RepoRoot'; run this script from the repository checkout."
}
if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot "src\unsloth_remote") -PathType Container)) {
    Stop-Update "src\unsloth_remote is missing from '$RepoRoot'; the checkout is incomplete."
}

$VenvPath = Resolve-RepoPath $VenvDir
$VenvPython = Join-Path $VenvPath "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    $VenvPython = Join-Path $VenvPath "bin/python"
}

Write-Step "Repository: $RepoRoot"
Write-Step "Preserved (never touched by update): config.yaml, secrets/, data/, logs/"

if (-not (Test-Path -LiteralPath $VenvPath -PathType Container)) {
    Stop-Update "virtual environment not found: $VenvPath. Run scripts\install.ps1 first."
}
if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    Stop-Update "'$VenvPath' exists but contains no interpreter. Recreate it with scripts\install.ps1."
}

& $VenvPython -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
    Stop-Update "'$VenvPython' is not Python 3.11 or newer; recreate the environment with scripts\install.ps1."
}

$InstallTarget = "."
if (-not $RuntimeOnly) {
    $InstallTarget = ".[dev]"
}

if ($DryRun) {
    Write-Step "[dry-run] would run from ${RepoRoot}: `"$VenvPython`" -m pip install --disable-pip-version-check --no-input -e `"$InstallTarget`""
    Write-Step "[dry-run] would run: `"$VenvPython`" -m pip check"
    Write-Step "[dry-run] no file changed"
    exit 0
}

Write-Step "Reinstalling package from $RepoRoot (-e `"$InstallTarget`")"
Push-Location -LiteralPath $RepoRoot
try {
    & $VenvPython -m pip install --disable-pip-version-check --no-input -e $InstallTarget
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        Stop-Update "package installation failed (network/PyPI access?). Fix the cause and run this script again; it is safe to repeat."
    }
}
finally {
    Pop-Location
}

Write-Step "Checking dependency consistency (pip check)"
& $VenvPython -m pip check
if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
    Stop-Update "pip check reported dependency problems. Review the output above; nothing was deleted."
}

$VersionOutput = & $VenvPython -c "import unsloth_remote; print(unsloth_remote.__version__)" 2>$null
if (($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) -or [string]::IsNullOrWhiteSpace(($VersionOutput | Out-String))) {
    Stop-Update "the updated package cannot be imported with '$VenvPython'."
}
Write-Step "Updated package version: $(($VersionOutput | Out-String).Trim())"

Write-Host ""
Write-Step "Restart the running process to use the updated code:"
Write-Note "Task Scheduler:  Stop-ScheduledTask -TaskName UnslothRemote; Start-ScheduledTask -TaskName UnslothRemote"
Write-Note "manual start:    .\.venv\Scripts\unsloth-remote.exe"
Write-Note "health check:    .\scripts\healthcheck.ps1"
Write-Host ""
Write-Step "Done."
exit 0
