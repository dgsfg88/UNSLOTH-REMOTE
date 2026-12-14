"""Safe workspace file resolver and ingest helper (P5-10).

The future ``send_workspace_file`` gateway tool must read a file produced by a
local Studio agent without accepting an arbitrary path. This module resolves a
caller-supplied path against an owner-configured list of workspace roots,
refuses every escape/alias shape, reads the file **once** through a single
descriptor and stores the bytes through :meth:`FileMediaStore.save_artifact`.

Safety model (``docs/SECURITY.md`` MC-02, MC-05, MC-08):

* Paths are validated **syntactically before any filesystem call**: empty/NUL,
  control characters, UNC/device namespaces, alternate data streams (``:``),
  ``..`` components (including trimmed forms such as ``.. `` / ``.. .``),
  drive-relative paths and Windows device names are refused with
  ``workspace_path_outside_root``.
* Before the requested path is touched, roots are validated: a usable root
  must exist, be a directory and have a non-link ``lstat`` (no symlink, junction
  or reparse point). If no root is usable the result is
  ``workspace_root_not_configured``; the selected root is re-verified before
  open.
* A relative path is only accepted when exactly one usable root is configured;
  more than one root yields ``workspace_path_ambiguous``. An absolute path must
  be lexically contained in a usable root (the most specific root wins when
  roots are nested).
* Every component below the root is checked for symlink/junction/reparse
  points (``workspace_path_symlink``); the final target must be a single-link
  regular file (``workspace_path_not_regular``). Containment is re-verified
  with ``realpath`` + ``commonpath`` (case-insensitive via ``normcase``).
* The target is opened once with ``O_NOFOLLOW``; the descriptor identity
  (``st_dev``/``st_ino``) must match the pre-open ``lstat`` and the size is
  capped both before and while reading. MIME detection uses the existing
  magic-byte validators; the bytes are stored as an outgoing artifact.
* No path, filename or file body appears in any log record, error message,
  error context or user message.

Known residual: a local attacker able to mutate the workspace inside the
lstat→open window is bounded by the identity + ``O_NOFOLLOW`` check (the same
TOCTOU window accepted by MC-05/AR-1). Hard-link rejection relies on
``st_nlink``; filesystems that do not report link counts reliably can only be
protected by the owner-only workspace ACL (MC-17).
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, Final

from unsloth_remote.config import Settings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.audit import emit_media_audit
from unsloth_remote.media.egress import TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES
from unsloth_remote.media.errors import (
    media_too_large,
    workspace_path_ambiguous,
    workspace_path_not_found,
    workspace_path_not_regular,
    workspace_path_outside_root,
    workspace_path_symlink,
    workspace_root_not_configured,
)
from unsloth_remote.media.store import FileMediaStore
from unsloth_remote.media.validators import detect_mime_bytes
from unsloth_remote.ports import MediaRecord

__all__ = ["WorkspaceFileIngress"]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: Streaming read chunk size (64 KiB).
_READ_CHUNK_BYTES: Final[int] = 65536

#: Windows reserved device names (checked on every platform for portability).
_WINDOWS_DEVICE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_PATH_SPLIT: Final[re.Pattern[str]] = re.compile(r"[\\/]")

_REPARSE_FLAG: Final[int] = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _has_reparse_attribute(info: os.stat_result) -> bool:
    """Return ``True`` when a stat result carries the Windows reparse attribute."""
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(int(attributes) & _REPARSE_FLAG)


def _is_link_stat(info: os.stat_result) -> bool:
    """Return ``True`` for a symlink mode or a Windows reparse point."""
    return stat.S_ISLNK(info.st_mode) or _has_reparse_attribute(info)


def _validate_syntax(raw: str) -> None:
    """Reject illegal path shapes before touching the filesystem (MC-05).

    Raises:
        UnslothRemoteError: ``workspace_path_outside_root`` for any refused
            shape. The message never contains the rejected path.
    """
    if not raw:
        raise workspace_path_outside_root()
    if "\x00" in raw:
        raise workspace_path_outside_root()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise workspace_path_outside_root()

    # UNC prefixes, device namespaces (\\?\, \\.\), and root-relative
    # backslash/slash paths. A single leading "/" stays valid on POSIX.
    if raw.startswith("\\\\") or raw.startswith("//") or raw.startswith("\\"):
        raise workspace_path_outside_root()

    has_drive = len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":"
    if has_drive:
        if os.name != "nt":
            # A Windows drive path cannot be inside a POSIX workspace root.
            raise workspace_path_outside_root()
        if len(raw) < 3 or raw[2] not in ("\\", "/"):
            # Drive-relative form such as ``C:foo`` is ambiguous.
            raise workspace_path_outside_root()
        if ":" in raw[2:]:
            raise workspace_path_outside_root()
    else:
        if ":" in raw:
            # Alternate data stream (``name:stream``) or stray drive colon.
            raise workspace_path_outside_root()
        if os.name == "nt" and raw[0] in ("/", "\\"):
            # Root-relative on Windows: current-drive ambiguity.
            raise workspace_path_outside_root()

    parts = _PATH_SPLIT.split(raw)
    for part in parts:
        if part == "..":
            raise workspace_path_outside_root()
        if not part:
            continue
        # Windows trims trailing dots and spaces from a component, so forms
        # such as ``.. `` / ``.. .`` / ``...`` act as parent references even
        # though they are not literally ``..``. Reject them lexically before
        # any filesystem call (defense in depth).
        if set(part) <= {".", " "} and part.count(".") >= 2:
            raise workspace_path_outside_root()
        trimmed = part.rstrip(" .")
        if not trimmed:
            continue
        if has_drive and trimmed.endswith(":") and len(trimmed) == 2:
            # The drive token itself (``C:``) is not a device name.
            continue
        stem = trimmed.split(".", 1)[0].upper()
        if stem in _WINDOWS_DEVICE_NAMES:
            raise workspace_path_outside_root()


def _root_is_usable(root: str) -> bool:
    """Return ``True`` when ``root`` exists, is a directory and is not a link.

    A root must be a real directory: a symlink, junction/reparse point, regular
    file or missing path is not a usable workspace root (ADR-004 §3, C2).
    """
    try:
        info = os.lstat(root)
    except OSError:
        return False
    if _is_link_stat(info):
        return False
    return stat.S_ISDIR(info.st_mode)


def _is_within(root: str, target: str) -> bool:
    """Return ``True`` when ``target`` is lexically contained in ``root``."""
    norm_root = os.path.normcase(os.path.normpath(root))
    norm_target = os.path.normcase(os.path.normpath(target))
    try:
        common = os.path.commonpath([norm_root, norm_target])
    except ValueError:
        return False
    return common == norm_root


def _relative_parts(root: str, target: str) -> list[str]:
    """Split the contained relative path from ``root`` to ``target``."""
    rel = os.path.relpath(target, root)
    if rel in ("", "."):
        return []
    return [part for part in _PATH_SPLIT.split(rel) if part not in ("", ".")]


def _normalize_root(root: Path) -> str:
    """Validate and normalise one configured workspace root.

    Failure modes: raises ``ValueError`` (a programming/config error) with a
    message that never contains the path.
    """
    try:
        text = os.fspath(root)
    except TypeError:
        raise ValueError("workspace root must be a path") from None
    if not isinstance(text, str) or not text or "\x00" in text:
        raise ValueError("workspace root must be a non-empty path")
    if any(part == ".." for part in Path(text).parts):
        raise ValueError("workspace root must not contain '..' components")
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        raise ValueError("workspace root must be an absolute path")
    return os.path.abspath(expanded)


def _read_capped(stream: BinaryIO, limit: int) -> bytes:
    """Read the whole stream once, aborting the moment ``limit`` is exceeded.

    Raises:
        UnslothRemoteError: ``media_too_large`` when the file grew past the cap.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise media_too_large(total, limit)
        chunks.append(chunk)
    return b"".join(chunks)


