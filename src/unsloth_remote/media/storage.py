"""Filesystem primitives for the media layer (MC-05, MC-06, MC-11, MC-16).

This module contains no database access and no artifact ids of its own: it owns
the directory layout, private file creation, containment checks, streaming
hash/copy helpers and filesystem usage accounting. :mod:`unsloth_remote.media.store`
orchestrates these primitives with the storage repository and the injected
``Clock``/``IdGenerator``.

Layout (``docs/SECURITY.md`` MC-04/MC-16 and ``media.root``)::

    <media.root>/incoming/<YYYY>/<MM>/<DD>/<artifact_id>.<ext>
    <media.root>/outgoing/<YYYY>/<MM>/<DD>/<artifact_id>.<ext>
    <media.root>/temporary/      (media-internal scratch, TTL-swept)
    <media.root>/thumbnails/     (reserved for P5-4 thumbnails)
    <media.tmp_root>/            (private staging for received bytes, MC-16)

The original filename is metadata only and never participates in a path.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Final

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.errors import media_disk_full, media_too_large
from unsloth_remote.storage.identifiers import ARTIFACT_ID

__all__ = [
    "COPY_CHUNK_BYTES",
    "MediaLayout",
    "TemporaryFile",
    "atomic_copy_into_place",
    "create_private_temp",
    "directory_usage",
    "hash_and_write",
    "iter_regular_files",
    "is_link_or_reparse",
    "remove_file_quietly",
    "resolve_contained",
    "validate_artifact_id",
]

#: Streaming copy size (64 KiB).
COPY_CHUNK_BYTES: Final[int] = 65536

_DIRECTION_SUBDIRS: Final[dict[str, str]] = {
    "ingress": "incoming",
    "egress": "outgoing",
}


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Observed identity of one regular file (used by tests/egress handles)."""

    device: int
    inode: int
    size: int


def validate_artifact_id(value: str) -> str:
    """Return ``value`` when it matches the frozen §4.8.2 artifact-id regex.

    Raises:
        ValueError: the id is malformed. Callers that face untrusted input map
            this to ``invalid_argument`` **before** any filesystem access.
    """
    if not isinstance(value, str) or ARTIFACT_ID.fullmatch(value) is None:
        raise ValueError("artifact_id does not match ^art_[A-Za-z0-9_-]{22,40}$")
    return value


@dataclass(frozen=True, slots=True)
class MediaLayout:
    """Configured filesystem roots plus their fixed subdirectories."""

    root: Path
    tmp_root: Path
    incoming: Path
    outgoing: Path
    temporary: Path
    thumbnails: Path

    @classmethod
    def from_roots(cls, root: Path, tmp_root: Path) -> MediaLayout:
        """Build the layout from ``media.root`` and ``media.tmp_root``."""
        root_path = Path(root)
        tmp_path = Path(tmp_root)
        return cls(
            root=root_path,
            tmp_root=tmp_path,
            incoming=root_path / "incoming",
            outgoing=root_path / "outgoing",
            temporary=root_path / "temporary",
            thumbnails=root_path / "thumbnails",
        )

    def ensure(self) -> None:
        """Create every directory with owner-only mode where the OS supports it.

        Failure modes: raises ``media_disk_full`` when a directory cannot be
        created or is a symlink/reparse point.
        """
        for directory in (
            self.root,
            self.incoming,
            self.outgoing,
            self.temporary,
            self.thumbnails,
            self.tmp_root,
        ):
            _ensure_private_dir(directory)

    def direction_root(self, direction: str) -> Path:
        """Return the root for ``ingress``/``egress``; raise ``ValueError`` otherwise."""
        try:
            return self.incoming if _DIRECTION_SUBDIRS[direction] == "incoming" else self.outgoing
        except KeyError:
            raise ValueError(f"unknown media direction {direction!r}") from None

    def rel_path_for(
        self,
        *,
        direction: str,
        artifact_id: str,
        extension: str,
        created_at: datetime,
    ) -> str:
        """Build the generated relative path stored in ``media_files.rel_path``.

        The path never contains a user filename: only the artifact id and the
        extension of the *detected* MIME type.
        """
        validate_artifact_id(artifact_id)
        if not extension.isascii() or not extension.isalnum():
            raise ValueError("extension must be a short alphanumeric token")
        if created_at.tzinfo is None:
            raise ValueError("created_at must be timezone-aware")
        subdir = _DIRECTION_SUBDIRS.get(direction)
        if subdir is None:
            raise ValueError(f"unknown media direction {direction!r}")
        return f"{subdir}/{created_at:%Y}/{created_at:%m}/{created_at:%d}/{artifact_id}.{extension}"

    def path_for_rel(self, rel_path: str) -> Path:
        """Resolve a stored relative path under ``root`` with containment checks."""
        return resolve_contained(self.root, rel_path)

    def root_for_relative(self, rel_path: str) -> Path:
        """Resolve an absolute-mime-style relative path when no root is known."""
        return resolve_contained(self.root, rel_path)


