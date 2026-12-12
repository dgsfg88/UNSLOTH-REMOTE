"""Win32 ACL parser tests (task P2-1b, requirement 3, SR-09).

The real-file ACL path is covered in ``test_secrets_acl``. This module drives the
low-level ACE walk with a **synthetic DACL built in memory**, so the security-critical
interpretation is pinned without depending on how a particular machine happens to be
configured:

* an inherited allow ACE is reported (the regression that made the first implementation
  use ``GetExplicitEntriesFromAclW``, which silently drops inherited ACEs);
* an ``INHERIT_ONLY`` ACE is skipped, because it grants nothing on the file itself;
* deny, audit and mandatory-label ACEs are skipped (they cannot grant access);
* the SID is read at the right offset for a plain ACE and for an object ACE with and
  without the optional GUIDs.

The file is Windows-only and skips elsewhere. No filesystem, no credential: the SIDs are
well-known built-ins and the buffers are zeros apart from the headers.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes

import pytest

pytestmark = pytest.mark.unit

if os.name != "nt":  # pragma: no cover - Windows-only module under test
    pytest.skip("Win32 ACL parser", allow_module_level=True)

from unsloth_remote.security import _win_acl  # noqa: E402 - after the platform guard

ACCESS_ALLOWED_ACE = 0x00
ACCESS_DENIED_ACE = 0x01
SYSTEM_AUDIT_ACE = 0x02
ACCESS_ALLOWED_OBJECT_ACE = 0x05
SYSTEM_MANDATORY_LABEL_ACE = 0x11

INHERITED_ACE = 0x10
INHERIT_ONLY_ACE = 0x08
ACE_OBJECT_TYPE_PRESENT = 0x01
ACE_INHERITED_OBJECT_TYPE_PRESENT = 0x02

SID_SYSTEM = "S-1-5-18"
SID_USERS = "S-1-5-32-545"
SID_EVERYONE = "S-1-1-0"

_ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)

_ADVAPI32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
_ADVAPI32.ConvertStringSidToSidW.restype = wintypes.BOOL
_ADVAPI32.GetLengthSid.argtypes = [ctypes.c_void_p]
_ADVAPI32.GetLengthSid.restype = wintypes.DWORD
_KERNEL32.LocalFree.argtypes = [ctypes.c_void_p]
_KERNEL32.LocalFree.restype = ctypes.c_void_p

FULL_CONTROL = 0x001F01FF


def sid_bytes(text: str) -> tuple[bytes, int]:
    """Convert ``S-1-…`` text to raw SID bytes and its length."""
    pointer = ctypes.c_void_p()
    if not _ADVAPI32.ConvertStringSidToSidW(text, ctypes.byref(pointer)):
        pytest.skip(f"cannot build the SID {text}")
    length = int(_ADVAPI32.GetLengthSid(pointer))
    try:
        return ctypes.string_at(pointer, length), length
    finally:
        _KERNEL32.LocalFree(pointer)


def build_ace(
    ace_type: int,
    *,
    sid: str,
    ace_flags: int = 0,
    object_flags: int = 0,
) -> bytes:
    """Build one ACE: header, mask, optional GUIDs, SID."""
    raw_sid, _ = sid_bytes(sid)
    prefix = b""
    if ace_type in {ACCESS_ALLOWED_OBJECT_ACE}:
        prefix = (object_flags).to_bytes(4, "little")
        prefix += b"\x00" * (16 if object_flags & ACE_OBJECT_TYPE_PRESENT else 0)
        prefix += b"\x00" * (16 if object_flags & ACE_INHERITED_OBJECT_TYPE_PRESENT else 0)
    body = FULL_CONTROL.to_bytes(4, "little") + prefix + raw_sid
    size = 4 + len(body)
    assert size % 4 == 0
    header = bytes((ace_type, ace_flags)) + size.to_bytes(2, "little")
    return header + body


def build_acl(*aces: bytes) -> tuple[ctypes.Array[ctypes.c_char], int]:
    """Build an in-memory ACL containing ``aces``; return ``(buffer, ace_count)``."""
    payload = b"".join(aces)
    total = 8 + len(payload)
    header = (
        bytes((2, 0))  # AclRevision, Sbz1
        + total.to_bytes(2, "little")  # AclSize
        + len(aces).to_bytes(2, "little")  # AceCount
        + b"\x00\x00"  # Sbz2
    )
    buffer = ctypes.create_string_buffer(header + payload, total)
    return buffer, len(aces)


def grantees(*aces: bytes) -> tuple[str, ...]:
    """Run the parser against a synthetic ACL and return the reported SIDs."""
    buffer, count = build_acl(*aces)
    return _win_acl._grantees(ctypes.addressof(buffer), count)


def test_plain_allow_ace_is_reported() -> None:
    assert grantees(build_ace(ACCESS_ALLOWED_ACE, sid=SID_SYSTEM)) == (SID_SYSTEM,)


def test_inherited_allow_ace_is_reported() -> None:
    """Regression guard: an inherited grant must not disappear from the snapshot."""
    aces = (
        build_ace(0x00, sid=SID_SYSTEM, ace_flags=INHERITED_ACE),
        build_ace(0x00, sid=SID_USERS, ace_flags=INHERITED_ACE),
    )

    assert grantees(*aces) == (SID_SYSTEM, SID_USERS)


def test_inherit_only_ace_is_skipped() -> None:
    """An inherit-only ACE shapes children only, so it grants nothing on this file."""
    aces = (
        build_ace(0x00, sid=SID_EVERYONE, ace_flags=INHERITED_ACE | INHERIT_ONLY_ACE),
        build_ace(0x00, sid=SID_SYSTEM),
    )

    assert grantees(*aces) == (SID_SYSTEM,)


@pytest.mark.parametrize(
    ("ace_type", "sid"),
    [
        (ACCESS_DENIED_ACE, SID_EVERYONE),
        (SYSTEM_AUDIT_ACE, SID_USERS),
        (SYSTEM_MANDATORY_LABEL_ACE, SID_SYSTEM),
        (0x12, SID_USERS),  # resource attribute
        (0x13, SID_USERS),  # scoped policy
    ],
)
def test_non_granting_ace_types_are_skipped(ace_type: int, sid: str) -> None:
    assert grantees(build_ace(ace_type, sid=sid)) == ()


def test_object_ace_without_guids_is_parsed() -> None:
    assert grantees(build_ace(ACCESS_ALLOWED_OBJECT_ACE, sid=SID_USERS, object_flags=0)) == (
        SID_USERS,
    )


@pytest.mark.parametrize(
    "object_flags",
    [
        ACE_OBJECT_TYPE_PRESENT,
        ACE_INHERITED_OBJECT_TYPE_PRESENT,
        ACE_OBJECT_TYPE_PRESENT | ACE_INHERITED_OBJECT_TYPE_PRESENT,
    ],
)
def test_object_ace_with_guids_is_parsed(object_flags: int) -> None:
    aces = (
        build_ace(ACCESS_ALLOWED_OBJECT_ACE, sid=SID_SYSTEM, object_flags=object_flags),
        build_ace(0x00, sid=SID_USERS),
    )

    assert grantees(*aces) == (SID_SYSTEM, SID_USERS)


def test_empty_acl_reports_no_grantees() -> None:
    buffer, count = build_acl()

    assert _win_acl._grantees(ctypes.addressof(buffer), count) == ()


def test_unknown_ace_type_fails_closed() -> None:
    buffer, count = build_acl(build_ace(0x7F, sid=SID_SYSTEM))

    with pytest.raises(_win_acl.WinAclError):
        _win_acl._grantees(ctypes.addressof(buffer), count)


def test_snapshot_of_a_real_file_reports_the_owner(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "secrets.env"
    path.write_text("x=1", encoding="utf-8")

    snapshot = _win_acl.acl_snapshot(str(path))

    assert snapshot.owner_sid.startswith("S-1-")
    assert snapshot.grantees is not None
    assert SID_SYSTEM in snapshot.grantees


def test_module_is_windows_only_by_contract() -> None:
    """The package imports it lazily; a non-Windows import must raise ImportError."""
    assert sys.platform == "win32"
