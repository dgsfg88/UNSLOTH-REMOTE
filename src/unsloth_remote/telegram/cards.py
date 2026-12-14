"""Telegram approval/question card transport (task P7-3, implements ``CardSender``).

The security services own the record; this module owns only the Bot API call that
shows the card and the small in-memory map that lets callbacks edit or withdraw it.
The two invariants of the seam:

* :meth:`TelegramCardSender.present` transmits ``request.card_text`` **byte for
  byte**, with ``parse_mode=None`` and link previews disabled, so display equals the
  stored fingerprint (``docs/INTERFACES.md`` §3.6.3, TM-76);
* a delivery failure is returned as ``CardReceipt(ok=False, error_code=...)`` and
  never raised, while ``asyncio.CancelledError`` still propagates (§4.2.8).

``cancel`` is best effort: it removes the inline keyboard (or edits to a fixed
cancelled line when the client has no reply-markup edit) and never raises.

The ``card_text`` is never logged or persisted here. The bounded
:class:`CardTracker` holds only ids: ``record_id -> message_id`` for edits and
``message_id -> question_id`` for routing a free-text reply to its question.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Final, Protocol

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import ApprovalRequest, CardReceipt, QuestionRequest
from unsloth_remote.security.cards import CardSender

from .callbacks import approval_callback_data, question_callback_data

__all__ = [
    "CANCELLED_CARD_TEXT",
    "CARD_TRACKER_MAX_ENTRIES",
    "CardBot",
    "CardTracker",
    "TelegramCardSender",
    "approval_keyboard",
    "question_keyboard",
]

#: Bound on remembered record/message ids, so a long-running bot cannot grow the map.
CARD_TRACKER_MAX_ENTRIES: Final[int] = 512

#: Fixed text used when a card must be edited without its original body (the port
#: never stores or re-derives card text).
CANCELLED_CARD_TEXT: Final[str] = "This request was cancelled. Nothing was approved or answered."

_LOG: Final[ComponentLogger] = get_logger("telegram")


class CardBot(Protocol):
    """The slice of ``telegram.Bot`` the card transport needs."""

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = True,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> object:
        """Send one message with an optional inline keyboard."""
        ...

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> object:
        """Edit one message in place."""
        ...

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> object:
        """Edit only the inline keyboard of one message."""
        ...


class CardTracker:
    """Bounded id map between a card record and its Telegram message.

    Args:
        max_entries: hard bound; the oldest record is evicted first.

    Failure modes: none; no method performs I/O or raises.
    """

    __slots__ = ("_by_record", "_max_entries", "_questions_by_message")

    def __init__(self, max_entries: int = CARD_TRACKER_MAX_ENTRIES) -> None:
        """Create the tracker. Failure modes: none."""
        self._max_entries = max(1, int(max_entries))
        self._by_record: OrderedDict[str, int] = OrderedDict()
        self._questions_by_message: OrderedDict[int, str] = OrderedDict()

    def remember(self, record_id: str, message_id: int, *, question: bool) -> None:
        """Record ``record_id <-> message_id``; for question cards also the inverse.

        Failure modes: none.
        """
        self._by_record.pop(record_id, None)
        self._by_record[record_id] = message_id
        if question:
            self._questions_by_message[message_id] = record_id
            self._questions_by_message.move_to_end(message_id)
            while len(self._questions_by_message) > self._max_entries:
                _old_message, old_record = self._questions_by_message.popitem(last=False)
                current = self._by_record.get(old_record)
                if current == _old_message:
                    self._by_record.pop(old_record, None)
        while len(self._by_record) > self._max_entries:
            old_record, old_message = self._by_record.popitem(last=False)
            if self._questions_by_message.get(old_message) == old_record:
                self._questions_by_message.pop(old_message, None)

    def message_id_for(self, record_id: str) -> int | None:
        """Return the card message id for ``record_id``, or ``None``."""
        return self._by_record.get(record_id)

    def question_id_for_message(self, message_id: int) -> str | None:
        """Return the ``qst_`` id whose card has ``message_id``, or ``None``."""
        return self._questions_by_message.get(message_id)

    def forget(self, record_id: str) -> None:
        """Drop one record and its inverse mapping. Failure modes: none."""
        message_id = self._by_record.pop(record_id, None)
        if message_id is not None and self._questions_by_message.get(message_id) == record_id:
            self._questions_by_message.pop(message_id, None)

    def __len__(self) -> int:
        """Number of remembered records."""
        return len(self._by_record)


def approval_keyboard(approval_id: str) -> InlineKeyboardMarkup:
    """Build the Approve/Reject inline keyboard for one approval card."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Approve",
                    callback_data=approval_callback_data(approval_id, "approve"),
                ),
                InlineKeyboardButton(
                    "Reject",
                    callback_data=approval_callback_data(approval_id, "deny"),
                ),
            ]
        ]
    )


