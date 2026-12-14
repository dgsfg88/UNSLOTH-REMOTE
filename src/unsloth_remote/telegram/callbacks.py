"""Inline button callbacks and free-text question replies (task P7-3).

The transport owns the *input* half of approvals and questions: validating the
opaque ``callback_data`` of a tapped button, enforcing ownership, calling the
storage-backed security services and updating the card in place. The services own
the record: single use, expiry, replay protection and audit. This module never
duplicates those rules; it only reports what the service returned.

Callback data (``docs/INTERFACES.md`` §4.2.6, SR-11) is short and server-validated::

    apr:<apr_id>:approve|deny
    qst:<qst_id>:<0-based choice index>

Nothing in ``callback_data`` is trusted as authority: the id is re-validated
against its frozen pattern, the tapping user must be the configured owner, and the
decision itself is the guarded ``UPDATE`` inside ``security``. Every callback query
is answered exactly once with a fixed sentence; raw exception text, tokens and
message bodies are never sent to the user or written to a log record.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from telegram import Update
from telegram.ext import ContextTypes

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import Answer, Decision

from .approval_ports import ApprovalDecider, CardLookup, QuestionAsker
from .commands import REFUSAL_TEXT, reply
from .messages import DEFAULT_CHUNK_CHARS, TELEGRAM_MAX_MESSAGE_CHARS
from .rate_limit import RateLimiter
from .registry import HandlerCallback

__all__ = [
    "ANSWER_RECORDED_TEXT",
    "ANSWER_TOO_LONG_TEXT",
    "APPROVAL_ALREADY_APPROVED_TOAST",
    "APPROVAL_ALREADY_DENIED_TOAST",
    "APPROVAL_ALREADY_EXPIRED_TOAST",
    "APPROVAL_APPROVED_TOAST",
    "APPROVAL_CLOSED_TOAST",
    "APPROVAL_DENIED_TOAST",
    "APPROVAL_EXPIRED_TOAST",
    "CALLBACK_DATA_MAX_BYTES",
    "CALLBACK_INVALID_TEXT",
    "CALLBACK_UNAVAILABLE_TEXT",
    "GENERIC_ERROR_TEXT",
    "MAX_ANSWER_CHARS",
    "OPTION_UNAVAILABLE_TOAST",
    "QUESTION_ALREADY_ANSWERED_TEXT",
    "QUESTION_ANSWERED_TOAST",
    "QUESTION_CLOSED_REPLY_TEXT",
    "QUESTION_CLOSED_TOAST",
    "QUESTION_ERROR_TEXT",
    "QUESTION_OPTIONS_ONLY_TEXT",
    "ParsedCallback",
    "answer_outcome_line",
    "approval_callback_data",
    "decision_outcome_line",
    "make_callback_handler",
    "make_question_reply_handler",
    "parse_callback_data",
    "question_callback_data",
    "sanitize_answer_text",
]

#: The Bot API limit for ``callback_data`` (1-64 **bytes**). Our data is 26-32 bytes.
CALLBACK_DATA_MAX_BYTES: Final[int] = 64

#: Maximum stored free-text answer length (§3.10, M-10).
MAX_ANSWER_CHARS: Final[int] = 4000

#: ``callback_data`` shapes. The record id is the full ``apr_``/``qst_`` id, whose
#: frozen pattern is ``<prefix>`` + 16 lowercase hex.
_APPROVAL_DATA_RE: Final[re.Pattern[str]] = re.compile(r"^apr:(apr_[0-9a-f]{16}):(approve|deny)$")
_QUESTION_DATA_RE: Final[re.Pattern[str]] = re.compile(r"^qst:(qst_[0-9a-f]{16}):([0-9])$")
_APPROVAL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^apr_[0-9a-f]{16}$")
_QUESTION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^qst_[0-9a-f]{16}$")

#: Fixed toast texts (callback answer) and replies. None of them carries a body,
#: an exception message, a token or an id the user did not already supply.
CALLBACK_INVALID_TEXT: Final[str] = "This button is not valid."
CALLBACK_UNAVAILABLE_TEXT: Final[str] = "This action is not available right now."
GENERIC_ERROR_TEXT: Final[str] = "Something went wrong. Please try again."
APPROVAL_APPROVED_TOAST: Final[str] = "Approved."
APPROVAL_DENIED_TOAST: Final[str] = "Rejected."
APPROVAL_EXPIRED_TOAST: Final[str] = "This approval expired or was cancelled; nothing was approved."
APPROVAL_ALREADY_APPROVED_TOAST: Final[str] = "Already approved."
APPROVAL_ALREADY_DENIED_TOAST: Final[str] = "Already rejected."
APPROVAL_ALREADY_EXPIRED_TOAST: Final[str] = "This approval was already resolved."
APPROVAL_CLOSED_TOAST: Final[str] = "This approval is unknown or no longer available."
QUESTION_ANSWERED_TOAST: Final[str] = "Answer recorded."
QUESTION_ALREADY_ANSWERED_TOAST: Final[str] = "Already answered."
QUESTION_CLOSED_TOAST: Final[str] = "This question is no longer open."
OPTION_UNAVAILABLE_TOAST: Final[str] = "That option is not available."
QUESTION_CLOSED_REPLY_TEXT: Final[str] = "This question is no longer open."
QUESTION_OPTIONS_ONLY_TEXT: Final[str] = "This question only accepts one of its options."
QUESTION_ALREADY_ANSWERED_TEXT: Final[str] = "This question was already answered; nothing changed."
ANSWER_RECORDED_TEXT: Final[str] = "Answer recorded."
ANSWER_TOO_LONG_TEXT: Final[str] = "That answer is too long; keep it to 4000 characters or fewer."
QUESTION_ERROR_TEXT: Final[str] = (
    "The answer could not be recorded right now. Try again in a moment."
)

#: Appended to the original card text when a card is edited to its outcome.
_OUTCOME_MARKER: Final[str] = "\n\nOutcome: "
_OTHER_RESOLVED_TEXT: Final[str] = "This request is no longer available."

_LOG: Final[ComponentLogger] = get_logger("telegram")

AnswerFn = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ParsedCallback:
    """One validated callback payload from an inline button.

    Attributes:
        kind: ``"approval"`` or ``"question"``.
        record_id: the validated ``apr_`` or ``qst_`` id.
        decision: ``"approved"``/``"denied"`` for an approval callback, else ``None``.
        choice_index: the 0-based option index for a question callback, else ``None``.
    """

    kind: str
    record_id: str
    decision: str | None = None
    choice_index: int | None = None


def approval_callback_data(approval_id: str, action: str) -> str:
    """Build the callback data for one approval button.

    Args:
        approval_id: ``apr_`` + 16 hex.
        action: ``"approve"`` or ``"deny"``.

    Returns:
        ``apr:<approval_id>:<action>``.

    Failure modes: :class:`ValueError` for a malformed id or action (programming
    error; a malformed card must never be sent).
    """
    if _APPROVAL_ID_RE.fullmatch(approval_id) is None:
        raise ValueError("approval_id must be 'apr_' + 16 lowercase hex")
    if action not in ("approve", "deny"):
        raise ValueError("action must be 'approve' or 'deny'")
    data = f"apr:{approval_id}:{action}"
    if len(data.encode("utf-8")) > CALLBACK_DATA_MAX_BYTES:
        raise ValueError(f"callback_data exceeds {CALLBACK_DATA_MAX_BYTES} bytes")
    return data


def question_callback_data(question_id: str, choice_index: int) -> str:
    """Build the callback data for one question-option button.

    Args:
        question_id: ``qst_`` + 16 hex.
        choice_index: 0-based option index (0-9; the schema allows at most ten options).

    Returns:
        ``qst:<question_id>:<choice_index>``.

    Failure modes: :class:`ValueError` for a malformed id or an out-of-range index
    (programming error).
    """
    if _QUESTION_ID_RE.fullmatch(question_id) is None:
        raise ValueError("question_id must be 'qst_' + 16 lowercase hex")
    if isinstance(choice_index, bool) or not isinstance(choice_index, int):
        raise ValueError("choice_index must be an integer")
    if not 0 <= choice_index <= 9:
        raise ValueError("choice_index must be 0..9")
    data = f"qst:{question_id}:{choice_index}"
    if len(data.encode("utf-8")) > CALLBACK_DATA_MAX_BYTES:
        raise ValueError(f"callback_data exceeds {CALLBACK_DATA_MAX_BYTES} bytes")
    return data


def parse_callback_data(data: object) -> ParsedCallback | None:
    """Parse and validate one ``callback_data`` string.

    Args:
        data: the untrusted ``CallbackQuery.data`` value.

    Returns:
        A :class:`ParsedCallback`, or ``None`` for anything that is not one of the
        two frozen shapes. A foreign or malformed id never reaches a service.
    """
    if not isinstance(data, str) or not data:
        return None
    if len(data.encode("utf-8", errors="ignore")) > CALLBACK_DATA_MAX_BYTES:
        return None
    approval = _APPROVAL_DATA_RE.fullmatch(data)
    if approval is not None:
        action = approval.group(2)
        return ParsedCallback(
            kind="approval",
            record_id=approval.group(1),
            decision="approved" if action == "approve" else "denied",
        )
    question = _QUESTION_DATA_RE.fullmatch(data)
    if question is not None:
        return ParsedCallback(
            kind="question",
            record_id=question.group(1),
            choice_index=int(question.group(2)),
        )
    return None


def sanitize_answer_text(text: str) -> str:
    """Sanitise one free-text Telegram answer before it reaches the service.

    Applies the same minimal pre-send discipline the gateway uses for outbound text:
    NFC normalisation, control-character stripping (``\\n`` and ``\\t`` kept),
    removal of the MCP UI sentinel lines and edge whitespace. It never mutates the
    length cap: the caller refuses an over-long answer with a fixed reply rather
    than truncating it silently (M-10).

    Args:
        text: the raw ``Message.text``.

    Returns:
        The cleaned answer, possibly empty.

    Failure modes: none.
    """
    normalized = unicodedata.normalize("NFC", text)
    cleaned = normalized.replace("\r\n", "\n").replace("\r", "\n")
    kept = "".join(
        ch for ch in cleaned if ch in "\n\t" or not unicodedata.category(ch).startswith("C")
    )
    lines = [
        line for line in kept.split("\n") if not line.startswith(("__MCP_UI__:", "__MCP_IMAGES__"))
    ]
    return "\n".join(lines).strip()


def decision_outcome_line(decision: Decision) -> str:
    """Render the plain-text outcome line for an approval card edit."""
    state = _value(decision.state)
    stamp = _stamp(decision.decided_at)
    if state == "approved":
        return f"Approved at {stamp}."
    if state == "denied":
        return f"Rejected at {stamp}."
    return "Expired or cancelled; nothing was approved."


def answer_outcome_line(answer: Answer) -> str:
    """Render the plain-text outcome line for a question card edit.

    The answer text is shown back to the owner (the card is their private message);
    it is capped for the edit so the message stays inside the Bot API limit, but it
    is never logged.
    """
    stamp = _stamp(answer.answered_at)
    if answer.choice_text:
        shown = answer.choice_text
    elif answer.text:
        shown = answer.text if len(answer.text) <= 200 else answer.text[:199] + "\u2026"
    else:
        shown = ""
    if shown:
        return f"Answer recorded: {shown} at {stamp}."
    return f"Answer recorded at {stamp}."


# --------------------------------------------------------------------------- #
# Inline callback handler
# --------------------------------------------------------------------------- #


def make_callback_handler(
    *,
    approvals: ApprovalDecider | None = None,
    questions: QuestionAsker | None = None,
    owner_user_id: int | None = None,
    logger: ComponentLogger | None = None,
) -> HandlerCallback:
    """Build the ``CallbackQueryHandler`` callback for approval/question cards.

    Args:
        approvals: the approval service, or ``None`` when approvals are not wired.
        questions: the question service, or ``None`` when questions are not wired.
        owner_user_id: ``telegram.owner_user_id``; only this user may decide/answer.
            ``None`` refuses every callback (fail closed).
        logger: optional component logger for tests.

    Returns:
        A ``python-telegram-bot`` handler callback. Every callback query is answered
        exactly once; failures become fixed sentences, never raw exceptions.
    """
    log = logger if logger is not None else _LOG

    async def _handle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = getattr(update, "callback_query", None)
        if query is None:
            return
        callback_id = getattr(query, "id", None)
        callback_id = callback_id if isinstance(callback_id, str) else ""
        answered = False

        async def answer(text: str) -> None:
            nonlocal answered
            if answered:
                return
            answered = True
            await _answer_callback(context, callback_id, text, log)

        user = getattr(query, "from_user", None)
        if user is None:
            user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if not _is_positive_int(user_id):
            log.warning(
                "telegram.callback_rejected",
                reason_code="missing_identity",
                outcome="rejected",
            )
            await answer(REFUSAL_TEXT)
            return
        if owner_user_id is None or user_id != owner_user_id:
            log.warning(
                "telegram.callback_rejected",
                reason_code="forbidden_actor",
                user_id=user_id,
                outcome="rejected",
            )
            await answer(REFUSAL_TEXT)
            return
        parsed = parse_callback_data(getattr(query, "data", None))
        if parsed is None:
            log.warning(
                "telegram.callback_rejected",
                reason_code="invalid_callback",
                user_id=user_id,
                outcome="rejected",
            )
            await answer(CALLBACK_INVALID_TEXT)
            return
        if parsed.kind == "approval":
            await _handle_approval(
                query=query,
                context=context,
                parsed=parsed,
                user_id=user_id,
                approvals=approvals,
                answer=answer,
                log=log,
            )
        else:
            await _handle_question(
                query=query,
                context=context,
                parsed=parsed,
                user_id=user_id,
                questions=questions,
                answer=answer,
                log=log,
            )

    return _handle


async def _handle_approval(
    *,
    query: object,
    context: ContextTypes.DEFAULT_TYPE,
    parsed: ParsedCallback,
    user_id: int,
    approvals: ApprovalDecider | None,
    answer: AnswerFn,
    log: ComponentLogger,
) -> None:
    """Apply one approval callback and edit the card to its outcome."""
    if approvals is None:
        log.warning(
            "telegram.callback_rejected",
            reason_code="approvals_unavailable",
            approval_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(CALLBACK_UNAVAILABLE_TEXT)
        return
    decision = parsed.decision
    if decision not in ("approved", "denied"):
        log.warning(
            "telegram.callback_rejected",
            reason_code="invalid_callback",
            approval_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(CALLBACK_INVALID_TEXT)
        return
    try:
        decided = await approvals.decide(parsed.record_id, decision=decision, decided_by=user_id)
    except asyncio.CancelledError:
        raise
    except UnslothRemoteError as exc:
        await _approval_failure(
            query=query,
            context=context,
            parsed=parsed,
            user_id=user_id,
            code=_code_of(exc),
            answer=answer,
            log=log,
        )
        return
    except Exception as exc:  # noqa: BLE001 - a handler must not leak an exception
        log.warning(
            "telegram.callback_failed",
            kind="approval",
            approval_id=parsed.record_id,
            user_id=user_id,
            error_class=type(exc).__name__,
            outcome="failed",
        )
        await answer(GENERIC_ERROR_TEXT)
        return

    state = _value(decided.state)
    delivery = _value(decided.delivery)
    if state == "approved":
        toast = APPROVAL_APPROVED_TOAST if delivery == "first" else APPROVAL_ALREADY_APPROVED_TOAST
    elif state == "denied":
        toast = APPROVAL_DENIED_TOAST if delivery == "first" else APPROVAL_ALREADY_DENIED_TOAST
    else:
        toast = APPROVAL_EXPIRED_TOAST if delivery == "first" else APPROVAL_ALREADY_EXPIRED_TOAST
    log.info(
        "telegram.callback_decided",
        kind="approval",
        approval_id=parsed.record_id,
        decision=state,
        delivery=delivery,
        decided_by=user_id,
        outcome="ok",
    )
    await answer(toast)
    await _edit_card(
        context=context,
        query=query,
        outcome_line=decision_outcome_line(decided),
        record_id=parsed.record_id,
        log=log,
    )


async def _approval_failure(
    *,
    query: object,
    context: ContextTypes.DEFAULT_TYPE,
    parsed: ParsedCallback,
    user_id: int,
    code: str,
    answer: AnswerFn,
    log: ComponentLogger,
) -> None:
    """Turn one approval service error into a fixed toast (and a closed card)."""
    log.warning(
        "telegram.callback_failed",
        kind="approval",
        approval_id=parsed.record_id,
        user_id=user_id,
        error_code=code,
        outcome="rejected" if code in ("unknown_approval", "forbidden_actor") else "failed",
    )
    if code == "forbidden_actor":
        await answer(REFUSAL_TEXT)
        return
    if code == "unknown_approval":
        await answer(APPROVAL_CLOSED_TOAST)
        await _edit_card(
            context=context,
            query=query,
            outcome_line=_OTHER_RESOLVED_TEXT,
            record_id=parsed.record_id,
            log=log,
        )
        return
    await answer(GENERIC_ERROR_TEXT)


async def _handle_question(
    *,
    query: object,
    context: ContextTypes.DEFAULT_TYPE,
    parsed: ParsedCallback,
    user_id: int,
    questions: QuestionAsker | None,
    answer: AnswerFn,
    log: ComponentLogger,
) -> None:
    """Apply one question-option callback and edit the card to its outcome."""
    if questions is None:
        log.warning(
            "telegram.callback_rejected",
            reason_code="questions_unavailable",
            question_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(CALLBACK_UNAVAILABLE_TEXT)
        return
    index = parsed.choice_index
    if index is None:
        log.warning(
            "telegram.callback_rejected",
            reason_code="invalid_callback",
            question_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(CALLBACK_INVALID_TEXT)
        return
    try:
        record = await questions.get(parsed.record_id)
    except asyncio.CancelledError:
        raise
    except UnslothRemoteError as exc:
        await _question_failure(
            query=query,
            context=context,
            question_id=parsed.record_id,
            user_id=user_id,
            code=_code_of(exc),
            answer=answer,
            log=log,
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "telegram.callback_failed",
            kind="question",
            question_id=parsed.record_id,
            user_id=user_id,
            error_class=type(exc).__name__,
            outcome="failed",
        )
        await answer(GENERIC_ERROR_TEXT)
        return
    if record is None:
        log.warning(
            "telegram.callback_rejected",
            reason_code="unknown_question",
            question_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(QUESTION_CLOSED_TOAST)
        await _edit_card(
            context=context,
            query=query,
            outcome_line=_OTHER_RESOLVED_TEXT,
            record_id=parsed.record_id,
            log=log,
        )
        return
    options = _decode_options(record.options_json)
    if options is None or not 0 <= index < len(options):
        log.warning(
            "telegram.callback_rejected",
            reason_code="option_unavailable",
            question_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(OPTION_UNAVAILABLE_TOAST)
        return
    choice_text = options[index]
    try:
        answered_carrier = await questions.answer(
            parsed.record_id,
            text=None,
            choice_index=index,
            choice_text=choice_text,
            decided_by=user_id,
        )
    except asyncio.CancelledError:
        raise
    except UnslothRemoteError as exc:
        await _question_failure(
            query=query,
            context=context,
            question_id=parsed.record_id,
            user_id=user_id,
            code=_code_of(exc),
            answer=answer,
            log=log,
        )
        return
    except ValueError as exc:
        log.warning(
            "telegram.callback_failed",
            kind="question",
            question_id=parsed.record_id,
            user_id=user_id,
            error_class=type(exc).__name__,
            outcome="failed",
        )
        await answer(GENERIC_ERROR_TEXT)
        return
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "telegram.callback_failed",
            kind="question",
            question_id=parsed.record_id,
            user_id=user_id,
            error_class=type(exc).__name__,
            outcome="failed",
        )
        await answer(GENERIC_ERROR_TEXT)
        return
    if answered_carrier is None:
        log.info(
            "telegram.callback_question_closed",
            question_id=parsed.record_id,
            user_id=user_id,
            outcome="rejected",
        )
        await answer(QUESTION_CLOSED_TOAST)
        await _edit_card(
            context=context,
            query=query,
            outcome_line="Expired or cancelled; no answer was recorded.",
            record_id=parsed.record_id,
            log=log,
        )
        return
    delivery = _value(answered_carrier.delivery)
    toast = QUESTION_ANSWERED_TOAST if delivery == "first" else QUESTION_ALREADY_ANSWERED_TOAST
    log.info(
        "telegram.callback_answered",
        kind="question",
        question_id=parsed.record_id,
        choice_index=index,
        delivery=delivery,
        decided_by=user_id,
        outcome="ok",
    )
    await answer(toast)
    await _edit_card(
        context=context,
        query=query,
        outcome_line=answer_outcome_line(answered_carrier),
        record_id=parsed.record_id,
        log=log,
    )


async def _question_failure(
    *,
    query: object,
    context: ContextTypes.DEFAULT_TYPE,
    question_id: str,
    user_id: int,
    code: str,
    answer: AnswerFn,
    log: ComponentLogger,
) -> None:
    """Turn one question service error into a fixed toast."""
    log.warning(
        "telegram.callback_failed",
        kind="question",
        question_id=question_id,
        user_id=user_id,
        error_code=code,
        outcome="rejected" if code in ("unknown_question", "forbidden_actor") else "failed",
    )
    if code == "forbidden_actor":
        await answer(REFUSAL_TEXT)
        return
    if code == "unknown_question":
        await answer(QUESTION_CLOSED_TOAST)
        await _edit_card(
            context=context,
            query=query,
            outcome_line=_OTHER_RESOLVED_TEXT,
            record_id=question_id,
            log=log,
        )
        return
    await answer(GENERIC_ERROR_TEXT)


# --------------------------------------------------------------------------- #
# Free-text reply handler
# --------------------------------------------------------------------------- #


def make_question_reply_handler(
    questions: QuestionAsker,
    *,
    owner_user_id: int | None,
    card_lookup: CardLookup,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
    logger: ComponentLogger | None = None,
) -> HandlerCallback:
    """Build the reply-to-card handler for free-text question answers.

    Args:
        questions: the question service.
        owner_user_id: only the configured owner may answer.
        card_lookup: maps the replied-to message id to its ``qst_`` id (the
            :class:`~unsloth_remote.telegram.cards.TelegramCardSender`).
        limit: characters per reply message (P3-5 chunking).
        limiter: the transport's per-chat bucket.
        logger: optional component logger for tests.

    Returns:
        A handler callback. A message that is not a reply to a tracked question card
        is ignored silently; a reply from a non-owner gets the fixed refusal.
    """
    log = logger if logger is not None else _LOG

    async def _handle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = getattr(update, "message", None)
        if message is None:
            message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = _message_chat_id(message)
        user = getattr(update, "effective_user", None)
        if user is None:
            user = getattr(message, "from_user", None)
        user_id = getattr(user, "id", None)
        if owner_user_id is None or not _is_positive_int(user_id) or user_id != owner_user_id:
            if _is_positive_int(user_id):
                log.warning(
                    "telegram.question_reply_rejected",
                    reason_code="forbidden_actor",
                    user_id=user_id,
                    outcome="rejected",
                )
            await reply(context, chat_id, REFUSAL_TEXT, limit=limit, limiter=limiter)
            return
        reply_to = getattr(message, "reply_to_message", None)
        target_id = getattr(reply_to, "message_id", None)
        if not isinstance(target_id, int) or isinstance(target_id, bool) or target_id <= 0:
            return
        question_id = card_lookup.question_id_for_message(target_id)
        if question_id is None:
            return
        raw_text = getattr(message, "text", None)
        if not isinstance(raw_text, str) or not raw_text.strip():
            return
        clean = sanitize_answer_text(raw_text)
        if not clean:
            return
        if len(clean) > MAX_ANSWER_CHARS:
            log.warning(
                "telegram.question_reply_rejected",
                reason_code="answer_too_long",
                question_id=question_id,
                user_id=user_id,
                outcome="rejected",
            )
            await reply(context, chat_id, ANSWER_TOO_LONG_TEXT, limit=limit, limiter=limiter)
            return
        try:
            record = await questions.get(question_id)
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            await _reply_failure(
                context=context,
                chat_id=chat_id,
                question_id=question_id,
                user_id=user_id,
                code=_code_of(exc),
                limit=limit,
                limiter=limiter,
                log=log,
            )
            return
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "telegram.question_reply_failed",
                question_id=question_id,
                user_id=user_id,
                error_class=type(exc).__name__,
                outcome="failed",
            )
            await reply(context, chat_id, QUESTION_ERROR_TEXT, limit=limit, limiter=limiter)
            return
        if record is None:
            log.info(
                "telegram.question_reply_rejected",
                reason_code="unknown_question",
                question_id=question_id,
                user_id=user_id,
                outcome="rejected",
            )
            await reply(context, chat_id, QUESTION_CLOSED_REPLY_TEXT, limit=limit, limiter=limiter)
            return
        if not record.allow_free_text:
            log.info(
                "telegram.question_reply_rejected",
                reason_code="free_text_not_allowed",
                question_id=question_id,
                user_id=user_id,
                outcome="rejected",
            )
            await reply(context, chat_id, QUESTION_OPTIONS_ONLY_TEXT, limit=limit, limiter=limiter)
            return
        try:
            answered = await questions.answer(
                question_id,
                text=clean,
                choice_index=None,
                choice_text=None,
                decided_by=user_id,
            )
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            await _reply_failure(
                context=context,
                chat_id=chat_id,
                question_id=question_id,
                user_id=user_id,
                code=_code_of(exc),
                limit=limit,
                limiter=limiter,
                log=log,
            )
            return
        except ValueError as exc:
            log.warning(
                "telegram.question_reply_failed",
                question_id=question_id,
                user_id=user_id,
                error_class=type(exc).__name__,
                outcome="failed",
            )
            await reply(context, chat_id, QUESTION_ERROR_TEXT, limit=limit, limiter=limiter)
            return
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "telegram.question_reply_failed",
                question_id=question_id,
                user_id=user_id,
                error_class=type(exc).__name__,
                outcome="failed",
            )
            await reply(context, chat_id, QUESTION_ERROR_TEXT, limit=limit, limiter=limiter)
            return
        if answered is None:
            log.info(
                "telegram.question_reply_closed",
                question_id=question_id,
                user_id=user_id,
                outcome="rejected",
            )
            await reply(context, chat_id, QUESTION_CLOSED_REPLY_TEXT, limit=limit, limiter=limiter)
            return
        delivery = _value(answered.delivery)
        text = ANSWER_RECORDED_TEXT if delivery == "first" else QUESTION_ALREADY_ANSWERED_TEXT
        log.info(
            "telegram.question_reply_answered",
            question_id=question_id,
            delivery=delivery,
            decided_by=user_id,
            outcome="ok",
        )
        await reply(context, chat_id, text, limit=limit, limiter=limiter)

    return _handle


async def _reply_failure(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int | None,
    question_id: str,
    user_id: int,
    code: str,
    limit: int,
    limiter: RateLimiter | None,
    log: ComponentLogger,
) -> None:
    """Turn one question service error into a fixed reply."""
    log.warning(
        "telegram.question_reply_failed",
        question_id=question_id,
        user_id=user_id,
        error_code=code,
        outcome="rejected" if code in ("unknown_question", "forbidden_actor") else "failed",
    )
    if code == "forbidden_actor":
        text = REFUSAL_TEXT
    elif code == "unknown_question":
        text = QUESTION_CLOSED_REPLY_TEXT
    else:
        text = QUESTION_ERROR_TEXT
    await reply(context, chat_id, text, limit=limit, limiter=limiter)


# --------------------------------------------------------------------------- #
# Card editing and delivery helpers
# --------------------------------------------------------------------------- #


async def _answer_callback(
    context: ContextTypes.DEFAULT_TYPE,
    callback_id: str,
    text: str,
    log: ComponentLogger,
) -> None:
    """Answer one callback query exactly once (best effort, never raises)."""
    if not callback_id:
        return
    try:
        await context.bot.answer_callback_query(callback_query_id=callback_id, text=text)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - an answer failure cannot undo a decision
        log.warning(
            "telegram.callback_answer_failed",
            error_code=_code_of(exc),
            outcome="failed",
        )


async def _edit_card(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: object,
    outcome_line: str,
    record_id: str,
    log: ComponentLogger,
) -> None:
    """Edit the card in place to show the outcome and drop the inline keyboard."""
    message = getattr(query, "message", None)
    if message is None:
        return
    chat_id = _message_chat_id(message)
    message_id = getattr(message, "message_id", None)
    if chat_id is None or not _is_positive_int(message_id):
        return
    base_text = getattr(message, "text", None)
    text = _compose_outcome_text(
        base_text if isinstance(base_text, str) else None, outcome_line, record_id
    )
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=None,
            reply_markup=None,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed edit is logged, never surfaced
        log.warning(
            "telegram.card_edit_failed",
            record_id=record_id,
            error_code=_code_of(exc),
            outcome="failed",
        )


def _compose_outcome_text(base_text: str | None, outcome_line: str, record_id: str) -> str:
    """Append the outcome line to the card text, replacing an earlier one."""
    base = base_text if base_text else f"Request {record_id}"
    cut = base.find(_OUTCOME_MARKER)
    if cut != -1:
        base = base[:cut]
    candidate = base + _OUTCOME_MARKER + outcome_line
    if len(candidate) <= TELEGRAM_MAX_MESSAGE_CHARS:
        return candidate
    fallback = f"Request {record_id}{_OUTCOME_MARKER}{outcome_line}"
    if len(fallback) <= TELEGRAM_MAX_MESSAGE_CHARS:
        return fallback
    return fallback[:TELEGRAM_MAX_MESSAGE_CHARS]


def _decode_options(options_json: str | None) -> tuple[str, ...] | None:
    """Decode the stored canonical JSON option list, or return ``None``."""
    if options_json is None:
        return None
    try:
        decoded = json.loads(options_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, list):
        return None
    return tuple(str(item) for item in decoded)


def _message_chat_id(message: object) -> int | None:
    """Return the chat id of a message-like object, tolerating both shapes."""
    value = getattr(message, "chat_id", None)
    if _is_positive_int(value):
        return value
    chat = getattr(message, "chat", None)
    value = getattr(chat, "id", None)
    return value if _is_positive_int(value) else None


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _value(enum_like: object) -> str:
    """Return the string value of a ``StrEnum`` or plain string."""
    value = getattr(enum_like, "value", enum_like)
    return str(value)


def _stamp(moment: datetime) -> str:
    """Render an instant as UTC ISO-8601 with a ``Z`` suffix."""
    if moment.tzinfo is None:
        rendered = moment.replace(tzinfo=UTC).isoformat(timespec="seconds")
    else:
        rendered = moment.astimezone(UTC).isoformat(timespec="seconds")
    return rendered.replace("+00:00", "Z")


def _code_of(error: object) -> str:
    """Map an exception to a §4.4.2 code without reading its message."""
    from .bot import error_code_for  # noqa: PLC0415 - deliberate: avoids import cycle

    return error_code_for(error)
