"""``events`` repository — the bounded journal (Q-4.12, §4.6.2).

The journal exists for diagnostics and consumer idempotency only: the bus itself
never replays (§4.3.3) and is never a source of truth. It is bounded by
``events.journal_ttl_s`` (24 h) **and** ``events.journal_max_rows`` (200 000), holds
no message body, and is pruned at startup and on a schedule.
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from sqlalchemy import Connection, select

from unsloth_remote.storage.models import events
from unsloth_remote.storage.records import EventRecord
from unsloth_remote.storage.repositories.base import Repository

#: Column list copied from :class:`EventRecord` when appending.
_COLUMNS: Final[tuple[str, ...]] = (
    "event_id",
    "name",
    "seq",
    "occurred_at",
    "corr_id",
    "causation_id",
    "origin_module",
    "payload_json",
    "created_at",
)


class EventJournalRepository(Repository):
    """Append and prune journal rows; never update one."""

    async def append(self, record: EventRecord) -> None:
        """Append one journal row.

        Args:
            record: the row to store. ``payload_json`` is the already-serialised frozen
                payload; storage does not inspect it.

        Returns:
            ``None``.

        Failure modes:
            * ``storage_constraint`` for a duplicate ``event_id`` or an invalid value.
              The caller (the bus) treats a journal failure as a dropped diagnostic
              record, never as a lost event (§4.3.3).
        """
        values = {column: getattr(record, column) for column in _COLUMNS}

        def _op(conn: Connection) -> None:
            conn.execute(sa.insert(events).values(**values))

        await self._db.write(_op)

    async def prune(self, *, now: int, ttl_s: int, max_rows: int) -> int:
        """Apply the frozen two-part bound: TTL first, then the row cap.

        Args:
            now: epoch seconds.
            ttl_s: ``events.journal_ttl_s``; rows with ``occurred_at < now - ttl_s`` are
                deleted. ``0`` disables the TTL bound (configuration allows it).
            max_rows: ``events.journal_max_rows``; the newest ``max_rows`` rows are
                kept and everything older is deleted.

        Returns:
            Number of rows deleted in total (TTL deletions plus cap deletions).

        Failure modes:
            * :class:`ValueError` when ``ttl_s`` or ``max_rows`` is negative.
        """
        if ttl_s < 0:
            raise ValueError("journal_ttl_s cannot be negative")
        if max_rows < 0:
            raise ValueError("journal_max_rows cannot be negative")
        cutoff = now - ttl_s

        def _op(conn: Connection) -> int:
            deleted = 0
            if ttl_s > 0:
                deleted += conn.execute(
                    sa.delete(events).where(events.c.occurred_at < cutoff)
                ).rowcount
            if max_rows > 0:
                keep_ids = (
                    select(events.c.event_id)
                    .order_by(
                        events.c.occurred_at.desc(),
                        events.c.seq.desc(),
                        events.c.event_id.desc(),
                    )
                    .limit(max_rows)
                )
                deleted += conn.execute(
                    sa.delete(events).where(events.c.event_id.not_in(keep_ids))
                ).rowcount
            return deleted

        return await self._db.write(_op)

    async def count(self) -> int:
        """Return the number of journal rows currently stored."""

        def _op(conn: Connection) -> int:
            return int(conn.execute(select(sa.func.count()).select_from(events)).scalar() or 0)

        return await self._db.read(_op)

    async def tail(self, *, limit: int = 50) -> tuple[EventRecord, ...]:
        """Return the newest journal rows, newest first (diagnostics only).

        Args:
            limit: maximum number of rows.

        Returns:
            The rows ordered by ``occurred_at``/``seq`` descending.
        """

        def _op(conn: Connection) -> tuple[EventRecord, ...]:
            rows = conn.execute(
                select(events)
                .order_by(events.c.occurred_at.desc(), events.c.seq.desc())
                .limit(limit)
            ).mappings()
            return tuple(EventRecord.from_row(row) for row in rows)

        return await self._db.read(_op)


__all__ = ["EventJournalRepository"]
