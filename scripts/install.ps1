#Requires -Version 5.1
<#
.SYNOPSIS
    Install Unsloth Remote into an isolated virtual environment (Windows).

.DESCRIPTION
    Prepares a personal installation of Unsloth Remote next to this repository:

      1. locates a Python interpreter >= 3.11 (never assumes a global one),
      2. creates the virtual environment (default: .venv) when it is missing,
      3. installs the project in editable mode (`-e ".[dev]"`, or `-e "."` with
         -RuntimeOnly),
      4. copies config.example.yaml to config.yaml when the latter is absent,
      5. creates data/, logs/ and secrets/ when they are missing,
      6. prints the exact next steps (config values, secrets, first start).

    The script is idempotent and non-destructive: it never overwrites config.yaml,
    never deletes an existing environment and never touches secrets. It does not
    install a service, register autostart or open a port.

    It never prints a secret: environment secrets are reported by name only.

.PARAMETER PythonPath
    Interpreter to use for the virtual environment. Default: discover `py -3`,
    `py -3.11`, `python`, `python3` and use the first one that is >= 3.11.

.PARAMETER VenvDir
    Virtual environment directory. Default: .venv (relative to the repository root).

.PARAMETER RuntimeOnly
    Install runtime dependencies only (no pytest/ruff/mypy).

.PARAMETER NonInteractive
    Never prompt. Suitable for automation and unattended provisioning.

.PARAMETER DryRun
    Print the actions without creating, installing or copying anything. Python
    discovery still runs because it is read-only.

.PARAMETER NoEditor
    Never offer to open config.yaml in an editor.

.EXAMPLE
    .\scripts\install.ps1

.EXAMPLE
    .\scripts\install.ps1 -DryRun -NonInteractive
#>
[CmdletBinding()]
param(
    [string]$PythonPath = "",
    [string]$VenvDir = ".venv",
    [switch]$RuntimeOnly,
    [switch]$NonInteractive,
    [switch]$DryRun,
    [switch]$NoEditor
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$ExampleConfig = Join-Path $RepoRoot "config.example.yaml"
$TargetConfig = Join-Path $RepoRoot "config.yaml"

function Write-Step {
    param([string]$Message)
    Write-Host "[install] $Message" -ForegroundColor Cyan
}

function Write-Note {
    param([string]$Message)
    Write-Host "          $Message"
}

function Write-Problem {
    param([string]$Message)
    Write-Host "[install] $Message" -ForegroundColor Yellow
}

function Stop-Install {
    param([string]$Message)
    Write-Host ""
    Write-Host "[install] FAILED: $Message" -ForegroundColor Red
    Write-Host "[install] Nothing was deleted; fix the cause and run this script again." -ForegroundColor Red
    exit 1
}

function Get-PythonVersion {
    <# Return the version string of an interpreter, or $null when it cannot run. #>
    param(
        [string]$Executable,
        [string[]]$PrefixArguments = @()
    )
    try {
        $output = & $Executable @PrefixArguments "--version" 2>&1
    }
    catch {
        return $null
    }
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        return $null
    }
    $line = ($output | Out-String).Trim()
    $match = [regex]::Match($line, "Python\s+(\d+)\.(\d+)\.(\d+)")
    if (-not $match.Success) {
        return $null
    }
    return [pscustomobject]@{
        Major = [int]$match.Groups[1].Value
        Minor = [int]$match.Groups[2].Value
        Patch = [int]$match.Groups[3].Value
        Text  = $match.Value
    }
}

