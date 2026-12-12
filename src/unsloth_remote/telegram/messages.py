"""Chunking and rate-limited plain-text delivery (tasks P3-5, P7-1).

Every outbound message of this transport passes through :func:`deliver` (or its
boolean wrapper :func:`deliver_text`), which owns the three delivery rules that must
not be duplicated per handler:

1. **Chunking** (:func:`chunk_text`) — a body longer than ``limit`` becomes
   several messages, each at most ``limit`` characters, cut on a paragraph, then a
   newline, then a sentence, then a word boundary, and only then hard-cut. Order
   is preserved, whitespace at a cut is consumed rather than duplicated, a single
   short message is returned unchanged, and a UTF-16 surrogate pair is never split
   across two messages.
2. **Rate limiting** (:class:`~.rate_limit.RateLimiter`) — one token per message
   from the per-chat bucket; a refusal reports ``telegram_rate_limited`` instead of
   sending the body, adds one fixed sentence for a waiting human when the caller
   asks for notices, and never sleeps.
3. **``RetryAfter``** — Telegram's flood control is honoured **once** with a
   bounded wait (:data:`RETRY_AFTER_MAX_WAIT_S`): a short server-provided delay is
   slept and the send retried exactly once; a delay longer than the bound is not
   waited for at all. Either way the second failure reports
   ``telegram_rate_limited`` and stops, so a handler can never be parked for an
   unbounded time.

:func:`deliver` returns a :class:`DeliveryResult` — a value with the outcome, the
last message id and the §4.4.2 code — because the notification port
(:mod:`.notifier`, P7-1) has to fill a ``NotifyReceipt`` from the same three rules
rather than re-implement them. The result carries no text.

The Bot API limit
-----------------

``sendMessage`` documents ``text`` as "1-4096 characters after entities parsing"
(https://core.telegram.org/bots/api#sendmessage, fetched 2026-12-12 for the Bot API
version this project targets; ``docs/INTERFACES.md`` still records it as ``O-8`` —
documented by Telegram, not observed by us in a live test).
:data:`TELEGRAM_MAX_MESSAGE_CHARS` is that ceiling as a hard guard, and
``telegram.message_chunk_chars`` (default 4000, validated 100-4000) is the
configurable value actually used, which leaves headroom for entity expansion.
``disable_web_page_preview`` is on and ``parse_mode`` is always ``None``
(§4.8.7 L-4), so nothing in a message can break the renderer and there is no
markup to fall back from.

Nothing here implements Studio, media, approvals or notification policy: it is a
transport primitive that other modules call. No message content, no chat id, no
token and no exception text is ever logged — a failure logs the event name, the
§4.4.2 code and at most the wait it was asked for.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Final, Protocol

from telegram.error import RetryAfter

from unsloth_remote.monitoring.logging import ComponentLogger, get_logger

from .rate_limit import RateLimiter

__all__ = [
    "DEFAULT_CHUNK_CHARS",
    "FLOODED_TEXT",
    "RETRY_AFTER_MAX_WAIT_S",
    "TELEGRAM_MAX_MESSAGE_CHARS",
    "THROTTLED_TEXT",
    "DeliveryResult",
    "MessageSender",
    "SleepFn",
    "chunk_text",
    "deliver",
    "deliver_text",
    "retry_after_seconds",
]

#: A bounded wait function (defaults to :func:`asyncio.sleep`); injected by tests.
SleepFn = Callable[[float], Awaitable[None]]

#: ``sendMessage.text`` ceiling documented by the Bot API (``O-8``). A wiring-time
#: hard guard: ``telegram.message_chunk_chars`` is validated far below it.
TELEGRAM_MAX_MESSAGE_CHARS: Final[int] = 4096

#: Characters per message when the caller passes no explicit limit. Matches the
#: ``telegram.message_chunk_chars`` default; the transport passes the configured
#: value instead.
DEFAULT_CHUNK_CHARS: Final[int] = 4000

#: Longest ``RetryAfter`` we are willing to wait out inside a handler. Telegram's
#: flood waits are commonly 1-60 s and its polling loop caps its own backoff at
#: 30 s; waiting a whole minute inside one command would stall the single-owner
#: bot, so anything above this bound is surfaced instead of slept.
RETRY_AFTER_MAX_WAIT_S: Final[float] = 5.0

#: One fixed sentence when our own bucket refuses a send. Short, actionable, no id,
#: no message text, no retry instructions that could loop (§4.4.2 style).
THROTTLED_TEXT: Final[str] = "Too many messages right now. Please wait a moment and try again."

#: One fixed sentence when Telegram's own flood control refused the retry.
FLOODED_TEXT: Final[str] = "Telegram asked the bot to slow down. Please try again in a moment."

_PARAGRAPH: Final[str] = "\n\n"
_SEPARATORS: Final[str] = " \t\n\r"

#: A sentence terminator followed by whitespace: the third boundary class, after
#: paragraph and newline. ``…`` is included because it ends sentences in prose.
_SENTENCE_END_RE: Final[re.Pattern[str]] = re.compile(r"[.!?\u2026](?=\s)")

_LOG: Final[ComponentLogger] = get_logger("telegram")


class MessageSender(Protocol):
    """The single Bot API method this module needs.

    Structural so a test can pass a recording fake, and satisfied by
    :class:`telegram.Bot` (keyword arguments only).
    """

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = True,
    ) -> object:
        """Send one plain-text message and return the sent message."""
        ...


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """What one :func:`deliver` call achieved, as a value rather than an exception.

    Args:
        delivered: every piece was accepted by Telegram.
        message_id: ``message_id`` of the last accepted piece (the message a receipt
            should reference), or ``None`` when nothing was delivered or the sender
            returned an object without one.
        error_code: the §4.4.2 code of the first failure
            (``telegram_rate_limited``, ``telegram_unavailable``,
            ``telegram_rejected``, ``telegram_payload_invalid``,
            ``telegram_conflict``, ``internal``), or ``None`` on success. A local
            bucket refusal is reported as ``telegram_rate_limited`` with
            ``retry_after_s`` filled in.
        retry_after_s: whole seconds a caller should wait before retrying, when the
            transport gave one. ``None`` otherwise.

    The type is how :class:`~unsloth_remote.telegram.notifier.TelegramNotificationPort`
    fills a ``NotifyReceipt`` without re-implementing chunking, the bucket or the
    ``RetryAfter`` rule. It deliberately carries no text.

    Frozen and truthy when delivered, so ``if not await deliver(...)`` reads as before.
    """

    delivered: bool
    message_id: int | None = None
    error_code: str | None = None
    retry_after_s: int | None = None

    def __bool__(self) -> bool:
        """Report delivery, so a caller may treat the result as a boolean."""
        return self.delivered


def chunk_text(text: str, limit: int = DEFAULT_CHUNK_CHARS) -> tuple[str, ...]:
    """Split plain text into ordered pieces of at most ``limit`` characters.

    Args:
        text: the body to deliver, already plain text (no markup is parsed or
            produced here).
        limit: maximum characters per piece, ``1..TELEGRAM_MAX_MESSAGE_CHARS``.

    Returns:
        The pieces, in order. ``()`` for empty **or whitespace-only** text (the Bot
        API trims text and then refuses the resulting empty message), and the text
        **unchanged** (one piece) when it already fits, so a short message is never
        re-flowed.

        A cut prefers a paragraph break (``"\\n\\n"``), then a line break, then a
        sentence end (``.``/``!``/``?``/``…`` followed by whitespace), then a
        space or tab, taking the **last** such boundary that fits. A single
        unbroken token is hard-cut so delivery always progresses. Separator
        whitespace at a cut is consumed instead of duplicated, so
        ``" ".join(pieces)`` normalises back to the original words.

        A UTF-16 surrogate pair is never split: when a cut would land between a
        high and a low surrogate it is moved back by one unit (one code point
        older). The only exception is ``limit == 1``, where no cut can preserve a
        two-unit pair.

    Failure modes: :class:`ValueError` when ``limit`` is below 1 or above
    :data:`TELEGRAM_MAX_MESSAGE_CHARS` — a programming error, refused instead of
    producing a message the Bot API would reject.
    """
    width = int(limit)
    if width < 1:
        raise ValueError("limit must be >= 1")
    if width > TELEGRAM_MAX_MESSAGE_CHARS:
        raise ValueError(
            f"limit must be <= {TELEGRAM_MAX_MESSAGE_CHARS} (the Bot API sendMessage ceiling)"
        )
    if not text:
        return ()
    if not text.strip():
        # Nothing but whitespace: the Bot API trims text and then refuses the message
        # ("message text is empty"), so it is not a message at all.
        return ()
    if len(text) <= width:
        return (text,)
    chunks: list[str] = []
    remaining = text
    while len(remaining) > width:
        cut = _cut_index(remaining, width)
        piece = remaining[:cut].rstrip()
        if piece:
            chunks.append(piece)
        remaining = remaining[cut:].lstrip(_SEPARATORS)
    tail = remaining.strip()
    if tail:
        chunks.append(tail)
    return tuple(chunks)


def retry_after_seconds(error: object) -> float | None:
    """Return the wait Telegram asked for in a ``RetryAfter``, in seconds.

    Args:
        error: any object; normally a :class:`telegram.error.RetryAfter`.

    Returns:
        The non-negative delay, or ``None`` when the error carries none.

    Failure modes: none.

    ``python-telegram-bot`` 22.8 stores the value as a ``datetime.timedelta`` in the
    private ``_retry_after`` slot (its own retry loop reads exactly that) and its
    public ``retry_after`` accessor emits a deprecation warning until the type
    changes, so the private slot is read first and the public attribute is only a
    fallback for a future release that drops it.
    """
    raw = getattr(error, "_retry_after", None)
    if isinstance(raw, timedelta):
        return max(0.0, raw.total_seconds())
    value = getattr(error, "retry_after", None)
    if isinstance(value, timedelta):
        return max(0.0, value.total_seconds())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    return None


async def deliver(
    sender: MessageSender,
    chat_id: int | None,
    text: str,
    *,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
    sleep: SleepFn | None = None,
    notices: bool = True,
    logger: ComponentLogger | None = None,
) -> DeliveryResult:
    """Deliver one plain-text body, chunked and rate limited (module docstring).

    Args:
        sender: the Bot API surface; ``context.bot`` at every call site.
        chat_id: destination chat. ``None`` is a no-op, because an update without
            a chat has nowhere to reply.
        text: already-rendered plain text, never a raw exception or a secret.
        limit: characters per message; the transport passes
            ``telegram.message_chunk_chars``.
        limiter: the transport's per-chat bucket. ``None`` sends unthrottled; the
            wiring in :mod:`.bot` always passes one, and only the refusal path
            deliberately opts out (its own throttle owns that rule).
        sleep: wait function for a flood retry; defaults to :func:`asyncio.sleep`.
            Injected by tests, which must never really sleep.
        notices: whether a throttled or flooded send may add one fixed explanation
            message for the human who is waiting (a command reply, an error notice).
            A fire-and-forget notification passes ``False``: its caller gets the
            reason in the :class:`DeliveryResult` and an extra line would be noise.
        logger: optional component logger; defaults to the ``telegram`` component.

    Returns:
        A :class:`DeliveryResult`. ``delivered=False`` covers a missing chat, an
        empty or whitespace-only body, a bucket refusal, a refused retry and a
        transport failure, with the reason in ``error_code``. A failure is a normal
        outcome (§4.2.8: ports do not raise for it) and the caller decides what it
        means.

    Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates. No
    wait can exceed :data:`RETRY_AFTER_MAX_WAIT_S`, and a second failure is never
    retried — one handler cannot be parked by a flood window.
    """
    if chat_id is None or not text:
        # No destination is a wiring bug; an empty body is a caller-side payload bug.
        return DeliveryResult(
            delivered=False,
            error_code="internal" if chat_id is None else "telegram_payload_invalid",
        )
    log = logger if logger is not None else _LOG
    pause: SleepFn = sleep if sleep is not None else asyncio.sleep
    pieces = chunk_text(text, limit)
    if not pieces:
        # Whitespace only: there is no message to deliver, so nothing was delivered.
        return DeliveryResult(delivered=False, error_code="telegram_payload_invalid")
    message_id: int | None = None
    for piece in pieces:
        if limiter is not None:
            decision = limiter.consume(chat_id)
            if not decision.allowed:
                log.warning(
                    "telegram.send_throttled",
                    error_code="telegram_rate_limited",
                    retry_after_s=round(decision.retry_after_s, 3),
                    pieces=len(pieces),
                    outcome="throttled",
                )
                if notices:
                    await _send_notice(sender, chat_id, THROTTLED_TEXT, log=log)
                return DeliveryResult(
                    delivered=False,
                    error_code="telegram_rate_limited",
                    retry_after_s=_whole_seconds(decision.retry_after_s),
                )
        outcome = await _send_chunk(sender, chat_id, piece, pause=pause, log=log)
        if outcome.delivered:
            message_id = outcome.message_id
            continue
        if notices and outcome.error_code == "telegram_rate_limited":
            await _send_notice(sender, chat_id, FLOODED_TEXT, log=log)
        return outcome
    return DeliveryResult(delivered=True, message_id=message_id)


async def deliver_text(
    sender: MessageSender,
    chat_id: int | None,
    text: str,
    *,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
    sleep: SleepFn | None = None,
    logger: ComponentLogger | None = None,
) -> bool:
    """Boolean convenience wrapper over :func:`deliver` (the P3-5 API).

    Args:
        sender: the Bot API surface.
        chat_id: destination chat.
        text: already-rendered plain text.
        limit: characters per message.
        limiter: the transport's per-chat bucket.
        sleep: wait function for a flood retry.
        logger: optional component logger.

    Returns:
        ``True`` exactly when :func:`deliver` delivered every piece. Callers that
        need the reason (:class:`~unsloth_remote.telegram.notifier.TelegramNotificationPort`)
        call :func:`deliver` instead.

    Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates.
    """
    result = await deliver(
        sender, chat_id, text, limit=limit, limiter=limiter, sleep=sleep, logger=logger
    )
    return result.delivered


# --------------------------------------------------------------------------- #
# Internals
# --------------------------------------------------------------------------- #


def _cut_index(text: str, limit: int) -> int:
    """Return the end index of the next piece: ``1..limit``, surrogate-safe.

    Args:
        text: the remaining body (longer than ``limit``).
        limit: maximum characters per piece.

    Returns:
        The cut index, always ``>= 1`` so the caller always makes progress.

    Failure modes: none.
    """
    window = text[:limit]
    cut = _soft_cut(window)
    if cut <= 0:
        cut = limit
    if 1 < cut < len(text) and _is_high_surrogate(text[cut - 1]) and _is_low_surrogate(text[cut]):
        cut -= 1
    return cut


def _soft_cut(window: str) -> int:
    """Return the last preferred boundary inside ``window``, or ``-1``.

    Args:
        window: the first ``limit`` characters of the remaining body.

    Returns:
        The index to cut at (the boundary itself is left for the next piece's
        ``lstrip``), or ``-1`` when no preferred boundary fits.

    Boundary order — paragraph, newline, sentence, word — is the §4.8.7-friendly
    preference order of task P3-5. Failure modes: none.
    """
    cut = window.rfind(_PARAGRAPH)
    if cut > 0:
        return cut
    cut = window.rfind("\n")
    if cut > 0:
        return cut
    sentence = -1
    for match in _SENTENCE_END_RE.finditer(window):
        sentence = match.end()
    if sentence > 0:
        return sentence
    cut = max(window.rfind(" "), window.rfind("\t"))
    return cut if cut > 0 else -1


def _is_high_surrogate(character: str) -> bool:
    """Whether ``character`` is a UTF-16 high surrogate code point (D800-DBFF)."""
    return "\ud800" <= character <= "\udbff"


def _is_low_surrogate(character: str) -> bool:
    """Whether ``character`` is a UTF-16 low surrogate code point (DC00-DFFF)."""
    return "\udc00" <= character <= "\udfff"


async def _send_chunk(
    sender: MessageSender,
    chat_id: int,
    text: str,
    *,
    pause: SleepFn,
    log: ComponentLogger,
) -> DeliveryResult:
    """Send one piece, honouring a ``RetryAfter`` exactly once.

    Args:
        sender: the Bot API surface.
        chat_id: destination chat.
        text: one chunk, already under the limit.
        pause: bounded wait used for a short flood delay.
        log: component logger.

    Returns:
        A :class:`DeliveryResult`: delivered with the message id, or failed with the
        §4.4.2 code and — for ``telegram_rate_limited`` — the whole-second wait.

    Failure modes: none surfaced apart from :class:`asyncio.CancelledError`.
    """
    try:
        message = await _send_once(sender, chat_id, text)
        return DeliveryResult(delivered=True, message_id=_message_id_of(message))
    except asyncio.CancelledError:
        raise
    except RetryAfter as exc:
        wait_s = retry_after_seconds(exc)
        if wait_s is None or wait_s > RETRY_AFTER_MAX_WAIT_S:
            log.warning(
                "telegram.send_flooded",
                error_code="telegram_rate_limited",
                retry_after_s=None if wait_s is None else round(wait_s, 3),
                waited=False,
                outcome="failed",
            )
            return DeliveryResult(
                delivered=False,
                error_code="telegram_rate_limited",
                retry_after_s=None if wait_s is None else _whole_seconds(wait_s),
            )
        log.warning(
            "telegram.send_flooded",
            error_code="telegram_rate_limited",
            retry_after_s=round(wait_s, 3),
            waited=True,
            outcome="retrying",
        )
        await pause(wait_s)
    except Exception as error:  # noqa: BLE001 - a send failure is reported, never raised
        return DeliveryResult(delivered=False, error_code=_error_code(error))
    return await _retry_once(sender, chat_id, text, log=log)


async def _retry_once(
    sender: MessageSender, chat_id: int, text: str, *, log: ComponentLogger
) -> DeliveryResult:
    """Retry one send after a bounded flood wait; never retries twice.

    Args:
        sender: the Bot API surface.
        chat_id: destination chat.
        text: the same chunk.
        log: component logger.

    Returns:
        The :class:`DeliveryResult` of the single retry.

    Failure modes: none surfaced apart from :class:`asyncio.CancelledError`.
    """
    try:
        message = await _send_once(sender, chat_id, text)
    except asyncio.CancelledError:
        raise
    except RetryAfter:
        log.warning(
            "telegram.send_flooded",
            error_code="telegram_rate_limited",
            waited=True,
            retries=1,
            outcome="failed",
        )
        return DeliveryResult(delivered=False, error_code="telegram_rate_limited")
    except Exception as error:  # noqa: BLE001 - a send failure is reported, never raised
        return DeliveryResult(delivered=False, error_code=_error_code(error), retry_after_s=None)
    return DeliveryResult(delivered=True, message_id=_message_id_of(message))


async def _send_once(sender: MessageSender, chat_id: int, text: str) -> object:
    """Perform one Bot API call with the transport's fixed rendering options.

    Args:
        sender: the Bot API surface.
        chat_id: destination chat.
        text: one body, already under the limit.

    Returns:
        Whatever the client returned (a ``Message`` for PTB); the caller only reads
        its ``message_id``.

    Failure modes: whatever the Bot API client raises — the callers above classify
    it and never let it escape a handler.

    ``parse_mode=None`` is passed explicitly so a future bot-level default cannot
    turn plain text into HTML or Markdown, and previews are disabled (§4.8.7 L-4).
    """
    return await sender.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=None,
        disable_web_page_preview=True,
    )


async def _send_notice(
    sender: MessageSender, chat_id: int, text: str, *, log: ComponentLogger
) -> None:
    """Send one fixed sentence, swallowing any failure.

    Args:
        sender: the Bot API surface.
        chat_id: destination chat.
        text: one of :data:`THROTTLED_TEXT` / :data:`FLOODED_TEXT` (never user text).
        log: component logger.

    Returns: ``None``. Failure modes: none surfaced; the notice itself may well be
    the very send Telegram is refusing, which is why it is attempted once and
    then forgotten.
    """
    try:
        await _send_once(sender, chat_id, text)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 - a notice cannot fail the caller
        log.warning("telegram.notice_failed", error_code=_error_code(error))


def _error_code(error: object) -> str:
    """Return the §4.4.2 code for a send failure.

    Args:
        error: the exception a send raised; only its type is read.

    Returns:
        ``telegram_rate_limited``, ``telegram_rejected``, ``telegram_payload_invalid``,
        ``telegram_conflict``, ``telegram_unavailable`` or ``internal``.

    Failure modes: none.

    The classifier lives in :mod:`.bot` (it owns the transport taxonomy) and is
    imported at call time: ``bot`` imports ``commands``, which imports this module,
    so a module-scope import would be circular.
    """
    from .bot import error_code_for  # noqa: PLC0415 - deliberate: avoids the import cycle

    return error_code_for(error)


def _whole_seconds(seconds: float) -> int:
    """Round a wait up to whole seconds, never below 1.

    Args:
        seconds: a non-negative delay.

    Returns:
        ``max(1, ceil(seconds))``, the shape §4.4.2 uses for ``retry_after_s``.

    Failure modes: none.
    """
    return max(1, math.ceil(seconds))


def _message_id_of(message: object) -> int | None:
    """Return ``message_id`` from a sent-message object, when it has one.

    Args:
        message: whatever the Bot API client returned.

    Returns:
        The integer id, or ``None`` for a fake, ``None`` or a non-integer value.

    Failure modes: none.
    """
    value = getattr(message, "message_id", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None
