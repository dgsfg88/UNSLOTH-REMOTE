"""``/chat``: one turn from Telegram to Studio and back (task P3-4a).

What this module owns
---------------------

The first real phone-chat flow. ``/chat <text>`` takes the text a user typed, stores it
as the user turn of the session bound to ``(chat_id, thread_id, persona)``, asks the
injected :class:`~unsloth_remote.ports.StudioChatClient` for one non-streaming answer and
stores that answer as the assistant turn. The answer is sent back as plain text.

Nothing here implements Studio, storage or policy:

* the chat client is a port (§4.2.4) — it owns the payload, the ``mcp_enabled: false``
  field (Q-4.8), the retries and the typed errors;
* the session store is a port (§4.2.7) — it owns the rows, the ids and the transaction;
* the allowlist is enforced by the group ``-1`` gate and again by the transport's
  per-command wrapper *before* this handler runs (:mod:`.bot`).

Phone-chat policy as implemented
--------------------------------

* **Transport, not a tool loop.** ``ChatRequest`` is built with ``mcp_enabled=False`` and
  no ``tools``/``tool_choice``; the client refuses anything else (§4.2.4, Q-4.8).
* **No invented model.** A ``ChatRequest`` needs a ``model_id``, and Studio's ``model`` is
  informational (the resident model answers, ``STUDIO_API`` §4.1). Rather than guess an
  id, the handler asks the client which models Studio reports as loaded
  (:func:`resolve_model_id`). When Studio reports none, the turn is refused with the
  fixed ``studio_no_model`` sentence: sending a downloaded-but-unloaded id would make
  Studio *auto-load* it (``STUDIO_API`` §4.1, E10), and loading a model from a chat
  message belongs to P4-2, not here.
* **Bounded context, one conversation.** Context is the last
  :attr:`ChatLimits.history_messages` stored turns of *this* session, capped at
  :attr:`ChatLimits.history_chars`. Nothing from another chat can enter it (the session
  is keyed by ``chat_id``) and stored ``artifact_ids`` are never replayed: a
  :class:`~unsloth_remote.ports.ChatMessage` is built with ``role`` and ``content`` only
  (attachments arrive with P5-4/P5-8). The persona system prompt is P6-1's job and is
  not invented here.
* **Honest transcript.** The user turn is stored *before* the Studio call, so a failed
  turn leaves the question on record with no answer rather than pretending it never
  happened. The assistant turn is stored only when Studio answered.
* **Plain text only.** No ``parse_mode`` and no markup transformation: nothing in the
  answer can break the renderer, so there is no "markdown fallback" to reach for on this
  path. Delivery is delegated to
  :func:`unsloth_remote.telegram.messages.deliver_text` through
  :func:`unsloth_remote.telegram.commands.reply`: the answer is split at
  ``telegram.message_chunk_chars`` (default 4000, below the Bot API's 4096-character
  message ceiling) and every piece spends one token of the transport's per-chat bucket
  (P3-5). One bounded ``RetryAfter`` retry is handled there, not here.

Failure policy
--------------

A typed :class:`~unsloth_remote.errors.UnslothRemoteError` whose code is in
:data:`ERROR_TEXTS` becomes one short fixed sentence; the log record carries the
``error_code`` and the ``corr_id`` only. The exception is never logged
(``exc=`` is not passed), so no upstream body, credential or exception text — all of
which may live inside an exception message — can reach a log sink or a user. An
unmapped code is re-raised so the transport's error handler answers with the generic
correlation-id notice instead of inventing a sentence.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final

from telegram import Update
from telegram.ext import ContextTypes

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import (
    ChatMessage,
    ChatRequest,
    ChatResult,
    IdGenerator,
    IdKind,
    MessageRecord,
    Origin,
    SessionKey,
    SessionStore,
    StudioChatClient,
    TokenUsage,
)

from .commands import reply
from .messages import TELEGRAM_MAX_MESSAGE_CHARS, chunk_text
from .rate_limit import RateLimiter
from .registry import HandlerCallback

__all__ = [
    "CHAT_DESCRIPTION",
    "CHAT_USAGE_TEXT",
    "DEFAULT_PERSONA_SLUG",
    "EMPTY_ANSWER_TEXT",
    "ERROR_TEXTS",
    "MAX_BOT_MESSAGE_CHARS",
    "MAX_REPLY_CHUNKS",
    "TRUNCATED_SUFFIX",
    "ChatLimits",
    "context_messages",
    "make_chat_handler",
    "resolve_model_id",
    "split_text",
]

#: ``agents.default_persona``'s default (``config.py``): the session a plain ``/chat``
#: belongs to until personas become selectable (P6-1/P6-2).
DEFAULT_PERSONA_SLUG: Final[str] = "assistant"

#: The one-line description ``/help`` renders for the command.
CHAT_DESCRIPTION: Final[str] = "send a message to Studio and get the answer"

#: What an empty ``/chat`` gets: a shape example, never an echo of what was typed.
CHAT_USAGE_TEXT: Final[str] = (
    "Send your message on the same line as the command, for example:\n"
    "/chat What is running in Studio right now?"
)

#: Studio answered with no text (``message.content: null`` is valid, ``STUDIO_API`` §4.2).
EMPTY_ANSWER_TEXT: Final[str] = "Studio returned an empty answer."

#: Suffix appended when the stored or delivered text had to be cut.
TRUNCATED_SUFFIX: Final[str] = "\n(truncated)"

#: The Bot API message-text ceiling (4096), owned by :mod:`.messages` (``O-8``).
#: ``telegram.message_chunk_chars`` is validated at or below it; this constant is the
#: wiring-time guard, not the runtime limit.
MAX_BOT_MESSAGE_CHARS: Final[int] = TELEGRAM_MAX_MESSAGE_CHARS

#: How many ``message_chunk_chars`` pieces one answer may become before it is cut, so
#: one huge answer cannot become hundreds of Bot API calls. Kept in step with the
#: transport's rate-limit burst: :data:`~.rate_limit.DEFAULT_BURST` is at least this,
#: so a legitimate long answer is never throttled by our own bucket (P3-5).
MAX_REPLY_CHUNKS: Final[int] = 8

#: Fixed, per-code user sentences (§3.16 / ``SECURITY.md`` §7: short, actionable, no
#: token, no path, no body, no exception class). Keys are §4.4.2 codes only.
ERROR_TEXTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "studio_unavailable": (
            "Studio is not reachable right now. Check that Unsloth Studio is running, "
            "then try again."
        ),
        "studio_no_model": "Studio has no model loaded. Load a model in Studio, then try again.",
        "studio_busy": "Studio is busy right now. Try again in a moment.",
        "studio_conflict": "Studio is busy right now. Try again in a moment.",
        "studio_timeout": "Studio did not answer in time. Try again in a moment.",
        "studio_auth_rejected": (
            "Studio rejected the API key. Check the Studio key in the configuration."
        ),
        "studio_validation": "Studio could not accept that message. Check the logs.",
        "studio_route_missing": (
            "This Studio version does not expose the chat route. Check the Studio version."
        ),
        "storage_unavailable": (
            "The conversation could not be saved right now. Try again in a moment."
        ),
        "storage_busy": ("The conversation could not be saved right now. Try again in a moment."),
    }
)

#: The roles a stored turn may contribute to the next request. ``system`` is excluded:
#: the persona prompt is assembled by P6-1/P6-2 and must not be smuggled in from history.
CONTEXT_ROLES: Final[frozenset[str]] = frozenset({"user", "assistant"})

#: ``agents.default_persona`` validation (``config.py`` ``_PERSONA_SLUG_RE`` shape).
_PERSONA_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]*")

_EVENT_TURN: Final[str] = "telegram.chat_turn"
_EVENT_FAILED: Final[str] = "telegram.chat_failed"
_EVENT_NO_MODEL: Final[str] = "telegram.chat_no_model"
_EVENT_HISTORY_WRITE: Final[str] = "telegram.chat_history_write_failed"

_LOG: Final[ComponentLogger] = get_logger("telegram")


@dataclass(frozen=True, slots=True)
class ChatLimits:
    """Bounds for one ``/chat`` turn.

    Args:
        history_messages: how many stored turns are loaded for context. Mirrors
            ``agents.context_max_messages`` (default 20, cap 200).
        history_chars: total character budget of the assembled context. Mirrors
            ``agents.context_max_chars`` (default 12000).
        prompt_chars: hard cap on one user message, applied **before** it is stored
            (Q-4.7: the caller caps at write time).

    The defaults match the configuration defaults; P3-4b passes the configured values.
    A value is validated once at wiring time so a bad bound fails in front of the
    operator, never in front of the user.

    Failure modes: :class:`ValueError` for a bound below 1, or ``prompt_chars`` above
    ``history_chars`` (a prompt the context budget could never carry).
    """

    history_messages: int = 20
    history_chars: int = 12_000
    prompt_chars: int = 12_000

    def __post_init__(self) -> None:
        """Validate the bounds (see the class docstring). Failure modes: ``ValueError``."""
        if self.history_messages < 1:
            raise ValueError("history_messages must be >= 1")
        if self.history_chars < 1:
            raise ValueError("history_chars must be >= 1")
        if self.prompt_chars < 1:
            raise ValueError("prompt_chars must be >= 1")
        if self.prompt_chars > self.history_chars:
            raise ValueError("prompt_chars must not exceed history_chars")


def make_chat_handler(
    chat: StudioChatClient,
    sessions: SessionStore,
    *,
    ids: IdGenerator,
    now: Callable[[], datetime] | None = None,
    limits: ChatLimits | None = None,
    persona_slug: str = DEFAULT_PERSONA_SLUG,
    reply_chars: int = 4000,
    limiter: RateLimiter | None = None,
    logger: ComponentLogger | None = None,
) -> HandlerCallback:
    """Build the ``/chat`` callback around the injected chat client and session store.

    Args:
        chat: the Studio chat port (§4.2.4). It owns the request payload, ``mcp_enabled:
            false`` and every retry.
        sessions: the session/message port (§4.2.7).
        ids: the injected id generator (Q-4.5); mints the message ids and the ``corr_id``
            of each turn.
        now: aware-UTC wall clock for ``created_at``/``received_at``; defaults to
            :func:`_utc_now`. Monotonic deadlines belong to :mod:`.rate_limit`.
        limits: context/prompt bounds; defaults to :class:`ChatLimits`.
        persona_slug: the persona the conversation is bound to; defaults to
            :data:`DEFAULT_PERSONA_SLUG` (``agents.default_persona``).
        reply_chars: maximum characters per delivered message —
            ``telegram.message_chunk_chars`` at the call site.
        limiter: the transport's per-chat token bucket; every delivered piece spends
            one token (P3-5). ``None`` sends unthrottled (tests only).
        logger: optional component logger; defaults to the ``telegram`` component.

    Returns:
        A handler with the ``python-telegram-bot`` signature. It is registered only when
        both ports exist (:mod:`.bot`), so a bot without a Studio client never
        advertises ``/chat``.

    Failure modes: :class:`ValueError` at build time for an invalid persona slug or a
    ``reply_chars`` outside ``1..4096``; nothing is raised for a normal turn failure.
    """

    if _PERSONA_SLUG_RE.fullmatch(persona_slug) is None:
        raise ValueError("persona_slug must be a slug of [a-z0-9_-], starting alphanumeric")
    if not 1 <= int(reply_chars) <= MAX_BOT_MESSAGE_CHARS:
        raise ValueError(f"reply_chars must be within 1..{MAX_BOT_MESSAGE_CHARS}")

    clock: Callable[[], datetime] = now if now is not None else _utc_now
    bounds = limits if limits is not None else ChatLimits()
    log = logger if logger is not None else _LOG
    # One owner, one conversation stream: serialising the whole turn keeps the stored
    # transcript in the order the answers were produced even if a caller ever dispatches
    # two updates concurrently (``build_application`` uses ``concurrent_updates(False)``).
    turn_lock = asyncio.Lock()

    async def _chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle ``/chat <text>`` (see the module docstring)."""
        chat_id = _chat_id(update)
        prompt = _prompt(update)
        if chat_id is None:
            return
        if not prompt:
            await reply(context, chat_id, CHAT_USAGE_TEXT)
            return
        async with turn_lock:
            await _turn(update, context, chat_id, prompt)

    async def _turn(
        update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, prompt: str
    ) -> None:
        """Run one turn: store, ask Studio, store, answer."""
        key = SessionKey(
            chat_id=chat_id,
            thread_id=_thread_id(update),
            persona_slug=persona_slug,
        )
        origin = _origin(update, chat_id=chat_id, ids=ids, now=clock)
        try:
            session = await sessions.get_or_create(key)
            await sessions.append_message(
                _record(
                    message_id=ids.new(IdKind.MESSAGE),
                    session_id=session.session_id,
                    role="user",
                    content=_cap(prompt, bounds.prompt_chars),
                    created_at=clock(),
                    telegram_message_id=_message_id(update),
                )
            )
            history = await sessions.history(session.session_id, bounds.history_messages)
            messages = context_messages(history, max_chars=bounds.history_chars)
            model_id = await resolve_model_id(chat)
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            await _refuse(context, chat_id, exc, origin=origin, log=log)
            return

        if model_id is None:
            log.warning(
                _EVENT_NO_MODEL,
                corr_id=origin.corr_id,
                session_id=session.session_id,
                error_code="studio_no_model",
            )
            await reply(context, chat_id, ERROR_TEXTS["studio_no_model"])
            return

        request = ChatRequest(
            messages=messages,
            model_id=model_id,
            thread_id=session.studio_thread_id,
            mcp_enabled=False,
        )
        try:
            result = await chat.complete(request, origin=origin)
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            await _refuse(context, chat_id, exc, origin=origin, log=log)
            return

        await _store_answer(
            sessions,
            ids=ids,
            log=log,
            session_id=session.session_id,
            result=result,
            now=clock,
            content_limit=bounds.history_chars,
        )
        await _send_answer(context, chat_id, result.content, reply_chars, limiter=limiter, log=log)
        log.debug(
            _EVENT_TURN,
            corr_id=origin.corr_id,
            session_id=session.session_id,
            context_messages=len(messages),
            content_chars=len(result.content),
            usage_total=None if result.usage is None else result.usage.total,
        )

    return _chat


