"""Static and syntax checks for the P8-4 operations scripts and docs.

PowerShell and POSIX shell checks run only when the corresponding interpreter
is available on the test machine (they are skipped otherwise). Nothing here
executes a destructive operation, installs a service or touches real data.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"

EXPECTED_SCRIPTS = [
    "ops_helper.py",
    "update.ps1",
    "update.sh",
    "uninstall.ps1",
    "uninstall.sh",
    "healthcheck.ps1",
    "healthcheck.sh",
    "backup.ps1",
    "backup.sh",
    "restore.ps1",
    "restore.sh",
    "gateway-token.ps1",
    "gateway-token.sh",
    "autostart-install.ps1",
    "autostart-install.sh",
    "autostart-uninstall.ps1",
    "autostart-uninstall.sh",
    "autostart/unsloth-remote.service.in",
    "autostart/unsloth-remote-task.xml.in",
]

PS_SCRIPTS = [name for name in EXPECTED_SCRIPTS if name.endswith(".ps1")]
SH_SCRIPTS = [name for name in EXPECTED_SCRIPTS if name.endswith(".sh")]


def test_expected_scripts_exist_and_are_not_empty() -> None:
    for relative in EXPECTED_SCRIPTS:
        path = SCRIPTS_DIR / relative
        assert path.is_file(), f"missing script: {relative}"
        assert path.stat().st_size > 0, f"empty script: {relative}"


def test_shell_scripts_have_shebang_and_lf_line_endings() -> None:
    for relative in SH_SCRIPTS:
        data = (SCRIPTS_DIR / relative).read_bytes()
        assert data.startswith(b"#!/usr/bin/env bash\n"), relative
        assert b"\r\n" not in data, f"CRLF line endings in {relative}"


def test_service_template_has_required_unit_settings() -> None:
    text = (SCRIPTS_DIR / "autostart" / "unsloth-remote.service.in").read_text(encoding="utf-8")
    for needle in (
        "__REPO_ROOT__",
        "__VENV_PYTHON__",
        "WorkingDirectory=__REPO_ROOT__",
        'ExecStart="__VENV_PYTHON__" -m unsloth_remote.main',
        "Restart=on-failure",
        "StandardOutput=journal",
        "WantedBy=default.target",
    ):
        assert needle in text
    assert "User=root" not in text


def test_windows_task_template_has_required_settings() -> None:
    text = (SCRIPTS_DIR / "autostart" / "unsloth-remote-task.xml.in").read_text(encoding="utf-8")
    for needle in (
        "__TASK_NAME__",
        "__USER_ID__",
        "__REPO_ROOT__",
        "__VENV_PYTHON__",
        "<LogonType>InteractiveToken</LogonType>",
        "<RunLevel>LeastPrivilege</RunLevel>",
        "<RestartOnFailure>",
        "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>",
        "<WorkingDirectory>__REPO_ROOT__</WorkingDirectory>",
    ):
        assert needle in text
    assert "HighestAvailable" not in text


def test_operations_doc_exists_and_installation_points_to_it() -> None:
    operations = (REPO_ROOT / "docs" / "OPERATIONS.md").read_text(encoding="utf-8")
    for topic in ("update", "uninstall", "healthcheck", "backup", "restore", "gateway-token"):
        assert topic in operations.lower()
    installation = (REPO_ROOT / "docs" / "INSTALLATION.md").read_text(encoding="utf-8")
    assert "docs/OPERATIONS.md" in installation or "OPERATIONS.md" in installation


def find_powershell() -> str | None:
    for name in ("powershell", "pwsh"):
        executable = shutil.which(name)
        if not executable:
            continue
        try:
            completed = subprocess.run(
                [executable, "-NoProfile", "-Command", "$PSVersionTable.PSVersion.Major"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode == 0:
            return executable
    return None


def find_bash() -> str | None:
    candidates: list[str] = []
    which = shutil.which("bash")
    if which:
        candidates.append(which)
    windows_candidates = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
    ]
    candidates.extend(windows_candidates)
    candidates.extend(["/bin/bash", "/usr/bin/bash"])
    for candidate in candidates:
        if not Path(candidate).exists():
            continue
        try:
            completed = subprocess.run(
                [candidate, "--version"], capture_output=True, timeout=15, check=False
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode == 0:
            return candidate
    return None


def test_powershell_scripts_parse() -> None:
    powershell = find_powershell()
    if powershell is None:
        pytest.skip("PowerShell is not available on this machine")
    command = (
        "$failed = $false; "
        "Get-ChildItem -LiteralPath $env:UR_SCRIPTS_DIR -Filter *.ps1 -Recurse | ForEach-Object { "
        "$tokens = $null; $errors = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile("
        "$_.FullName, [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { "
        "Write-Output $_.FullName; "
        "$errors | ForEach-Object { Write-Output $_.Message }; "
        "$failed = $true } }; "
        "if ($failed) { exit 1 } else { exit 0 }"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**__import__("os").environ, "UR_SCRIPTS_DIR": str(SCRIPTS_DIR)},
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_posix_scripts_pass_bash_syntax_check() -> None:
    bash = find_bash()
    if bash is None:
        pytest.skip("No working bash/sh interpreter found on this machine")
    for relative in SH_SCRIPTS:
        script = (SCRIPTS_DIR / relative).relative_to(REPO_ROOT).as_posix()
        completed = subprocess.run(
            [bash, "-n", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, f"{relative}: {completed.stdout}{completed.stderr}"


def test_posix_scripts_support_help() -> None:
    bash = find_bash()
    if bash is None:
        pytest.skip("No working bash/sh interpreter found on this machine")
    for relative in SH_SCRIPTS:
        script = (SCRIPTS_DIR / relative).relative_to(REPO_ROOT).as_posix()
        completed = subprocess.run(
            [bash, script, "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, f"{relative}: {completed.stdout}{completed.stderr}"
        assert (completed.stdout + completed.stderr).strip() != "", relative
