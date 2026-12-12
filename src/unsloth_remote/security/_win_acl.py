"""Windows DACL reader for the secret-file ACL check (task P2-1b).

This module is the *only* place in the package that talks to the Win32 security API.
It is imported lazily by :func:`unsloth_remote.security.secrets._windows_acl_snapshot`,
only on Windows, so a Linux process never loads ``ctypes`` security code.

It answers exactly one question for the loader: **who can reach this file, and who
owns it?** It applies no policy. The policy (which SIDs are acceptable) lives in
:func:`unsloth_remote.security.secrets.sid_policy_violation`, where it can be
unit-tested with plain strings.

Why ctypes and not ``icacls``/``subprocess``: AGENTS.md forbids a shell path in the
product, ``icacls`` output is localised and version-dependent, and parsing human text
is not an authorisation control. The calls used here are documented Win32 APIs.

Why the raw ACE walk and not ``GetExplicitEntriesFromAclW``: that helper was measured
to **drop inherited ACEs** (a file inheriting ``Users:(R)`` from its parent came back
with zero entries), which is precisely the case that must be refused. Walking the
ACL with ``GetAce`` sees inherited ACEs too.

Reading rules:

* ``GetNamedSecurityInfoW`` returns the owner and the DACL in one call.
* Every ACE is inspected. An ACE whose ``AceFlags`` has ``INHERIT_ONLY_ACE`` set does
  not apply to this object (it only shapes children) and is skipped; an ``INHERITED_ACE``
  is kept, because an inherited grant applies here.
* Only *allow* ACE types are reported (plain, object and callback variants). Deny ACEs
  only remove access, so they cannot widen the audience; audit, alarm and mandatory
  label entries grant nothing.
* A NULL DACL (``grantees is None``) means "no restriction at all" and is reported as
  such; the caller refuses it.

Every failure path raises :class:`WinAclError` with a Win32 error code (an integer,
never a path or a value), so the caller can fail closed with a typed error.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Final

if sys.platform != "win32":  # pragma: no cover - the module is Windows-only by design
    raise ImportError("unsloth_remote.security._win_acl is a Windows-only module")

__all__ = ["AclSnapshot", "WinAclError", "acl_snapshot"]

# --------------------------------------------------------------------------- #
# Win32 constants (winnt.h)
# --------------------------------------------------------------------------- #

SE_FILE_OBJECT: Final[int] = 1
OWNER_SECURITY_INFORMATION: Final[int] = 0x00000001
DACL_SECURITY_INFORMATION: Final[int] = 0x00000004

ERROR_SUCCESS: Final[int] = 0

#: ACE types that can grant access (winnt.h ``*_ACE_TYPE``).
ALLOW_ACE_TYPES: Final[frozenset[int]] = frozenset(
    {
        0x00,  # ACCESS_ALLOWED_ACE_TYPE
        0x05,  # ACCESS_ALLOWED_OBJECT_ACE_TYPE
        0x09,  # ACCESS_ALLOWED_CALLBACK_ACE_TYPE
        0x0B,  # ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE
    }
)
#: ACE types that provably cannot grant access: deny, audit/alarm, mandatory label,
#: resource attribute, scoped policy and process trust. They either remove access or
#: carry policy/audit metadata.
_NON_GRANTING_ACE_TYPES: Final[frozenset[int]] = frozenset(
    {0x01, 0x02, 0x03, 0x06, 0x0A, 0x0C, 0x0D, 0x0E, 0x11, 0x12, 0x13, 0x14}
)
#: ACE types whose body is ``Mask`` followed by a SID.
_SIMPLE_ACE_TYPES: Final[frozenset[int]] = frozenset({0x00, 0x01, 0x09, 0x0A})
#: ACE types whose body is ``Mask``, ``Flags``, optional GUIDs, then a SID.
_OBJECT_ACE_TYPES: Final[frozenset[int]] = frozenset({0x05, 0x06, 0x0B, 0x0C})

INHERIT_ONLY_ACE: Final[int] = 0x08
ACE_OBJECT_TYPE_PRESENT: Final[int] = 0x01
ACE_INHERITED_OBJECT_TYPE_PRESENT: Final[int] = 0x02

_GUID_BYTES: Final[int] = 16
_MASK_BYTES: Final[int] = 4
_FLAGS_BYTES: Final[int] = 4

_ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)


class WinAclError(RuntimeError):
    """A Win32 security call failed.

    Inputs: the failing call name and its numeric error code.
    Outputs: an exception whose ``str()`` carries the call name and the code only —
    never a path, a SID list or a secret value.
    Failure modes: none; constructing and formatting never raise.
    """

    def __init__(self, call: str, code: int) -> None:
        super().__init__(f"{call} failed with Win32 error {code}")
        self.call = call
        self.code = code


@dataclass(frozen=True, slots=True)
class AclSnapshot:
    """The owner and the applicable allow-grantees of one file.

    Attributes:
        owner_sid: the file owner as ``S-1-5-…`` text.
        grantees: SID strings of every allow ACE that applies to this object, or
            ``None`` when the object has no DACL at all (unrestricted access).

    Failure modes: none; the type is a frozen value.
    """

    owner_sid: str
    grantees: tuple[str, ...] | None


class _Acl(ctypes.Structure):
    _fields_ = [
        ("AclRevision", wintypes.BYTE),
        ("Sbz1", wintypes.BYTE),
        ("AclSize", wintypes.WORD),
        ("AceCount", wintypes.WORD),
        ("Sbz2", wintypes.WORD),
    ]


class _AceHeader(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", ctypes.c_ushort),
    ]


_ADVAPI32.GetNamedSecurityInfoW.argtypes = [
    wintypes.LPWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
]
_ADVAPI32.GetNamedSecurityInfoW.restype = wintypes.DWORD

_ADVAPI32.GetAce.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p),
]
_ADVAPI32.GetAce.restype = wintypes.BOOL

_ADVAPI32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
_ADVAPI32.ConvertSidToStringSidW.restype = wintypes.BOOL

_KERNEL32.LocalFree.argtypes = [ctypes.c_void_p]
_KERNEL32.LocalFree.restype = ctypes.c_void_p


def _sid_to_string(sid: int) -> str:
    """Render one SID pointer as ``S-1-5-…`` text.

    Args:
        sid: the SID address as an integer.

    Returns:
        The canonical SID string.

    Raises:
        WinAclError: the SID cannot be rendered (treated as "cannot verify").
    """
    if not sid:
        raise WinAclError("ConvertSidToStringSidW", 87)  # ERROR_INVALID_PARAMETER
    text = wintypes.LPWSTR()
    if not _ADVAPI32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise WinAclError("ConvertSidToStringSidW", ctypes.get_last_error())
    try:
        return str(text.value)
    finally:
        _KERNEL32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def _read_u32(address: int) -> int:
    """Read one little-endian ``DWORD`` at ``address``."""
    return int(ctypes.c_uint32.from_address(address).value)


def _ace_sid_address(ace_type: int, ace_address: int) -> int:
    """Return the address of the SID inside one ACE.

    Args:
        ace_type: the ACE type byte.
        ace_address: address of the ACE header.

    Returns:
        The SID address.

    Raises:
        WinAclError: the ACE layout is not one this module models.
    """
    header = ctypes.sizeof(_AceHeader)
    if ace_type in _SIMPLE_ACE_TYPES:
        return ace_address + header + _MASK_BYTES
    if ace_type in _OBJECT_ACE_TYPES:
        flags_address = ace_address + header + _MASK_BYTES
        offset = header + _MASK_BYTES + _FLAGS_BYTES
        flags = _read_u32(flags_address)
        if flags & ACE_OBJECT_TYPE_PRESENT:
            offset += _GUID_BYTES
        if flags & ACE_INHERITED_OBJECT_TYPE_PRESENT:
            offset += _GUID_BYTES
        return ace_address + offset
    raise WinAclError("GetAce", 87)  # an ACE type this module does not model


def _grantees(dacl: int, ace_count: int) -> tuple[str, ...]:
    """Collect the SIDs of every allow ACE that applies to this object.

    Args:
        dacl: DACL address.
        ace_count: number of ACEs in the DACL.

    Returns:
        SID strings, in ACL order (duplicates included, so the caller can report them).

    Raises:
        WinAclError: ``GetAce`` fails, an allow ACE cannot be interpreted, or an ACE type
            is not one of the two known sets. An unmodelled type fails closed instead of
            being assumed harmless: a future Windows ACE type could grant access.
    """
    found: list[str] = []
    for index in range(ace_count):
        ace = ctypes.c_void_p()
        if not _ADVAPI32.GetAce(dacl, index, ctypes.byref(ace)):
            raise WinAclError("GetAce", ctypes.get_last_error())
        if not ace.value:
            raise WinAclError("GetAce", 87)
        header = ctypes.cast(ace, ctypes.POINTER(_AceHeader)).contents
        if header.AceFlags & INHERIT_ONLY_ACE:
            continue  # shapes children only; grants nothing on this file
        if header.AceType in _NON_GRANTING_ACE_TYPES:
            continue
        if header.AceType not in ALLOW_ACE_TYPES:
            raise WinAclError("GetAce", 87)  # unmodelled ACE type: fail closed
        found.append(_sid_to_string(_ace_sid_address(header.AceType, ace.value or 0)))
    return tuple(found)


def acl_snapshot(path: str) -> AclSnapshot:
    """Read the owner and the applicable allow-grantees of one file.

    Args:
        path: absolute path of an existing regular file.

    Returns:
        An :class:`AclSnapshot`. ``grantees`` is ``None`` when the file has no DACL,
        which means every principal has full access.

    Raises:
        WinAclError: any Win32 call fails, or an ACE uses a layout that cannot be
            interpreted. The caller must fail closed.
    """
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    status = _ADVAPI32.GetNamedSecurityInfoW(
        path,
        SE_FILE_OBJECT,
        OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if status != ERROR_SUCCESS:
        raise WinAclError("GetNamedSecurityInfoW", int(status))
    try:
        if not owner.value:
            raise WinAclError("GetNamedSecurityInfoW", 87)
        owner_sid = _sid_to_string(owner.value)
        if not dacl.value:
            return AclSnapshot(owner_sid=owner_sid, grantees=None)
        acl = ctypes.cast(dacl, ctypes.POINTER(_Acl)).contents
        return AclSnapshot(owner_sid=owner_sid, grantees=_grantees(dacl.value, int(acl.AceCount)))
    finally:
        if descriptor.value:
            _KERNEL32.LocalFree(descriptor)


def _probe() -> AclSnapshot:  # pragma: no cover - manual smoke helper
    """Return the snapshot of this module's own file (manual diagnostics only)."""
    return acl_snapshot(os.path.abspath(__file__))