async def resolve_model_id(chat: StudioChatClient) -> str | None:
    """Return the ``model_id`` of a model Studio already has loaded, or ``None``.

    Args:
        chat: the Studio chat port; only its verified ``loaded_models`` read is used.

    Returns:
        The id of the first resident model, or ``None`` when Studio reports nothing
        loaded. No id is ever synthesised: a ``ChatRequest`` needs one, and Studio's
        ``model`` field is informational (``STUDIO_API`` §4.1), so an invented value
        would either 404 or silently auto-load a model.

    Failure modes: the client's Studio taxonomy propagates (the caller maps it to a
    fixed sentence).
    """
    for model in await chat.loaded_models():
        if model.loaded and model.model_id:
            return model.model_id
    return None


def context_messages(
    records: Sequence[MessageRecord], *, max_chars: int
) -> tuple[ChatMessage, ...]:
    """Assemble the bounded request context from stored turns.

    Args:
        records: stored messages of **one** session, oldest first (the store's order).
        max_chars: total character budget; the newest turn is always kept, because a
            request without the user's message would answer the wrong question.

    Returns:
        The user/assistant turns that fit, oldest first, as :class:`ChatMessage`s with
        ``role`` and ``content`` only. ``artifact_ids`` are deliberately not copied (no
        attachment replay before P5-4) and a ``system`` row is skipped (the persona
        prompt is P6-1/P6-2).

    Failure modes: none; an empty or all-whitespace history yields ``()``.
    """
    selected: list[ChatMessage] = []
    used = 0
    for record in reversed(records):
        if record.role not in CONTEXT_ROLES:
            continue
        if not record.content.strip():
            continue
        if selected and used + len(record.content) > max_chars:
            break
        selected.append(ChatMessage(role=record.role, content=record.content))
        used += len(record.content)
    selected.reverse()
    return tuple(selected)


