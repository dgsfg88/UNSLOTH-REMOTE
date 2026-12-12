"""``gateway_questions`` repository — the §3.10 state machine on top of SQLite.

Frozen rules implemented here:

* **First answer wins.** ``answer`` is a guarded ``UPDATE … WHERE state='pending' AND
  expires_at > now``; ``rowcount = 0`` means the first answer (or the expiry) already
  won and the later answer is discarded (§3.10).
* **Resume is storage-first.** ``ask_user(question_id=…)`` re-reads the row:
  ``pending`` blocks again, ``answered`` returns the stored answer inside the
  resolvability window, outside it the caller answers ``unknown_question`` (H-1 —
  the same one window, one meaning rule as approvals).
* **A new question never reuses a card.** Without ``question_id`` a new row and a new
  card are created; there is no fingerprint dedupe for questions.
* **Expiry is monotonic** and has the same three reasons as approvals
  (``timeout``, ``undeliverable``, ``token_rotated``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from sqlalchemy import Connection, or_, select, update
from sqlalchemy.exc import IntegrityError

from unsloth_remote.ports import IdKind
from unsloth_remote.storage import faults
from unsloth_remote.storage.identifiers import require_short_id
from unsloth_remote.storage.models import gateway_questions
from unsloth_remote.storage.records import (
    AnswerOutcome,
    DeliveryMark,
    QuestionRecord,
)
from unsloth_remote.storage.repositories.base import Repository, canonical_json

#: States a resolvability query may report (§3.10 table).
_RESOLVABLE_STATES: Final[tuple[str, ...]] = ("answered", "expired")

#: Maximum stored answer length (M-10).
MAX_ANSWER_CHARS: Final[int] = 4000


class QuestionRepository(Repository):
    """Persistence and atomic transitions for question records."""

    async def create(
        self,
        *,
        question: str,
        options: Sequence[str] | None,
        allow_free_text: bool,
        owner_chat_id: int,
        card_sha256: str,
        card_chars: int,
        now: int,
        ttl_s: int,
        task_id: str | None = None,
        mcp_session_id: str | None = None,
        question_id: str | None = None,
        card_state: str = "sent",
    ) -> QuestionRecord:
        """Insert a new pending question and its card metadata.

        Args:
            question: the rendered question text, stored so a resume is
                byte-identical; already sanitised and sentinel-neutralised (§4.8.7).
            options: ordered option labels (displayed complete, B-1), or ``None`` for
                free text only.
            allow_free_text: whether free text is accepted alongside the options.
            owner_chat_id: the Telegram chat that shows the card (§3.12).
            card_sha256: digest of the rendered card; the text is never stored.
            card_chars: rendered card length.
            now: epoch seconds.
            ttl_s: ``gateway.question_ttl_s``.
            task_id: display/dedupe hint only.
            mcp_session_id: audit correlation only.
            question_id: the id minted by ``mcp`` before rendering; ``None`` mints one.
            card_state: ``sent`` (default) or ``failed``.

        Returns:
            The stored record.

        Failure modes:
            * :class:`ValueError` for a malformed ``question_id``, an
              over-long answer-shaped value is not possible here — but a card state
              outside the enum is rejected.
            * ``storage_constraint`` for a duplicate id or an invalid enum.
        """
        if card_state not in ("sent", "failed"):
            raise ValueError("card_state must be 'sent' or 'failed'")
        if question_id is not None:
            require_short_id(question_id, field="question_id")
        new_id = question_id if question_id is not None else self._new_id(IdKind.QUESTION)
        digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
        options_json = None if options is None else canonical_json(list(options))
        expires_at = now + ttl_s

        def _op(conn: Connection) -> QuestionRecord:
            try:
                conn.execute(
                    sa.insert(gateway_questions).values(
                        question_id=new_id,
                        question=question,
                        question_sha256=digest,
                        question_chars=len(question),
                        options_json=options_json,
                        allow_free_text=1 if allow_free_text else 0,
                        owner_chat_id=owner_chat_id,
                        mcp_session_id=mcp_session_id,
                        task_id=task_id,
                        card_sha256=card_sha256,
                        card_chars=card_chars,
                        card_state=card_state,
                        telegram_message_id=None,
                        state="pending",
                        answer_text=None,
                        answer_choice_index=None,
                        answer_choice_text=None,
                        answered_at=None,
                        expires_at=expires_at,
                        terminal_at=None,
                        closed_at=None,
                        decided_by=None,
                        expired_reason=None,
                        delivered_at=None,
                        delivery_count=0,
                        created_at=now,
                        schema_version=self._schema_version,
                    )
                )
            except IntegrityError as exc:
                raise faults.map_dbapi_error(exc, table="gateway_questions") from None
            return self._require(conn, new_id)

        return await self._db.write(_op)

    async def get(
        self, question_id: str, *, now: int, replay_window_s: int
    ) -> QuestionRecord | None:
        """Return the record only while it is resolvable, expiring lazily (H-1).

        Expiry is lazy on every read (§3.9 rule 3), so a ``pending`` row whose
        ``expires_at`` has passed is expired here (``timeout``,
        ``terminal_at = expires_at``) and then reported as ``expired`` inside its
        window.

        Args:
            question_id: the record id.
            now: epoch seconds.
            replay_window_s: ``gateway.approval_replay_window_s`` — one window, one
                meaning, also for questions (§3.10 "Re-ask").

        Returns:
            ``pending`` and unexpired, or terminal inside its window; ``None`` for an
            unknown, closed or out-of-window id (the caller answers
            ``unknown_question``).

        Failure modes: mapped storage errors only.
        """

        def _op(conn: Connection) -> QuestionRecord | None:
            record = self._read(conn, question_id)
            if record is None:
                return None
            if (
                record.state == "pending"
                and record.expires_at is not None
                and record.expires_at <= now
            ):
                self._expire_one(conn, question_id, now, "timeout")
                record = self._read(conn, question_id)
                if record is None:  # pragma: no cover - a just-read row vanished
                    return None
            if record.state == "pending":
                return record
            if (
                record.state in _RESOLVABLE_STATES
                and record.terminal_at is not None
                and record.terminal_at + replay_window_s >= now
            ):
                return record
            return None

        return await self._db.write(_op)

    async def get_row(self, question_id: str) -> QuestionRecord | None:
        """Return the row in any state (audit/support only; not a resolvability answer)."""

        def _op(conn: Connection) -> QuestionRecord | None:
            row = (
                conn.execute(
                    select(gateway_questions).where(gateway_questions.c.question_id == question_id)
                )
                .mappings()
                .first()
            )
            return None if row is None else QuestionRecord.from_row(row)

        return await self._db.read(_op)

    async def answer(
        self,
        question_id: str,
        *,
        text: str | None,
        choice_index: int | None,
        choice_text: str | None,
        decided_by: int,
        now: int,
    ) -> AnswerOutcome:
        """Record the first answer; every later answer is discarded (§3.10).

        Args:
            question_id: the record id.
            text: the free-text answer, already sanitised and sentinel-neutralised;
                ``None`` when the owner pressed an option button.
            choice_index: 0-based option index, or ``None``.
            choice_text: the option text the owner actually saw, or ``None``.
            decided_by: the owner user id; mandatory on a decision (M-9).
            now: epoch seconds.

        Returns:
            An :class:`AnswerOutcome`. ``applied`` is ``True`` only for the call that
            won the guard; ``previous_state`` is the state seen before the attempt.

        Failure modes:
            * :class:`ValueError` when the answer is longer than 4000 characters
              (M-10), when nothing was answered, or when ``decided_by`` is missing.
            * ``storage_constraint`` when a guarded update would violate a CHECK
              (should be impossible).
        """
        if decided_by <= 0:
            raise ValueError("decided_by is mandatory on an answer (M-9)")
        if text is None and choice_index is None:
            raise ValueError("an answer needs free text or a choice index")
        if text is not None and len(text) > MAX_ANSWER_CHARS:
            raise ValueError(f"an answer is capped at {MAX_ANSWER_CHARS} characters (M-10)")
        if choice_index is not None and choice_index < 0:
            raise ValueError("choice_index is 0-based and cannot be negative")

        def _op(conn: Connection) -> AnswerOutcome:
            previous = self._state_of(conn, question_id)
            applied = conn.execute(
                update(gateway_questions)
                .where(
                    gateway_questions.c.question_id == question_id,
                    gateway_questions.c.state == "pending",
                    or_(
                        gateway_questions.c.expires_at.is_(None),
                        gateway_questions.c.expires_at > now,
                    ),
                )
                .values(
                    state="answered",
                    answered_at=now,
                    terminal_at=now,
                    answer_text=text,
                    answer_choice_index=choice_index,
                    answer_choice_text=choice_text,
                    decided_by=decided_by,
                )
            ).rowcount
            if applied == 0:
                # Lazy expiry on read (§3.9 rule 3, applied to questions): a tap on a
                # stale card must see "expired", never an answerable pending row.
                self._expire_one(conn, question_id, now, "timeout")
            return AnswerOutcome(
                applied=applied == 1,
                record=self._read(conn, question_id),
                previous_state=previous,
            )

        return await self._db.write(_op)

    async def expire_due(self, *, now: int) -> int:
        """Expire every pending question past its deadline (§3.10).

        Args:
            now: epoch seconds.

        Returns:
            Number of rows expired (``expired_reason = 'timeout'``,
            ``terminal_at = expires_at``).
        """
        statement = (
            update(gateway_questions)
            .where(
                gateway_questions.c.state == "pending",
                gateway_questions.c.expires_at.is_not(None),
                gateway_questions.c.expires_at <= now,
            )
            .values(
                state="expired",
                expired_reason="timeout",
                terminal_at=gateway_questions.c.expires_at,
            )
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def expire_pending(self, *, now: int, reason: str) -> int:
        """Expire every pending question with an explicit reason (H-3 revocation).

        Args:
            now: epoch seconds, recorded as ``terminal_at``.
            reason: ``undeliverable`` or ``token_rotated``.

        Returns:
            Number of rows expired.

        Failure modes: :class:`ValueError` for a reason outside the frozen enum.
        """
        if reason not in ("undeliverable", "token_rotated"):
            raise ValueError("expired_reason must be 'undeliverable' or 'token_rotated'")
        statement = (
            update(gateway_questions)
            .where(gateway_questions.c.state == "pending")
            .values(state="expired", expired_reason=reason, terminal_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def fail_unsent_cards(self, *, now: int) -> int:
        """Expire pending questions whose card commit never happened (TM-87).

        Args:
            now: epoch seconds.

        Returns:
            Number of rows expired with ``expired_reason = 'undeliverable'``.
        """
        statement = (
            update(gateway_questions)
            .where(
                gateway_questions.c.state == "pending",
                gateway_questions.c.card_state == "failed",
            )
            .values(state="expired", expired_reason="undeliverable", terminal_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def attach_card(self, question_id: str, *, telegram_message_id: int) -> bool:
        """Record the Telegram message id of a sent card (never re-sent, §3.15)."""

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(gateway_questions)
                .where(
                    gateway_questions.c.question_id == question_id,
                    gateway_questions.c.telegram_message_id.is_(None),
                )
                .values(telegram_message_id=telegram_message_id)
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def mark_card_failed(self, question_id: str, *, now: int) -> bool:
        """Record that the card commit failed and fail closed (TM-87)."""

        def _op(conn: Connection) -> bool:
            applied = conn.execute(
                update(gateway_questions)
                .where(
                    gateway_questions.c.question_id == question_id,
                    gateway_questions.c.state == "pending",
                )
                .values(
                    card_state="failed",
                    state="expired",
                    expired_reason="undeliverable",
                    terminal_at=now,
                )
            ).rowcount
            return applied == 1

        return await self._db.write(_op)

    async def mark_delivered(self, question_id: str, *, now: int) -> DeliveryMark:
        """Mark a report delivered at most once and count every report (§3.10)."""

        def _op(conn: Connection) -> DeliveryMark:
            if self._state_of(conn, question_id) is None:
                return DeliveryMark(first=False, known=False)
            first = conn.execute(
                update(gateway_questions)
                .where(
                    gateway_questions.c.question_id == question_id,
                    gateway_questions.c.delivered_at.is_(None),
                )
                .values(delivered_at=now)
            ).rowcount
            conn.execute(
                update(gateway_questions)
                .where(gateway_questions.c.question_id == question_id)
                .values(delivery_count=gateway_questions.c.delivery_count + 1)
            )
            return DeliveryMark(first=first == 1, known=True)

        return await self._db.write(_op)

    async def close_due(self, *, now: int, retention_s: int) -> int:
        """Close retained questions whose retention has elapsed (§3.10).

        Args:
            now: epoch seconds.
            retention_s: ``gateway.retention_s`` measured from ``terminal_at``.

        Returns:
            Number of rows closed; a closed row discloses no answer (H-1).
        """
        statement = (
            update(gateway_questions)
            .where(
                gateway_questions.c.state.in_(_RESOLVABLE_STATES),
                gateway_questions.c.terminal_at.is_not(None),
                gateway_questions.c.terminal_at + retention_s <= now,
            )
            .values(state="closed", closed_at=now)
        )
        return await self._db.write(lambda conn: conn.execute(statement).rowcount)

    async def list_pending(self, *, now: int) -> tuple[QuestionRecord, ...]:
        """List pending, unexpired questions a restart must re-arm (§3.15 query 2)."""

        def _op(conn: Connection) -> tuple[QuestionRecord, ...]:
            rows = conn.execute(
                select(gateway_questions)
                .where(
                    gateway_questions.c.state == "pending",
                    or_(
                        gateway_questions.c.expires_at.is_(None),
                        gateway_questions.c.expires_at > now,
                    ),
                )
                .order_by(gateway_questions.c.created_at, gateway_questions.c.question_id)
            ).mappings()
            return tuple(QuestionRecord.from_row(row) for row in rows)

        return await self._db.read(_op)

    async def count_pending(self) -> int:
        """Return the number of pending questions (§3.13 pending cap)."""

        def _op(conn: Connection) -> int:
            return int(
                conn.execute(
                    select(sa.func.count())
                    .select_from(gateway_questions)
                    .where(gateway_questions.c.state == "pending")
                ).scalar()
                or 0
            )

        return await self._db.read(_op)

    async def count_created_since(self, since: int) -> int:
        """Count questions created at or after ``since`` (part of the M-2 card cap)."""

        def _op(conn: Connection) -> int:
            return int(
                conn.execute(
                    select(sa.func.count())
                    .select_from(gateway_questions)
                    .where(gateway_questions.c.created_at >= since)
                ).scalar()
                or 0
            )

        return await self._db.read(_op)

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _read(conn: Connection, question_id: str) -> QuestionRecord | None:
        """Read one row inside the current transaction."""
        row = (
            conn.execute(
                select(gateway_questions).where(gateway_questions.c.question_id == question_id)
            )
            .mappings()
            .first()
        )
        return None if row is None else QuestionRecord.from_row(row)

    def _require(self, conn: Connection, question_id: str) -> QuestionRecord:
        """Read one row that must exist."""
        record = self._read(conn, question_id)
        if record is None:
            raise faults.constraint_violated(
                "a just-written question row disappeared", table="gateway_questions"
            )
        return record

    def _state_of(self, conn: Connection, question_id: str) -> str | None:
        """Return the current ``state`` of a row, or ``None`` when unknown."""
        return conn.execute(
            select(gateway_questions.c.state).where(gateway_questions.c.question_id == question_id)
        ).scalar()

    def _expire_one(self, conn: Connection, question_id: str, now: int, reason: str) -> int:
        """Expire one question lazily on read (§3.9 rule 3, §3.10).

        Args:
            conn: connection inside the write transaction.
            question_id: the record id.
            now: epoch seconds; the guard is ``expires_at <= now``.
            reason: the frozen ``expired_reason`` value.

        Returns:
            ``rowcount`` of the guarded update (0 when it was already terminal or has
            no deadline).
        """
        return conn.execute(
            update(gateway_questions)
            .where(
                gateway_questions.c.question_id == question_id,
                gateway_questions.c.state == "pending",
                gateway_questions.c.expires_at.is_not(None),
                gateway_questions.c.expires_at <= now,
            )
            .values(
                state="expired",
                expired_reason=reason,
                terminal_at=gateway_questions.c.expires_at,
            )
        ).rowcount


__all__ = ["MAX_ANSWER_CHARS", "QuestionRepository"]
