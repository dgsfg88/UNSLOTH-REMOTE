#Requires -Version 5.1
<#
.SYNOPSIS
    Generate or rotate the Unsloth Remote gateway token (Windows).

.DESCRIPTION
    Writes UNSLOTH_REMOTE_GATEWAY_TOKEN=urg_<43 URL-safe chars> into
    secrets\secrets.env without ever printing the token, and applies owner-only
    permissions (icacls). Refuses to overwrite an existing token without -Force.
    Other lines in the secret file are preserved.

.PARAMETER SecretFile
    Secret file to update (default: secrets/secrets.env). A relative path is
    resolved against the repository root.

.PARAMETER Force
    Overwrite an existing UNSLOTH_REMOTE_GATEWAY_TOKEN.

.PARAMETER KeepPrevious
    Store the old token as UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS (planned rotation).

.PARAMETER DropPrevious
    Remove UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS (emergency revocation / end of
    grace window).

.PARAMETER DryRun
    Report what would change; do not write.

.PARAMETER VenvDir
    Virtual environment directory (default: .venv).

.PARAMETER Help
    Show this help and exit.

.NOTES
    The token value is never printed. The file is written with owner-only
    permissions. Refresh Studio after rotating:
        .\.venv\Scripts\python.exe scripts\register_studio_gateway.py --register
    See docs\OPERATIONS.md for the full rotation procedure.
#>
[CmdletBinding()]
param(
    [string]$SecretFile = "secrets/secrets.env",
    [string]$VenvDir = ".venv",
    [switch]$Force,
    [switch]$KeepPrevious,
    [switch]$DropPrevious,
    [switch]$DryRun,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

if ($Help) {
    Write-Host @"
Usage: .\scripts\gateway-token.ps1 [options]

Options:
  -SecretFile PATH  Secret file to update (default: secrets/secrets.env)
  -VenvDir DIR      Virtual environment directory (default: .venv)
  -Force            Overwrite an existing UNSLOTH_REMOTE_GATEWAY_TOKEN
  -KeepPrevious     Store the old token as UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS
  -DropPrevious     Remove UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS
  -DryRun           Report what would change; do not write
  -Help             Show this help

Writes UNSLOTH_REMOTE_GATEWAY_TOKEN=urg_<43 URL-safe chars> without printing the
value and applies owner-only permissions (icacls). Refuses to overwrite an
existing token without -Force. Other lines in the secret file are preserved.
Refresh Studio after rotating:
  .\.venv\Scripts\python.exe scripts\register_studio_gateway.py --register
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
    Write-Host "[gateway-token] FAILED: helper script missing: $HelperPath" -ForegroundColor Red
    exit 1
}

$VenvPath = Resolve-RepoPath $VenvDir
$HelperPython = Find-HelperPython -VenvPath $VenvPath
if ($null -eq $HelperPython) {
    Write-Host "[gateway-token] FAILED: no Python 3.11+ interpreter found" -ForegroundColor Red
    exit 1
}

$helperArgs = @(
    "gateway-token", "--root", $RepoRoot, "--secret-file", $SecretFile
)
if ($Force) { $helperArgs += "--force" }
if ($KeepPrevious) { $helperArgs += "--keep-previous" }
if ($DropPrevious) { $helperArgs += "--drop-previous" }
if ($DryRun) { $helperArgs += "--dry-run" }

& $HelperPython $HelperPath @helperArgs
exit $LASTEXITCODE