def split_text(text: str, limit: int) -> tuple[str, ...]:
    """Split plain text into pieces of at most ``limit`` characters.

    Args:
        text: the answer to deliver; plain text, no markup (the send site passes
            ``parse_mode=None``).
        limit: maximum characters per piece, ``1..4096``.

    Returns:
        The pieces, in order — the documented result of
        :func:`unsloth_remote.telegram.messages.chunk_text`, which owns the rules
        (paragraph, newline, sentence, word, then a hard cut; no surrogate pair is
        split; boundary whitespace is consumed; a short text is one piece).

    Failure modes: :class:`ValueError` when ``limit`` is below 1 or above the Bot
    API ceiling.

    This name is kept as the delivery helper's historical entry point; P3-5 moved
    the implementation to :mod:`.messages` so the chunking rules live in exactly
    one place.
    """
    return chunk_text(text, limit)


# --------------------------------------------------------------------------- #
# Internals
# --------------------------------------------------------------------------- #


async def _refuse(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    error: UnslothRemoteError,
    *,
    origin: Origin,
    log: ComponentLogger,
) -> None:
    """Map one typed failure to its fixed sentence, or re-raise an unmapped code.

    Args:
        context: handler context (its bot answers).
        chat_id: destination chat.
        error: the typed failure. Only its ``code`` is read.
        origin: the turn's origin, for the correlation id.
        log: component logger.

    Returns: ``None``.

    Raises:
        UnslothRemoteError: when the code has no fixed sentence here, so the transport's
        error handler answers with the generic correlation-id notice instead.

    Failure modes: none beyond the documented re-raise. The exception object — and
    therefore its message, which may quote an upstream body — is never logged or sent.
    """
    text = ERROR_TEXTS.get(error.code)
    if text is None:
        raise error
    log.warning(
        _EVENT_FAILED,
        error_code=error.code,
        corr_id=origin.corr_id,
        outcome="failed",
    )
    await reply(context, chat_id, text)


