"""``ArtifactEgressPort`` implementation — verify and orchestrate ``send_file``.

Implements MC-12 and ``docs/INTERFACES.md`` §3.7.5:

1. the artifact id must match the frozen schema **before any filesystem access**
   (a malformed/path-shaped id returns ``invalid_argument`` with zero store
   calls);
2. resolution happens only through the media store's owner-scoped ``get``;
3. state must be ``ready``, ``detected_mime`` must be in the egress allowlist
   and the stored size must fit ``gateway.max_artifact_bytes`` and the
   configured/Telegram upload cap;
4. the store returns a single verified descriptor (``EgressHandle``, no
   ``path``) with identity re-check and a re-hash on that same descriptor;
5. ``(artifact_id, owner_chat)`` dedupe (including retry of a ``failed`` send
   with the same ``send_id``) is applied through ``media_sends`` when a
   repository is injected;
6. upload is delegated to the injected :class:`TelegramFileUploader`; this
   module never imports ``telegram`` and never touches the Bot API.

The port never raises for a delivery failure: it returns ``SendReceipt`` with
``ok=False`` and an error code. ``asyncio.CancelledError`` is propagated after a
best-effort release of the send reservation.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from unsloth_remote.config import Settings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.media.audit import MediaAuditHook, emit_media_audit
from unsloth_remote.media.validators import validate_egress_mime
from unsloth_remote.ports import (
    ArtifactState,
    Clock,
    EgressHandle,
    IdGenerator,
    IdKind,
    MediaRecord,
    MediaStore,
    SendReceipt,
    TelegramFileUploader,
)
from unsloth_remote.storage.identifiers import ARTIFACT_ID
from unsloth_remote.storage.repositories.media import MediaRepository

__all__ = ["MediaArtifactEgress", "TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES"]

_LOG: Final[logging.Logger] = logging.getLogger(__name__)

#: Telegram Bot API documented bot upload ceiling (50 MiB). ``media.max_upload_bytes``
#: is bounded to the same ceiling by config; this constant is made explicit so
#: the effective cap is logged/documented and can be re-verified in P5-8b.
#: Never silently hardcoded: it is exported and combined with the configured caps
#: through ``min(...)``.
TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES: Final[int] = 50 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _Reservation:
    """Internal outcome of the ``media_sends`` reservation attempt."""

    send_id: str
    deduplicated: bool
    status: str
    telegram_message_id: int | None


class MediaArtifactEgress:
    """Concrete ``ports.ArtifactEgressPort`` over ``MediaStore`` + uploader."""

    def __init__(
        self,
        *,
        store: MediaStore,
        uploader: TelegramFileUploader,
        clock: Clock,
        ids: IdGenerator,
        settings: Settings,
        repository: MediaRepository | None = None,
        audit: MediaAuditHook | None = None,
    ) -> None:
        """Bind the egress port to its store, injected uploader and settings.

        Args:
            store: owner-scoped media store.
            uploader: injected Telegram file uploader (never the Bot API here).
            clock: injected clock.
            ids: injected id generator.
            settings: frozen settings snapshot.
            repository: optional ``media_sends`` repository for reservation/dedupe.
            audit: optional synchronous audit hook ``(event, fields) -> None``;
                receives ids/enums/digests only and its failures are swallowed.
                May also be set later through :attr:`audit_hook`.
        """
        self._store = store
        self._uploader = uploader
        self._clock = clock
        self._ids = ids
        self._settings = settings
        self._repository = repository
        self._audit = audit

    @property
    def audit_hook(self) -> MediaAuditHook | None:
        """Return the currently configured egress audit hook, if any."""
        return self._audit

    @audit_hook.setter
    def audit_hook(self, hook: MediaAuditHook | None) -> None:
        """Attach or clear the audit hook (allows late wiring by the runtime)."""
        self._audit = hook

    def _emit_audit(self, event: str, fields: Mapping[str, Any]) -> None:
        """Emit one media egress audit event through the injected hook (never raises)."""
        emit_media_audit(self._audit, event, fields)

    def effective_upload_limit_bytes(self) -> int:
        """Return the active egress size cap (configured caps and Telegram ceiling)."""
        return min(
            int(self._settings.gateway.max_artifact_bytes),
            int(self._settings.media.max_upload_bytes),
            TELEGRAM_BOT_API_UPLOAD_LIMIT_BYTES,
        )

    def _dedupe_window_s(self) -> int:
        """Return the ``(artifact_id, chat)`` dedupe window.

        The value is ``gateway.artifact_dedupe_window_s`` (§4.5.3/§3.17).
        """
        return int(self._settings.gateway.artifact_dedupe_window_s)

    @staticmethod
    def _failure(
        code: str,
        send_id: str,
        *,
        record: MediaRecord | None = None,
        retry_after_s: int | None = None,
        sha256: str | None = None,
    ) -> SendReceipt:
        """Build a fail-closed receipt, filling metadata only when resolved."""
        return SendReceipt(
            ok=False,
            status="failed",
            send_id=send_id,
            telegram_message_id=None,
            error_code=code,
            retry_after_s=retry_after_s,
            size_bytes=None if record is None else record.size_bytes,
            sha256=sha256 if sha256 is not None else (None if record is None else record.sha256),
            kind=None if record is None else record.kind,
        )

    async def send(
        self,
        artifact_id: str,
        owner_chat_id: int,
        caption: str | None,
        deadline_s: float,
    ) -> SendReceipt:
        """Verify and upload one stored artifact to the owner (``ArtifactEgressPort``)."""
        send_id = self._ids.new(IdKind.SEND)
        try:
            receipt = await self._send_once(
                artifact_id=artifact_id,
                owner_chat_id=owner_chat_id,
                caption=caption,
                deadline_s=deadline_s,
                send_id=send_id,
            )
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            receipt = self._failure(exc.code, send_id, retry_after_s=exc.retry_after_s)
        except Exception:
            _LOG.warning("media.egress.internal_error")
            receipt = self._failure("internal", send_id)
        self._emit_egress_audit(receipt, artifact_id)
        return receipt

    async def _send_once(
        self,
        *,
        artifact_id: str,
        owner_chat_id: int,
        caption: str | None,
        deadline_s: float,
        send_id: str,
    ) -> SendReceipt:
        """Run the validation/upload pipeline once for the pre-minted ``send_id``."""
        if not isinstance(artifact_id, str) or ARTIFACT_ID.fullmatch(artifact_id) is None:
            return self._failure("invalid_argument", send_id)

        record = await self._store.get(artifact_id, owner_chat_id)
        if record is None:
            return self._failure("artifact_missing", send_id)
        if record.state is ArtifactState.ingesting:
            return self._failure("artifact_not_ready", send_id, record=record, retry_after_s=2)
        if record.state is not ArtifactState.ready:
            return self._failure("artifact_missing", send_id, record=record)
        if not validate_egress_mime(record.detected_mime):
            return self._failure("media_type_rejected", send_id, record=record)
        limit = self.effective_upload_limit_bytes()
        if record.size_bytes > limit:
            return self._failure("artifact_too_large", send_id, record=record)

        try:
            handle_context = self._store.open_for_egress(artifact_id, owner_chat_id)
        except UnslothRemoteError as exc:
            return self._failure(exc.code, send_id, record=record, retry_after_s=exc.retry_after_s)
        except OSError:
            return self._failure("artifact_missing", send_id, record=record)

        with handle_context as handle:
            return await self._send_verified(
                record=record,
                handle=handle,
                owner_chat_id=owner_chat_id,
                caption=caption,
                deadline_s=deadline_s,
                candidate_send_id=send_id,
                limit=limit,
            )

    def _emit_egress_audit(self, receipt: SendReceipt, requested_artifact_id: object) -> None:
        """Emit one egress outcome event with ids/enums/digests only.

        A malformed/path-shaped requested id is never copied into the event; only an
        id matching the frozen artifact schema is reported.
        """
        if not receipt.ok:
            event = "media.egress.failed"
        elif receipt.status == "delivered":
            event = "media.egress.delivered"
        else:
            event = "media.egress.queued"
        artifact_id: str | None = None
        if (
            isinstance(requested_artifact_id, str)
            and ARTIFACT_ID.fullmatch(requested_artifact_id) is not None
        ):
            artifact_id = requested_artifact_id
        self._emit_audit(
            event,
            {
                "send_id": receipt.send_id,
                "artifact_id": artifact_id,
                "status": receipt.status,
                "error_code": receipt.error_code,
                "size_bytes": receipt.size_bytes,
                "sha256": receipt.sha256,
            },
        )

    async def _send_verified(
        self,
        *,
        record: MediaRecord,
        handle: EgressHandle,
        owner_chat_id: int,
        caption: str | None,
        deadline_s: float,
        candidate_send_id: str,
        limit: int,
    ) -> SendReceipt:
        """Cross-check the verified handle, reserve/dedupe, then upload."""
        if (
            handle.size_bytes != record.size_bytes
            or handle.detected_mime != record.detected_mime
            or handle.sha256 != record.sha256
        ):
            return self._failure("artifact_checksum_mismatch", candidate_send_id, record=record)
        if handle.size_bytes > limit:
            return self._failure("artifact_too_large", candidate_send_id, record=record)

        send_id = candidate_send_id
        reserved = False
        if self._repository is not None:
            try:
                reservation = await self._reserve_send(
                    artifact_id=record.artifact_id,
                    owner_chat_id=owner_chat_id,
                    caption=caption,
                    candidate_send_id=candidate_send_id,
                )
            except UnslothRemoteError as exc:
                return self._failure(
                    exc.code,
                    candidate_send_id,
                    record=record,
                    retry_after_s=exc.retry_after_s,
                )
            send_id = reservation.send_id
            if reservation.deduplicated:
                return SendReceipt(
                    ok=True,
                    status="delivered" if reservation.status == "delivered" else "queued",
                    send_id=send_id,
                    telegram_message_id=reservation.telegram_message_id,
                    error_code=None,
                    retry_after_s=None,
                    size_bytes=record.size_bytes,
                    sha256=record.sha256,
                    kind=record.kind,
                )
            reserved = True

        try:
            upload_receipt = await self._uploader.upload(
                owner_chat_id,
                handle,
                caption=caption,
                filename=handle.filename,
                mime=handle.detected_mime,
                deadline_s=deadline_s,
            )
        except asyncio.CancelledError:
            if reserved:
                try:
                    await self._repository.mark_send_failed(send_id, error_code="internal")  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001 - best effort during cancellation
                    pass
            raise
        except Exception:
            if reserved:
                await self._mark_failed(send_id, "internal")
            return self._failure("internal", send_id, record=record)

        if not upload_receipt.ok:
            code = upload_receipt.error_code or "internal"
            if reserved:
                await self._mark_failed(send_id, code)
            return self._failure(
                code,
                send_id,
                record=record,
                retry_after_s=upload_receipt.retry_after_s,
            )

        if reserved:
            now_epoch = int(self._clock.now().timestamp())
            try:
                await self._repository.mark_send_delivered(  # type: ignore[union-attr]
                    send_id,
                    telegram_message_id=upload_receipt.telegram_message_id,
                    now=now_epoch,
                )
            except UnslothRemoteError:
                # The bytes were delivered; do not turn a metadata write failure
                # into a second upload. Report success with the upload's message id.
                _LOG.warning("media.egress.mark_delivered_failed")

        return SendReceipt(
            ok=True,
            status="delivered",
            send_id=send_id,
            telegram_message_id=upload_receipt.telegram_message_id,
            error_code=None,
            retry_after_s=None,
            size_bytes=record.size_bytes,
            sha256=handle.sha256,
            kind=record.kind,
        )

    async def _mark_failed(self, send_id: str, error_code: str) -> None:
        """Record a failed upload without masking the delivery result."""
        if self._repository is None:
            return
        try:
            await self._repository.mark_send_failed(send_id, error_code=error_code)
        except UnslothRemoteError:
            _LOG.warning("media.egress.mark_failed_failed")

    async def _reserve_send(
        self,
        *,
        artifact_id: str,
        owner_chat_id: int,
        caption: str | None,
        candidate_send_id: str,
    ) -> _Reservation:
        """Reserve or dedupe a ``media_sends`` row (including failed retries)."""
        repository = self._repository
        assert repository is not None  # guarded by the caller
        now_epoch = int(self._clock.now().timestamp())
        window = self._dedupe_window_s()
        caption_sha256 = (
            hashlib.sha256(caption.encode("utf-8")).hexdigest() if caption is not None else None
        )
        caption_chars = len(caption) if caption is not None else None

        existing = await repository.list_sends(artifact_id)
        live = next(
            (
                row
                for row in existing
                if row.owner_chat_id == owner_chat_id
                and row.status in ("queued", "delivered")
                and (row.expires_at is None or row.expires_at > now_epoch)
            ),
            None,
        )
        if live is not None:
            return _Reservation(
                send_id=live.send_id,
                deduplicated=True,
                status=live.status,
                telegram_message_id=live.telegram_message_id,
            )
        failed = next(
            (
                row
                for row in existing
                if row.owner_chat_id == owner_chat_id and row.status == "failed"
            ),
            None,
        )
        if failed is not None:
            requeued = await repository.requeue_send(
                failed.send_id, now=now_epoch, dedupe_window_s=window
            )
            if requeued:
                return _Reservation(
                    send_id=failed.send_id,
                    deduplicated=False,
                    status="queued",
                    telegram_message_id=None,
                )

        reservation = await repository.reserve_send(
            artifact_id=artifact_id,
            owner_chat_id=owner_chat_id,
            now=now_epoch,
            dedupe_window_s=window,
            caption_sha256=caption_sha256,
            caption_chars=caption_chars,
            send_id=candidate_send_id,
        )
        if reservation.deduplicated:
            stored = await repository.get_send(reservation.send_id)
            return _Reservation(
                send_id=reservation.send_id,
                deduplicated=True,
                status=stored.status if stored is not None else "queued",
                telegram_message_id=stored.telegram_message_id if stored is not None else None,
            )
        return _Reservation(
            send_id=reservation.send_id,
            deduplicated=False,
            status="queued",
            telegram_message_id=None,
        )