function Find-CompatiblePython {
    <# Return @{ Exe; PrefixArguments; Text } for the first Python >= 3.11 found. #>
    if ($PythonPath) {
        $resolved = $null
        try {
            $resolved = (Get-Command $PythonPath -ErrorAction Stop).Source
        }
        catch {
            Stop-Install "PythonPath '$PythonPath' was not found. Pass a full path to python.exe."
        }
        $version = Get-PythonVersion -Executable $resolved
        if ($null -eq $version) {
            Stop-Install "PythonPath '$PythonPath' did not answer '--version'. Pass a working interpreter."
        }
        if ($version.Major -lt 3 -or ($version.Major -eq 3 -and $version.Minor -lt 11)) {
            Stop-Install "PythonPath '$PythonPath' is $($version.Text); 3.11 or newer is required."
        }
        return [pscustomobject]@{
            Exe             = $resolved
            PrefixArguments = @()
            Text            = $version.Text
        }
    }

    $candidates = @(
        @{ Exe = "py"; PrefixArguments = @("-3") },
        @{ Exe = "py"; PrefixArguments = @("-3.11") },
        @{ Exe = "python"; PrefixArguments = @() },
        @{ Exe = "python3"; PrefixArguments = @() }
    )
    $seen = @()
    foreach ($candidate in $candidates) {
        $command = Get-Command $candidate.Exe -ErrorAction SilentlyContinue
        if ($null -eq $command) {
            continue
        }
        $key = "$($command.Source)|$($candidate.PrefixArguments -join ' ')"
        if ($seen -contains $key) {
            continue
        }
        $seen += $key
        $version = Get-PythonVersion -Executable $command.Source -PrefixArguments $candidate.PrefixArguments
        if ($null -eq $version) {
            continue
        }
        if ($version.Major -gt 3 -or ($version.Major -eq 3 -and $version.Minor -ge 11)) {
            return [pscustomobject]@{
                Exe             = $command.Source
                PrefixArguments = $candidate.PrefixArguments
                Text            = $version.Text
            }
        }
    }
    Stop-Install ("No Python 3.11+ interpreter found. Install Python 3.11 or newer " +
        "(python.org or the Microsoft Store) and run this script again, or pass -PythonPath.")
}

function Resolve-RepoPath {
    param([string]$Path)
    if ([System.IO.Path]::IsPathRooted($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $RepoRoot $Path))
}

# ---------------------------------------------------------------------------
# 1. Python
# ---------------------------------------------------------------------------
Write-Step "Repository: $RepoRoot"
$python = Find-CompatiblePython
Write-Step "Python: $($python.Text) ($($python.Exe))"

# ---------------------------------------------------------------------------
# 2. Virtual environment
# ---------------------------------------------------------------------------
$VenvPath = Resolve-RepoPath $VenvDir
$VenvPython = Join-Path $VenvPath "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    $VenvPython = Join-Path $VenvPath "bin/python"
}

if (Test-Path -LiteralPath $VenvPath) {
    Write-Step "Virtual environment: $VenvPath (kept)"
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        Stop-Install ("'$VenvPath' exists but contains no interpreter. " +
            "Move it away (or pass -VenvDir) and run this script again.")
    }
    $venvVersion = Get-PythonVersion -Executable $VenvPython
    if ($null -eq $venvVersion) {
        Stop-Install "'$VenvPath' exists but its interpreter does not run. Recreate it manually."
    }
    if ($venvVersion.Major -lt 3 -or ($venvVersion.Major -eq 3 -and $venvVersion.Minor -lt 11)) {
        Stop-Install ("'$VenvPath' uses $($venvVersion.Text); 3.11 or newer is required. " +
            "Remove it manually and run this script again.")
    }
    Write-Note "interpreter: $($venvVersion.Text)"
}
elseif ($DryRun) {
    Write-Step "[dry-run] would create virtual environment: $VenvPath"
    $VenvPython = Join-Path $VenvPath "Scripts\python.exe"
}
else {
    Write-Step "Creating virtual environment: $VenvPath"
    & $python.Exe @($python.PrefixArguments) -m venv $VenvPath
    if (($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) -or -not (Test-Path -LiteralPath $VenvPython)) {
        Stop-Install "Virtual environment creation failed. Check that the 'venv' module is available."
    }
    # Report the interpreter the environment actually received.
    $venvVersion = Get-PythonVersion -Executable $VenvPython
    if ($null -ne $venvVersion) {
        Write-Note "interpreter: $($venvVersion.Text)"
    }
}

# ---------------------------------------------------------------------------
# 3. Dependencies (editable install)
# ---------------------------------------------------------------------------
$InstallTarget = "."
if (-not $RuntimeOnly) {
    $InstallTarget = ".[dev]"
}