async def _store_answer(
    sessions: SessionStore,
    *,
    ids: IdGenerator,
    log: ComponentLogger,
    session_id: str,
    result: ChatResult,
    now: Callable[[], datetime],
    content_limit: int,
) -> None:
    """Append the assistant turn; a storage failure is logged, never fatal to the reply.

    Args:
        sessions: the session port.
        ids: id generator for the message id.
        log: component logger.
        session_id: the session the turn belongs to.
        result: Studio's answer.
        now: wall clock for ``created_at``.
        content_limit: write-time cap on the stored answer (the context budget).

    Returns: ``None``.

    The answer already exists, so a failed append must not also swallow it: it is
    logged with its ``error_code`` and the reply is still delivered.
    """
    usage: TokenUsage | None = result.usage
    try:
        await sessions.append_message(
            _record(
                message_id=ids.new(IdKind.MESSAGE),
                session_id=session_id,
                role="assistant",
                content=_cap(result.content, content_limit),
                created_at=now(),
                model_id=result.model_id,
                studio_monitor_id=result.monitor_id,
                tokens_in=None if usage is None else usage.prompt,
                tokens_out=None if usage is None else usage.completion,
            )
        )
    except asyncio.CancelledError:
        raise
    except UnslothRemoteError as exc:
        log.warning(
            _EVENT_HISTORY_WRITE,
            error_code=exc.code,
            session_id=session_id,
            outcome="failed",
        )


