"""Storage-backed questions behind the frozen ``QuestionPort`` (task P7-2, §3.10).

Questions are the second blocking surface: the agent asks one question, the owner answers
free text or presses an option, and the answer comes back to the blocked call. This module
replaces the process-local question dict with a row per question, so a restart no longer
loses a pending question and "first answer wins" is decided by a guarded ``UPDATE``
instead of by an in-memory flag.

What the service guarantees
---------------------------

* **First answer wins.** ``answer`` is the repository's guarded update; a later answer
  from a stale card is discarded and the stored answer is returned with
  ``delivery: repeat`` (§3.10).
* **Options are data.** The option text the owner tapped is stored as
  ``answer_choice_text`` next to the 0-based index, so ``choice_index`` always maps to the
  text that was displayed (B-1). The card text itself is never persisted, only its
  digest.
* **Resume.** ``wait`` is storage-first: an answer that already exists is returned
  immediately; a ``pending`` question blocks; after ``terminal_at +
  approval_replay_window_s`` the id answers ``unknown_question`` (H-1 — the same window
  and the same rule as approvals).
* **Fail closed on delivery.** A card that cannot be delivered is expired with
  ``expired_reason='undeliverable'``; the question never looks answerable.
* **Owner authority.** Only ``telegram.owner_user_id`` may answer; anyone else is
  refused with ``forbidden_actor`` and audited.
* **Revocation (H-3).** ``revoke`` expires every pending question with
  ``expired_reason='token_rotated'`` and wakes blocked callers.
* **Lazy timeout expiry report.** ``wait`` returns ``None`` for an expired question
  without consuming the delivery mark; the first ``claim_delivery`` reports
  ``delivery: first`` and writes the single ``QUESTION_EXPIRED`` audit row, while
  repeats report ``repeat`` and audit nothing.
* **Durable counts.** ``pending_count`` and ``created_since`` read the repository's
  metadata counts (§3.13 pending cap, M-2 card budget) with no caching.

Deliberately **not** here: card rendering/measurement (``mcp/text.py``, B-1), the pending
and card-rate caps enforcement (§3.13, gateway tools), event publication, and the
retention sweeper.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import error_for
from unsloth_remote.ports import (
    Answer,
    CardReceipt,
    DeliveryStatus,
    IdKind,
    Origin,
    Outcome,
    QuestionRequest,
    ResolutionLatch,
)
from unsloth_remote.security.audit import (
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_REJECTED,
    QUESTION_REQUESTED,
    AuditTrail,
)
from unsloth_remote.security.cards import CardSender, require_card, ttl_seconds
from unsloth_remote.storage import Database, QuestionRecord
from unsloth_remote.storage.identifiers import require_short_id

__all__ = [
    "QuestionDraft",
    "QuestionOpened",
    "QuestionRehydrated",
    "QuestionService",
    "QuestionText",
    "question_resolvable_until",
]

_LOG: Final[logging.Logger] = logging.getLogger("unsloth_remote.security")

#: §3.7.4 schema bounds, re-checked here so a malformed draft cannot reach the table.
_QUESTION_MAX_CHARS: Final[int] = 2000
_OPTION_MAX_CHARS: Final[int] = 200
_OPTIONS_MIN: Final[int] = 2
_OPTIONS_MAX: Final[int] = 10

#: Terminal states whose answer/expiry is reportable inside the window (§3.10).
_RESOLVABLE_STATES: Final[frozenset[str]] = frozenset({"answered", "expired"})


@dataclass(frozen=True, slots=True)
class QuestionText:
    """The question text and options a ``QuestionRequest`` carrier does not include.

    ``ports.QuestionRequest`` carries the rendered card, its digest and the option
    *count* only, so a caller using the storage-backed ``present`` path for a new record
    supplies the question and its options here.
    """

    question: str
    options: tuple[str, ...] | None = None
    allow_free_text: bool = True


@dataclass(frozen=True, slots=True)
class QuestionDraft:
    """Everything one question needs before its card is stored and sent (§3.7.4).

    Attributes:
        question_id: ``qst_`` + 16 hex, minted by the caller before rendering.
        owner_chat_id: the single owner chat (§3.12).
        question: the sanitised question text, stored so a resume is byte-identical.
        options: the ordered option labels (2–10) or ``None`` for free text only.
        allow_free_text: whether free text is accepted alongside the options.
        card_text: the rendered card, transmitted byte-for-byte.
        card_sha256: ``sha256(card_text)``; the only persisted form of the text.
        expires_at: the answer deadline, UTC-aware.
        origin: trigger correlation (§4.2.3).
        task_id: display/dedupe hint only (§3.12).
    """

    question_id: str
    owner_chat_id: int
    question: str
    options: tuple[str, ...] | None
    allow_free_text: bool
    card_text: str
    card_sha256: str
    expires_at: datetime
    origin: Origin
    task_id: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionOpened:
    """Result of :meth:`QuestionService.open` (§3.7.4).

    Attributes:
        record: the stored (always new) pending question.
        card: the presentation outcome; ``ok=False`` means the row is already expired
            with ``expired_reason='undeliverable'``.

    Failure modes: none; a frozen value.
    """

    record: QuestionRecord
    card: CardReceipt


@dataclass(frozen=True, slots=True)
class QuestionRehydrated:
    """Counts produced by :meth:`QuestionService.rehydrate` (§3.15)."""

    pending: tuple[str, ...]
    expired_due: int
    expired_undeliverable: int


def question_resolvable_until(record: QuestionRecord, *, replay_window_s: int) -> datetime | None:
    """Return ``terminal_at + approval_replay_window_s`` or ``None`` while pending.

    Args:
        record: the row to describe.
        replay_window_s: ``gateway.approval_replay_window_s`` — questions share the same
            window as approvals (H-1: one window, one meaning).

    Returns:
        The UTC instant after which the id answers ``unknown_question``, or ``None``
        while pending.

    Failure modes: none; a pure function over the row.
    """
    if record.state == "pending" or record.terminal_at is None:
        return None
    return datetime.fromtimestamp(record.terminal_at + replay_window_s, UTC)


def _instant(epoch: int | None) -> datetime | None:
    """Convert stored epoch seconds to an aware UTC instant (``None`` passes through)."""
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC)


class QuestionService:
    """The §3.10 question state machine over real storage, plus the frozen port.

    Inputs: the open database, the resolution latch, the card sender, the audit trail,
    the gateway settings and the owner's Telegram user id.

    Outputs: implements ``ports.QuestionPort`` (``present``, ``wait``, ``cancel``) and
    adds ``open``, ``get``, ``claim_delivery``, ``answer``, ``revoke`` and ``rehydrate``.

    Failure modes: raises the §4.4.2 taxonomy errors ``unknown_question``,
    ``forbidden_actor``, ``invalid_argument``, ``storage_corrupt`` and the mapped storage
    errors; propagates :class:`asyncio.CancelledError` from a wait and leaves the record
    pending. No method logs or returns a question text, an answer text or a token.
    """

    def __init__(
        self,
        *,
        database: Database,
        latch: ResolutionLatch,
        cards: CardSender,
        audit: AuditTrail,
        settings: GatewaySettings,
        owner_user_id: int | None,
    ) -> None:
        """Bind the service to its collaborators (same shapes as the approval service)."""
        self._database = database
        self._questions = database.questions
        self._latch = latch
        self._cards = cards
        self._audit = audit
        self._settings = settings
        self._owner_user_id = owner_user_id

    # ------------------------------------------------------------------ #
    # Record keeping (§3.10 "New question", "Options")
    # ------------------------------------------------------------------ #

    async def open(self, draft: QuestionDraft) -> QuestionOpened:
        """Store a new pending question and present its card.

        Args:
            draft: the sanitised, rendered question.

        Returns:
            A :class:`QuestionOpened`. A delivery failure is reported in ``card.ok`` and
            the row is already expired with ``expired_reason='undeliverable'``.

        Raises:
            UnslothRemoteError: ``invalid_argument`` when the card exceeds the budget.
            ValueError: a malformed id, a digest that does not match the card, an option
                list outside 2–10 entries, or a naive/past deadline.
            AuditAppendError: an unaudited present is not allowed (§3.16).
        """
        self._require_draft(draft)
        now = self._database.now_epoch()
        record = await self._questions.create(
            question=draft.question,
            options=draft.options,
            allow_free_text=draft.allow_free_text,
            owner_chat_id=draft.owner_chat_id,
            card_sha256=draft.card_sha256,
            card_chars=len(draft.card_text),
            now=now,
            ttl_s=ttl_seconds(draft.expires_at, now=now),
            task_id=draft.task_id,
            mcp_session_id=draft.origin.mcp_session_id,
            question_id=draft.question_id,
            card_state="sent",
        )
        card = await self._present_card(draft, record)
        await self._audit.write(
            event=QUESTION_REQUESTED,
            origin=draft.origin,
            tool="ask_user",
            outcome=Outcome.ok if card.ok else Outcome.failed,
            error_code=None if card.ok else (card.error_code or "telegram_unavailable"),
            question_id=record.question_id,
            sha256=record.card_sha256,
            size_bytes=record.card_chars,
        )
        fresh = await self._questions.get_row(record.question_id) or record
        _LOG.debug("question opened: state=%s options=%d", fresh.state, len(draft.options or ()))
        return QuestionOpened(record=fresh, card=card)

    async def present(
        self, request: QuestionRequest, *, text: QuestionText | None = None
    ) -> CardReceipt:
        """Present the card of a question record, at most once (§3.15, frozen port).

        Args:
            request: the rendered card and ids.
            text: the question and options; required only when the record does not exist
                yet, because the frozen carrier carries no question text by design.

        Returns:
            The :class:`~unsloth_remote.ports.CardReceipt`. A record that already has a
            ``telegram_message_id`` returns ``ok=True`` with that id and sends nothing.

        Raises:
            ValueError: the record is unknown and ``text`` was not supplied, or the stored
                digest differs from the request's.
            UnslothRemoteError: the same codes as :meth:`open`.
        """
        existing = await self._questions.get_row(request.question_id)
        if existing is None:
            if text is None:
                raise ValueError(
                    "present() needs the question text for a new record; "
                    "use open(QuestionDraft(...)) or pass text=QuestionText(...)"
                )
            opened = await self.open(
                QuestionDraft(
                    question_id=request.question_id,
                    owner_chat_id=request.owner_chat_id,
                    question=text.question,
                    options=text.options,
                    allow_free_text=text.allow_free_text,
                    card_text=request.card_text,
                    card_sha256=request.card_sha256,
                    expires_at=request.expires_at,
                    origin=request.origin,
                )
            )
            return opened.card
        if existing.card_sha256 != request.card_sha256:
            raise ValueError("the presented card is not the card bound to this question_id")
        if existing.telegram_message_id is not None:
            return CardReceipt(
                ok=True, telegram_message_id=existing.telegram_message_id, error_code=None
            )
        if existing.state != "pending":
            return CardReceipt(ok=False, telegram_message_id=None, error_code="unknown_question")
        draft = QuestionDraft(
            question_id=existing.question_id,
            owner_chat_id=existing.owner_chat_id,
            question=existing.question,
            options=_options_of(existing),
            allow_free_text=existing.allow_free_text,
            card_text=request.card_text,
            card_sha256=request.card_sha256,
            expires_at=datetime.fromtimestamp(
                existing.expires_at or self._database.now_epoch(), UTC
            ),
            origin=request.origin,
            task_id=existing.task_id,
        )
        return await self._present_card(draft, existing)

    # ------------------------------------------------------------------ #
    # Resolution (§3.7.4, §3.10)
    # ------------------------------------------------------------------ #

    async def get(self, question_id: str) -> QuestionRecord | None:
        """Return the record only while it is resolvable (H-1), expiring lazily.

        Args:
            question_id: the ``qst_`` id from an untrusted caller.

        Returns:
            ``pending`` and unexpired, or terminal inside its window; ``None`` for an
            unknown/closed/out-of-window id (the caller answers ``unknown_question``).
        """
        return await self._questions.get(
            question_id,
            now=self._database.now_epoch(),
            replay_window_s=self._settings.approval_replay_window_s,
        )

    async def claim_delivery(self, question_id: str) -> DeliveryStatus:
        """Mark this report as the first delivery of the answer, at most once.

        A lazily expired ``timeout`` question has no answer to deliver, so the first
        delivery claim also writes its single ``QUESTION_EXPIRED`` audit row: the mark
        is at-most-once, so exactly one reader records the expiry, and repeats audit
        nothing. ``undeliverable`` is audited by the failed present and
        ``token_rotated`` by revocation, so those reasons are never audited here.

        Args:
            question_id: the record id.

        Returns:
            ``first`` for the one call that set ``delivered_at``, ``repeat`` afterwards.

        Raises:
            UnslothRemoteError: ``unknown_question`` when the id does not exist.
            AuditAppendError: an unaudited expiry is not allowed (§3.16).
        """
        mark = await self._questions.mark_delivered(question_id, now=self._database.now_epoch())
        if not mark.known:
            raise error_for("unknown_question")
        if mark.first:
            record = await self._questions.get_row(question_id)
            if (
                record is not None
                and record.state == "expired"
                and record.expired_reason == "timeout"
            ):
                await self._audit.write(
                    event=QUESTION_EXPIRED,
                    origin=self._system_origin("mcp"),
                    outcome=Outcome.ok,
                    decision="expired",
                    question_id=question_id,
                )
        return DeliveryStatus.first if mark.first else DeliveryStatus.repeat

    async def wait(self, question_id: str, deadline: float) -> Answer | None:
        """Await the owner's answer for one question (§3.7.4, frozen port).

        Storage is authoritative: an answer recorded before the wait started is returned
        immediately; an answer recorded while blocked wakes the latch and is then
        re-read.

        Args:
            question_id: the ``qst_`` id.
            deadline: a **monotonic** deadline in ``Clock.monotonic`` seconds.

        Returns:
            The :class:`~unsloth_remote.ports.Answer`, or ``None`` when the deadline was
            reached while the question is still open **or** the question expired without
            an answer. The two are deliberately indistinguishable here (the frozen port
            has no third value); the tool layer calls :meth:`get` to render ``pending``
            versus ``expired``.

        Raises:
            UnslothRemoteError: ``unknown_question`` when the id is unknown, closed or past
                its resolvability window.
            asyncio.CancelledError: the caller went away; the record stays pending.
        """
        record = await self.get(question_id)
        if record is None:
            await self._audit_unknown(question_id)
            raise error_for("unknown_question")
        if record.state == "pending":
            await self._latch.wait(question_id, deadline)
            record = await self.get(question_id)
            if record is None:  # the window elapsed while this call was blocked
                await self._audit_unknown(question_id)
                raise error_for("unknown_question")
            if record.state != "answered":
                return None
        if record.state != "answered":
            return None
        return await self._answer(record)

    async def answer(
        self,
        question_id: str,
        *,
        text: str | None,
        choice_index: int | None,
        choice_text: str | None,
        decided_by: int,
    ) -> Answer | None:
        """Record the owner's answer; the first answer wins (callback path, §3.10).

        Args:
            question_id: the record id from the tapped button or the reply.
            text: the sanitised free-text answer, or ``None`` for a bare option tap.
            choice_index: the 0-based option index, or ``None``.
            choice_text: the option text the owner actually saw, or ``None``.
            decided_by: the answering Telegram user id; only the configured owner is
                accepted.

        Returns:
            The stored :class:`~unsloth_remote.ports.Answer` (``delivery: first`` when
            this call recorded it, ``repeat`` when it was already answered), or ``None``
            when the question is no longer answerable (expired/closed) — the tap is
            acknowledged and discarded, nothing is written.

        Raises:
            ValueError: no text and no choice, an over-long answer (M-10), a negative
                index, or a missing ``decided_by`` (programming errors).
            UnslothRemoteError: ``forbidden_actor`` for a non-owner answer,
                ``unknown_question`` for an unknown or out-of-window id.
        """
        if decided_by <= 0:
            raise ValueError("decided_by is mandatory on an answer (M-9)")
        origin = self._system_origin("telegram")
        if self._owner_user_id is None or decided_by != self._owner_user_id:
            await self._audit.write(
                event=QUESTION_REJECTED,
                origin=origin,
                outcome=Outcome.rejected,
                error_code="forbidden_actor",
                question_id=question_id,
            )
            raise error_for("forbidden_actor")
        outcome = await self._questions.answer(
            question_id,
            text=text,
            choice_index=choice_index,
            choice_text=choice_text,
            decided_by=decided_by,
            now=self._database.now_epoch(),
        )
        if outcome.record is None:
            raise error_for("unknown_question")
        if not outcome.applied:
            await self._audit.write(
                event=QUESTION_REJECTED,
                origin=origin,
                outcome=Outcome.rejected,
                error_code="callback_rejected",
                question_id=question_id,
                decision=outcome.record.state,
            )
            if outcome.record.state != "answered":
                return None
            return self._build_answer(outcome.record, DeliveryStatus.repeat)

        carrier = self._build_answer(outcome.record, DeliveryStatus.first)
        await self._audit.write(
            event=QUESTION_ANSWERED,
            origin=origin,
            outcome=Outcome.ok,
            decision="answered",
            decided_by=decided_by,
            question_id=question_id,
        )
        self._latch.resolve(question_id, carrier)
        return carrier

    async def cancel(self, record_id: str, reason: str) -> None:
        """Best-effort withdrawal of a question card (frozen port, H-3). Never raises."""
        try:
            await self._cards.cancel(record_id, reason)
        except Exception:  # best effort: a failed edit must not break revocation
            await self._audit.write(
                event=QUESTION_REJECTED,
                origin=self._system_origin("telegram"),
                outcome=Outcome.failed,
                error_code="telegram_unavailable",
                question_id=record_id,
            )

    # ------------------------------------------------------------------ #
    # Revocation and restart (§3.10, §3.15)
    # ------------------------------------------------------------------ #

    async def revoke(self, *, reason: str = "token_rotated") -> int:
        """Expire every pending question with an explicit reason (H-3).

        Args:
            reason: ``token_rotated`` (emergency revocation) or ``undeliverable``.

        Returns:
            The number of rows expired; each is audited and its blocked waiters woken.

        Raises:
            ValueError: ``reason`` is outside the frozen enum.
        """
        now = self._database.now_epoch()
        pending = await self._questions.list_pending(now=now)
        expired = await self._questions.expire_pending(now=now, reason=reason)
        origin = self._system_origin("main")
        for record in pending:
            row = await self._questions.get_row(record.question_id)
            if (
                row is None or row.state != "expired" or row.expired_reason != reason
            ):  # pragma: no cover - raced row (answered, or expired by another reason)
                continue
            await self._audit.write(
                event=QUESTION_EXPIRED,
                origin=origin,
                outcome=Outcome.ok,
                decision="expired",
                question_id=row.question_id,
            )
            self._latch.resolve(row.question_id, self._expired_wake(row))
        _LOG.warning("questions revoked: expired=%d reason=%s", expired, reason)
        return expired

    # ------------------------------------------------------------------ #
    # Durable volume counts (§3.13, M-2; P7-4f)
    # ------------------------------------------------------------------ #

    async def pending_count(self) -> int:
        """Return the number of durably pending question records (§3.13 pending cap).

        Delegates to the repository's metadata query, so the count survives a restart,
        crash loop or out-of-band answer/expiry. No caching and no secrets are involved;
        only the stored state is counted.

        Returns:
            The count of rows in state ``pending``.

        Failure modes: mapped storage errors only.
        """
        return await self._questions.count_pending()

    async def created_since(self, since_epoch: int) -> int:
        """Count question records created at or after a wall-clock instant (M-2).

        Args:
            since_epoch: inclusive lower bound on ``created_at`` in **wall-clock epoch
                seconds** (not a monotonic clock reading), matching the stored column.

        Returns:
            The durable count of rows with ``created_at >= since_epoch``; derived from
            storage so the rolling-hour card budget cannot be reset by a restart.

        Failure modes: mapped storage errors only.
        """
        return await self._questions.count_created_since(since_epoch)

    async def rehydrate(self) -> QuestionRehydrated:
        """Fail closed after a restart and report what is still answerable (§3.15).

        Cards whose send never committed are expired as ``undeliverable``, including a
        ``pending`` row with no committed ``telegram_message_id`` (the TM-87 crash case);
        due rows expire as ``timeout``; the remaining pending ids are returned.

        Returns:
            A :class:`QuestionRehydrated`; the caller audits the counts.

        Failure modes: mapped storage errors only.
        """
        now = self._database.now_epoch()
        undeliverable = await self._questions.fail_unsent_cards(now=now)
        for record in await self._questions.list_pending(now=now):
            if record.telegram_message_id is None:
                if await self._questions.mark_card_failed(record.question_id, now=now):
                    undeliverable += 1
        due = await self._questions.expire_due(now=now)
        pending = await self._questions.list_pending(now=now)
        _LOG.info(
            "questions rehydrated: pending=%d expired_due=%d undeliverable=%d",
            len(pending),
            due,
            undeliverable,
        )
        return QuestionRehydrated(
            pending=tuple(record.question_id for record in pending),
            expired_due=due,
            expired_undeliverable=undeliverable,
        )

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _require_draft(self, draft: QuestionDraft) -> None:
        """Validate a draft before anything is stored or sent.

        Raises:
            ValueError: malformed id, unsafe owner chat, digest mismatch, a question or
                option outside the §3.7.4 bounds, or a naive/past deadline.
            UnslothRemoteError: ``invalid_argument`` when the card exceeds the budget.
        """
        require_short_id(draft.question_id, field="question_id")
        if not draft.question_id.startswith("qst_"):
            raise ValueError("question_id must be a 'qst_' id")
        if draft.owner_chat_id == 0:
            raise ValueError("owner_chat_id must not be 0")
        if not 1 <= len(draft.question) <= _QUESTION_MAX_CHARS:
            raise ValueError(f"question must be 1-{_QUESTION_MAX_CHARS} characters (3.7.4)")
        if draft.options is not None:
            if not _OPTIONS_MIN <= len(draft.options) <= _OPTIONS_MAX:
                raise ValueError(f"options must have {_OPTIONS_MIN}-{_OPTIONS_MAX} entries (3.7.4)")
            for option in draft.options:
                if not 1 <= len(option) <= _OPTION_MAX_CHARS:
                    raise ValueError(
                        f"each option must be 1-{_OPTION_MAX_CHARS} characters (3.7.4)"
                    )
        require_card(
            card_text=draft.card_text,
            card_sha256=draft.card_sha256,
            settings=self._settings,
        )
        ttl_seconds(draft.expires_at, now=self._database.now_epoch())

    async def _present_card(self, draft: QuestionDraft, record: QuestionRecord) -> CardReceipt:
        """Send the card for a question at most once, failing closed on delivery failure."""
        request = QuestionRequest(
            question_id=draft.question_id,
            owner_chat_id=draft.owner_chat_id,
            card_text=draft.card_text,
            card_sha256=draft.card_sha256,
            option_count=len(draft.options or ()),
            expires_at=draft.expires_at,
            origin=draft.origin,
        )
        try:
            receipt = await self._cards.present(request)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a broken transport must not look like a sent card
            _LOG.error("question card send raised: error_class=%s", type(exc).__name__)
            receipt = CardReceipt(
                ok=False, telegram_message_id=None, error_code="telegram_unavailable"
            )
        if not receipt.ok:
            await self._questions.mark_card_failed(
                draft.question_id, now=self._database.now_epoch()
            )
            return receipt
        if receipt.telegram_message_id is not None:
            await self._questions.attach_card(
                draft.question_id, telegram_message_id=receipt.telegram_message_id
            )
        return receipt

    async def _answer(self, record: QuestionRecord) -> Answer:
        """Build the answer for an answered, resolvable record and claim its delivery."""
        delivery = await self.claim_delivery(record.question_id)
        return self._build_answer(record, delivery)

    def _build_answer(self, record: QuestionRecord, delivery: DeliveryStatus) -> Answer:
        """Build the frozen ``Answer`` carrier from one answered row.

        ``text`` is ``""`` for a bare option tap (the frozen carrier has no optional
        text); ``choice_text`` is the option the owner actually saw, so a ``choice_index``
        can always be explained later.
        """
        answered_at = _instant(record.answered_at or record.terminal_at)
        if answered_at is None:  # pragma: no cover - answered rows always carry a time
            raise error_for("storage_corrupt")
        return Answer(
            text=record.answer_text or "",
            choice_index=record.answer_choice_index,
            choice_text=record.answer_choice_text,
            answered_at=answered_at,
            delivery=delivery,
        )

    def _expired_wake(self, record: QuestionRecord) -> Answer:
        """Build the wake-only ``Answer`` that releases a blocked wait on revocation (D-2).

        The frozen ``ResolutionLatch.resolve`` accepts only a ``Decision`` or an
        ``Answer`` (never ``None``), while the frozen ``QuestionPort.wait`` reports an
        expiry as ``None``. This carrier is therefore only a wake-up signal:
        :meth:`wait` discards the latch value and re-reads storage, so a revoked
        question returns ``None`` (the tool layer renders ``expired``) and no caller
        ever observes this as an owner answer. It carries no text, no choice and
        ``delivery: repeat`` so it can never claim a first delivery or an answer that
        was never given.
        """
        terminal_at = _instant(record.terminal_at)
        if terminal_at is None:  # pragma: no cover - expired rows always carry a time
            terminal_at = self._database.clock.now()
        return Answer(
            text="",
            choice_index=None,
            choice_text=None,
            answered_at=terminal_at,
            delivery=DeliveryStatus.repeat,
        )

    async def _audit_unknown(self, question_id: str) -> None:
        """Audit a read of an unknown/closed/expired-window question id."""
        await self._audit.write(
            event=QUESTION_REJECTED,
            origin=self._system_origin("mcp"),
            outcome=Outcome.rejected,
            error_code="unknown_question",
            question_id=question_id,
        )

    def _system_origin(self, module: str) -> Origin:
        """Origin for an event that did not come from one MCP tool call (§4.2.3).

        ``module`` is ``telegram`` for an answer, ``mcp`` for a read whose origin the
        frozen port does not carry (a wait), and ``main`` for a start-up action such as
        revocation. The correlation id is minted from the injected generator; it is never
        identity and never authorisation.
        """
        return Origin(
            module=module,
            corr_id=self._database.new_id(IdKind.CORRELATION),
            received_at=self._database.clock.now(),
        )


def _options_of(record: QuestionRecord) -> tuple[str, ...] | None:
    """Decode the stored ``options_json`` back into a tuple (``None`` when absent).

    The stored form is the canonical JSON of the ordered labels, written by the
    repository; a record whose JSON cannot be decoded is treated as "no options" rather
    than raising on a read path, because the record already answers that question.
    """
    if record.options_json is None:
        return None
    try:
        decoded = json.loads(record.options_json)
    except (TypeError, ValueError):  # pragma: no cover - storage writes canonical JSON
        return None
    if not isinstance(decoded, list):
        return None  # pragma: no cover - same
    return tuple(str(item) for item in decoded)
