"""Owner-only ACL tests (task P2-1b, requirement 3, SR-09).

Two layers are tested separately, because the security property must be provable
without a platform:

* the **policy** functions (:func:`sid_policy_violation`,
  :func:`mode_policy_violation`) take plain strings/ints, so the rule is checked on
  every OS;
* the **platform path** is exercised with a replaced Win32 snapshot on Windows, with
  ``chmod`` on POSIX, and once against a real DACL applied by ``icacls`` (test-only).

Every error must be typed, and must carry neither a value nor a filesystem path.
"""

from __future__ import annotations

import getpass
import os
import stat
from pathlib import Path

import pytest
from secret_support import (
    SID_ADMINISTRATORS,
    SID_EVERYONE,
    SID_OWNER,
    SID_SYSTEM,
    SID_USERS,
    STUDIO,
    STUDIO_KEY,
    owner_only_acl,
    permissive_acl,
    real_windows_acl,
    standard_body,
    windows_snapshot,
    write_secret_file,
)

from unsloth_remote.config import CONFIG_SECRET_FILE_PERMISSIONS, ConfigError
from unsloth_remote.security import (
    SecretFileProvider,
    mode_policy_violation,
    sid_policy_violation,
    verify_secret_file_permissions,
)
from unsloth_remote.security import secrets as secrets_module

pytestmark = pytest.mark.unit


def assert_non_owner_only(error: ConfigError, path: Path) -> None:
    """Assert the typed ACL error and that it leaks neither a value nor the path."""
    assert error.code == CONFIG_SECRET_FILE_PERMISSIONS
    assert error.field == "security.secret_file"
    assert STUDIO_KEY not in str(error)
    assert STUDIO_KEY not in repr(error)
    assert STUDIO_KEY not in error.user_message
    assert str(path) not in str(error)
    assert path.name not in str(error)


# --------------------------------------------------------------------------- #
# Policy: Windows SIDs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "grantees",
    [
        (SID_SYSTEM, SID_ADMINISTRATORS, SID_OWNER),
        (SID_OWNER,),
        (SID_SYSTEM,),
        (),
        # Inherited placeholders that the system resolves to the file's own owner.
        (SID_OWNER, "S-1-3-0"),
        (SID_OWNER, "S-1-3-4"),
        (SID_SYSTEM, SID_ADMINISTRATORS, "S-1-3-4"),
    ],
)
def test_sid_policy_accepts_system_administrators_and_owner(
    grantees: tuple[str, ...],
) -> None:
    assert sid_policy_violation(SID_OWNER, grantees).ok is True


@pytest.mark.parametrize("intruder", [SID_USERS, SID_EVERYONE, "S-1-5-11", "S-1-5-7"])
def test_sid_policy_rejects_any_other_principal(intruder: str) -> None:
    verdict = sid_policy_violation(SID_OWNER, (SID_SYSTEM, SID_OWNER, intruder))

    assert verdict.ok is False
    assert intruder not in verdict.detail  # the SID list is not echoed either
    assert "SYSTEM" in verdict.detail


def test_sid_policy_rejects_a_null_dacl() -> None:
    verdict = sid_policy_violation(SID_OWNER, None)

    assert verdict.ok is False
    assert "unrestricted" in verdict.detail


def test_sid_policy_rejects_an_unknown_owner() -> None:
    assert sid_policy_violation("", (SID_SYSTEM,)).ok is False


# --------------------------------------------------------------------------- #
# Policy: POSIX mode bits
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", [0o600, 0o400, 0o500, 0o700])
def test_mode_policy_accepts_owner_only_and_stricter(mode: int) -> None:
    assert mode_policy_violation(mode).ok is True


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644, 0o666, 0o777, 0o601])
def test_mode_policy_rejects_group_or_other_access(mode: int) -> None:
    assert mode_policy_violation(mode).ok is False


def test_posix_verdict_rejects_a_foreign_owner() -> None:
    if not hasattr(os, "geteuid"):  # pragma: no cover - Windows has no POSIX owner
        pytest.skip("POSIX-only ownership rule")
    foreign = os.geteuid() + 1
    info = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 0, foreign, 0, 0, 0, 0, 0))

    verdict = secrets_module._posix_verdict(info)

    assert verdict.ok is False
    assert "another user" in verdict.detail


