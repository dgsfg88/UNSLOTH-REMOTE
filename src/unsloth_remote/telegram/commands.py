"""Minimal command surface: ``/start``, ``/help`` and ``/status`` (task P3-1).

Three commands only, all **plain text** (no ``parse_mode``, previews disabled —
``docs/INTERFACES.md`` §4.8.7 L-4) and all reachable only after the allowlist gate in
:mod:`unsloth_remote.telegram.bot`.

``/status`` renders an injected health probe. It is the :meth:`Runtime.snapshot` /
:meth:`Runtime.health` callable supplied by the composition root, so the message can
only show what the core platform actually reported; this module never invents a
Studio, model or media state (P3-1 scope).

There is deliberately **no general text handler** yet: a plain message is not routed
anywhere until P3-4 adds the chat path, so the bot cannot silently drop or answer one.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from typing import Any, Final, Protocol

from telegram import Update
from telegram.ext import ContextTypes

from unsloth_remote.monitoring.health import HealthSnapshot

__all__ = [
    "HELP_TEXT",
    "MAX_STATUS_CHARS",
    "REFUSAL_TEXT",
    "START_TEXT",
    "STATUS_TIMEOUT_S",
    "HandlerCallback",
    "HealthProbe",
    "help_command",
    "make_status_handler",
    "reply",
    "start_command",
    "status_text",
]

#: Handler signature accepted by ``python-telegram-bot`` 22.x.
HandlerCallback = Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]

#: The fixed refusal of ``docs/SECURITY.md`` §4.1 and the §4.4.2 ``not_authorised``
#: user message: one short sentence, no detail, no hint about the owner.
REFUSAL_TEXT: Final[str] = "Not authorised."

#: ``/start`` — first contact. It states what this bot is and nothing it cannot back.
START_TEXT: Final[str] = (
    "Unsloth Remote is connected.\n"
    "This is the private bridge between your local Unsloth Studio and Telegram.\n"
    "Use /help for the commands, /status for a health check."
)

#: ``/help`` — the command list of this phase. Later phases extend it.
HELP_TEXT: Final[str] = (
    "Unsloth Remote commands\n"
    "/start - confirm the bot is reachable\n"
    "/help - show this list\n"
    "/status - report core platform health\n"
    "\n"
    "Only allowlisted users are answered. A notification, approval or chat reply "
    "arrives here when Studio sends one."
)

#: Budget for the injected health probe. A hung probe must not hold the handler; the
#: answer then says the snapshot is unavailable instead of guessing.
STATUS_TIMEOUT_S: Final[float] = 10.0

#: A rendered status must fit one Telegram message with headroom (4096 is the Bot API
#: ceiling; ``gateway.card_max_chars`` uses 3500 for the same reason).
MAX_STATUS_CHARS: Final[int] = 3500

_NO_HEALTH_TEXT: Final[str] = "Status is not available: no health source is wired into the bot."
_HEALTH_FAILED_TEXT: Final[str] = "Status is not available right now. Try again in a moment."


class HealthProbe(Protocol):
    """The health callable injected into ``/status``.

    ``Runtime.snapshot`` is synchronous and cheap (last observed values);
    ``Runtime.health`` is a coroutine that runs the probes once. Both are accepted, so
    the composition root decides which freshness it wants.
    """

    def __call__(self) -> HealthSnapshot | Awaitable[HealthSnapshot]:
        """Return a snapshot, or an awaitable resolving to one."""
        ...


async def reply(context: ContextTypes.DEFAULT_TYPE, chat_id: int | None, text: str) -> bool:
    """Send one plain-text message and report whether Telegram accepted it.

    Args:
        context: the handler context (its ``bot`` is the transport).
        chat_id: destination chat; ``None`` is a no-op.
        text: already-rendered plain text, never a raw exception or a secret.

    Returns:
        ``True`` when the send succeeded, ``False`` for a missing chat or a Telegram
        failure. A failure is a normal outcome (§4.2.8: ports do not raise for it) and
        is left to the caller to log. ``parse_mode`` is passed explicitly as ``None``,
        so a future bot-level default cannot turn a plain-text message into HTML or
        Markdown (L-4).

    Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates.
    """
    if chat_id is None or not text:
        return False
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=None,
            disable_web_page_preview=True,
        )
    except Exception:  # noqa: BLE001 - a failed reply is reported, never raised
        return False
    return True


def status_text(snapshot: HealthSnapshot, *, poller: str | None = None) -> str:
    """Render one :class:`~unsloth_remote.monitoring.health.HealthSnapshot` as plain text.

    Args:
        snapshot: the immutable health view; only its own fields are used.
        poller: this transport's polling state (``running``/``backoff``/``stopped``),
            omitted when the caller has none.

    Returns:
        A short multi-line report, capped at :data:`MAX_STATUS_CHARS`. It contains
        component names, statuses, §4.4.2 codes and UTC timestamps only — no path, no
        URL, no chat id and no secret, because the snapshot holds none.

    Failure modes: none.
    """
    lines: list[str] = [
        "Unsloth Remote status",
        f"state: {snapshot.status.value} (ready={'yes' if snapshot.ready else 'no'}, "
        f"live={'yes' if snapshot.live else 'no'})",
    ]
    if poller:
        lines.append(f"polling: {poller}")
    if snapshot.started_at is not None:
        lines.append(f"started: {_stamp(snapshot.started_at)}")
    lines.append(f"observed: {_stamp(snapshot.generated_at)}")
    if snapshot.components:
        lines.append("components:")
        for component in snapshot.components:
            detail = "" if component.error_code is None else f" ({component.error_code})"
            stale = " [stale]" if component.stale else ""
            lines.append(f"- {component.name}: {component.status.value}{detail}{stale}")
    else:
        lines.append("components: none registered")
    text = "\n".join(lines)
    if len(text) <= MAX_STATUS_CHARS:
        return text
    return text[: MAX_STATUS_CHARS - 14].rstrip() + "\n(truncated)"


async def read_health(
    probe: HealthProbe, *, timeout_s: float = STATUS_TIMEOUT_S
) -> HealthSnapshot | None:
    """Resolve the injected health probe inside one bounded budget.

    Args:
        probe: synchronous or asynchronous health callable.
        timeout_s: hard budget; a probe that overruns it is abandoned.

    Returns:
        The snapshot, or ``None`` when the probe failed or timed out. A failure is
        rendered as "not available", never as an invented status.

    Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates.
    """
    try:
        async with asyncio.timeout(timeout_s):
            result = probe()
            if inspect.isawaitable(result):
                return await result
            return result
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a broken probe becomes "not available"
        return None


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/start``: one static paragraph.

    Args:
        update: the incoming update (its chat is the reply target).
        context: the handler context.

    Returns: ``None``. Failure modes: none surfaced.
    """
    await reply(context, _chat_id(update), START_TEXT)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/help``: the command list of this phase.

    Args:
        update: the incoming update.
        context: the handler context.

    Returns: ``None``. Failure modes: none surfaced.
    """
    await reply(context, _chat_id(update), HELP_TEXT)


def make_status_handler(
    health: HealthProbe | None,
    *,
    poller_state: Callable[[], str] | None = None,
    timeout_s: float = STATUS_TIMEOUT_S,
) -> HandlerCallback:
    """Build the ``/status`` callback around an injected health probe.

    Args:
        health: the probe (``Runtime.snapshot``/``Runtime.health``); ``None`` makes the
            command answer that no health source is wired, rather than fake one.
        poller_state: optional callable returning the transport's polling state.
        timeout_s: probe budget passed to :func:`read_health`.

    Returns:
        A handler callback with the ``python-telegram-bot`` signature.

    Failure modes: none; a failing probe yields the "not available" sentence.
    """

    async def _status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = _chat_id(update)
        if health is None:
            await reply(context, chat_id, _NO_HEALTH_TEXT)
            return
        snapshot = await read_health(health, timeout_s=timeout_s)
        if snapshot is None:
            await reply(context, chat_id, _HEALTH_FAILED_TEXT)
            return
        poller = None
        if poller_state is not None:
            try:
                poller = poller_state()
            except Exception:  # noqa: BLE001 - a status label cannot fail the reply
                poller = None
        await reply(context, chat_id, status_text(snapshot, poller=poller))

    return _status


def _chat_id(update: Update) -> int | None:
    """Return the update's chat id, or ``None`` when it has no chat.

    Args:
        update: the incoming update.

    Returns: the id or ``None``. Failure modes: none.
    """
    chat = getattr(update, "effective_chat", None)
    return None if chat is None else getattr(chat, "id", None)


def _stamp(moment: datetime) -> str:
    """Render a snapshot timestamp as UTC ISO-8601 with a ``Z`` suffix.

    Args:
        moment: an aware (or, defensively, naive) datetime.

    Returns:
        The second-precision UTC string. Failure modes: none.
    """
    try:
        rendered = moment.isoformat(timespec="seconds")
    except (TypeError, ValueError):  # pragma: no cover - datetime.isoformat is total
        return "unknown"
    return rendered.replace("+00:00", "Z")