async def _send_answer(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    content: str,
    limit: int,
    *,
    limiter: RateLimiter | None,
    log: ComponentLogger,
) -> None:
    """Deliver one plain-text answer, split under the Bot API ceiling.

    Args:
        context: handler context (its bot sends).
        chat_id: destination chat.
        content: Studio's answer text.
        limit: characters per message.
        limiter: the transport's per-chat bucket (P3-5); one token per piece.
        log: component logger.

    Returns: ``None``. An empty answer becomes :data:`EMPTY_ANSWER_TEXT`. A send that
    Telegram refuses stops the remaining pieces (a failure is usually a blocked bot or a
    rate limit, where retrying immediately would only add load); it is logged without
    any content. Chunking and the one bounded ``RetryAfter`` retry are
    :func:`unsloth_remote.telegram.messages.deliver_text`'s job, reached through
    :func:`unsloth_remote.telegram.commands.reply`.
    """
    body = content.strip()
    if not body:
        await reply(context, chat_id, EMPTY_ANSWER_TEXT, limit=limit, limiter=limiter)
        return
    budget = limit * MAX_REPLY_CHUNKS
    if len(body) > budget:
        body = body[: budget - len(TRUNCATED_SUFFIX)].rstrip() + TRUNCATED_SUFFIX
    for piece in split_text(body, limit):
        if not await reply(context, chat_id, piece, limit=limit, limiter=limiter):
            log.warning("telegram.chat_reply_failed", outcome="failed")
            return


