"""Shared helpers for the security unit tests (task P2-1b).

Every value here is a synthetic fixture, never a credential: the tokens are built from
repeated characters so a leak is both obvious and harmless. Nothing in this file reads
the process environment, the network or a real secret file.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from unsloth_remote.security import secrets as secrets_module

#: Synthetic S-1-shaped value (``sk-unsloth-`` + repeated char).
STUDIO_KEY = "sk-unsloth-" + "a" * 32
#: Synthetic S-2-shaped value (``urg_`` + 43 chars, as §3.4.1 requires).
GATEWAY_TOKEN = "urg_" + "b" * 43
#: Synthetic S-3-shaped value (``<bot_id>:<secret>``).
TELEGRAM_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
#: A second gateway token, for the rotation / previous-token cases.
GATEWAY_TOKEN_PREVIOUS = "urg_" + "c" * 43

STUDIO = "UNSLOTH_REMOTE_STUDIO_API_KEY"
GATEWAY = "UNSLOTH_REMOTE_GATEWAY_TOKEN"
TELEGRAM = "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"
GATEWAY_PREVIOUS = "UNSLOTH_REMOTE_GATEWAY_TOKEN_PREVIOUS"

#: Windows principals used by the ACL policy tests.
SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRATORS = "S-1-5-32-544"
SID_USERS = "S-1-5-32-545"
SID_EVERYONE = "S-1-1-0"
SID_OWNER = "S-1-5-21-1111111111-2222222222-3333333333-1001"

SECRETS_DIR_NAME = "secrets"
SECRET_FILE_NAME = "secrets.env"


def secrets_dir(tmp_path: Path) -> Path:
    """Create and return the ``secrets/`` directory under ``tmp_path``."""
    directory = tmp_path / SECRETS_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def write_secret_file(tmp_path: Path, text: str, *, name: str = SECRET_FILE_NAME) -> Path:
    """Write ``text`` into ``<tmp_path>/secrets/<name>`` and return the path."""
    path = secrets_dir(tmp_path) / name
    path.write_text(text, encoding="utf-8")
    return path


def standard_body(
    *,
    studio: str = STUDIO_KEY,
    gateway: str = GATEWAY_TOKEN,
    telegram: str = TELEGRAM_TOKEN,
) -> str:
    """Return a well-formed three-secret file body."""
    return (
        "# synthetic fixtures only; never a credential\n"
        f"{STUDIO}={studio}\n"
        f"{GATEWAY}={gateway}\n"
        f"{TELEGRAM}={telegram}\n"
    )


def secret_of(provider: object, name: str) -> str:
    """Return the unmasked value a provider holds for ``name`` (asserting it exists).

    Args:
        provider: any ``config.SecretProvider``.
        name: canonical secret name.

    Returns:
        The raw value, for comparison in a test only. A missing name fails the test.
    """
    value = provider.get(name)  # type: ignore[attr-defined]
    assert value is not None, f"{name} is not defined"
    return str(value.get_secret_value())


def permissive_acl(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make the owner-only ACL check fail on the current platform.

    Windows: the Win32 snapshot is replaced with one that includes ``BUILTIN\\Users``
    (the real DACL of a shared machine, so no privilege is needed). POSIX: the file is
    made group/world readable with ``chmod``.

    Args:
        monkeypatch: the pytest patcher of the current test.
        path: the secret file the provider will read.
    """
    if os.name == "nt":
        monkeypatch.setattr(
            secrets_module,
            "_windows_acl_snapshot",
            lambda _path: (SID_OWNER, (SID_SYSTEM, SID_ADMINISTRATORS, SID_OWNER, SID_USERS)),
        )
    else:
        path.chmod(0o644)


def owner_only_acl(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Force a passing ACL check on every platform.

    Windows: a snapshot with exactly SYSTEM, Administrators and the owner. POSIX:
    ``chmod 0600``.

    Args:
        monkeypatch: the pytest patcher of the current test.
        path: the secret file the provider will read.
    """
    if os.name == "nt":
        monkeypatch.setattr(
            secrets_module,
            "_windows_acl_snapshot",
            lambda _path: (SID_OWNER, (SID_SYSTEM, SID_ADMINISTRATORS, SID_OWNER)),
        )
    else:
        path.chmod(0o600)


def windows_snapshot(monkeypatch: pytest.MonkeyPatch, value: object) -> None:
    """Replace the Win32 snapshot reader with a fixed value or a raising callable."""
    if callable(value):
        monkeypatch.setattr(secrets_module, "_windows_acl_snapshot", value)
    else:
        monkeypatch.setattr(secrets_module, "_windows_acl_snapshot", lambda _path: value)


def real_windows_acl(path: Path, *arguments: str) -> None:
    """Apply ``icacls`` arguments to ``path`` or skip the test.

    Test-only: ``icacls`` is the platform tool an owner would use, and this is the one
    place the suite checks the ctypes reader against a real DACL. The product never
    spawns a process (AGENTS.md rule 3).

    Args:
        path: file whose ACL is changed.
        arguments: ``icacls`` arguments.

    Raises:
        pytest.skip.Exception: ``icacls`` is missing or refuses (no privilege).
    """
    import subprocess

    icacls = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe"
    executable = str(icacls if icacls.exists() else "icacls")
    completed = subprocess.run(  # fixed tool, absolute path, no shell: test-only
        [executable, str(path), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"icacls unavailable for this test: {completed.returncode}")


__all__ = [
    "GATEWAY",
    "GATEWAY_PREVIOUS",
    "GATEWAY_TOKEN",
    "GATEWAY_TOKEN_PREVIOUS",
    "SECRETS_DIR_NAME",
    "SECRET_FILE_NAME",
    "SID_ADMINISTRATORS",
    "SID_EVERYONE",
    "SID_OWNER",
    "SID_SYSTEM",
    "SID_USERS",
    "STUDIO",
    "STUDIO_KEY",
    "TELEGRAM",
    "TELEGRAM_TOKEN",
    "owner_only_acl",
    "permissive_acl",
    "real_windows_acl",
    "secret_of",
    "secrets_dir",
    "standard_body",
    "windows_snapshot",
    "write_secret_file",
]