if ($DryRun) {
    Write-Step "[dry-run] would run: `"$VenvPython`" -m pip install -e `"$InstallTarget`" (from $RepoRoot)"
}
else {
    Write-Step "Installing dependencies: -e `"$InstallTarget`""
    Push-Location -LiteralPath $RepoRoot
    try {
        & $VenvPython -m pip install --disable-pip-version-check -e $InstallTarget
        if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
            Stop-Install ("Dependency installation failed. Check network/proxy access to PyPI, " +
                "then run this script again (it is safe to repeat).")
        }
    }
    finally {
        Pop-Location
    }
    Write-Note "installed: editable package from $RepoRoot"
}

# ---------------------------------------------------------------------------
# 4. Configuration file
# ---------------------------------------------------------------------------
if (Test-Path -LiteralPath $TargetConfig) {
    Write-Step "Configuration: config.yaml (kept, never overwritten)"
}
elseif (-not (Test-Path -LiteralPath $ExampleConfig)) {
    Stop-Install "config.example.yaml is missing from $RepoRoot; the checkout is incomplete."
}
elseif ($DryRun) {
    Write-Step "[dry-run] would copy config.example.yaml -> config.yaml"
}
else {
    Copy-Item -LiteralPath $ExampleConfig -Destination $TargetConfig
    Write-Step "Configuration: created config.yaml from config.example.yaml"
    Write-Note "edit it: telegram.owner_user_id, telegram.owner_chat_id,"
    Write-Note "         telegram.allowed_user_ids (values marked REPLACE)."
}

# ---------------------------------------------------------------------------
# 5. Runtime directories
# ---------------------------------------------------------------------------
foreach ($directory in @("data", "logs", "secrets")) {
    $path = Join-Path $RepoRoot $directory
    if (Test-Path -LiteralPath $path) {
        continue
    }
    if ($DryRun) {
        Write-Step "[dry-run] would create directory: $path"
        continue
    }
    New-Item -ItemType Directory -Path $path -Force | Out-Null
    Write-Note "created: $path"
}

# ---------------------------------------------------------------------------
# 6. Secrets status (names only, never values)
# ---------------------------------------------------------------------------
Write-Step "Secrets are not created by this script and are never printed."
$secretNames = @(
    "UNSLOTH_REMOTE_STUDIO_API_KEY",
    "UNSLOTH_REMOTE_GATEWAY_TOKEN",
    "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"
)
foreach ($name in $secretNames) {
    $value = [System.Environment]::GetEnvironmentVariable($name)
    if ([string]::IsNullOrWhiteSpace($value)) {
        Write-Note "$name : not set in this shell"
    }
    else {
        Write-Note "$name : set in this shell"
    }
}
$SecretFile = Join-Path $RepoRoot "secrets\secrets.env"
if (Test-Path -LiteralPath $SecretFile) {
    Write-Note "secret file: secrets\secrets.env (present)"
}
else {
    Write-Note "secret file: secrets\secrets.env (missing)"
}

# ---------------------------------------------------------------------------
# 7. Next steps
# ---------------------------------------------------------------------------
Write-Host ""
Write-Step "Next steps"
Write-Host "  1. Put the three secrets in secrets\secrets.env (owner-only) or in this shell:"
Write-Host "       Copy-Item .env.example secrets\secrets.env"
Write-Host "       notepad secrets\secrets.env"
Write-Host "       icacls secrets\secrets.env /inheritance:r /grant:r `"$env:USERNAME`":(R,W)"
Write-Host "     Names: UNSLOTH_REMOTE_STUDIO_API_KEY, UNSLOTH_REMOTE_GATEWAY_TOKEN,"
Write-Host "            UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN. They must all differ."
Write-Host "  2. Verify Unsloth Studio is running on 127.0.0.1:8888 (its default)."
Write-Host "  3. Start the bot from the repository root (config paths are relative):"
Write-Host "       .\.venv\Scripts\python.exe -m unsloth_remote.main"
Write-Host "  4. Stop it with Ctrl+C. No inbound port is opened; Telegram is polled outbound."
Write-Host ""
Write-Note "Studio registration of the loopback MCP gateway (port 8790, path /mcp) is"
Write-Note "documented in docs\INSTALLATION.md. The gateway itself lands in P4-8."
Write-Host ""

if (-not $DryRun) {
    if (-not $NonInteractive -and -not $NoEditor) {
        $answer = Read-Host "[install] Open config.yaml in Notepad now? [y/N]"
        if ($answer -match "^(?i)y") {
            Start-Process -FilePath "notepad.exe" -ArgumentList $TargetConfig
        }
    }
}

Write-Step "Done."
exit 0