class WorkspaceFileIngress:
    """Resolve and ingest one file from an owner-configured workspace root."""

    def __init__(
        self,
        *,
        roots: Sequence[Path],
        store: FileMediaStore,
        settings: Settings,
        owner_chat_id: int,
    ) -> None:
        """Bind the resolver to its roots, media store, settings and owner chat.

        Args:
            roots: owner-configured workspace roots (normalised here; an empty
                sequence is allowed and reported as ``workspace_root_not_configured``
                at ingest time).
            store: the concrete media store (``save_artifact`` is additive, not
                part of the frozen ``MediaStore`` protocol).
            settings: frozen settings snapshot (size caps and ZIP/MIME limits).
            owner_chat_id: owner chat id recorded on the stored artifact.
        """
        self._roots: tuple[str, ...] = tuple(_normalize_root(Path(root)) for root in roots)
        self._store = store
        self._settings = settings
        self._owner_chat_id = int(owner_chat_id)

    def effective_limit_bytes(self) -> int:
        """Return the hard byte cap applied before reading a workspace file.

        Combines ``media.max_upload_bytes`` and ``gateway.max_artifact_bytes``
        with the documented Telegram Bot API ceiling via ``min(...)``.
        """
        return min(
            int(self._settings.media.max_upload_bytes),
            int(self._settings.gateway.max_artifact_bytes),
            TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES,
        )

    def _usable_roots(self) -> tuple[str, ...]:
        """Return the configured roots that exist, are directories and are not links."""
        return tuple(root for root in self._roots if _root_is_usable(root))

    def _require_usable_root(self, root: str) -> None:
        """Re-validate a selected root itself immediately before use."""
        if not _root_is_usable(root):
            raise workspace_root_not_configured()

    def _resolve_candidate(self, raw: str) -> tuple[str, str]:
        """Map an untrusted path string to ``(root, lexical_candidate)``.

        Root usability is validated **before** touching the requested path: a
        missing root, a non-directory root or a symlinked/junction/reparse root
        is unusable, and no usable root yields ``workspace_root_not_configured``.

        Raises:
            UnslothRemoteError: ``workspace_root_not_configured``,
                ``workspace_path_ambiguous`` or ``workspace_path_outside_root``.
        """
        if not self._roots:
            raise workspace_root_not_configured()
        usable_roots = self._usable_roots()
        if not usable_roots:
            raise workspace_root_not_configured()
        _validate_syntax(raw)

        is_absolute = os.path.isabs(raw) if os.name == "nt" else raw.startswith("/")
        if not is_absolute:
            if len(usable_roots) != 1:
                raise workspace_path_ambiguous()
            root = usable_roots[0]
            candidate = os.path.abspath(os.path.join(root, raw))
            if not _is_within(root, candidate):
                raise workspace_path_outside_root()
            return root, candidate

        candidate = os.path.normpath(raw)
        matches = [root for root in usable_roots if _is_within(root, candidate)]
        if not matches:
            raise workspace_path_outside_root()
        # Nested roots: the most specific (longest) root wins deterministically.
        root = max(matches, key=len)
        return root, candidate

    def _verify_components(self, root: str, candidate: str) -> None:
        """Refuse symlink/junction/reparse components below the root."""
        current = root
        for part in _relative_parts(root, candidate):
            current = os.path.join(current, part)
            if os.path.lexists(current):
                try:
                    info = os.lstat(current)
                except OSError:
                    continue
                if _is_link_stat(info):
                    raise workspace_path_symlink()

    def _open_single_descriptor(self, candidate: str, limit: int) -> bytes:
        """Open once, verify identity/size, and read the bounded bytes."""
        try:
            link_info = os.lstat(candidate)
        except OSError:
            raise workspace_path_not_found() from None
        if _is_link_stat(link_info):
            raise workspace_path_symlink()
        if not stat.S_ISREG(link_info.st_mode):
            raise workspace_path_not_regular()
        if int(getattr(link_info, "st_nlink", 1)) > 1:
            raise workspace_path_not_regular()
        if int(link_info.st_size) > limit:
            raise media_too_large(int(link_info.st_size), limit)

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(candidate, flags)
        except FileNotFoundError:
            raise workspace_path_not_found() from None
        except IsADirectoryError:
            raise workspace_path_not_regular() from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise workspace_path_symlink() from None
            raise workspace_path_not_found() from None

        try:
            fd_info = os.fstat(fd)
            if _is_link_stat(fd_info):
                raise workspace_path_symlink()
            if not stat.S_ISREG(fd_info.st_mode):
                raise workspace_path_not_regular()
            if (fd_info.st_dev, fd_info.st_ino) != (link_info.st_dev, link_info.st_ino):
                raise workspace_path_not_regular()
            if int(getattr(fd_info, "st_nlink", 1)) > 1:
                raise workspace_path_not_regular()
            if int(fd_info.st_size) > limit:
                raise media_too_large(int(fd_info.st_size), limit)
            handle = os.fdopen(fd, "rb")
            fd = -1
            with handle:
                data = _read_capped(handle, limit)
            if len(data) != int(fd_info.st_size):
                raise workspace_path_not_regular()
            return data
        except OSError:
            raise workspace_path_not_found() from None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _read_source(self, path: str) -> tuple[bytes, str | None]:
        """Resolve the path, enforce containment and read the bounded bytes."""
        root, candidate = self._resolve_candidate(path)
        self._require_usable_root(root)
        self._verify_components(root, candidate)

        # realpath containment as a second layer after the component walk.
        root_real = os.path.realpath(root)
        target_real = os.path.realpath(candidate)
        if not _is_within(root_real, target_real):
            raise workspace_path_outside_root()

        # Re-verify the root itself before open, not only the components below it.
        self._require_usable_root(root)
        limit = self.effective_limit_bytes()
        data = self._open_single_descriptor(candidate, limit)
        return data, os.path.basename(candidate) or None

    async def ingest(
        self,
        path: str,
        *,
        declared_name: str | None = None,
        declared_mime: str | None = None,
    ) -> MediaRecord:
        """Resolve, validate and store one workspace file as an outgoing artifact.

        Args:
            path: absolute path, or a path relative to the single configured root.
            declared_name: untrusted original filename for display metadata and
                the refused-extension belt; defaults to the target basename.
            declared_mime: untrusted declared MIME recorded only as metadata.

        Returns:
            The stored :class:`~unsloth_remote.ports.MediaRecord`
            (``state=ready``) with SHA-256 and size of the stored bytes.

        Raises:
            UnslothRemoteError: ``workspace_root_not_configured``,
                ``workspace_path_ambiguous``, ``workspace_path_outside_root``,
                ``workspace_path_symlink``, ``workspace_path_not_found``,
                ``workspace_path_not_regular``, ``media_too_large``,
                ``media_type_rejected``, ``media_quarantined``,
                ``media_quota_exceeded`` or ``media_disk_full``. No message,
                user message or context carries the path or the file body.
        """
        try:
            if not isinstance(path, str):
                raise workspace_path_outside_root()
            data, fallback_name = self._read_source(path)
            limit = self.effective_limit_bytes()

            effective_name = declared_name
            if effective_name is None:
                effective_name = fallback_name
            elif not isinstance(effective_name, str):
                effective_name = None

            # Magic-byte detection with the existing validators (MC-02).
            detect_mime_bytes(
                data,
                settings=self._settings.media,
                declared_name=effective_name,
                size_limit=limit,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, UnslothRemoteError) else "internal"
            emit_media_audit(
                self._store.audit_hook,
                "media.ingest_failed",
                {"error_code": code, "direction": "egress", "outcome": "failed"},
            )
            raise

        record = await self._store.save_artifact(
            data,
            owner_chat_id=self._owner_chat_id,
            direction="egress",
            declared_name=effective_name,
            declared_mime=declared_mime if isinstance(declared_mime, str) else None,
        )
        _LOG.info(
            "media.workspace_ingested",
            extra={
                "artifact_id": record.artifact_id,
                "size_bytes": record.size_bytes,
                "detected_mime": record.detected_mime,
            },
        )
        return record
