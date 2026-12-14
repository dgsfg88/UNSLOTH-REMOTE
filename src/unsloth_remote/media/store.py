"""``MediaStore`` implementation over the filesystem and ``media_files`` repository.

The store streams an untrusted download into a private temp file under
``media.tmp_root`` (MC-16), hashes it while writing, enforces the direction's
hard byte cap, detects the type by magic bytes, atomically commits it under a
generated ``art_`` id (MC-04/MC-06) and inserts metadata **last** through
:class:`~unsloth_remote.storage.repositories.media.MediaRepository`.
SQLite never receives file bytes (MC-10).

``open_for_egress`` returns a validated single-descriptor handle (no ``path``
attribute, M-3/TM-88): it verifies owner, state, path containment, file identity
and re-hashes on the very descriptor it returns. Because the frozen
``MediaStore.open_for_egress`` signature is synchronous while the storage
repository is async, the store keeps a small metadata cache populated by
``get``/``ingest``/``save_artifact``/``quarantine``; egress always calls the
owner-scoped async ``get`` immediately before ``open_for_egress``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import logging
import os
import stat
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Final, cast

from unsloth_remote.config import Settings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.audit import MediaAuditHook, emit_media_audit
from unsloth_remote.media.errors import (
    artifact_checksum_mismatch,
    artifact_missing,
    artifact_not_ready,
    invalid_artifact_id,
    media_disk_full,
    media_quarantined,
    media_quota_exceeded,
    media_too_large,
)
from unsloth_remote.media.storage import (
    COPY_CHUNK_BYTES,
    MediaLayout,
    TemporaryFile,
    atomic_copy_into_place,
    create_private_temp,
    directory_usage,
    hash_stream,
    is_link_or_reparse,
    iter_regular_files,
    remove_file_quietly,
    validate_artifact_id,
)
from unsloth_remote.media.validators import (
    detect_media_type,
    extension_for_mime,
    sanitize_filename,
)
from unsloth_remote.ports import (
    ArtifactState,
    CleanupReport,
    Clock,
    EgressHandle,
    IdGenerator,
    IdKind,
    MediaIngestRequest,
    MediaKind,
    MediaRecord,
    Origin,
)
from unsloth_remote.storage.identifiers import ARTIFACT_ID
from unsloth_remote.storage.records import MediaFileDraft, MediaFileRecord
from unsloth_remote.storage.repositories.media import MediaRepository

__all__ = ["FileMediaStore", "OpenEgressHandle"]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: Retries for CSPRNG id collision when picking a final path.
_ID_ALLOCATION_ATTEMPTS: Final[int] = 5

#: Batch size for the cleanup candidate loop.
_CLEANUP_BATCH: Final[int] = 500


class OpenEgressHandle:
    """Single validated descriptor for one artifact; exposes no ``path`` (TM-88)."""

    __slots__ = (
        "_closed",
        "artifact_id",
        "detected_mime",
        "filename",
        "sha256",
        "size_bytes",
        "stream",
    )

    def __init__(
        self,
        *,
        artifact_id: str,
        size_bytes: int,
        sha256: str,
        filename: str,
        detected_mime: str,
        stream: BinaryIO,
    ) -> None:
        self.artifact_id = artifact_id
        self.size_bytes = int(size_bytes)
        self.sha256 = sha256
        self.filename = filename
        self.detected_mime = detected_mime
        self.stream = stream
        self._closed = False

    def fileno(self) -> int:
        """Return the underlying descriptor; raises ``OSError`` when closed."""
        if self._closed:
            raise OSError("egress handle is closed")
        return int(self.stream.fileno())

    def __enter__(self) -> OpenEgressHandle:
        """Enter the context and return this handle."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        """Close the descriptor without raising."""
        if self._closed:
            return
        self._closed = True
        try:
            self.stream.close()
        except OSError:
            pass


def _as_media_kind(value: str) -> MediaKind:
    """Convert a persisted kind string to :class:`MediaKind`."""
    try:
        return MediaKind(value)
    except ValueError:
        return MediaKind.other


def _as_artifact_state(value: str) -> ArtifactState:
    """Convert a persisted state string to :class:`ArtifactState`."""
    try:
        return ArtifactState(value)
    except ValueError:
        return ArtifactState.quarantined


def _to_media_record(row: MediaFileRecord) -> MediaRecord:
    """Convert a ``media_files`` row into the frozen :class:`MediaRecord` carrier."""
    created = datetime.fromtimestamp(row.created_at or 0, tz=UTC)
    expires = None if row.expires_at is None else datetime.fromtimestamp(row.expires_at, tz=UTC)
    return MediaRecord(
        artifact_id=row.artifact_id,
        sha256=row.sha256,
        size_bytes=row.size_bytes,
        detected_mime=row.detected_mime,
        declared_mime=row.declared_mime,
        kind=_as_media_kind(row.kind),
        state=_as_artifact_state(row.state),
        display_name=row.display_name,
        created_at=created,
        expires_at=expires,
    )


async def _iterate_chunks(stream_obj: object) -> AsyncIterator[bytes]:
    """Yield byte chunks from an async or sync download stream.

    Supports an async iterator (``__aiter__``) or a sync binary file object
    with ``read(n)``. Anything else is rejected.
    """
    aiter_attr = getattr(stream_obj, "__aiter__", None)
    if callable(aiter_attr):
        iterator = cast(Any, stream_obj).__aiter__()
        async for chunk in iterator:
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise media_quarantined("download stream yielded non-bytes data")
            yield bytes(chunk)
        return
    read_attr = getattr(stream_obj, "read", None)
    if callable(read_attr):
        reader = cast(Any, stream_obj)

        while True:
            chunk = reader.read(COPY_CHUNK_BYTES)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise media_quarantined("download stream returned non-bytes data")
            yield bytes(chunk)
        return
    raise media_quarantined("unsupported media download stream")


class FileMediaStore:
    """Filesystem + SQLite metadata implementation of ``ports.MediaStore``."""

    def __init__(
        self,
        *,
        settings: Settings,
        repository: MediaRepository,
        clock: Clock,
        ids: IdGenerator,
        cwd: Path | None = None,
        quota_bytes: int | None = None,
        audit: MediaAuditHook | None = None,
    ) -> None:
        """Bind the store to its settings, metadata repository and injected ids/clock.

        Args:
            settings: frozen settings snapshot.
            repository: ``Database.media`` repository (metadata only).
            clock: injected clock for timestamps and expiry arithmetic.
            ids: injected id generator (§4.8.2).
            cwd: base for relative ``media.root``/``media.tmp_root``.
            quota_bytes: optional explicit quota override for tests; production
                uses ``settings.media.quota_bytes``.
            audit: optional synchronous audit hook ``(event, fields) -> None``;
                it receives ids/enums/digests only and its failures are swallowed.
                May also be set later through :attr:`audit_hook`.
        """
        self._settings = settings
        self._media = settings.media
        self._repo = repository
        self._clock = clock
        self._ids = ids
        self._audit = audit
        base = Path.cwd() if cwd is None else Path(cwd)
        base = base if base.is_absolute() else Path.cwd() / base
        root = self._media.root if self._media.root.is_absolute() else base / self._media.root
        tmp_root = (
            self._media.tmp_root
            if self._media.tmp_root.is_absolute()
            else base / self._media.tmp_root
        )
        self.layout = MediaLayout.from_roots(root, tmp_root)
        self.layout.ensure()
        self.quota_bytes = (
            int(quota_bytes) if quota_bytes is not None else int(self._media.quota_bytes)
        )
        self._records: dict[str, MediaFileRecord] = {}

    @property
    def audit_hook(self) -> MediaAuditHook | None:
        """Return the currently configured media audit hook, if any."""
        return self._audit

    @audit_hook.setter
    def audit_hook(self, hook: MediaAuditHook | None) -> None:
        """Attach or clear the audit hook (allows late wiring by the runtime)."""
        self._audit = hook

    def _emit_audit(self, event: str, fields: Mapping[str, Any]) -> None:
        """Emit one media audit event through the injected hook (never raises)."""
        emit_media_audit(self._audit, event, fields)

    # ------------------------------------------------------------------ #
    # MediaStore: ingest / save / get
    # ------------------------------------------------------------------ #

    async def ingest(self, req: MediaIngestRequest, *, origin: Origin) -> MediaRecord:
        """Store one inbound Telegram file (protocol ``MediaStore.ingest``)."""
        return await self._ingest_impl(
            stream_obj=req.stream,
            owner_chat_id=req.owner_chat_id,
            declared_name=req.declared_name,
            declared_mime=req.declared_mime,
            declared_size_bytes=req.declared_size_bytes,
            source_update_id=req.source_update_id,
            direction="ingress",
            origin=origin,
        )

    async def save_artifact(
        self,
        data: bytes,
        *,
        owner_chat_id: int,
        direction: str = "egress",
        declared_name: str | None = None,
        declared_mime: str | None = None,
        origin: Origin | None = None,
    ) -> MediaRecord:
        """Store an already-produced artifact (Studio egress/outgoing directory).

        This is an additive helper beyond the ``MediaStore`` protocol for
        outbound artifacts created locally; it shares the same validation and
        atomic-write pipeline.
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise media_quarantined("artifact data must be bytes")
        return await self._ingest_impl(
            stream_obj=io.BytesIO(bytes(data)),
            owner_chat_id=owner_chat_id,
            declared_name=declared_name,
            declared_mime=declared_mime,
            declared_size_bytes=len(data),
            source_update_id=None,
            direction=direction,
            origin=origin,
        )

    async def _ingest_impl(
        self,
        *,
        stream_obj: object,
        owner_chat_id: int,
        declared_name: str | None,
        declared_mime: str | None,
        declared_size_bytes: int | None,
        source_update_id: int | None,
        direction: str,
        origin: Origin | None,
    ) -> MediaRecord:
        """Shared ingest pipeline: stage → cap/hash → validate → quota → commit → row."""
        if direction not in ("ingress", "egress"):
            raise ValueError(f"unknown media direction {direction!r}")
        limit = (
            self._media.max_download_bytes
            if direction == "ingress"
            else self._media.max_upload_bytes
        )
        temporary: TemporaryFile | None = None
        stage_path: Path | None = None
        final_path: Path | None = None
        row_created = False
        committed = False
        try:
            if declared_size_bytes is not None and declared_size_bytes > limit:
                raise media_too_large(declared_size_bytes, limit)

            temporary = create_private_temp(self.layout.tmp_root, prefix="media-stage-")
            stage_path = temporary.path
            size_bytes, sha256 = await self._stream_to_temp(stream_obj, temporary, max_bytes=limit)
            stage = self._open_staging(stage_path)
            try:
                detected = detect_media_type(
                    stage,
                    size_bytes=size_bytes,
                    settings=self._media,
                    declared_name=declared_name,
                    size_limit=limit,
                )
            finally:
                stage.close()

            current_usage = directory_usage(self.layout.incoming, self.layout.outgoing)
            if current_usage + size_bytes > self.quota_bytes:
                raise media_quota_exceeded()

            now = self._clock.now()
            created_epoch = int(now.timestamp())
            expires_epoch = created_epoch + int(self._media.artifact_ttl_h) * 3600
            clean_name = sanitize_filename(declared_name)

            new_artifact_id, rel_path, final_path = self._allocate_path(
                direction=direction,
                extension=detected.extension,
                created_at=now,
            )

            stage = self._open_staging(stage_path)
            try:
                atomic_copy_into_place(
                    stage,
                    final_path,
                    expected_size=size_bytes,
                    max_bytes=size_bytes,
                )
            finally:
                stage.close()

            draft = MediaFileDraft(
                artifact_id=new_artifact_id,
                sha256=sha256,
                size_bytes=size_bytes,
                detected_mime=detected.mime,
                kind=detected.kind.value,
                rel_path=rel_path,
                owner_chat_id=owner_chat_id,
                direction=direction,
                created_at=created_epoch,
                state="ingesting",
                declared_mime=declared_mime,
                display_name=clean_name,
                source_update_id=source_update_id,
                expires_at=expires_epoch,
            )
            try:
                await self._repo.create(draft)
                row_created = True
                ready = await self._repo.mark_ready(
                    new_artifact_id,
                    detected_mime=detected.mime,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    expires_at=expires_epoch,
                )
                if not ready:
                    raise media_quarantined("artifact could not be promoted to ready")
                row = await self._repo.get(new_artifact_id)
                if row is None:  # pragma: no cover - defensive: the row was just written
                    raise UnslothRemoteError(
                        "internal", message="media row disappeared after write"
                    )
            except BaseException:
                if row_created:
                    try:
                        await self._repo.mark_deleted(new_artifact_id)
                    except BaseException:
                        pass
                raise

            self._records[new_artifact_id] = row
            committed = True
            _LOG.info(
                "media.ingested",
                extra={
                    "artifact_id": new_artifact_id,
                    "size_bytes": size_bytes,
                    "detected_mime": detected.mime,
                    "direction": direction,
                    "has_origin": origin is not None,
                },
            )
            self._emit_audit(
                "media.ingested",
                {
                    "artifact_id": new_artifact_id,
                    "sha256": sha256,
                    "size_bytes": size_bytes,
                    "detected_mime": detected.mime,
                    "direction": direction,
                    "outcome": "ok",
                },
            )
            return _to_media_record(row)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, UnslothRemoteError) else "internal"
            self._emit_audit(
                "media.ingest_failed",
                {
                    "error_code": code,
                    "direction": direction,
                    "outcome": "failed",
                },
            )
            raise
        finally:
            if not committed and final_path is not None:
                remove_file_quietly(final_path)
            if temporary is not None:
                temporary.close()
            if stage_path is not None:
                remove_file_quietly(stage_path)

    async def _stream_to_temp(
        self, stream_obj: object, temporary: TemporaryFile, *, max_bytes: int
    ) -> tuple[int, str]:
        """Write the download stream to the private temp file with a hard cap."""
        digest = hashlib.sha256()
        total = 0
        fd = temporary.fd
        try:
            with os.fdopen(fd, "wb") as handle:
                temporary.fd = -1
                async for chunk in _iterate_chunks(stream_obj):
                    total += len(chunk)
                    if total > max_bytes:
                        raise media_too_large(total, max_bytes)
                    handle.write(chunk)
                    digest.update(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            raise media_disk_full("staging file could not be written") from None
        return total, digest.hexdigest()

    def _open_staging(self, stage_path: Path) -> BinaryIO:
        """Open the private staging file read-only with no-follow semantics."""
        if is_link_or_reparse(stage_path):
            raise media_quarantined("staging file is a symlink or reparse point")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(stage_path, flags)
        except OSError:
            raise media_disk_full("staging file could not be reopened") from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise media_quarantined("staging file is not a regular file")
        except Exception:
            os.close(fd)
            raise
        return os.fdopen(fd, "rb")

    def _allocate_path(
        self,
        *,
        direction: str,
        extension: str,
        created_at: datetime,
    ) -> tuple[str, str, Path]:
        """Mint an artifact id and a collision-free generated relative path."""
        for _ in range(_ID_ALLOCATION_ATTEMPTS):
            artifact_id = self._ids.new(IdKind.ARTIFACT)
            validate_artifact_id(artifact_id)
            rel_path = self.layout.rel_path_for(
                direction=direction,
                artifact_id=artifact_id,
                extension=extension,
                created_at=created_at,
            )
            final_path = self.layout.path_for_rel(rel_path)
            if artifact_id in self._records or final_path.exists():
                continue
            return artifact_id, rel_path, final_path
        raise media_disk_full("could not allocate a unique artifact path")

    async def get(self, artifact_id: str, owner_chat_id: int) -> MediaRecord | None:
        """Owner-scoped lookup; ``None`` for unknown, foreign or deleted ids."""
        if not isinstance(artifact_id, str) or ARTIFACT_ID.fullmatch(artifact_id) is None:
            return None
        row = await self._repo.get(artifact_id)
        if row is None:
            self._records.pop(artifact_id, None)
            return None
        if row.state == "deleted":
            self._records.pop(artifact_id, None)
            return None
        if row.owner_chat_id != owner_chat_id:
            return None
        self._records[artifact_id] = row
        return _to_media_record(row)

    # ------------------------------------------------------------------ #
    # MediaStore: egress handle
    # ------------------------------------------------------------------ #

    def open_for_egress(self, artifact_id: str, owner_chat_id: int) -> EgressHandle:
        """Open and verify one artifact for upload (single descriptor, M-3)."""
        if not isinstance(artifact_id, str) or ARTIFACT_ID.fullmatch(artifact_id) is None:
            raise invalid_artifact_id()
        row = self._records.get(artifact_id)
        if row is None:
            raise artifact_missing()
        if row.owner_chat_id != owner_chat_id:
            raise artifact_missing()
        if row.state == "ingesting":
            raise artifact_not_ready()
        if row.state != "ready":
            raise artifact_missing()

        try:
            path = self.layout.path_for_rel(row.rel_path)
        except ValueError:
            raise artifact_missing() from None
        if is_link_or_reparse(path):
            raise artifact_missing()
        try:
            link_info = os.lstat(path)
        except OSError:
            raise artifact_missing() from None
        if not stat.S_ISREG(link_info.st_mode):
            raise artifact_missing()

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            raise artifact_missing() from None
        stream: BinaryIO | None = None
        try:
            fd_info = os.fstat(fd)
            if not stat.S_ISREG(fd_info.st_mode):
                raise artifact_missing()
            if getattr(fd_info, "st_file_attributes", 0) & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
            ):
                raise artifact_missing()
            if (fd_info.st_dev, fd_info.st_ino) != (link_info.st_dev, link_info.st_ino):
                raise artifact_missing()
            if fd_info.st_size != row.size_bytes:
                raise artifact_checksum_mismatch()
            stream = os.fdopen(fd, "rb")
            fd = -1
            actual_size, actual_sha = hash_stream(stream)
            stream.seek(0)
            if actual_size != row.size_bytes or not hmac.compare_digest(actual_sha, row.sha256):
                raise artifact_checksum_mismatch()
            try:
                extension = extension_for_mime(row.detected_mime)
            except ValueError:
                raise artifact_missing() from None
            return OpenEgressHandle(
                artifact_id=artifact_id,
                size_bytes=row.size_bytes,
                sha256=actual_sha,
                filename=f"{artifact_id}.{extension}",
                detected_mime=row.detected_mime,
                stream=stream,
            )
        except BaseException:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise

    # ------------------------------------------------------------------ #
    # MediaStore: quarantine / sweep
    # ------------------------------------------------------------------ #

    async def quarantine(self, artifact_id: str, reason: str) -> None:
        """Mark an artifact unusable without deleting its bytes synchronously."""
        if not isinstance(artifact_id, str) or ARTIFACT_ID.fullmatch(artifact_id) is None:
            raise artifact_missing()
        changed = await self._repo.quarantine(artifact_id, failure_code=reason)
        row = await self._repo.get(artifact_id)
        if row is None or row.state == "deleted":
            self._records.pop(artifact_id, None)
            raise artifact_missing()
        if not changed and row.state != "quarantined":
            raise artifact_missing()
        self._records[artifact_id] = row

    async def sweep(self, now: datetime) -> CleanupReport:
        """Apply TTL, temp expiry and quota LRU eviction; never evict referenced artifacts."""
        if now.tzinfo is None:
            raise ValueError("sweep requires a timezone-aware datetime")
        ts = int(now.timestamp())
        deleted = 0
        freed_bytes = 0
        failures = 0
        skipped_referenced: set[str] = set()
        expired_ids: set[str] = set()

        await self._repo.sweep_expired_sends(now=ts)
        await self._repo.reconcile_refs(now=ts)

        skipped_referenced.update(await self._referenced_expired(ts))
        expired_ids.update(skipped_referenced)

        seen: set[str] = set()
        while True:
            candidates = await self._repo.cleanup_candidates(now=ts, limit=_CLEANUP_BATCH)
            pending = [row for row in candidates if row.artifact_id not in seen]
            if not pending:
                break
            for candidate in pending:
                seen.add(candidate.artifact_id)
                expired_ids.add(candidate.artifact_id)
                outcome = await self._delete_artifact(candidate.artifact_id)
                if outcome == "skipped":
                    skipped_referenced.add(candidate.artifact_id)
                elif outcome == "failed":
                    failures += 1
                elif isinstance(outcome, int):
                    deleted += 1
                    freed_bytes += outcome

        temp_deleted, temp_freed, temp_failures = self._sweep_temporary(ts)
        deleted += temp_deleted
        freed_bytes += temp_freed
        failures += temp_failures

        quota_deleted, quota_freed, quota_failures, quota_skipped = await self._evict_quota()
        deleted += quota_deleted
        freed_bytes += quota_freed
        failures += quota_failures
        skipped_referenced.update(quota_skipped)

        report = CleanupReport(
            deleted=deleted,
            freed_bytes=freed_bytes,
            skipped_referenced=len(skipped_referenced),
            failures=failures,
        )
        self._emit_audit(
            "media.swept",
            {
                "deleted": deleted,
                "expired": len(expired_ids),
                "skipped": len(skipped_referenced),
                "failed": failures,
                "freed_bytes": freed_bytes,
                "outcome": "ok" if failures == 0 else "partial",
            },
        )
        return report

    async def _referenced_expired(self, ts: int) -> set[str]:
        """Find expired ready artifacts currently held by a pending send."""
        found: set[str] = set()
        for path, _size in self._artifact_files():
            artifact_id = path.name.split(".", 1)[0]
            if ARTIFACT_ID.fullmatch(artifact_id) is None:
                continue
            row = await self._repo.get(artifact_id)
            if row is None or row.state != "ready" or row.ref_count <= 0:
                continue
            if row.expires_at is not None and row.expires_at <= ts:
                found.add(artifact_id)
        return found

    def _artifact_files(self) -> list[tuple[Path, int]]:
        """List regular artifact files under the incoming and outgoing roots."""
        files: list[tuple[Path, int]] = []
        for directory in (self.layout.incoming, self.layout.outgoing):
            for path, size in iter_regular_files(directory):
                if ARTIFACT_ID.fullmatch(path.name.split(".", 1)[0]) is not None:
                    files.append((path, size))
        return files

    async def _delete_artifact(self, artifact_id: str) -> int | str:
        """Delete one ready, unreferenced artifact; return bytes, ``skipped`` or ``failed``."""
        row = await self._repo.get(artifact_id)
        if row is None:
            self._records.pop(artifact_id, None)
            return "failed"
        if row.state != "ready":
            return "failed"
        if row.ref_count > 0:
            return "skipped"
        try:
            path = self.layout.path_for_rel(row.rel_path)
        except ValueError:
            return "failed"
        if is_link_or_reparse(path):
            return "failed"
        freed = 0
        try:
            if path.exists():
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode):
                    return "failed"
                freed = int(info.st_size)
                path.unlink()
        except FileNotFoundError:
            freed = 0
        except OSError:
            return "failed"
        try:
            await self._repo.mark_deleted(artifact_id)
        except UnslothRemoteError:
            return "failed"
        self._records.pop(artifact_id, None)
        return freed

    def _sweep_temporary(self, ts: int) -> tuple[int, int, int]:
        """Remove expired scratch files from ``media.tmp_root`` and ``media/temporary``."""
        cutoff = ts - int(self._media.tmp_ttl_s)
        deleted = 0
        freed = 0
        failures = 0
        for directory in (self.layout.tmp_root, self.layout.temporary):
            for path, size in iter_regular_files(directory):
                try:
                    mtime = os.lstat(path).st_mtime
                except OSError:
                    failures += 1
                    continue
                if mtime > cutoff:
                    continue
                try:
                    path.unlink()
                except OSError:
                    failures += 1
                    continue
                deleted += 1
                freed += size
        return deleted, freed, failures

    async def _evict_quota(self) -> tuple[int, int, int, set[str]]:
        """LRU-evict unreferenced ready artifacts while usage exceeds ``quota_bytes``."""
        usage = directory_usage(self.layout.incoming, self.layout.outgoing)
        if usage <= self.quota_bytes:
            return 0, 0, 0, set()
        candidates: list[tuple[int, int, str]] = []
        for path, _size in self._artifact_files():
            artifact_id = path.name.split(".", 1)[0]
            row = await self._repo.get(artifact_id)
            if row is None or row.state != "ready" or row.ref_count > 0:
                continue
            last_used = max(int(row.last_sent_at or 0), int(row.created_at or 0))
            candidates.append((last_used, row.created_at or 0, artifact_id))
        candidates.sort()
        deleted = 0
        freed_total = 0
        failures = 0
        skipped: set[str] = set()
        for _last, _created, artifact_id in candidates:
            if usage <= self.quota_bytes:
                break
            outcome = await self._delete_artifact(artifact_id)
            if outcome == "skipped":
                skipped.add(artifact_id)
            elif outcome == "failed":
                failures += 1
            elif isinstance(outcome, int):
                deleted += 1
                freed_total += outcome
                usage -= outcome
        return deleted, freed_total, failures, skipped
