"""Command surface: ``/start``, ``/help``, ``/status`` and ``/settings`` (task P3-2).

Every command here is backed by data the bot already has:

* ``/start`` — one fixed paragraph;
* ``/help`` — rendered from :class:`~unsloth_remote.telegram.registry.CommandRegistry`,
  so it can never list a command the bot does not have;
* ``/status`` — an injected health probe (:class:`HealthProbe`), i.e. the
  :meth:`Runtime.snapshot` / :meth:`Runtime.health` callable of the composition root;
* ``/settings`` — the ``telegram.*`` snapshot the transport is running with, minus
  every secret and every id (§4.5.3, §4.8.7).

Everything is **plain text** (no ``parse_mode``, previews disabled — ``docs/INTERFACES.md``
§4.8.7 L-4) and reachable only after the allowlist gate in
:mod:`unsloth_remote.telegram.bot` plus that module's per-handler re-check.

Delivery (task P3-5) goes through :func:`reply`, which is a thin wrapper over
:func:`unsloth_remote.telegram.messages.deliver_text`: every command reply is split
under ``telegram.message_chunk_chars`` and spends one token of the transport's
per-chat bucket. The renderers in this module already cap their own text well
below one message (``MAX_STATUS_CHARS``/``MAX_HELP_CHARS`` = 3500), so in practice
a command answers in one message; the wrapper is what guarantees that, not each
renderer.

An unknown command is answered by :func:`unknown_command`, registered as
``MessageHandler(filters.COMMAND)`` *after* the known commands: one fixed hint
(:data:`UNKNOWN_COMMAND_TEXT`) that never quotes what the user sent.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Final, Protocol

from telegram import Update
from telegram.ext import ContextTypes

from unsloth_remote.config import TelegramSettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.health import HealthSnapshot
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import Decision

from .access import AccessPolicy
from .approval_ports import ApprovalDecider
from .messages import DEFAULT_CHUNK_CHARS, SleepFn, deliver_text
from .rate_limit import RateLimiter
from .registry import CommandRegistry, HandlerCallback

__all__ = [
    "APPROVAL_ALREADY_APPROVED_TEXT",
    "APPROVAL_ALREADY_DENIED_TEXT",
    "APPROVAL_ALREADY_EXPIRED_TEXT",
    "APPROVAL_APPROVED_TEXT",
    "APPROVAL_DENIED_TEXT",
    "APPROVAL_ERROR_TEXT",
    "APPROVAL_EXPIRED_TEXT",
    "APPROVAL_UNKNOWN_TEXT",
    "APPROVE_DESCRIPTION",
    "APPROVE_USAGE_TEXT",
    "HELP_DESCRIPTION",
    "MAX_STATUS_CHARS",
    "REFUSAL_TEXT",
    "REJECT_DESCRIPTION",
    "REJECT_USAGE_TEXT",
    "SETTINGS_DESCRIPTION",
    "START_DESCRIPTION",
    "START_TEXT",
    "STATUS_DESCRIPTION",
    "STATUS_TIMEOUT_S",
    "UNKNOWN_COMMAND_TEXT",
    "HandlerCallback",
    "HealthProbe",
    "accepted_user_count",
    "make_approval_command_handler",
    "make_help_handler",
    "make_settings_handler",
    "make_status_handler",
    "reply",
    "settings_text",
    "start_command",
    "status_text",
    "unknown_command",
]

#: The fixed refusal of ``docs/SECURITY.md`` §4.1 and the §4.4.2 ``not_authorised``
#: user message: one short sentence, no detail, no hint about the owner.
REFUSAL_TEXT: Final[str] = "Not authorised."

#: ``/start`` — first contact. It states what this bot is and nothing it cannot back.
START_TEXT: Final[str] = (
    "Unsloth Remote is connected.\n"
    "This is the private bridge between your local Unsloth Studio and Telegram.\n"
    "Use /help for the commands, /status for a health check."
)

#: One-line descriptions, the single source of truth for ``/help``. They are
#: registered by the transport and rendered by
#: :meth:`~unsloth_remote.telegram.registry.CommandRegistry.help_text`, so the list a
#: user sees and the handlers the bot registers cannot drift apart.
START_DESCRIPTION: Final[str] = "confirm the bot is reachable"
HELP_DESCRIPTION: Final[str] = "list the available commands"
STATUS_DESCRIPTION: Final[str] = "report core platform health"
SETTINGS_DESCRIPTION: Final[str] = "show the Telegram settings in use"
APPROVE_DESCRIPTION: Final[str] = "approve an approval request by id"
REJECT_DESCRIPTION: Final[str] = "reject an approval request by id"

#: Fallback-command copy (P7-3). Fixed sentences only: no exception text, no body.
APPROVE_USAGE_TEXT: Final[str] = "Usage: /approve <approval_id>"
REJECT_USAGE_TEXT: Final[str] = "Usage: /reject <approval_id>"
APPROVAL_APPROVED_TEXT: Final[str] = "Approval approved."
APPROVAL_DENIED_TEXT: Final[str] = "Approval rejected."
APPROVAL_ALREADY_APPROVED_TEXT: Final[str] = "This approval was already approved; nothing changed."
APPROVAL_ALREADY_DENIED_TEXT: Final[str] = "This approval was already rejected; nothing changed."
APPROVAL_EXPIRED_TEXT: Final[str] = (
    "This approval has expired or was cancelled; nothing was approved."
)
APPROVAL_ALREADY_EXPIRED_TEXT: Final[str] = (
    "This approval has already expired; nothing was approved."
)
APPROVAL_UNKNOWN_TEXT: Final[str] = "Unknown or already closed approval id."
APPROVAL_ERROR_TEXT: Final[str] = (
    "The decision could not be recorded right now. Try again in a moment."
)

_APPROVAL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^apr_[0-9a-f]{16}$")
_LOG: Final[ComponentLogger] = get_logger("telegram")

#: The one answer an unknown command gets. Fixed text: it never echoes the command
#: the sender typed (untrusted input, §4.8.7) and never reveals whether a future
#: command exists.
UNKNOWN_COMMAND_TEXT: Final[str] = "Unknown command. Use /help for the available commands."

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


async def reply(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int | None,
    text: str,
    *,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
    sleep: SleepFn | None = None,
) -> bool:
    """Deliver one plain-text message, chunked and rate limited (P3-5).

    Args:
        context: the handler context (its ``bot`` is the transport).
        chat_id: destination chat; ``None`` is a no-op.
        text: already-rendered plain text, never a raw exception or a secret.
        limit: characters per message; ``telegram.message_chunk_chars`` at the
            wiring site. A body longer than this is delivered as several messages.
        limiter: the transport's per-chat token bucket. ``None`` sends unthrottled;
            :mod:`.bot` passes its limiter everywhere except the refusal path,
            whose own throttle already owns that rule.
        sleep: wait function for a bounded flood retry; defaults to
            :func:`asyncio.sleep`. Tests inject a recorder so nothing really sleeps.

    Returns:
        ``True`` when Telegram accepted every piece, ``False`` for a missing chat,
        an empty body, a bucket refusal or a transport failure. A failure is a
        normal outcome (§4.2.8: ports do not raise for it) and is left to the
        caller to log.

    Failure modes: none surfaced; :class:`asyncio.CancelledError` propagates.
    ``parse_mode`` is always ``None`` (:func:`unsloth_remote.telegram.messages.deliver_text`
    passes it explicitly), so a future bot-level default cannot turn a plain-text
    message into HTML or Markdown (L-4).
    """
    return await deliver_text(
        context.bot,
        chat_id,
        text,
        limit=limit,
        limiter=limiter,
        sleep=sleep,
    )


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


async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
) -> None:
    """Handle ``/start``: one static paragraph.

    Args:
        update: the incoming update (its chat is the reply target).
        context: the handler context.
        limit: characters per delivered message (P3-5 chunking).
        limiter: the transport's per-chat bucket; ``None`` sends unthrottled.

    Returns: ``None``. Failure modes: none surfaced.
    """
    await reply(context, _chat_id(update), START_TEXT, limit=limit, limiter=limiter)


def make_help_handler(
    registry: CommandRegistry,
    *,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
) -> HandlerCallback:
    """Build the ``/help`` callback around the live command registry.

    Args:
        registry: the registry the transport registers its commands in. The text is
            rendered **at call time**, so ``/help`` always matches the handlers that
            are actually wired — including ``/help`` itself.
        limit: characters per delivered message (P3-5 chunking).
        limiter: the transport's per-chat bucket; ``None`` sends unthrottled.

    Returns:
        A handler callback with the ``python-telegram-bot`` signature.

    Failure modes: none; an empty registry renders its own "no command" line.
    """

    async def _help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await reply(context, _chat_id(update), registry.help_text(), limit=limit, limiter=limiter)

    return _help


async def unknown_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
) -> None:
    """Handle any ``/command`` the registry does not know: one fixed hint.

    Args:
        update: the incoming update (only its chat is read).
        context: the handler context.
        limit: characters per delivered message (P3-5 chunking).
        limiter: the transport's per-chat bucket; ``None`` sends unthrottled.

    Returns:
        ``None``. The answer is :data:`UNKNOWN_COMMAND_TEXT` verbatim: the message text
        is never read, so nothing the sender typed can be echoed, and no Studio, media
        or approval code is reached (§4.8.7). Failure modes: none surfaced.
    """
    await reply(context, _chat_id(update), UNKNOWN_COMMAND_TEXT, limit=limit, limiter=limiter)


def accepted_user_count(access: AccessPolicy) -> int:
    """Count the Telegram accounts this transport will actually answer.

    Args:
        access: the allowlist/chat policy the gate enforces.

    Returns:
        ``0`` when no owner is configured, ``1`` while only the owner is accepted (the
        product default, even if ``telegram.allowed_user_ids`` names more), otherwise
        the number of distinct accepted ids. The owner id itself is never returned or
        rendered — only this count.

    Failure modes: none.
    """
    owner = access.owner_user_id
    if owner is None:
        return 0
    if not access.allow_multiple_users:
        return 1
    return len(access.allowed_user_ids | {owner})


def settings_text(
    settings: TelegramSettings,
    access: AccessPolicy,
    *,
    poller: str | None = None,
) -> str:
    """Render the ``telegram.*`` settings the bot is running with, as plain text.

    Args:
        settings: the immutable ``telegram`` section (``docs/INTERFACES.md`` §4.5.3).
        access: the allowlist policy, used only for the accepted-user **count**.
        poller: this transport's polling state (``running``/``backoff``/``stopped``),
            omitted from the line when the caller has none.

    Returns:
        A header line plus eight field lines, each a label and a value the bot really
        holds: enabled, polling, owner configured (``yes``/``no``), accepted-user count,
        message chunk size, edit interval, update-dedupe TTL and the webhook status. It
        never contains the bot token, an owner/user/chat id, a URL or any other secret:
        the only values are booleans, one count, three validated integers and fixed
        phrases.

    Failure modes: none.
    """
    polling = "long polling" if poller is None else f"long polling ({poller})"
    if not access.allow_multiple_users:
        users = f"{accepted_user_count(access)} (owner only)"
    else:
        users = f"{accepted_user_count(access)} (multiple users enabled)"
    if settings.webhook_url is None:
        webhook = "none (long polling only)"
    else:
        # Never render the URL: configuration validation already refuses a non-null
        # value, and a URL can embed credentials.
        webhook = "set, refused (long polling only)"
    lines: list[str] = [
        "Unsloth Remote Telegram settings",
        f"enabled: {'yes' if settings.enabled else 'no'}",
        f"polling: {polling}",
        f"owner configured: {'yes' if settings.owner_user_id is not None else 'no'}",
        f"allowed users: {users}",
        f"message chunk: {settings.message_chunk_chars} characters",
        f"edit interval: {settings.edit_interval_ms} ms",
        f"update dedupe TTL: {settings.update_dedupe_ttl_s} s",
        f"webhook: {webhook}",
    ]
    return "\n".join(lines)


def make_settings_handler(
    settings: TelegramSettings,
    access: AccessPolicy,
    *,
    poller_state: Callable[[], str] | None = None,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
) -> HandlerCallback:
    """Build the ``/settings`` callback around the injected settings snapshot.

    Args:
        settings: the immutable ``telegram`` section this transport runs with.
        access: the allowlist policy, used only for the accepted-user count.
        poller_state: optional callable returning the transport's polling state.
        limit: characters per delivered message (P3-5 chunking).
        limiter: the transport's per-chat bucket; ``None`` sends unthrottled.

    Returns:
        A handler callback with the ``python-telegram-bot`` signature.

    Failure modes: none; a raising ``poller_state`` only drops the state suffix.
    """

    async def _settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        poller = None
        if poller_state is not None:
            try:
                poller = poller_state()
            except Exception:  # noqa: BLE001 - a status label cannot fail the reply
                poller = None
        await reply(
            context,
            _chat_id(update),
            settings_text(settings, access, poller=poller),
            limit=limit,
            limiter=limiter,
        )

    return _settings


def make_status_handler(
    health: HealthProbe | None,
    *,
    poller_state: Callable[[], str] | None = None,
    timeout_s: float = STATUS_TIMEOUT_S,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
) -> HandlerCallback:
    """Build the ``/status`` callback around an injected health probe.

    Args:
        health: the probe (``Runtime.snapshot``/``Runtime.health``); ``None`` makes the
            command answer that no health source is wired, rather than fake one.
        poller_state: optional callable returning the transport's polling state.
        timeout_s: probe budget passed to :func:`read_health`.
        limit: characters per delivered message (P3-5 chunking).
        limiter: the transport's per-chat bucket; ``None`` sends unthrottled.

    Returns:
        A handler callback with the ``python-telegram-bot`` signature.

    Failure modes: none; a failing probe yields the "not available" sentence.
    """

    async def _status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = _chat_id(update)
        if health is None:
            await reply(context, chat_id, _NO_HEALTH_TEXT, limit=limit, limiter=limiter)
            return
        snapshot = await read_health(health, timeout_s=timeout_s)
        if snapshot is None:
            await reply(context, chat_id, _HEALTH_FAILED_TEXT, limit=limit, limiter=limiter)
            return
        poller = None
        if poller_state is not None:
            try:
                poller = poller_state()
            except Exception:  # noqa: BLE001 - a status label cannot fail the reply
                poller = None
        await reply(
            context, chat_id, status_text(snapshot, poller=poller), limit=limit, limiter=limiter
        )

    return _status


def make_approval_command_handler(
    approvals: ApprovalDecider,
    *,
    decision: str,
    owner_user_id: int | None,
    limit: int = DEFAULT_CHUNK_CHARS,
    limiter: RateLimiter | None = None,
    logger: ComponentLogger | None = None,
) -> HandlerCallback:
    """Build the ``/approve`` or ``/reject`` fallback command (owner only).

    Args:
        approvals: the approval service (the same ``decide`` the buttons call).
        decision: ``"approved"`` for ``/approve`` or ``"denied"`` for ``/reject``.
        owner_user_id: ``telegram.owner_user_id``; only this user may decide.
        limit: characters per reply message (P3-5 chunking).
        limiter: the transport's per-chat bucket.
        logger: optional component logger for tests.

    Returns:
        A handler callback. Missing/malformed ids, unknown ids, a non-owner sender
        and any service failure all produce fixed sentences; no raw exception text
        or token is ever replied or logged.

    Failure modes: :class:`ValueError` for an invalid ``decision`` (programming
    error at wiring time).
    """
    if decision not in ("approved", "denied"):
        raise ValueError("decision must be 'approved' or 'denied'")
    usage = APPROVE_USAGE_TEXT if decision == "approved" else REJECT_USAGE_TEXT
    log = logger if logger is not None else _LOG

    async def _handle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = _chat_id(update)
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if (
            owner_user_id is None
            or isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id != owner_user_id
        ):
            log.warning(
                "telegram.approval_command_rejected",
                reason_code="forbidden_actor",
                user_id=user_id if isinstance(user_id, int) else None,
                outcome="rejected",
            )
            await reply(context, chat_id, REFUSAL_TEXT, limit=limit, limiter=limiter)
            return
        approval_id = _approval_argument(update, context)
        if approval_id is None:
            await reply(context, chat_id, usage, limit=limit, limiter=limiter)
            return
        if _APPROVAL_ID_RE.fullmatch(approval_id) is None:
            await reply(context, chat_id, APPROVAL_UNKNOWN_TEXT, limit=limit, limiter=limiter)
            return
        try:
            decided = await approvals.decide(approval_id, decision=decision, decided_by=user_id)
        except asyncio.CancelledError:
            raise
        except UnslothRemoteError as exc:
            code = _error_code_of(exc)
            log.warning(
                "telegram.approval_command_failed",
                approval_id=approval_id,
                error_code=code,
                outcome="rejected" if code in ("unknown_approval", "forbidden_actor") else "failed",
            )
            if code == "unknown_approval":
                text = APPROVAL_UNKNOWN_TEXT
            elif code == "forbidden_actor":
                text = REFUSAL_TEXT
            else:
                text = APPROVAL_ERROR_TEXT
            await reply(context, chat_id, text, limit=limit, limiter=limiter)
            return
        except Exception as exc:  # noqa: BLE001 - a handler never leaks an exception
            log.warning(
                "telegram.approval_command_failed",
                approval_id=approval_id,
                error_class=type(exc).__name__,
                outcome="failed",
            )
            await reply(context, chat_id, APPROVAL_ERROR_TEXT, limit=limit, limiter=limiter)
            return
        state = _enum_value(decided.state)
        delivery = _enum_value(decided.delivery)
        log.info(
            "telegram.approval_command_decided",
            approval_id=approval_id,
            decision=state,
            delivery=delivery,
            decided_by=user_id,
            outcome="ok",
        )
        await reply(
            context,
            chat_id,
            _decision_reply(decided),
            limit=limit,
            limiter=limiter,
        )

    return _handle


def _approval_argument(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    """Return the command argument id from ``context.args`` or the message text."""
    args = getattr(context, "args", None)
    if isinstance(args, (list, tuple)) and args:
        value = str(args[0]).strip()
        return value or None
    message = getattr(update, "message", None)
    if message is None:
        message = getattr(update, "effective_message", None)
    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return None
    parts = text.split()
    if len(parts) < 2:
        return None
    value = parts[1].strip()
    return value or None


def _decision_reply(decided: Decision) -> str:
    """Render the fixed user-facing reply for a ``Decision``."""
    state = _enum_value(decided.state)
    delivery = _enum_value(decided.delivery)
    if delivery == "repeat":
        if state == "approved":
            return APPROVAL_ALREADY_APPROVED_TEXT
        if state == "denied":
            return APPROVAL_ALREADY_DENIED_TEXT
        return APPROVAL_ALREADY_EXPIRED_TEXT
    if state == "approved":
        return APPROVAL_APPROVED_TEXT
    if state == "denied":
        return APPROVAL_DENIED_TEXT
    return APPROVAL_EXPIRED_TEXT


def _enum_value(value: object) -> str:
    """Return the string value of a ``StrEnum`` or plain string."""
    return str(getattr(value, "value", value))


def _error_code_of(error: object) -> str:
    """Return the §4.4.2 code of an exception without reading its message."""
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and code else "internal"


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
