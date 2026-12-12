"""``media_files`` / ``media_sends`` repository — metadata and restart-surviving dedupe.

Storage never sees bytes: a row holds the SHA-256 computed while writing, the size,
the detected MIME, a generated relative path and the state. Two dedupe rules are
frozen and both live here because both are "a ``SELECT`` and an ``INSERT`` in one
``BEGIN IMMEDIATE`` transaction" (§4.6.2, §3.15):

* ``media_sends`` — ``(artifact_id, owner_chat_id)`` with
  ``status IN ('queued','delivered') AND expires_at > now``. A live row returns the
  existing ``send_id`` and uploads nothing; a ``failed`` row never suppresses a retry,
  and a retry reuses the **same** ``send_id`` (§3.7.5).
* ``media_files`` — inbound dedupe on ``(sha256, size_bytes)`` for the media layer's
  own window (MC-07). Storage exposes the lookup; the window is the caller's.

``ref_count`` is the reason an artifact cannot be swept while a ``send_file`` is in
flight (MC-11). It is bumped on reservation, released on delivery/failure, and
recomputed from the queued sends at startup (§4.6.3 row 8), so a crash can never pin
an artifact for ever.
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from sqlalchemy import Connection, select, update
from sqlalchemy.exc import IntegrityError

from unsloth_remote.ports import IdKind
from unsloth_remote.storage import faults
from unsloth_remote.storage.identifiers import require_artifact_id, require_short_id
from unsloth_remote.storage.models import media_files, media_sends
from unsloth_remote.storage.records import (
    MediaFileDraft,
    MediaFileRecord,
    MediaSendRecord,
    SendReservation,
)
from unsloth_remote.storage.repositories.base import Repository

#: Statuses of a ``media_sends`` row that still hold the dedupe window (§4.6.2).
_LIVE_SEND_STATUSES: Final[tuple[str, ...]] = ("queued", "delivered")

#: Error code recorded when a queued send is repaired after a restart (§4.6.3 row 5).
RESTART_ERROR_CODE: Final[str] = "restart"


class MediaRepository(Repository):
    """Persistence for artifact metadata and artifact-send records."""

    # ------------------------------------------------------------------ #
    # media_files
    # ------------------------------------------------------------------ #

    async def create(self, draft: MediaFileDraft) -> MediaFileRecord:
        """Insert the metadata row for a newly written artifact.

        Args:
            draft: the metadata the media layer computed while writing the file.

        Returns:
            The stored record.

        Failure modes:
            * :class:`ValueError` for a malformed ``artifact_id``.
            * ``storage_constraint`` for an invalid enum (``kind``, ``state``,
              ``direction``) or a duplicate id.
        """
        require_artifact_id(draft.artifact_id)

        def _op(conn: Connection) -> MediaFileRecord:
            try:
                conn.execute(
                    sa.insert(media_files).values(
                        artifact_id=draft.artifact_id,
                        sha256=draft.sha256,
                        size_bytes=draft.size_bytes,
                        declared_mime=draft.declared_mime,
                        detected_mime=draft.detected_mime,
                        kind=draft.kind,
                        display_name=draft.display_name,
                        rel_path=draft.rel_path,
                        state=draft.state,
                        direction=draft.direction,
                        owner_chat_id=draft.owner_chat_id,
                        source_update_id=draft.source_update_id,
                        ref_count=0,
                        failure_code=None,
                        created_at=draft.created_at,
                        expires_at=draft.expires_at,
                        last_sent_at=None,
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="media_files") from None
            return self._require_file(conn, draft.artifact_id)

        return await self._db.write(_op)

    async def get(self, artifact_id: str) -> MediaFileRecord | None:
        """Return one artifact's metadata, or ``None`` when unknown."""

        def _op(conn: Connection) -> MediaFileRecord | None:
            row = (
                conn.execute(select(media_files).where(media_files.c.artifact_id == artifact_id))
                .mappings()
                .first()
            )
            return None if row is None else MediaFileRecord.from_row(row)

        return await self._db.read(_op)

    async def find_by_digest(
        self, *, sha256: str, size_bytes: int, since: int | None = None
    ) -> tuple[MediaFileRecord, ...]:
        """Find artifacts with the same content digest (MC-07 inbound dedupe lookup).

        Args:
            sha256: content digest computed at ingest.
            size_bytes: content length; part of the key so a truncated file is a
                different artifact.
            since: optional inclusive lower bound on ``created_at`` (the caller's
                dedupe window); ``None`` searches all time.

        Returns:
            Matching records, newest first.
        """

        def _op(conn: Connection) -> tuple[MediaFileRecord, ...]:
            statement = select(media_files).where(
                media_files.c.sha256 == sha256,
                media_files.c.size_bytes == size_bytes,
            )
            if since is not None:
                statement = statement.where(media_files.c.created_at >= since)
            statement = statement.order_by(media_files.c.created_at.desc())
            rows = conn.execute(statement).mappings()
            return tuple(MediaFileRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    async def mark_ready(
        self,
        artifact_id: str,
        *,
        detected_mime: str,
        sha256: str,
        size_bytes: int,
        expires_at: int,
    ) -> bool:
        """Promote an ingested artifact to ``ready`` after validation.

        Args:
            artifact_id: the artifact id.
            detected_mime: the MIME decided by detection (never the declared one).
            sha256: the digest of the bytes as stored.
            size_bytes: the stored size.
            expires_at: end of the retention window (``media.artifact_ttl_h``).

        Returns:
            ``True`` when a row moved from ``ingesting`` to ``ready``. Only that
            transition is allowed, so a quarantined artifact cannot be revived by a
            late call.
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(media_files)
                .where(
                    media_files.c.artifact_id == artifact_id,
                    media_files.c.state == "ingesting",
                )
                .values(
                    state="ready",
                    detected_mime=detected_mime,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    expires_at=expires_at,
                    failure_code=None,
                )
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def quarantine(self, artifact_id: str, *, failure_code: str) -> bool:
        """Move an artifact to ``quarantined`` and record why (MC-07/MC-08).

        Args:
            artifact_id: the artifact id.
            failure_code: a §4.4.2 code (for example ``media_type_rejected``).

        Returns:
            ``True`` when the row changed. A ``deleted`` row is never revived.
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(media_files)
                .where(
                    media_files.c.artifact_id == artifact_id,
                    media_files.c.state.in_(("ingesting", "ready")),
                )
                .values(state="quarantined", failure_code=failure_code)
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def mark_deleted(self, artifact_id: str) -> bool:
        """Mark an artifact ``deleted`` after its bytes were removed (metadata survives).

        Returns:
            ``True`` when the row changed. Deletion is refused while a send record
            still references the artifact, which the FK ``ON DELETE RESTRICT``
            enforces for a hard delete; this method only changes the state.
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(media_files)
                .where(
                    media_files.c.artifact_id == artifact_id,
                    media_files.c.state != "deleted",
                )
                .values(state="deleted")
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def set_expiry(self, artifact_id: str, *, expires_at: int) -> bool:
        """Set or extend the retention deadline of one artifact."""

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(media_files)
                .where(media_files.c.artifact_id == artifact_id)
                .values(expires_at=expires_at)
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def cleanup_candidates(self, *, now: int, limit: int) -> tuple[MediaFileRecord, ...]:
        """List artifacts that are safe to delete now.

        A candidate is ``ready``, past its ``expires_at`` and **not referenced** by a
        pending ``send_file`` (``ref_count = 0``, MC-11).

        Args:
            now: epoch seconds.
            limit: maximum number of rows to return (the sweeper batches).

        Returns:
            The candidates, oldest deadline first.
        """

        def _op(conn: Connection) -> tuple[MediaFileRecord, ...]:
            rows = conn.execute(
                select(media_files)
                .where(
                    media_files.c.state == "ready",
                    media_files.c.ref_count == 0,
                    media_files.c.expires_at.is_not(None),
                    media_files.c.expires_at <= now,
                )
                .order_by(media_files.c.expires_at)
                .limit(limit)
            ).mappings()
            return tuple(MediaFileRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    async def bump_ref(self, artifact_id: str) -> int:
        """Increment ``ref_count`` so cleanup cannot evict a referenced artifact.

        Args:
            artifact_id: the artifact id.

        Returns:
            The new ``ref_count`` (0 when the artifact is unknown).
        """

        def _op(conn: Connection) -> int:
            conn.execute(
                update(media_files)
                .where(media_files.c.artifact_id == artifact_id)
                .values(ref_count=media_files.c.ref_count + 1)
            )
            return int(
                conn.execute(
                    select(media_files.c.ref_count).where(media_files.c.artifact_id == artifact_id)
                ).scalar()
                or 0
            )

        return await self._db.write(_op)

    async def release_ref(self, artifact_id: str) -> int:
        """Decrement ``ref_count`` without ever going negative.

        Args:
            artifact_id: the artifact id.

        Returns:
            The new ``ref_count`` (0 when the artifact is unknown or already 0).
        """

        def _op(conn: Connection) -> int:
            conn.execute(
                update(media_files)
                .where(
                    media_files.c.artifact_id == artifact_id,
                    media_files.c.ref_count > 0,
                )
                .values(ref_count=media_files.c.ref_count - 1)
            )
            return int(
                conn.execute(
                    select(media_files.c.ref_count).where(media_files.c.artifact_id == artifact_id)
                ).scalar()
                or 0
            )

        return await self._db.write(_op)

    async def reconcile_refs(self, *, now: int) -> int:
        """Recompute ``ref_count`` from the queued sends (§4.6.3 row 8).

        A stale reference must not pin an artifact for ever (MC-11).

        Args:
            now: epoch seconds; only sends whose window is still open count.

        Returns:
            Number of artifact rows whose ``ref_count`` changed.
        """
        expected = (
            select(sa.func.count())
            .select_from(media_sends)
            .where(
                media_sends.c.artifact_id == media_files.c.artifact_id,
                media_sends.c.status == "queued",
                sa.or_(
                    media_sends.c.expires_at.is_(None),
                    media_sends.c.expires_at > now,
                ),
            )
            .scalar_subquery()
        )
        statement = (
            update(media_files)
            .where(media_files.c.ref_count != expected)
            .values(ref_count=expected)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    # ------------------------------------------------------------------ #
    # media_sends
    # ------------------------------------------------------------------ #

    async def reserve_send(
        self,
        *,
        artifact_id: str,
        owner_chat_id: int,
        now: int,
        dedupe_window_s: int,
        caption_sha256: str | None = None,
        caption_chars: int | None = None,
        send_id: str | None = None,
    ) -> SendReservation:
        """Reserve one ``send_file`` record or reuse a live one (§3.7.5, §3.15).

        Args:
            artifact_id: the artifact to send; must already exist.
            owner_chat_id: the owner chat — the only allowed recipient (§3.12).
            now: epoch seconds.
            dedupe_window_s: ``gateway.artifact_dedupe_window_s``.
            caption_sha256: digest of the caption; the caption text is not stored.
            caption_chars: caption length in characters.
            send_id: an id minted by ``mcp`` before the upload; ``None`` mints one.

        Returns:
            A :class:`SendReservation` — ``deduplicated`` is ``True`` when a live row
            already covers this ``(artifact_id, owner_chat_id)`` and nothing must be
            uploaded. ``ref_count`` is bumped only for a new reservation.

        Failure modes:
            * :class:`ValueError` for a malformed ``send_id``/``artifact_id``.
            * ``storage_constraint`` when the artifact does not exist (the FK is the
              authority: a send record can never name a missing artifact).
            * ``storage_constraint`` for a duplicate ``send_id``.
        """
        require_artifact_id(artifact_id)
        if send_id is not None:
            require_short_id(send_id, field="send_id")
        new_id = send_id if send_id is not None else self._new_id(IdKind.SEND)
        expires_at = now + dedupe_window_s

        def _op(conn: Connection) -> SendReservation:
            live = (
                conn.execute(
                    select(media_sends)
                    .where(
                        media_sends.c.artifact_id == artifact_id,
                        media_sends.c.owner_chat_id == owner_chat_id,
                        media_sends.c.status.in_(_LIVE_SEND_STATUSES),
                        media_sends.c.expires_at.is_not(None),
                        media_sends.c.expires_at > now,
                    )
                    .order_by(media_sends.c.created_at.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
            if live is not None:
                record = MediaSendRecord.from_row(live)
                return SendReservation(record.send_id, deduplicated=True, attempts=record.attempts)
            try:
                conn.execute(
                    sa.insert(media_sends).values(
                        send_id=new_id,
                        artifact_id=artifact_id,
                        owner_chat_id=owner_chat_id,
                        status="queued",
                        telegram_message_id=None,
                        attempts=1,
                        last_error_code=None,
                        caption_sha256=caption_sha256,
                        caption_chars=caption_chars,
                        created_at=now,
                        delivered_at=None,
                        expires_at=expires_at,
                        schema_version=self._schema_version,
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="media_sends") from None
            conn.execute(
                update(media_files)
                .where(media_files.c.artifact_id == artifact_id)
                .values(ref_count=media_files.c.ref_count + 1)
            )
            return SendReservation(new_id, deduplicated=False, attempts=1)

        return await self._db.write(_op)

    async def get_send(self, send_id: str) -> MediaSendRecord | None:
        """Return one send record, or ``None`` when unknown."""

        def _op(conn: Connection) -> MediaSendRecord | None:
            row = (
                conn.execute(select(media_sends).where(media_sends.c.send_id == send_id))
                .mappings()
                .first()
            )
            return None if row is None else MediaSendRecord.from_row(row)

        return await self._db.read(_op)

    async def mark_send_delivered(
        self, send_id: str, *, telegram_message_id: int | None, now: int
    ) -> bool:
        """Record a completed upload and release the artifact reference.

        Args:
            send_id: the send record id.
            telegram_message_id: the Telegram message id, when known.
            now: epoch seconds stored in ``delivered_at``.

        Returns:
            ``True`` when a ``queued``/``failed``row became ``delivered``.
        """

        def _op(conn: Connection) -> bool:
            record = self._send_row(conn, send_id)
            if record is None:
                return False
            applied = conn.execute(
                update(media_sends)
                .where(
                    media_sends.c.send_id == send_id,
                    media_sends.c.status.in_(("queued", "failed")),
                )
                .values(
                    status="delivered",
                    telegram_message_id=telegram_message_id,
                    delivered_at=now,
                )
            ).rowcount
            if applied == 1:
                conn.execute(
                    update(media_files)
                    .where(
                        media_files.c.artifact_id == record.artifact_id,
                        media_files.c.ref_count > 0,
                    )
                    .values(
                        ref_count=media_files.c.ref_count - 1,
                        last_sent_at=now,
                    )
                )
            return applied == 1

        return await self._db.write(_op)

    async def mark_send_failed(self, send_id: str, *, error_code: str) -> bool:
        """Record a failed upload; retrying reuses the **same** ``send_id`` (§3.7.5).

        Args:
            send_id: the send record id.
            error_code: a §4.4.2 code.

        Returns:
            ``True`` when the row changed and the artifact reference was released.
        """

        def _op(conn: Connection) -> bool:
            record = self._send_row(conn, send_id)
            if record is None:
                return False
            applied = conn.execute(
                update(media_sends)
                .where(
                    media_sends.c.send_id == send_id,
                    media_sends.c.status.in_(("queued", "failed")),
                )
                .values(
                    status="failed",
                    last_error_code=error_code,
                    attempts=media_sends.c.attempts + 1,
                )
            ).rowcount
            if applied == 1 and record.status == "queued":
                conn.execute(
                    update(media_files)
                    .where(
                        media_files.c.artifact_id == record.artifact_id,
                        media_files.c.ref_count > 0,
                    )
                    .values(ref_count=media_files.c.ref_count - 1)
                )
            return applied == 1

        return await self._db.write(_op)

    async def requeue_send(self, send_id: str, *, now: int, dedupe_window_s: int) -> bool:
        """Retry a failed upload with the same ``send_id`` (§3.7.5).

        Args:
            send_id: the existing send record id.
            now: epoch seconds.
            dedupe_window_s: the new window, measured from ``now``.

        Returns:
            ``True`` when a ``failed`` row was put back to ``queued`` (and the artifact
            reference re-taken). A ``delivered`` row is never requeued.
        """

        def _op(conn: Connection) -> bool:
            record = self._send_row(conn, send_id)
            if record is None or record.status != "failed":
                return False
            applied = conn.execute(
                update(media_sends)
                .where(
                    media_sends.c.send_id == send_id,
                    media_sends.c.status == "failed",
                )
                .values(
                    status="queued",
                    attempts=media_sends.c.attempts + 1,
                    expires_at=now + dedupe_window_s,
                    last_error_code=None,
                )
            ).rowcount
            if applied == 1:
                conn.execute(
                    update(media_files)
                    .where(media_files.c.artifact_id == record.artifact_id)
                    .values(ref_count=media_files.c.ref_count + 1)
                )
            return applied == 1

        return await self._db.write(_op)

    async def fail_queued_sends(self) -> int:
        """Repair queued sends after a restart (§4.6.3 row 5).

        Returns:
            Number of rows set to ``failed`` with ``last_error_code = 'restart'``.
            The retry path keeps the same ``send_id``.
        """
        statement = (
            update(media_sends)
            .where(media_sends.c.status == "queued")
            .values(status="failed", last_error_code=RESTART_ERROR_CODE)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def sweep_expired_sends(self, *, now: int) -> int:
        """Delete send records whose dedupe window has ended.

        Args:
            now: epoch seconds.

        Returns:
            Number of rows deleted. The FK ``ON DELETE RESTRICT`` only protects the
            artifact row, so removing a send record is always allowed and is what
            eventually lets a retired artifact be deleted.
        """
        statement = sa.delete(media_sends).where(
            media_sends.c.expires_at.is_not(None),
            media_sends.c.expires_at <= now,
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def list_sends(self, artifact_id: str) -> tuple[MediaSendRecord, ...]:
        """List every send record of one artifact, newest first (audit/support)."""

        def _op(conn: Connection) -> tuple[MediaSendRecord, ...]:
            rows = conn.execute(
                select(media_sends)
                .where(media_sends.c.artifact_id == artifact_id)
                .order_by(media_sends.c.created_at.desc())
            ).mappings()
            return tuple(MediaSendRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _read_file(conn: Connection, artifact_id: str) -> MediaFileRecord | None:
        """Read one ``media_files`` row inside the current transaction."""
        row = (
            conn.execute(select(media_files).where(media_files.c.artifact_id == artifact_id))
            .mappings()
            .first()
        )
        return None if row is None else MediaFileRecord.from_row(row)

    def _require_file(self, conn: Connection, artifact_id: str) -> MediaFileRecord:
        """Read a row that must exist."""
        record = self._read_file(conn, artifact_id)
        if record is None:
            raise faults.constraint_violated(
                "a just-written media row disappeared", table="media_files"
            )
        return record

    @staticmethod
    def _send_row(conn: Connection, send_id: str) -> MediaSendRecord | None:
        """Read one ``media_sends`` row inside the current transaction."""
        row = (
            conn.execute(select(media_sends).where(media_sends.c.send_id == send_id))
            .mappings()
            .first()
        )
        return None if row is None else MediaSendRecord.from_row(row)


__all__ = ["RESTART_ERROR_CODE", "MediaRepository"]