def question_keyboard(question_id: str, option_count: int) -> InlineKeyboardMarkup | None:
    """Build one inline button per question option, in order (``None`` for free text)."""
    if option_count <= 0:
        return None
    rows = [
        [
            InlineKeyboardButton(
                f"Option {index + 1}",
                callback_data=question_callback_data(question_id, index),
            )
        ]
        for index in range(option_count)
    ]
    return InlineKeyboardMarkup(rows)


class TelegramCardSender(CardSender):
    """``CardSender`` over the Bot API (``telegram/cards.py``, §3.18 / §4.2.3).

    Args:
        sender: the Bot API surface (``Application.bot`` or a test fake).
        owner_chat_id: the single configured owner chat; routing uses this value
            and never a request field (§3.12).
        max_entries: bound on remembered card message ids.
        logger: optional component logger.

    Failure modes: construction raises :class:`ValueError` for an unusable chat id
    or bound; :meth:`present` and :meth:`cancel` never raise for a delivery failure
    and propagate only :class:`asyncio.CancelledError`.
    """

    __slots__ = ("_log", "_owner_chat_id", "_sender", "_tracker")

    def __init__(
        self,
        sender: CardBot,
        *,
        owner_chat_id: int,
        max_entries: int = CARD_TRACKER_MAX_ENTRIES,
        logger: ComponentLogger | None = None,
    ) -> None:
        """Create the sender (see the class docstring). Failure modes: ``ValueError``."""
        if isinstance(owner_chat_id, bool) or not isinstance(owner_chat_id, int):
            raise ValueError("owner_chat_id must be a Telegram chat id")
        if owner_chat_id == 0:
            raise ValueError("owner_chat_id must not be 0")
        self._sender = sender
        self._owner_chat_id = owner_chat_id
        self._tracker = CardTracker(max_entries=max_entries)
        self._log = logger if logger is not None else _LOG

    @property
    def owner_chat_id(self) -> int:
        """The configured destination chat."""
        return self._owner_chat_id

    @property
    def tracker(self) -> CardTracker:
        """The bounded record/message id map (also satisfies ``CardLookup``)."""
        return self._tracker

    def question_id_for_message(self, message_id: int) -> str | None:
        """Return the ``qst_`` id whose card has ``message_id``, or ``None``."""
        return self._tracker.question_id_for_message(message_id)

    def message_id_for(self, record_id: str) -> int | None:
        """Return the card message id for a record, or ``None``."""
        return self._tracker.message_id_for(record_id)

    async def present(self, request: ApprovalRequest | QuestionRequest) -> CardReceipt:
        """Send one approval or question card, byte-for-byte, at most once.

        Args:
            request: the rendered card, its ids and origin.

        Returns:
            A :class:`~unsloth_remote.ports.CardReceipt`. Re-presenting a record this
            sender already sent returns the stored message id and sends nothing.

        Failure modes: never raises for a delivery failure; propagates
        :class:`asyncio.CancelledError`.
        """
        if isinstance(request, ApprovalRequest):
            record_id = request.approval_id
            is_question = False
            try:
                markup: InlineKeyboardMarkup | None = approval_keyboard(record_id)
            except ValueError as exc:
                self._log.error(
                    "telegram.card_keyboard_invalid",
                    record_id=record_id,
                    error_class=type(exc).__name__,
                    outcome="failed",
                )
                return CardReceipt(
                    ok=False, telegram_message_id=None, error_code="telegram_payload_invalid"
                )
        elif isinstance(request, QuestionRequest):
            record_id = request.question_id
            is_question = True
            try:
                markup = question_keyboard(record_id, request.option_count)
            except ValueError as exc:
                self._log.error(
                    "telegram.card_keyboard_invalid",
                    record_id=record_id,
                    error_class=type(exc).__name__,
                    outcome="failed",
                )
                return CardReceipt(
                    ok=False, telegram_message_id=None, error_code="telegram_payload_invalid"
                )
        else:  # pragma: no cover - the type union excludes it; defensive
            raise TypeError("request must be ApprovalRequest or QuestionRequest")

        existing = self._tracker.message_id_for(record_id)
        if existing is not None:
            return CardReceipt(ok=True, telegram_message_id=existing, error_code=None)

        if request.owner_chat_id != self._owner_chat_id:
            # Routing is configuration, never a request field (§3.12).
            self._log.warning(
                "telegram.card_chat_mismatch",
                record_id=record_id,
                card_kind="question" if is_question else "approval",
                outcome="rerouted",
            )
        try:
            message = await self._sender.send_message(
                chat_id=self._owner_chat_id,
                text=request.card_text,
                parse_mode=None,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a delivery failure is a receipt, not a raise
            code = _error_code(exc)
            self._log.warning(
                "telegram.card_send_failed",
                record_id=record_id,
                card_kind="question" if is_question else "approval",
                error_code=code,
                outcome="failed",
            )
            return CardReceipt(ok=False, telegram_message_id=None, error_code=code)

        message_id = _message_id_of(message)
        if message_id is not None:
            self._tracker.remember(record_id, message_id, question=is_question)
        else:  # pragma: no cover - a real Message always carries one
            self._log.warning(
                "telegram.card_send_no_message_id",
                record_id=record_id,
                card_kind="question" if is_question else "approval",
                outcome="failed",
            )
        self._log.info(
            "telegram.card_sent",
            record_id=record_id,
            card_kind="question" if is_question else "approval",
            telegram_message_id=message_id,
            outcome="ok",
        )
        return CardReceipt(ok=True, telegram_message_id=message_id, error_code=None)

    async def cancel(self, record_id: str, reason: str) -> None:
        """Best-effort withdrawal of a card (H-3): remove its buttons/update text.

        Args:
            record_id: the ``apr_``/``qst_`` id.
            reason: a short reason code (``token_rotated``).

        Returns:
            ``None``. Never raises for a failed edit; only
            :class:`asyncio.CancelledError` propagates.
        """
        message_id = self._tracker.message_id_for(record_id)
        if message_id is None:
            self._log.info(
                "telegram.card_cancel_skipped",
                record_id=record_id,
                reason=reason,
                outcome="ok",
            )
            return
        try:
            edit_markup = getattr(self._sender, "edit_message_reply_markup", None)
            if callable(edit_markup):
                await edit_markup(
                    chat_id=self._owner_chat_id,
                    message_id=message_id,
                    reply_markup=None,
                )
            else:
                await self._sender.edit_message_text(
                    chat_id=self._owner_chat_id,
                    message_id=message_id,
                    text=CANCELLED_CARD_TEXT,
                    parse_mode=None,
                    reply_markup=None,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - best effort, never raised
            self._log.warning(
                "telegram.card_cancel_failed",
                record_id=record_id,
                reason=reason,
                error_code=_error_code(exc),
                outcome="failed",
            )
        else:
            self._log.info(
                "telegram.card_cancelled",
                record_id=record_id,
                reason=reason,
                outcome="ok",
            )
        finally:
            self._tracker.forget(record_id)


def _message_id_of(message: object) -> int | None:
    """Return ``message_id`` from a sent-message object, when it has one."""
    value = getattr(message, "message_id", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _error_code(error: object) -> str:
    """Map a Bot API exception to a §4.4.2 code without reading its message."""
    from .bot import error_code_for  # noqa: PLC0415 - deliberate: avoids the import cycle

    return error_code_for(error)