def test_posix_verdict_accepts_owner_only_mode() -> None:
    if not hasattr(os, "geteuid"):  # pragma: no cover - Windows has no POSIX owner
        pytest.skip("POSIX-only ownership rule")
    info = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 0, os.geteuid(), 0, 0, 0, 0, 0))

    assert secrets_module._posix_verdict(info).ok is True


# --------------------------------------------------------------------------- #
# The control in front of the provider
# --------------------------------------------------------------------------- #


def test_default_construction_requires_an_owner_only_acl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, standard_body())
    permissive_acl(monkeypatch, path)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)

    assert_non_owner_only(excinfo.value, path)


def test_windows_snapshot_without_extra_principal_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, standard_body())
    if os.name != "nt":  # pragma: no cover - platform-specific layer
        pytest.skip("Windows-only platform layer")
    owner_only_acl(monkeypatch, path)

    loaded = SecretFileProvider(path)

    assert loaded.get(STUDIO).get_secret_value() == STUDIO_KEY
    assert loaded.acl_required is True


@pytest.mark.parametrize(
    "snapshot",
    [
        (SID_OWNER, (SID_EVERYONE,)),
        (SID_OWNER, None),
        ("", (SID_SYSTEM,)),
    ],
)
def test_windows_snapshot_violations_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot: tuple[str, tuple[str, ...] | None]
) -> None:
    if os.name != "nt":  # pragma: no cover - platform-specific layer
        pytest.skip("Windows-only platform layer")
    path = write_secret_file(tmp_path, standard_body())
    windows_snapshot(monkeypatch, snapshot)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)

    assert_non_owner_only(excinfo.value, path)


def test_windows_snapshot_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":  # pragma: no cover - platform-specific layer
        pytest.skip("Windows-only platform layer")
    path = write_secret_file(tmp_path, standard_body())

    def broken(_path: object) -> tuple[str, tuple[str, ...]]:
        raise OSError(5, "Access is denied")

    windows_snapshot(monkeypatch, broken)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)

    assert_non_owner_only(excinfo.value, path)
    assert "could not be verified" in excinfo.value.message


def test_windows_platform_failure_becomes_a_typed_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":  # pragma: no cover - platform-specific layer
        pytest.skip("Windows-only platform layer")
    path = write_secret_file(tmp_path, standard_body())
    from unsloth_remote.security import _win_acl

    def broken(_path: str) -> object:
        raise _win_acl.WinAclError("GetNamedSecurityInfoW", 5)

    monkeypatch.setattr(_win_acl, "acl_snapshot", broken)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)

    assert_non_owner_only(excinfo.value, path)
    assert "could not be verified" in excinfo.value.message


def test_acl_check_can_be_disabled_only_explicitly(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    path.chmod(0o644)

    loaded = SecretFileProvider(path, require_owner_only_acl=False)

    assert loaded.acl_required is False
    assert loaded.get(STUDIO).get_secret_value() == STUDIO_KEY


def test_verify_permissions_is_idempotent_for_an_owner_only_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_secret_file(tmp_path, standard_body())
    owner_only_acl(monkeypatch, path)

    verify_secret_file_permissions(path)  # must not raise
    verify_secret_file_permissions(path, info=path.lstat())  # nor with a passed stat


# --------------------------------------------------------------------------- #
# Real platform ACLs (no mocks)
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL test")
def test_real_windows_dacl_is_read_and_enforced(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    real_windows_acl(path, "/inheritance:r", "/grant:r", f"{getpass.getuser()}:(R,W)")

    loaded = SecretFileProvider(path)  # only the owner can reach the file
    assert loaded.get(STUDIO).get_secret_value() == STUDIO_KEY

    real_windows_acl(path, "/grant", f"*{SID_EVERYONE}:(R)")

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)
    assert_non_owner_only(excinfo.value, path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode test")
def test_real_posix_mode_is_enforced(tmp_path: Path) -> None:
    path = write_secret_file(tmp_path, standard_body())
    path.chmod(0o600)
    assert SecretFileProvider(path).get(STUDIO).get_secret_value() == STUDIO_KEY

    path.chmod(0o640)

    with pytest.raises(ConfigError) as excinfo:
        SecretFileProvider(path)
    assert_non_owner_only(excinfo.value, path)