def _ensure_private_dir(directory: Path) -> None:
    """Create one directory, refusing symlink/reparse points and forcing 0700."""
    if directory.exists() and is_link_or_reparse(directory):
        raise media_disk_full("media directory is a symlink or reparse point")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise media_disk_full("media directory could not be created") from None
    if is_link_or_reparse(directory):
        raise media_disk_full("media directory is a symlink or reparse point")
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def is_link_or_reparse(path: Path) -> bool:
    """Return ``True`` when ``path`` is a symlink, junction or Windows reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def resolve_contained(root: Path, rel_path: str) -> Path:
    """Resolve ``rel_path`` under ``root`` and refuse escapes or links (MC-05).

    Args:
        root: configured media root (may be relative; resolved against cwd).
        rel_path: stored relative path using ``/`` separators.

    Returns:
        An absolute, containment-verified path (the final component may not
        exist yet).

    Raises:
        ValueError: the path is absolute, contains ``..``/``.``/empty
            components, a backslash, colon, drive letter or NUL; or resolving it
            would leave ``root``; or any existing component is a symlink/reparse
            point.
    """
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError("empty relative media path")
    if "\x00" in rel_path or "\\" in rel_path:
        raise ValueError("media path contains an illegal character")
    if rel_path.startswith("/") or ":" in rel_path:
        raise ValueError("media path must be relative without drive/stream separators")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("media path contains an illegal component")

    resolved_root = root if root.is_absolute() else Path.cwd() / root
    current = resolved_root
    for part in parts:
        current = current / part
        if current.exists() and is_link_or_reparse(current):
            raise ValueError("media path traverses a symlink or reparse point")

    root_real = os.path.realpath(resolved_root)
    target_real = os.path.realpath(current)
    try:
        common = os.path.commonpath([os.path.normcase(root_real), os.path.normcase(target_real)])
    except ValueError:
        raise ValueError("media path escapes the media root") from None
    if common != os.path.normcase(root_real):
        raise ValueError("media path escapes the media root")
    return current


@dataclass(slots=True)
class TemporaryFile:
    """An open private temporary file created with ``O_CREAT|O_EXCL``."""

    path: Path
    fd: int

    def close(self) -> None:
        """Close the descriptor once; never raises."""
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


def create_private_temp(directory: Path, *, prefix: str = "stage-") -> TemporaryFile:
    """Create a unique 0600 temp file in ``directory`` using ``O_EXCL`` (MC-16)."""
    _ensure_private_dir(directory)
    try:
        fd, raw_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(directory))
    except OSError:
        raise media_disk_full("temporary file could not be created") from None
    return TemporaryFile(path=Path(raw_path), fd=fd)


def remove_file_quietly(path: Path) -> None:
    """Remove one regular file, ignoring a missing file.

    Refuses to follow a symlink or reparse point.
    """
    try:
        if is_link_or_reparse(path):
            return
        path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        return


def hash_and_write(
    source: BinaryIO,
    destination: BinaryIO,
    *,
    max_bytes: int,
    initial_size: int = 0,
) -> tuple[int, str]:
    """Copy ``source`` to ``destination`` while hashing and enforcing a hard cap.

    Args:
        source: readable binary stream (already at the desired offset).
        destination: writable binary stream.
        max_bytes: hard ceiling; the copy aborts immediately when exceeded.
        initial_size: bytes already counted before this call (0 for a fresh file).

    Returns:
        ``(size_bytes, sha256_hex)`` for the bytes written.

    Raises:
        UnslothRemoteError: ``media_too_large`` when the cap is exceeded, or
            ``media_disk_full`` on a write failure.
    """
    digest = hashlib.sha256()
    total = int(initial_size)
    try:
        while True:
            chunk = source.read(COPY_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise media_too_large(total, max_bytes)
            destination.write(chunk)
            digest.update(chunk)
        destination.flush()
        os.fsync(destination.fileno())
    except OSError:
        raise media_disk_full("staging file could not be written") from None
    return total, digest.hexdigest()


def hash_stream(stream: BinaryIO, *, max_bytes: int | None = None) -> tuple[int, str]:
    """Hash a readable stream from offset 0 without writing anything.

    Returns ``(size_bytes, sha256_hex)``. Raises ``media_too_large`` when
    ``max_bytes`` is given and exceeded.
    """
    digest = hashlib.sha256()
    total = 0
    stream.seek(0)
    while True:
        chunk = stream.read(COPY_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise media_too_large(total, max_bytes)
        digest.update(chunk)
    return total, digest.hexdigest()


def atomic_copy_into_place(
    source: BinaryIO,
    final_path: Path,
    *,
    expected_size: int,
    max_bytes: int,
) -> int:
    """Copy staged bytes to a private temp file beside ``final_path`` and replace.

    The temp file is created in the destination directory with ``O_EXCL`` and
    mode 0600, flushed and fsync'd, then moved with :func:`os.replace` (MC-06).
    The destination must not already exist (a generated id is unique).

    Returns:
        Bytes written (equal to ``expected_size``).

    Raises:
        UnslothRemoteError: ``media_disk_full`` on any filesystem failure or if
            the final path already exists.
    """
    if final_path.exists() or is_link_or_reparse(final_path):
        raise media_disk_full("destination artifact path already exists")
    parent = final_path.parent
    _ensure_private_dir(parent)
    temp_path: Path | None = None
    try:
        fd, raw_temp = tempfile.mkstemp(prefix=".atomic-", suffix=".tmp", dir=str(parent))
        temp_path = Path(raw_temp)
        source.seek(0)
        with os.fdopen(fd, "wb") as handle:
            total, _digest = hash_and_write(source, handle, max_bytes=max_bytes)
        if total != expected_size:
            raise media_disk_full("staged artifact length changed before commit")
        if os.name != "nt":
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
        if final_path.exists():
            raise media_disk_full("destination artifact path already exists")
        os.replace(temp_path, final_path)
        temp_path = None
        _fsync_directory(parent)
        return total
    except UnslothRemoteError:
        raise
    except OSError:
        raise media_disk_full("artifact could not be committed atomically") from None
    finally:
        if temp_path is not None:
            remove_file_quietly(temp_path)


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync (POSIX only; a no-op on Windows)."""
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def iter_regular_files(directory: Path) -> Iterator[tuple[Path, int]]:
    """Yield ``(path, size)`` for regular non-symlink files below ``directory``.

    Directories are walked without following symlinks or reparse points; a
    symlinked/junction directory is skipped. Errors are ignored.
    """
    if not directory.exists() or is_link_or_reparse(directory):
        return
    stack: list[Path] = [directory]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_symlink() or is_link_or_reparse(path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    yield path, int(size)
            except OSError:
                continue


def directory_usage(*directories: Path) -> int:
    """Sum the sizes of regular files below every given directory."""
    total = 0
    for directory in directories:
        for _path, size in iter_regular_files(directory):
            total += size
    return total
