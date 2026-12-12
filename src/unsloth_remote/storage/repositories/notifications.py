"""``notifications`` repository — dedupe and outcome only, never a body (Q-4.6).

The frozen dedupe rule (§4.6.2):

```text
dedupe_key = ? AND owner_chat_id = ?
AND status IN ('delivered','queued') AND expires_at > :now
```

A ``failed`` row never suppresses a repeat: the body is not stored, so a repeat is
the only way to re-attempt it. A dedupe keyless call always sends — that is the
caller's choice and the per-tool rate limit bounds it.

The ``SELECT`` and the ``INSERT`` run inside one ``BEGIN IMMEDIATE`` transaction, so
the single-writer executor makes the dedupe atomic without a sliding-window index.
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from sqlalchemy import Connection, and_, select, update
from sqlalchemy.exc import IntegrityError

from unsloth_remote.ports import IdKind
from unsloth_remote.storage import faults
from unsloth_remote.storage.models import notifications
from unsloth_remote.storage.records import NotificationRecord, NotificationReservation
from unsloth_remote.storage.repositories.base import Repository

#: Statuses a live (dedupe-suppressing) row may have (Q-4.6).
_LIVE_STATUSES: Final[tuple[str, ...]] = ("delivered", "queued")

#: Error code recorded when a queued row is repaired after a restart (§4.6.3 row 4).
RESTART_ERROR_CODE: Final[str] = "restart"


class NotificationRepository(Repository):
    """Persistence and dedupe for notification records."""

    async def reserve(
        self,
        *,
        owner_chat_id: int,
        level: str,
        body_sha256: str,
        body_chars: int,
        now: int,
        dedupe_window_s: int,
        dedupe_key: str | None = None,
        task_id: str | None = None,
        notification_id: str | None = None,
    ) -> NotificationReservation:
        """Reserve the right to send one notification, or reuse a live record.

        Args:
            owner_chat_id: the Telegram chat that will receive it.
            level: ``info``/``progress``/``warning``/``error``.
            body_sha256: digest of the body; **the body itself is never stored**.
            body_chars: body length in characters.
            now: epoch seconds.
            dedupe_window_s: ``gateway.notify_dedupe_window_s``; the reservation dies
                at ``now + dedupe_window_s``.
            dedupe_key: caller-supplied key, <= 128 chars, or ``None`` (always send).
            task_id: display/dedupe hint only.
            notification_id: an id minted by the caller before the outbox enqueue;
                ``None`` mints one with the injected generator.

        Returns:
            A :class:`NotificationReservation`. ``deduplicated`` is ``True`` when a
            live row already exists and nothing must be sent again.

        Failure modes:
            * ``storage_constraint`` for an invalid ``level`` or a duplicate id.
            * :class:`ValueError` for a ``dedupe_key`` longer than 128 characters.
        """
        if dedupe_key is not None and len(dedupe_key) > 128:
            raise ValueError("dedupe_key is capped at 128 characters")
        new_id = (
            notification_id if notification_id is not None else self._new_id(IdKind.NOTIFICATION)
        )
        expires_at = now + dedupe_window_s

        def _op(conn: Connection) -> NotificationReservation:
            if dedupe_key is not None:
                live = (
                    conn.execute(
                        select(notifications)
                        .where(
                            notifications.c.dedupe_key == dedupe_key,
                            notifications.c.owner_chat_id == owner_chat_id,
                            notifications.c.status.in_(_LIVE_STATUSES),
                            notifications.c.expires_at.is_not(None),
                            notifications.c.expires_at > now,
                        )
                        .order_by(notifications.c.created_at.desc())
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if live is not None:
                    record = NotificationRecord.from_row(live)
                    return NotificationReservation(
                        record.notification_id, deduplicated=True, attempts=record.attempts
                    )
            try:
                conn.execute(
                    sa.insert(notifications).values(
                        notification_id=new_id,
                        dedupe_key=dedupe_key,
                        owner_chat_id=owner_chat_id,
                        level=level,
                        task_id=task_id,
                        body_sha256=body_sha256,
                        body_chars=body_chars,
                        status="queued",
                        telegram_message_id=None,
                        attempts=1,
                        last_error_code=None,
                        created_at=now,
                        delivered_at=None,
                        expires_at=expires_at,
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="notifications") from None
            return NotificationReservation(new_id, deduplicated=False, attempts=1)

        return await self._db.write(_op)

    async def mark_delivered(
        self, notification_id: str, *, telegram_message_id: int | None, now: int
    ) -> bool:
        """Record a successful delivery.

        Args:
            notification_id: the reservation id.
            telegram_message_id: the Telegram message id, when known.
            now: epoch seconds stored in ``delivered_at``.

        Returns:
            ``True`` when a queued/failed row became ``delivered``.
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(notifications)
                .where(
                    notifications.c.notification_id == notification_id,
                    notifications.c.status.in_(("queued", "failed")),
                )
                .values(
                    status="delivered",
                    delivered_at=now,
                    telegram_message_id=telegram_message_id,
                )
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def mark_failed(self, notification_id: str, *, error_code: str) -> bool:
        """Record a failed attempt; a failed row never dedupes (Q-4.6).

        Args:
            notification_id: the reservation id.
            error_code: a §4.4.2 code describing the failure.

        Returns:
            ``True`` when the row was updated. ``attempts`` is incremented so a
            repeated failure is visible.
        """

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(notifications)
                .where(
                    notifications.c.notification_id == notification_id,
                    notifications.c.status.in_(("queued", "failed")),
                )
                .values(
                    status="failed",
                    last_error_code=error_code,
                    attempts=notifications.c.attempts + 1,
                )
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def get(self, notification_id: str) -> NotificationRecord | None:
        """Return one record by id, in any status."""

        def _op(conn: Connection) -> NotificationRecord | None:
            row = (
                conn.execute(
                    select(notifications).where(notifications.c.notification_id == notification_id)
                )
                .mappings()
                .first()
            )
            return None if row is None else NotificationRecord.from_row(row)

        return await self._db.read(_op)

    async def fail_queued(self) -> int:
        """Repair queued rows after a restart (§4.6.3 row 4).

        The body was never persisted and the in-process outbox is gone, so a row must
        not claim ``queued`` for 120 s after a restart. A repeat with the same
        ``dedupe_key`` re-attempts, because a ``failed`` row never dedupes.

        Returns:
            Number of rows set to ``failed`` with ``last_error_code = 'restart'``.
        """
        statement = (
            update(notifications)
            .where(notifications.c.status == "queued")
            .values(status="failed", last_error_code=RESTART_ERROR_CODE)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def sweep_expired(self, *, now: int) -> int:
        """Delete rows whose dedupe window has ended.

        Args:
            now: epoch seconds.

        Returns:
            Number of rows deleted. Only dedupe metadata is removed; no body exists.
        """
        statement = sa.delete(notifications).where(
            and_(
                notifications.c.expires_at.is_not(None),
                notifications.c.expires_at <= now,
            )
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)


__all__ = ["RESTART_ERROR_CODE", "NotificationRepository"]
