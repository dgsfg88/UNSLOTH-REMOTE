"""Telegram file upload transport (task P5-8b, ``docs/INTERFACES.md`` §4.2.5, Q-4.3).

This module is the **only** code that touches the Bot API for stored artifacts. The
media layer verifies the artifact, opens one descriptor (:class:`EgressHandle`) and
calls :meth:`TelegramFileUploader.upload`; it never imports this module and never hands
over a filesystem path.

What the upload does
--------------------

* Sends ``handle.stream`` through ``send_document`` so the verified bytes travel as an
  ordinary document (Telegram does not recompress it the way it may a photo), with the
  generated ``filename`` and — when supplied — the already-sanitised ``caption``
  verbatim. No re-encoding, truncation or path access ever happens here.
* The Bot API ``sendDocument`` has no MIME form field; ``python-telegram-bot`` derives
  the multipart content type from the filename. ``mime`` is therefore accepted for the
  frozen protocol without inventing a field Telegram does not document.
* ``deadline_s`` is a monotonic **budget** for the whole call (:mod:`.messages` uses the
  same convention for text). The remaining budget caps the per-request connect/read/
  write timeouts passed to PTB and wraps the await in :func:`asyncio.timeout`, so a
  stalled socket cannot hold the tool call past the budget. A ``RetryAfter`` is waited
  out at most **once**, only when the server-provided delay fits both the remaining
  budget and :data:`~.messages.RETRY_AFTER_MAX_WAIT_S`; nothing is retried past the
  deadline.
* Delivery failures never raise: they are returned as ``UploadReceipt(ok=False, ...)``
  with the frozen code vocabulary of §4.2.5 —
  ``telegram_too_large`` (terminal, too-big ``BadRequest``),
  ``telegram_rejected`` (terminal ``Forbidden`` / non-size ``BadRequest``) and
  ``telegram_unavailable`` (network/timeout/flood/deadline/bot-not-ready/rate-limited).
  :class:`asyncio.CancelledError` always propagates (§4.2.8).

Lazy bot and shared rate limit
------------------------------

The ``Application`` is built later than the ports that need ``Application.bot``, so the
uploader accepts either a bot object or a zero-argument provider resolved per upload.
When nothing is available yet (provider absent, returns ``None`` or raises), the call
returns ``telegram_unavailable`` instead of raising. An injected
:class:`~.rate_limit.RateLimiter` is the same per-chat bucket the transport uses for
text; one token is spent per upload and a refusal returns ``telegram_unavailable`` with
``retry_after_s`` rather than blocking.

Logging
-------

Records carry only ids, sizes, codes and outcomes (``artifact_id``, ``size_bytes``,
``telegram_message_id``, ``error_code``, ``retry_after_s``). The caption, file bytes,
bot token, filename and any path are never logged.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import Any, Final, Protocol, TypeAlias, cast

from telegram.error import BadRequest, Forbidden, RetryAfter

from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import EgressHandle, UploadReceipt

from .messages import RETRY_AFTER_MAX_WAIT_S, SleepFn, retry_after_seconds
from .rate_limit import RateLimiter

__all__ = [
    "TOO_LARGE_MARKERS",
    "BotProvider",
    "BotSource",
    "TelegramFileUploader",
    "UploadBot",
]

#: Substrings (lower-case) that identify a Telegram "file too big" rejection, which is
#: terminal and reported as ``telegram_too_large`` rather than a generic chat rejection.
#: Observed Bot API wording: "File is too big", "Request Entity Too Large".
TOO_LARGE_MARKERS: Final[tuple[str, ...]] = (
    "too big",
    "too large",
    "file size exceeds",
    "maximum file size",
)

_LOG: Final[ComponentLogger] = get_logger("telegram")


class UploadBot(Protocol):
    """The slice of ``telegram.Bot`` this module needs.

    Structural so a unit test can pass a recording fake, and satisfied by
    :class:`telegram.Bot` (``send_document`` accepts these keyword arguments; verified
    against the installed python-telegram-bot 22.8).
    """

    async def send_document(
        self,
        chat_id: int,
        document: object,
        *,
        caption: str | None = None,
        filename: str | None = None,
        parse_mode: str | None = None,
        read_timeout: float | None = None,
        write_timeout: float | None = None,
        connect_timeout: float | None = None,
    ) -> object:
        """Upload one document and return the sent message object."""
        ...


#: Zero-argument provider returning the bot once the application exists (or ``None``).
BotProvider: TypeAlias = Callable[[], UploadBot | None]

#: What a caller may inject: a bot, a lazy provider, or nothing yet.
BotSource: TypeAlias = UploadBot | BotProvider


class TelegramFileUploader:
    """Structural implementation of ``ports.TelegramFileUploader`` (one ``send_document``).

    Args:
        bot: an injected bot object, a zero-argument provider returning the bot (or
            ``None`` while the application is not built), or ``None`` when the wiring
            has not provided one yet. A provider that raises is treated as unavailable.
        bot_provider: keyword alias for a zero-argument provider; mutually exclusive
            with ``bot``.
        limiter: optional per-chat token bucket shared with the transport's outbound
            messages. One token is spent per upload attempt; a refusal is reported, never
            slept on.
        clock: monotonic seconds source for the deadline (injected by tests).
        sleep: wait function for a bounded ``RetryAfter`` pause; defaults to
            :func:`asyncio.sleep` and is injected by tests.
        logger: optional component logger; defaults to the ``telegram`` component.

    Inputs: :meth:`upload` with a chat, an :class:`EgressHandle` and the frozen keyword
    arguments. Outputs: an :class:`UploadReceipt`.

    Failure modes: construction raises :class:`ValueError` for a negative limiter
    bound (from :class:`RateLimiter`); :meth:`upload` never raises for a delivery
    failure and propagates only :class:`asyncio.CancelledError`.

    Not thread-safe; one instance is driven by one asyncio loop.
    """

    __slots__ = ("_bot", "_clock", "_limiter", "_log", "_sleep")

    def __init__(
        self,
        bot: BotSource | None = None,
        *,
        bot_provider: BotProvider | None = None,
        limiter: RateLimiter | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: SleepFn | None = None,
        logger: ComponentLogger | None = None,
    ) -> None:
        """Create the uploader (see the class docstring). Failure modes: ``ValueError``."""
        if bot is not None and bot_provider is not None:
            raise ValueError("pass either bot or bot_provider, not both")
        self._bot: object = bot if bot is not None else bot_provider
        self._limiter = limiter
        self._clock = clock
        self._sleep: SleepFn = sleep if sleep is not None else asyncio.sleep
        self._log = logger if logger is not None else _LOG

    # -- TelegramFileUploader ---------------------------------------------- #

    async def upload(
        self,
        chat_id: int,
        handle: EgressHandle,
        *,
        caption: str | None,
        filename: str,
        mime: str,
        deadline_s: float,
    ) -> UploadReceipt:
        """Upload one already-verified descriptor as a Telegram document (§4.2.5).

        Args:
            chat_id: destination chat (the owner chat, chosen by the caller's routing).
            handle: the verified :class:`EgressHandle`. Only ``handle.stream``,
                ``handle.artifact_id`` and ``handle.size_bytes`` are read; no path is
                ever derived or opened.
            caption: optional already-sanitised caption, sent verbatim; omitted when
                ``None``.
            filename: generated filename for the multipart upload (never a path).
            mime: detected MIME from the handle; part of the frozen protocol — the Bot
                API call has no separate MIME field.
            deadline_s: monotonic budget in seconds for the whole call.

        Returns:
            ``UploadReceipt(ok=True, telegram_message_id=<int>, ...)`` on success, or
            ``ok=False`` with ``error_code`` in ``telegram_too_large``,
            ``telegram_rejected`` or ``telegram_unavailable`` (plus ``retry_after_s``
            where Telegram or the local bucket supplied a wait).

        Failure modes: never raises for a delivery failure; propagates
        :class:`asyncio.CancelledError`.
        """
        # ``mime`` is part of the frozen signature; the Bot API call has no separate
        # MIME form field (see the module docstring).
        artifact_id = handle.artifact_id
        size_bytes = handle.size_bytes
        deadline_at = self._clock() + max(0.0, float(deadline_s))

        if deadline_at - self._clock() <= 0.0:
            return self._failed(
                artifact_id,
                size_bytes,
                "telegram_unavailable",
                event="telegram.file_upload_deadline",
            )

        bot = self._resolve_bot()
        if bot is None:
            return self._failed(
                artifact_id,
                size_bytes,
                "telegram_unavailable",
                event="telegram.file_upload_bot_unavailable",
            )

        if self._limiter is not None:
            decision = self._limiter.consume(chat_id)
            if not decision.allowed:
                retry_after_s = _whole_seconds(decision.retry_after_s)
                self._log.warning(
                    "telegram.file_upload_throttled",
                    artifact_id=artifact_id,
                    size_bytes=size_bytes,
                    error_code="telegram_unavailable",
                    retry_after_s=retry_after_s,
                    outcome="throttled",
                )
                return UploadReceipt(
                    ok=False,
                    telegram_message_id=None,
                    error_code="telegram_unavailable",
                    retry_after_s=retry_after_s,
                )

        # PTB reads the stream into memory when it builds the multipart payload, before
        # awaiting the network. Remember where the descriptor started so a bounded
        # RetryAfter retry can seek back and upload the exact same bytes again.
        start_pos = _stream_position(handle.stream)
        retried = False
        while True:
            remaining = deadline_at - self._clock()
            if remaining <= 0.0:
                return self._failed(
                    artifact_id,
                    size_bytes,
                    "telegram_unavailable",
                    event="telegram.file_upload_deadline",
                )
            try:
                message = await self._send_once(
                    bot=bot,
                    chat_id=chat_id,
                    handle=handle,
                    caption=caption,
                    filename=filename,
                    timeout_s=remaining,
                )
            except asyncio.CancelledError:
                raise
            except RetryAfter as exc:
                wait_s = retry_after_seconds(exc)
                wait_whole_s = None if wait_s is None else _whole_seconds(wait_s)
                remaining_after = deadline_at - self._clock()
                fits = (
                    not retried
                    and wait_s is not None
                    and wait_s <= RETRY_AFTER_MAX_WAIT_S
                    and wait_s < remaining_after
                )
                if wait_s is None or not fits:
                    self._log.warning(
                        "telegram.file_upload_flooded",
                        artifact_id=artifact_id,
                        size_bytes=size_bytes,
                        error_code="telegram_unavailable",
                        retry_after_s=wait_whole_s,
                        waited=False,
                        outcome="failed",
                    )
                    return UploadReceipt(
                        ok=False,
                        telegram_message_id=None,
                        error_code="telegram_unavailable",
                        retry_after_s=wait_whole_s,
                    )
                retried = True
                if not _rewind(handle.stream, start_pos):
                    self._log.warning(
                        "telegram.file_upload_rewind_failed",
                        artifact_id=artifact_id,
                        size_bytes=size_bytes,
                        error_code="telegram_unavailable",
                        retry_after_s=wait_whole_s,
                        outcome="failed",
                    )
                    return UploadReceipt(
                        ok=False,
                        telegram_message_id=None,
                        error_code="telegram_unavailable",
                        retry_after_s=wait_whole_s,
                    )
                self._log.warning(
                    "telegram.file_upload_flooded",
                    artifact_id=artifact_id,
                    size_bytes=size_bytes,
                    error_code="telegram_unavailable",
                    retry_after_s=wait_whole_s,
                    waited=True,
                    outcome="retrying",
                )
                await self._sleep(wait_s)
                continue
            except Exception as exc:  # noqa: BLE001 - delivery failure is a receipt
                code = _classify_error(exc)
                self._log.warning(
                    "telegram.file_upload_failed",
                    artifact_id=artifact_id,
                    size_bytes=size_bytes,
                    error_code=code,
                    error_class=type(exc).__name__,
                    outcome="failed",
                )
                return UploadReceipt(
                    ok=False,
                    telegram_message_id=None,
                    error_code=code,
                    retry_after_s=None,
                )

            message_id = _message_id_of(message)
            if message_id is None:  # pragma: no cover - a real Message always carries one
                self._log.warning(
                    "telegram.file_upload_no_message_id",
                    artifact_id=artifact_id,
                    size_bytes=size_bytes,
                    outcome="failed",
                )
            self._log.info(
                "telegram.file_uploaded",
                artifact_id=artifact_id,
                size_bytes=size_bytes,
                telegram_message_id=message_id,
                outcome="ok",
            )
            return UploadReceipt(
                ok=True,
                telegram_message_id=message_id,
                error_code=None,
                retry_after_s=None,
            )

    # -- internals ---------------------------------------------------------- #

    def _resolve_bot(self) -> UploadBot | None:
        """Resolve the bot lazily, or ``None`` when no usable bot exists yet.

        Returns:
            The bot object, or ``None`` when the wiring passed nothing, a provider
            returned ``None``/an unusable value, or the provider raised. An object
            exposing an ``Application``-style ``.bot`` attribute is also accepted.

        Failure modes: none surfaced; a provider exception is logged by class name and
        reported as unavailable.
        """
        candidate: object = self._bot
        if candidate is None:
            return None
        if not _has_send_document(candidate):
            if not callable(candidate):
                return None
            try:
                candidate = candidate()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - provider failure is unavailability
                self._log.warning(
                    "telegram.file_upload_bot_provider_failed",
                    error_class=type(exc).__name__,
                    error_code="telegram_unavailable",
                    outcome="failed",
                )
                return None
            if candidate is None:
                return None
        if _has_send_document(candidate):
            return cast(UploadBot, candidate)
        inner = getattr(candidate, "bot", None)
        if _has_send_document(inner):
            return cast(UploadBot, inner)
        return None

    async def _send_once(
        self,
        *,
        bot: UploadBot,
        chat_id: int,
        handle: EgressHandle,
        caption: str | None,
        filename: str,
        timeout_s: float,
    ) -> object:
        """Perform one bounded ``send_document`` call over the open stream.

        Args:
            bot: resolved Bot API surface.
            chat_id: destination chat.
            handle: verified descriptor; ``handle.stream`` is passed, never a path.
            caption: optional caption, passed verbatim only when provided.
            filename: generated filename, passed when provided.
            timeout_s: remaining monotonic budget; caps every PTB timeout and the whole
                await.

        Returns:
            Whatever the client returned (a ``Message`` for PTB).

        Failure modes: whatever the client raises — the caller classifies it; a budget
        overrun raises built-in :class:`TimeoutError` (mapped to unavailable);
        :class:`asyncio.CancelledError` propagates.
        """
        options: dict[str, Any] = {
            "parse_mode": None,
            "read_timeout": timeout_s,
            "write_timeout": timeout_s,
            "connect_timeout": timeout_s,
        }
        if filename:
            options["filename"] = filename
        if caption is not None:
            options["caption"] = caption
        async with asyncio.timeout(timeout_s):
            return await bot.send_document(chat_id, handle.stream, **options)

    def _failed(
        self,
        artifact_id: str,
        size_bytes: int,
        code: str,
        *,
        event: str,
    ) -> UploadReceipt:
        """Log and return one value-free failure receipt.

        Args:
            artifact_id: the artifact id (safe to log).
            size_bytes: verified size in bytes (safe to log).
            code: the frozen §4.2.5 error code.
            event: stable dotted log event name.

        Returns:
            ``UploadReceipt(ok=False, telegram_message_id=None, error_code=code,
            retry_after_s=None)``.

        Failure modes: none; logging never raises.
        """
        self._log.warning(
            event,
            artifact_id=artifact_id,
            size_bytes=size_bytes,
            error_code=code,
            outcome="failed",
        )
        return UploadReceipt(
            ok=False,
            telegram_message_id=None,
            error_code=code,
            retry_after_s=None,
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _has_send_document(candidate: object) -> bool:
    """Report whether ``candidate`` has a callable ``send_document`` method."""
    return callable(getattr(candidate, "send_document", None))


def _classify_error(error: BaseException) -> str:
    """Map a Bot API failure to the frozen §4.2.5 upload code without reading bodies.

    Args:
        error: the exception the send raised; only its type and, for a ``BadRequest``,
            Telegram's own error message are inspected.

    Returns:
        ``telegram_too_large`` for a too-big ``BadRequest``; ``telegram_rejected`` for
        ``Forbidden`` and any other ``BadRequest``; ``telegram_unavailable`` for
        network/timeout/unknown failures.

    Failure modes: none.
    """
    if isinstance(error, Forbidden):
        return "telegram_rejected"
    if isinstance(error, BadRequest):
        return "telegram_too_large" if _is_too_large(error) else "telegram_rejected"
    return "telegram_unavailable"


def _is_too_large(error: BadRequest) -> bool:
    """Report whether a ``BadRequest`` carries a Telegram file-too-big marker."""
    message = getattr(error, "message", None)
    text = message if isinstance(message, str) else str(error)
    lowered = text.lower()
    return any(marker in lowered for marker in TOO_LARGE_MARKERS)


def _whole_seconds(seconds: float) -> int:
    """Round a wait up to whole seconds, never below 1 (the §4.4.2 shape)."""
    return max(1, math.ceil(seconds))


def _message_id_of(message: object) -> int | None:
    """Return ``message_id`` from a sent-message object, when it has one."""
    value = getattr(message, "message_id", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _stream_position(stream: object) -> int | None:
    """Return the stream's current read offset, or ``None`` when it cannot be read.

    Inputs: the binary stream of an :class:`EgressHandle`. Outputs: an integer offset
    suitable for :meth:`seek`, or ``None`` for a non-seekable stream. Failure modes:
    none; an exception from ``tell`` is treated as non-seekable.
    """
    tell = getattr(stream, "tell", None)
    if not callable(tell):
        return None
    try:
        position = tell()
    except Exception:  # noqa: BLE001 - a stream that cannot tell is simply not rewindable
        return None
    if isinstance(position, int) and not isinstance(position, bool):
        return position
    return None


def _rewind(stream: object, position: int | None) -> bool:
    """Seek ``stream`` back to ``position`` for one bounded retry.

    Inputs: the binary stream and the offset captured before the first attempt.
    Outputs: ``True`` when the stream is positioned at ``position`` again, ``False``
    when the stream is not rewindable. Failure modes: none; a seek failure returns
    ``False`` so the caller reports unavailability instead of sending an empty file.
    """
    if position is None:
        return False
    seek = getattr(stream, "seek", None)
    if not callable(seek):
        return False
    try:
        seek(position)
    except Exception:  # noqa: BLE001 - an unrewindable stream cannot be retried
        return False
    return True
