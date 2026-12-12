"""``sessions`` / ``messages`` repository — the ``SessionStore`` port (P6-2 data).

One session is one ``(chat_id, thread_id)`` conversation bound to a persona; a
message row is the transport history. ``messages.content`` is the **only** place a
chat body may be persisted (Q-4.7): it is capped by the caller at write time, kept
for ``agents.history_retention_days`` and never copied into the audit or an event
payload.

``reset`` archives a session instead of deleting it (§4.2.7 ``SessionStore.reset``
contract), so history is never destroyed by a user action.

**Open contract question (reported to the orchestrator, not resolved here).**
§4.2.7 says ``reset`` archives the session *and the next message starts a new one*,
but the frozen unique index ``ux_sessions_key UNIQUE (chat_id, thread_id)`` allows
exactly one row per conversation, and archiving keeps that row. A second row for the
same key is therefore impossible without a schema change (a generation column or a
partial unique index on ``state='active'``). Storage implements the frozen schema and
does not invent either: :meth:`SessionRepository.reset` archives, and
:meth:`SessionRepository.get_or_create` returns the existing row **including** its
archived state rather than silently reactivating it. P6-2 must decide whether a
reset means "reuse the row with a cleared history" or needs a §4.6.2 change note.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import Connection, delete, func, select, update

from unsloth_remote.ports import IdKind, MessageRecord, SessionKey, SessionRecord
from unsloth_remote.storage.models import messages, personas, sessions
from unsloth_remote.storage.repositories.base import Repository, canonical_json

if TYPE_CHECKING:
    from sqlalchemy.engine import RowMapping


def _to_datetime(epoch: int) -> datetime:
    """Convert a stored epoch second to an aware UTC ``datetime``.

    Args:
        epoch: INTEGER epoch seconds from the row.

    Returns:
        The same instant with ``tzinfo=timezone.utc`` (§4.8.1: never naive).
    """
    return datetime.fromtimestamp(epoch, tz=UTC)


class SessionRepository(Repository):
    """Conversation binding and message history for the agents module."""

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Return the session for ``(chat_id, thread_id)``, creating it on first use.

        Args:
            key: the frozen :class:`~unsloth_remote.ports.SessionKey`. The persona slug
                is resolved to a ``personas.persona_id``; an unknown slug stores
                ``NULL`` rather than inventing a row.

        Returns:
            The existing or new record. The unique index ``ux_sessions_key`` makes the
            operation idempotent even under a retry.

        Failure modes:
            * ``storage_constraint`` when the unique key or a CHECK rejects the insert
              (should be impossible under the single writer).
        """

        def _op(conn: Connection) -> SessionRecord:
            row = (
                conn.execute(
                    select(sessions).where(
                        sessions.c.chat_id == key.chat_id,
                        sessions.c.thread_id == key.thread_id,
                    )
                )
                .mappings()
                .first()
            )
            if row is not None:
                return self._to_record(row)
            persona_id = conn.execute(
                select(personas.c.persona_id).where(personas.c.slug == key.persona_slug)
            ).scalar()
            session_id = self._new_id(IdKind.SESSION)
            conn.execute(
                sessions.insert().values(
                    session_id=session_id,
                    chat_id=key.chat_id,
                    thread_id=key.thread_id,
                    persona_id=persona_id,
                    studio_thread_id=None,
                    state="active",
                    message_count=0,
                    created_at=now,
                    last_used_at=now,
                )
            )
            return SessionRecord(
                session_id=session_id,
                chat_id=key.chat_id,
                thread_id=key.thread_id,
                persona_id=None if persona_id is None else str(persona_id),
                studio_thread_id=None,
                state="active",
                message_count=0,
                created_at=_to_datetime(now),
                last_used_at=_to_datetime(now),
            )

        now = self._db.now_epoch()
        return await self._db.write(_op)

    async def get(self, session_id: str) -> SessionRecord | None:
        """Return one session by id, or ``None`` when unknown."""

        def _op(conn: Connection) -> SessionRecord | None:
            row = (
                conn.execute(select(sessions).where(sessions.c.session_id == session_id))
                .mappings()
                .first()
            )
            return None if row is None else self._to_record(row)

        return await self._db.read(_op)

    async def bind_persona(self, session_id: str, persona_slug: str) -> bool:
        """Bind a session to a persona slug (Q-4.10: prompt + parameters only).

        Args:
            session_id: the session id.
            persona_slug: the persona to bind; an unknown slug stores ``NULL``.

        Returns:
            ``True`` when the session exists and was updated.
        """

        def _op(conn: Connection) -> bool:
            persona_id = conn.execute(
                select(personas.c.persona_id).where(personas.c.slug == persona_slug)
            ).scalar()
            applied = conn.execute(
                update(sessions)
                .where(sessions.c.session_id == session_id)
                .values(persona_id=persona_id, last_used_at=now)
            ).rowcount
            return applied == 1

        now = self._db.now_epoch()
        return await self._db.write(_op)

    async def set_studio_thread(self, session_id: str, studio_thread_id: str | None) -> bool:
        """Store the ``thread_id`` this session sends to Studio (P1-3 §7.3).

        Returns:
            ``True`` when the session exists and was updated.
        """
        statement = (
            update(sessions)
            .where(sessions.c.session_id == session_id)
            .values(studio_thread_id=studio_thread_id)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount == 1)

    async def append_message(self, msg: MessageRecord) -> None:
        """Append one message and bump the session's counters in the same transaction.

        Args:
            msg: the frozen :class:`~unsloth_remote.ports.MessageRecord`. ``content`` is
                already capped by the caller and ``content_chars`` is its length.

        Returns:
            ``None``.

        Failure modes:
            * ``storage_constraint`` when the session does not exist (the FK is the
              authority) or the role is outside the frozen enum.
        """

        def _op(conn: Connection) -> None:
            conn.execute(
                messages.insert().values(
                    message_id=msg.message_id,
                    session_id=msg.session_id,
                    role=msg.role,
                    content=msg.content,
                    content_chars=msg.content_chars,
                    artifact_ids_json=(
                        None if not msg.artifact_ids else canonical_json(list(msg.artifact_ids))
                    ),
                    model_id=msg.model_id,
                    studio_monitor_id=msg.studio_monitor_id,
                    tokens_in=msg.tokens_in,
                    tokens_out=msg.tokens_out,
                    telegram_message_id=msg.telegram_message_id,
                    created_at=int(msg.created_at.timestamp()),
                )
            )
            conn.execute(
                update(sessions)
                .where(sessions.c.session_id == msg.session_id)
                .values(
                    message_count=sessions.c.message_count + 1,
                    last_used_at=int(msg.created_at.timestamp()),
                )
            )

        await self._db.write(_op)

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Return the newest ``limit`` messages in chronological order.

        Args:
            session_id: the session id.
            limit: maximum number of messages (``agents.context_max_messages`` bounds
                how many a caller asks for).

        Returns:
            The most recent messages, oldest first, so a caller can pass them straight
            to a chat request. Empty when the session has no history.

        Failure modes:
            * :class:`ValueError` when ``limit`` is not positive.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")

        def _op(conn: Connection) -> tuple[MessageRecord, ...]:
            rows = (
                conn.execute(
                    select(messages)
                    .where(messages.c.session_id == session_id)
                    .order_by(messages.c.created_at.desc(), messages.c.message_id.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
            return tuple(self._to_message(row) for row in reversed(rows))

        return await self._db.read(_op)

    async def reset(self, session_id: str) -> bool:
        """Archive a session; it is never deleted (§4.2.7 ``SessionStore.reset``).

        Args:
            session_id: the session id.

        Returns:
            ``True`` when the session existed and was archived.
        """
        statement = (
            update(sessions)
            .where(sessions.c.session_id == session_id, sessions.c.state == "active")
            .values(state="archived")
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount == 1)

    async def delete_messages_before(self, *, cutoff: int) -> int:
        """Delete messages older than the history retention window (Q-4.7 sweeper).

        Args:
            cutoff: epoch seconds; messages with ``created_at < cutoff`` are removed.

        Returns:
            Number of deleted rows. Only ``messages`` is touched; sessions and
            artifacts are not (A-5's artifact question belongs to P5-1).
        """
        statement = delete(messages).where(messages.c.created_at < cutoff)
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def count_messages(self, session_id: str) -> int:
        """Return the number of stored messages of one session."""

        def _op(conn: Connection) -> int:
            return int(
                conn.execute(
                    select(func.count())
                    .select_from(messages)
                    .where(messages.c.session_id == session_id)
                ).scalar()
                or 0
            )

        return await self._db.read(_op)

    @staticmethod
    def _to_record(row: RowMapping) -> SessionRecord:
        """Convert a row mapping to the frozen :class:`SessionRecord`."""
        return SessionRecord(
            session_id=str(row["session_id"]),
            chat_id=int(row["chat_id"]),
            thread_id=int(row["thread_id"]),
            persona_id=None if row["persona_id"] is None else str(row["persona_id"]),
            studio_thread_id=(
                None if row["studio_thread_id"] is None else str(row["studio_thread_id"])
            ),
            state=str(row["state"]),
            message_count=int(row["message_count"]),
            created_at=_to_datetime(int(row["created_at"])),
            last_used_at=_to_datetime(int(row["last_used_at"])),
        )

    @staticmethod
    def _to_message(row: RowMapping) -> MessageRecord:
        """Convert a row mapping to the frozen :class:`MessageRecord`."""
        artifact_ids: tuple[str, ...] = ()
        if row["artifact_ids_json"]:
            artifact_ids = tuple(str(item) for item in json.loads(str(row["artifact_ids_json"])))
        return MessageRecord(
            message_id=str(row["message_id"]),
            session_id=str(row["session_id"]),
            role=str(row["role"]),
            content=str(row["content"]),
            content_chars=int(row["content_chars"]),
            artifact_ids=artifact_ids,
            model_id=None if row["model_id"] is None else str(row["model_id"]),
            studio_monitor_id=(
                None if row["studio_monitor_id"] is None else str(row["studio_monitor_id"])
            ),
            tokens_in=None if row["tokens_in"] is None else int(row["tokens_in"]),
            tokens_out=None if row["tokens_out"] is None else int(row["tokens_out"]),
            telegram_message_id=(
                None if row["telegram_message_id"] is None else int(row["telegram_message_id"])
            ),
            created_at=_to_datetime(int(row["created_at"])),
        )


__all__ = ["SessionRepository"]