def _record(
    *,
    message_id: str,
    session_id: str,
    role: str,
    content: str,
    created_at: datetime,
    model_id: str | None = None,
    studio_monitor_id: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    telegram_message_id: int | None = None,
) -> MessageRecord:
    """Build one :class:`MessageRecord` with the frozen field list (§4.2.9).

    Args:
        message_id: ``msg_`` id from the injected generator.
        session_id: the session the message belongs to.
        role: ``user`` or ``assistant`` (the frozen enum).
        content: the text, already capped by the caller (Q-4.7).
        created_at: aware-UTC timestamp.
        model_id: Studio's echoed model id, assistant turns only.
        studio_monitor_id: ``x-unsloth-monitor-id``, assistant turns only.
        tokens_in: ``usage.prompt``, when Studio reported usage.
        tokens_out: ``usage.completion``, when Studio reported usage.
        telegram_message_id: the inbound Telegram message id, user turns only.

    Returns:
        The frozen record; ``content_chars`` is the real length and ``artifact_ids`` is
        empty (this path never stores or replays attachments).

    Failure modes: none.
    """
    return MessageRecord(
        message_id=message_id,
        session_id=session_id,
        role=role,
        content=content,
        content_chars=len(content),
        artifact_ids=(),
        model_id=model_id,
        studio_monitor_id=studio_monitor_id,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        telegram_message_id=telegram_message_id,
        created_at=created_at,
    )


def _origin(
    update: Update, *, chat_id: int, ids: IdGenerator, now: Callable[[], datetime]
) -> Origin:
    """Build the :class:`Origin` of one turn (``module="telegram"``).

    Args:
        update: the inbound update; only ``update_id`` is read.
        chat_id: the effective chat.
        ids: id generator for the ``corr_`` id (§4.4.3).
        now: wall clock for ``received_at``.

    Returns:
        The origin: the triggering chat and update id, no user identity (an origin is
        never authorisation, §3.12).

    Failure modes: none.
    """
    return Origin(
        module="telegram",
        corr_id=ids.new(IdKind.CORRELATION),
        received_at=now(),
        chat_id=chat_id,
        update_id=_as_int(getattr(update, "update_id", None)),
    )


def _cap(text: str, limit: int) -> str:
    """Cut ``text`` to ``limit`` characters, marking the cut.

    Args:
        text: the text to bound.
        limit: maximum characters (``>= 1``).

    Returns:
        ``text`` unchanged when it fits, otherwise its head plus
        :data:`TRUNCATED_SUFFIX` within ``limit``. Applied at write time, which is the
        Q-4.7 rule for ``messages.content``.

    Failure modes: none for ``limit >= 1``.
    """
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATED_SUFFIX):
        return TRUNCATED_SUFFIX[:limit]
    return text[: limit - len(TRUNCATED_SUFFIX)].rstrip() + TRUNCATED_SUFFIX


def _prompt(update: Update) -> str:
    """Return the text after the ``/chat`` token, or ``""`` when there is none.

    Args:
        update: the inbound update.

    Returns:
        The message text with the command token (``/chat`` or ``/chat@botname``) removed
        and the remainder stripped. Everything after the first whitespace run is kept
        verbatim, so newlines and formatting survive. ``""`` when the update has no
        message text or no argument.

    Failure modes: none; a malformed update yields ``""``.
    """
    message = getattr(update, "effective_message", None)
    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return ""
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def _thread_id(update: Update) -> int:
    """Return the conversation-topic id, ``0`` when the chat has no topic.

    Args:
        update: the inbound update.

    Returns:
        ``message_thread_id`` when the message carries an integer one, else ``0`` —
        ``SessionRecord.thread_id`` documents ``0`` as "no topic".

    Failure modes: none; a non-integer value counts as "no topic".
    """
    message = getattr(update, "effective_message", None)
    value = getattr(message, "message_thread_id", None)
    return value if isinstance(value, int) else 0


def _message_id(update: Update) -> int | None:
    """Return the inbound Telegram message id, when the update carries one."""
    message = getattr(update, "effective_message", None)
    value = getattr(message, "message_id", None)
    return value if isinstance(value, int) else None


def _chat_id(update: Update) -> int | None:
    """Return the update's chat id, or ``None`` when it has no chat."""
    chat = getattr(update, "effective_chat", None)
    return None if chat is None else getattr(chat, "id", None)


def _as_int(value: object) -> int | None:
    """Return ``value`` when it is an ``int`` (``bool`` excluded), else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC ``datetime`` (§4.8.1)."""
    return datetime.now(UTC)
