"""Telegram transport bootstrap: long polling, gate, dedupe, shutdown (task P3-1).

What this module owns
---------------------

* One ``python-telegram-bot`` 22.x :class:`~telegram.ext.Application`, built **only**
  from ``telegram.bot_token`` and driven by **outbound long polling**. No webhook is
  ever set; ``telegram.webhook_url`` is refused (config already forbids it) and the
  polling bootstrap deletes any webhook left on the bot account.
* A handler-group ``-1`` gate: ``update_id`` dedupe → allowlist → chat scope. Nothing
  else runs for a rejected update, and an unknown user gets one short refusal.
* The command surface as a registry (:mod:`.registry`): ``/start``, ``/help``,
  ``/status``, ``/settings``, plus ``/chat`` **when** a Studio chat client and a session
  store are injected (P3-4a) and a trailing ``MessageHandler(filters.COMMAND)`` that
  answers any other command with one fixed hint. There is still no general text handler:
  a plain message is not routed anywhere, so the bot cannot silently drop or answer one.
* A redacted error handler and a bounded shutdown: stop polling, let ``Application``
  drain, cancel leftover handler tasks, close the Application. Every step is
  idempotent, so a second ``stop()`` is a no-op and a second ``start()`` while running
  does nothing.

Reconnection
------------

Verified against the installed ``python-telegram-bot`` 22.8
(``telegram/ext/_utils/networkloop.py::network_retry_loop``, called by
``Updater._start_polling`` with ``max_retries=-1``): a failed ``getUpdates`` never
ends the process. The wait between attempts starts at 1 s and grows by 1.5x capped
at 30 s (``min(30, 1.5 * interval)``); a ``TimedOut`` is retried immediately
(interval 0); a ``RetryAfter`` waits the server-provided delay plus 0.5 s. Only a
plain ``TelegramError`` (network failure, conflict, …) is reported to the
``error_callback`` we pass, so :meth:`TelegramBot.on_poll_error` records
``backoff`` for health for exactly those; ``RetryAfter``/``TimedOut`` are handled
inside the loop without calling it, and an ``InvalidToken`` aborts the loop
instead of retrying (its ``on_poll_error`` ERROR branch is therefore defensive:
correct if PTB ever routes one there, unreachable in 22.8). Every path here is
tested against the installed loop in ``tests/unit/telegram/test_polling_backoff.py``,
including that the callback itself never raises — PTB aborts the loop if it does.
Only the initial bootstrap (delete-webhook / allowed-updates) is bounded here
(``POLL_BOOTSTRAP_RETRIES``). A supervised *process* restart is out of scope (P8).

Delivery
--------

Every outbound message — command reply, ``/chat`` answer, error notice — goes
through :func:`.commands.reply` → :func:`.messages.deliver_text`, so chunking under
``telegram.message_chunk_chars``, the per-chat token bucket
(:class:`.rate_limit.RateLimiter`) and the single bounded ``RetryAfter`` retry are
applied in one place (P3-5). The bucket is per :class:`TelegramBot`, so two tests
(or two transports) never share tokens.

Known limits of this task
------------------------

``telegram.poll_limit`` is validated by config but not plumbed: PTB 22's
``Updater.start_polling`` has no ``limit`` parameter and the Bot API default is
already 100, which is the configured default. Revisiting it belongs to P3-5 or
later; nothing depends on it.

Token handling
--------------

The token is read from :class:`pydantic.SecretStr` exactly once, inside
:func:`build_application`, and handed straight to the PTB builder. It is never stored
in a log field, never formatted into an error and never included in a refusal or notice
string; the logging pipeline additionally masks its exact value (§4.8.5). Building the
application also raises the ``telegram`` library logger's floor to WARNING, because
PTB's DEBUG output includes the base URL (which embeds the token) — see
:func:`_harden_library_logging`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Protocol

from telegram import Update
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_SECRET_MISSING,
    SECRET_TELEGRAM_BOT_TOKEN,
    ConfigError,
    TelegramSettings,
)
from unsloth_remote.errors import ALL_ERROR_CODES, UnslothRemoteError
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.ports import IdGenerator, IdKind, SessionStore, StudioChatClient

from .access import AccessDecision, AccessPolicy, RefusalThrottle
from .approval_ports import ApprovalDecider, CardLookup, QuestionAsker
from .audit import AuditHook, emit_audit
from .callbacks import make_callback_handler, make_question_reply_handler
from .chat import CHAT_DESCRIPTION, DEFAULT_PERSONA_SLUG, ChatLimits, make_chat_handler
from .commands import (
    APPROVE_DESCRIPTION,
    HELP_DESCRIPTION,
    REFUSAL_TEXT,
    REJECT_DESCRIPTION,
    SETTINGS_DESCRIPTION,
    START_DESCRIPTION,
    STATUS_DESCRIPTION,
    HandlerCallback,
    HealthProbe,
    make_approval_command_handler,
    make_help_handler,
    make_settings_handler,
    make_status_handler,
    reply,
    start_command,
    unknown_command,
)
from .dedupe import UpdateDeduper
from .rate_limit import RateLimiter
from .registry import CommandRegistry, CommandSpec
from .tasks import HandlerTasks

__all__ = [
    "ALLOWED_UPDATES",
    "ALLOWED_UPDATES_WITH_CALLBACKS",
    "APPLICATION_ERROR_CODE",
    "POLL_BOOTSTRAP_RETRIES",
    "BotState",
    "TelegramBot",
    "build_application",
    "error_code_for",
]

#: Update kinds the transport asks Telegram for when no callback services are wired.
#: ``callback_query`` is added (see :data:`ALLOWED_UPDATES_WITH_CALLBACKS`) only when
#: an approval or question service is injected, so a tap is never delivered without
#: a handler (P3-3/P7-3).
ALLOWED_UPDATES: Final[tuple[str, ...]] = ("message",)

#: Update kinds when approval/question callbacks are wired.
ALLOWED_UPDATES_WITH_CALLBACKS: Final[tuple[str, ...]] = ("message", "callback_query")

#: Bounded bootstrap attempts (delete-webhook + allowed-updates). The long-poll loop
#: itself retries forever with its own capped backoff; only this first phase must not
#: block a startup indefinitely.
POLL_BOOTSTRAP_RETRIES: Final[int] = 3

#: Default error code for a handler failure that is neither an ``UnslothRemoteError``
#: nor a Telegram transport error.
APPLICATION_ERROR_CODE: Final[str] = "internal"

_POLL_RUNNING: Final[str] = "running"
_POLL_BACKOFF: Final[str] = "backoff"
_POLL_STOPPED: Final[str] = "stopped"

#: The library logger whose DEBUG output can contain the bot token (see
#: :func:`_harden_library_logging`), and the floor this transport keeps.
_PTB_LOGGER_NAME: Final[str] = "telegram"
_PTB_LOG_FLOOR: Final[int] = logging.WARNING

_NOTICE_TEMPLATE: Final[str] = (
    "Something went wrong while handling that request. Reference: {corr_id}"
)

_LOG: Final[ComponentLogger] = get_logger("telegram")


class BotState(StrEnum):
    """Lifecycle state of one :class:`TelegramBot` (mirrors ``RuntimePhase``)."""

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class PollingUpdater(Protocol):
    """The slice of ``telegram.ext.Updater`` this transport drives."""

    @property
    def running(self) -> bool:
        """Whether the updater is polling right now."""
        ...

    async def start_polling(
        self,
        *,
        poll_interval: float = 0.0,
        timeout: int = 10,  # noqa: ASYNC109 - PTB names the long-poll hold "timeout"
        bootstrap_retries: int = 0,
        allowed_updates: Sequence[str] | None = None,
        drop_pending_updates: bool | None = None,
        error_callback: Callable[[TelegramError], None] | None = None,
    ) -> object:
        """Start long polling and return the update queue (ignored here)."""
        ...

    async def stop(self) -> None:
        """Stop polling and wait for the polling task."""
        ...


class ApplicationLike(Protocol):
    """The slice of ``telegram.ext.Application`` this transport needs.

    Declared as a protocol so a unit test can drive the lifecycle with a fake whose
    methods only record calls: no socket, no token validation, no event loop policy.
    """

    @property
    def updater(self) -> PollingUpdater | None:
        """The polling updater, or ``None`` when the application has none."""
        ...

    @property
    def running(self) -> bool:
        """Whether the application is running."""
        ...

    @property
    def bot(self) -> Any:
        """The bot used by handlers."""
        ...

    async def initialize(self) -> None:
        """Fetch bot identity and prepare the application."""
        ...

    async def start(self) -> None:
        """Start the update processor."""
        ...

    async def stop(self) -> None:
        """Stop fetching updates and drain the queue."""
        ...

    async def shutdown(self) -> None:
        """Close the bot and the updater."""
        ...

    def add_handler(self, handler: Any, group: int = 0) -> None:
        """Register one handler in a group."""
        ...

    def add_error_handler(self, callback: Any, block: bool = True) -> None:
        """Register the application-level error handler."""
        ...


def build_application(settings: TelegramSettings) -> ApplicationLike:
    """Build the real ``python-telegram-bot`` application for long polling.

    Args:
        settings: the validated ``telegram`` section. ``bot_token`` must be set; the
            owner ids and allowlist are enforced by :class:`AccessPolicy`, not here.

    Returns:
        An uninitialised :class:`~telegram.ext.Application` with
        ``concurrent_updates(False)``: updates are processed one at a time, which keeps
        ordering and the "one refusal per unknown user" rule deterministic for a
        single-owner bot. Building performs no network I/O.

    Failure modes:
        :class:`~unsloth_remote.config.ConfigError` ``config_secret_missing`` when the
        token is absent — a value-free error that never echoes the token.
    """
    token = _bot_token(settings)
    _harden_library_logging()
    return Application.builder().token(token).concurrent_updates(False).build()


def _harden_library_logging() -> None:
    """Raise PTB's own log floor to WARNING so its DEBUG URL line never leaks the token.

    ``telegram.Bot`` logs ``"Set Bot API URL: <base url>"`` at DEBUG, and the base URL
    embeds ``https://api.telegram.org/bot<token>``. That is the one place the Bot API
    client could put the token into a *log* line, so the transport (the only owner of
    the bot token) raises the library logger's floor once, before the bot exists.

    The floor is never lowered: a deployment that deliberately set ``telegram`` to
    ERROR keeps it. Our own records are redacted by ``monitoring/redaction.py``
    independently of this line.

    Returns: ``None``. Failure modes: none.
    """
    logger = logging.getLogger(_PTB_LOGGER_NAME)
    if logger.level == logging.NOTSET or logger.level < _PTB_LOG_FLOOR:
        logger.setLevel(_PTB_LOG_FLOOR)


class TelegramBot:
    """Own the Telegram long-polling lifecycle of one process.

    Args:
        settings: the immutable ``telegram`` settings snapshot.
        health: optional health probe for ``/status`` (``Runtime.snapshot`` or
            ``Runtime.health``). ``None`` makes ``/status`` say no source is wired.
        application_factory: builds the application; defaults to
            :func:`build_application`. Tests pass a fake.
        ids: injected :class:`~unsloth_remote.ports.IdGenerator` (Q-4.5); used only to
            mint the ``corr_id`` of an error record.
        clock: monotonic seconds source for dedupe and refusal throttling.
        dedupe: pre-built dedupe cache; defaults to one sized by
            ``telegram.update_dedupe_ttl_s``.
        shutdown_grace_s: how long ``stop`` may wait for PTB to drain and for leftover
            handler tasks to unwind.
        chat: optional Studio chat port (§4.2.4). ``/chat`` is registered only when this
            **and** ``sessions`` are both supplied; the command is absent otherwise,
            because a handler without a backend could only lie (P3-4a).
        sessions: optional session/message port (§4.2.7); the other half of ``/chat``.
        persona_slug: the persona a plain ``/chat`` conversation is bound to; defaults to
            ``agents.default_persona``'s default.
        chat_limits: context bounds for one turn; defaults to :class:`ChatLimits`.
        now: aware-UTC wall clock injected into ``/chat`` (message timestamps and
            ``Origin.received_at``); defaults to ``datetime.now(UTC)``.
        limiter: per-chat outbound token bucket (P3-5). Defaults to a fresh
            :class:`~.rate_limit.RateLimiter` with the module's conservative values;
            injected so a test can force a refusal without sending a dozen messages.
        approvals: approval service for inline decision callbacks and ``/approve`` /
            ``/reject`` (P7-3). ``None`` leaves the callback and fallback commands
            unregistered.
        questions: question service for option callbacks and reply-to-card answers.
            ``None`` leaves the question handlers unregistered.
        card_lookup: maps a question card message id back to its ``qst_`` id; pass
            the :class:`~unsloth_remote.telegram.cards.TelegramCardSender` instance
            to enable free-text replies to question cards.
        audit: optional synchronous audit hook (P8-2-B1c-T). It receives
            ``telegram.unknown_user`` (ids/enums only, never a user id or message
            text). A failing hook is swallowed; :class:`asyncio.CancelledError`
            propagates.

    Inputs: settings plus the injected collaborators. Outputs: :meth:`start`,
    :meth:`stop`, :attr:`state`, :attr:`poller`, :attr:`application`.
    Failure modes: :meth:`start` raises ``config_*`` for an unusable configuration and
    re-raises any failure of PTB initialisation after rolling back; :meth:`stop` never
    raises for a normal failure.

    Not thread-safe; one instance is driven by one asyncio loop.
    """

    __slots__ = (
        "_access",
        "_application",
        "_approvals",
        "_audit",
        "_callback_handler",
        "_card_lookup",
        "_chat",
        "_chat_limits",
        "_clock",
        "_commands",
        "_dedupe",
        "_factory",
        "_health",
        "_ids",
        "_limiter",
        "_lock",
        "_now",
        "_persona_slug",
        "_poll_state",
        "_questions",
        "_refusals",
        "_reply_handler",
        "_sessions",
        "_settings",
        "_shutdown_grace_s",
        "_start_handler",
        "_state",
        "_tasks",
        "_unknown_handler",
    )

    def __init__(
        self,
        settings: TelegramSettings,
        *,
        health: HealthProbe | None = None,
        application_factory: Callable[[TelegramSettings], ApplicationLike] | None = None,
        ids: IdGenerator | None = None,
        clock: Callable[[], float] | None = None,
        dedupe: UpdateDeduper | None = None,
        shutdown_grace_s: float = 10.0,
        chat: StudioChatClient | None = None,
        sessions: SessionStore | None = None,
        persona_slug: str = DEFAULT_PERSONA_SLUG,
        chat_limits: ChatLimits | None = None,
        now: Callable[[], datetime] | None = None,
        limiter: RateLimiter | None = None,
        approvals: ApprovalDecider | None = None,
        questions: QuestionAsker | None = None,
        card_lookup: CardLookup | None = None,
        audit: AuditHook | None = None,
    ) -> None:
        """Build an unstarted transport (see the class docstring)."""
        self._settings = settings
        self._audit = audit
        self._health = health
        self._factory: Callable[[TelegramSettings], ApplicationLike] = (
            application_factory or build_application
        )
        self._ids = ids if ids is not None else SystemIdGenerator()
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._chat = chat
        self._sessions = sessions
        self._persona_slug = persona_slug
        self._chat_limits = chat_limits if chat_limits is not None else ChatLimits()
        self._now: Callable[[], datetime] = now if now is not None else _utc_now
        self._limiter = limiter if limiter is not None else RateLimiter()
        self._approvals = approvals
        self._questions = questions
        self._card_lookup = card_lookup
        self._dedupe = (
            dedupe
            if dedupe is not None
            else UpdateDeduper(settings.update_dedupe_ttl_s, clock=self._clock)
        )
        self._refusals = RefusalThrottle(clock=self._clock)
        self._access = AccessPolicy.from_settings(settings)
        self._tasks = HandlerTasks()
        # Bound once: the two fixed-text commands still need the transport's chunk
        # limit and bucket, and PTB only ever passes (update, context).
        self._start_handler = self._bind(start_command)
        self._unknown_handler = self._bind(unknown_command)
        self._callback_handler = self._build_callback_handler()
        self._reply_handler = self._build_reply_handler()
        self._commands = self._build_commands()
        self._shutdown_grace_s = max(0.0, float(shutdown_grace_s))
        self._lock = asyncio.Lock()
        self._application: ApplicationLike | None = None
        self._state = BotState.CREATED
        self._poll_state = _POLL_STOPPED

    # -- inspection --------------------------------------------------------- #

    @property
    def settings(self) -> TelegramSettings:
        """The immutable settings snapshot this transport was built with."""
        return self._settings

    @property
    def access(self) -> AccessPolicy:
        """The allowlist/chat policy the gate enforces."""
        return self._access

    @property
    def commands(self) -> CommandRegistry:
        """The command registry: exactly the commands this build implements.

        ``/help`` renders it and :meth:`_ensure_application` registers it, so the list
        a user sees and the handlers that exist cannot disagree (P3-2 requirement 1).
        """
        return self._commands

    @property
    def state(self) -> BotState:
        """The lifecycle state."""
        return self._state

    @property
    def poller(self) -> str:
        """The ``TelegramHealth.poller`` token: ``running``, ``backoff`` or ``stopped``."""
        if self._state is BotState.RUNNING:
            return self._poll_state
        return _POLL_STOPPED

    @property
    def application(self) -> ApplicationLike | None:
        """The built application, or ``None`` before :meth:`start` / after :meth:`stop`."""
        return self._application

    def build(self) -> ApplicationLike:
        """Build the application and register this phase's handlers, without starting it.

        Returns:
            The application, carrying the group ``-1`` gate, one handler per available
            command, the trailing unknown-command handler and the error handler.

        Failure modes: whatever the factory or PTB handler registration raises. Nothing
        is cached when registration fails, so a retry rebuilds cleanly.
        """
        return self._ensure_application()

    @property
    def dedupe(self) -> UpdateDeduper:
        """The update-id cache in use (exposed for diagnostics and tests)."""
        return self._dedupe

    @property
    def limiter(self) -> RateLimiter:
        """The per-chat outbound bucket every reply spends a token from (P3-5)."""
        return self._limiter

    @property
    def callbacks_wired(self) -> bool:
        """Whether approval/question services are wired (callback updates requested)."""
        return self._approvals is not None or self._questions is not None

    @property
    def allowed_updates(self) -> tuple[str, ...]:
        """Update kinds passed to ``start_polling`` for this build.

        ``callback_query`` is included only when an approval or question service is
        wired, so a button tap is never requested without a handler (P3-3/P7-3).
        """
        if self.callbacks_wired:
            return ALLOWED_UPDATES_WITH_CALLBACKS
        return ALLOWED_UPDATES

    # -- lifecycle ---------------------------------------------------------- #

    async def start(self) -> None:
        """Build, initialise and start long polling.

        Inputs: none.
        Outputs: ``None``; :attr:`state` becomes ``running`` and :attr:`poller`
        ``running`` on success.

        Failure modes:
            * :class:`~unsloth_remote.config.ConfigError` for a disabled transport, a
              missing owner/token or a configured webhook URL (long polling only).
            * Any exception from PTB initialisation; the application is rolled back
              first and :attr:`state` is left ``failed``.
            * ``internal`` when called while already starting, stopping, stopped or
              failed; calling it again while ``running`` is a no-op.
            * Propagates :class:`asyncio.CancelledError` after the same rollback.
        """
        async with self._lock:
            if self._state is BotState.RUNNING:
                return
            if self._state is not BotState.CREATED:
                raise _internal(f"start() is refused from state {self._state.value!r}")
            self._require_startable()
            self._state = BotState.STARTING
            try:
                application = self._ensure_application()
                await application.initialize()
                await application.start()
                updater = application.updater
                if updater is None:  # pragma: no cover - defensive: builder always adds one
                    raise _internal("long polling requires an updater")
                await updater.start_polling(
                    timeout=self._settings.poll_timeout_s,
                    bootstrap_retries=POLL_BOOTSTRAP_RETRIES,
                    allowed_updates=list(self.allowed_updates),
                    drop_pending_updates=self._settings.drop_pending_updates,
                    error_callback=self.on_poll_error,
                )
            except BaseException as exc:
                # BaseException: a cancellation must also close what it opened.
                await self._rollback_start()
                self._state = BotState.FAILED
                _LOG.error(
                    "telegram.start_failed", exc=_as_exception(exc), error_code=error_code_for(exc)
                )
                raise
            self._state = BotState.RUNNING
            self._poll_state = _POLL_RUNNING
            _LOG.info(
                "telegram.started",
                poll_timeout_s=self._settings.poll_timeout_s,
                drop_pending_updates=self._settings.drop_pending_updates,
                allowed_updates=",".join(self.allowed_updates),
                dedupe_ttl_s=self._dedupe.ttl_s,
                allow_multiple_users=self._settings.allow_multiple_users,
                allowlist_size=len(self._access.allowed_user_ids),
                bootstrap_retries=POLL_BOOTSTRAP_RETRIES,
                message_chunk_chars=self._settings.message_chunk_chars,
                rate_limit_per_minute=self._limiter.per_minute,
                rate_limit_burst=self._limiter.burst,
            )

    async def stop(self) -> None:
        """Stop polling, cancel leftover handlers and close the application.

        Inputs: none.
        Outputs: ``None``; :attr:`state` becomes ``stopped`` and :attr:`application`
        ``None``.

        Order: ``updater.stop`` (no new updates) → ``application.stop`` inside the
        shutdown grace (PTB drains the queue) → cancel any handler still running →
        ``application.shutdown``. A drain timeout is logged and does not fail shutdown,
        because a stuck handler must not be able to keep the process alive.

        Failure modes: none surfaced for a normal failure (it is logged at WARNING);
        calling it twice, or before ``start``, is a no-op. Propagates
        :class:`asyncio.CancelledError`.
        """
        async with self._lock:
            if self._state in (BotState.STOPPED, BotState.STOPPING):
                return
            application, self._application = self._application, None
            if self._state is BotState.CREATED or application is None:
                self._state = BotState.STOPPED
                self._poll_state = _POLL_STOPPED
                return
            self._state = BotState.STOPPING
            _LOG.info(
                "telegram.stopping", poller=self._poll_state, active_handlers=self._tasks.active
            )
            try:
                cancelled = await self._teardown(application)
            except asyncio.CancelledError:
                # A cancelled shutdown stays retryable: the application goes back on the
                # instance so the next stop() runs the remaining closers instead of
                # returning on a half-stopped transport.
                self._application = application
                self._state = BotState.FAILED
                raise
            self._poll_state = _POLL_STOPPED
            self._state = BotState.STOPPED
            _LOG.info("telegram.stopped", cancelled_handlers=cancelled)

    async def _teardown(self, application: ApplicationLike) -> int:
        """Stop polling, drain, cancel leftover handlers and close the application.

        Args:
            application: the application to close; the caller already detached it.

        Returns:
            The number of handler tasks that had to be cancelled.

        Failure modes: none surfaced for normal failures (each is logged and the next
        step still runs, because a stuck handler must not keep the process alive);
        propagates :class:`asyncio.CancelledError`.
        """
        updater = application.updater
        if updater is not None:
            try:
                await updater.stop()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - shutdown must reach the close step
                _LOG.warning("telegram.updater_stop_failed")

        try:
            async with asyncio.timeout(self._shutdown_grace_s):
                if _is_running(application):
                    await application.stop()
        except TimeoutError:
            _LOG.warning(
                "telegram.drain_timeout",
                grace_s=self._shutdown_grace_s,
                active_handlers=self._tasks.active,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - shutdown must reach the close step
            _LOG.warning("telegram.application_stop_failed")

        cancelled = await self._tasks.cancel_all(timeout_s=self._shutdown_grace_s)
        if cancelled:
            _LOG.info("telegram.handlers_cancelled", count=cancelled)

        try:
            await application.shutdown()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a close failure is reported, not raised
            _LOG.warning("telegram.shutdown_failed")
        return cancelled

    # -- gate --------------------------------------------------------------- #

    async def gate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Group ``-1`` gate: dedupe, allowlist, chat scope.

        Args:
            update: any incoming update.
            context: the handler context.

        Returns:
            ``None`` for an accepted update.

        Raises:
            telegram.ext.ApplicationHandlerStop: always for a rejected or duplicate
            update, so no later group can run. Never raises for a send failure.

        Failure modes: none; a refusal send failure is swallowed by :func:`reply`.
        """
        self._poll_state = _POLL_RUNNING
        update_id = getattr(update, "update_id", None)
        if self._dedupe.seen(update_id):
            _LOG.debug("telegram.update_duplicate", update_id=update_id)
            raise ApplicationHandlerStop
        decision = self._decide(update)
        if decision is not AccessDecision.ALLOWED:
            await self._refuse(update, context, decision)
            raise ApplicationHandlerStop

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Application-level error handler: redacted log plus one generic notice.

        Args:
            update: the update being handled, or ``None``.
            context: the handler context; ``context.error`` is the failure.

        Returns: ``None``; nothing is ever re-raised, so one bad update cannot stop the
        polling loop. Failure modes: none surfaced (the notice send is best-effort).
        """
        error = getattr(context, "error", None)
        code = error_code_for(error)
        corr_id = self._ids.new(IdKind.CORRELATION)
        _LOG.error(
            "telegram.handler_failed",
            exc=_as_exception(error),
            error_code=code,
            corr_id=corr_id,
        )
        if update is None or self._decide(update) is not AccessDecision.ALLOWED:
            return
        notice = _NOTICE_TEMPLATE.format(corr_id=corr_id)
        await reply(context, _chat_id(update), notice, limiter=self._limiter)

    def on_poll_error(self, error: TelegramError) -> None:
        """Record one failed polling attempt (PTB's ``error_callback``).

        Args:
            error: the Telegram error PTB is about to retry.

        Returns: ``None``. Failure modes: none; this runs inside PTB's retry loop, which
        aborts if the callback raises, so it cannot raise.

        The loop keeps retrying (PTB backoff, cap 30 s); this method only records
        ``backoff`` for health and logs a value-free ``error_code``. A terminal
        ``InvalidToken`` is logged at ERROR because no retry can fix it.
        """
        self._poll_state = _POLL_BACKOFF
        code = error_code_for(error)
        if isinstance(error, InvalidToken):
            _LOG.error("telegram.poll_failed", error_code=code, retryable=False)
            return
        _LOG.warning("telegram.poll_error", error_code=code, retryable=True)

    # -- internals ---------------------------------------------------------- #

    def _require_startable(self) -> None:
        """Refuse a configuration the transport cannot safely run.

        Failure modes:
            * ``config_invalid`` for a disabled transport, a missing owner identity or
              a non-null ``telegram.webhook_url`` (long polling only).
            * ``config_secret_missing`` when ``telegram.bot_token`` is absent.
            Every message names a field and never carries a value.
        """
        settings = self._settings
        if not settings.enabled:
            raise ConfigError(
                CONFIG_INVALID,
                field="telegram.enabled",
                message="the Telegram transport is disabled",
            )
        if settings.webhook_url is not None:
            raise ConfigError(
                CONFIG_INVALID,
                field="telegram.webhook_url",
                message="must be null: the bot uses long polling only",
            )
        if settings.owner_user_id is None:
            raise ConfigError(
                CONFIG_INVALID,
                field="telegram.owner_user_id",
                message="is required to start the Telegram transport",
            )
        if settings.owner_chat_id is None:
            raise ConfigError(
                CONFIG_INVALID,
                field="telegram.owner_chat_id",
                message="is required to start the Telegram transport",
            )
        if settings.bot_token is None:
            raise ConfigError(
                CONFIG_SECRET_MISSING,
                field=SECRET_TELEGRAM_BOT_TOKEN,
                message=(
                    "required secret is not set; add it to the environment or the secret file"
                ),
            )

    def _ensure_application(self) -> ApplicationLike:
        """Build the application once and register the gate, commands and error handler.

        Returns:
            The application, already carrying every handler of this phase: the group
            ``-1`` gate, one handler per available command and the trailing
            unknown-command handler.

        Failure modes: whatever the factory raises (normally a ``config_*`` error or a
        PTB construction error). Nothing is cached when registration fails.

        PTB keeps handler groups sorted ascending and runs at most one handler per
        group — the first whose ``check_update`` matches. Group ``-1`` therefore always
        runs first (the gate cannot be reordered by a later registration), and within
        group ``0`` the unknown-command ``MessageHandler`` sits after every
        ``CommandHandler``, so it only sees a command no known handler claimed.
        """
        if self._application is not None:
            return self._application
        application = self._factory(self._settings)
        application.add_handler(TypeHandler(Update, self.gate), group=-1)
        for spec in self._commands.available:
            application.add_handler(CommandHandler(spec.name, spec.handler))
        if self._callback_handler is not None:
            application.add_handler(CallbackQueryHandler(self._callback_handler))
        if self._reply_handler is not None:
            application.add_handler(
                MessageHandler(filters.REPLY & ~filters.COMMAND, self._reply_handler)
            )
        application.add_handler(
            MessageHandler(filters.COMMAND, self._guarded(self._unknown_handler))
        )
        application.add_error_handler(self.on_error)
        self._application = application
        return application

    def _build_callback_handler(self) -> HandlerCallback | None:
        """Build the inline-button handler when either approval/question service is wired.

        Returns: the guarded callback, or ``None`` when no service is wired (so no
        ``callback_query`` update is requested and no tap is ever unhandled).
        Failure modes: none; handler construction performs no I/O.
        """
        if self._approvals is None and self._questions is None:
            return None
        return self._guarded(
            make_callback_handler(
                approvals=self._approvals,
                questions=self._questions,
                owner_user_id=self._settings.owner_user_id,
            )
        )

    def _build_reply_handler(self) -> HandlerCallback | None:
        """Build the reply-to-card free-text handler when questions + lookup are wired.

        Returns: the guarded handler, or ``None`` when either half is missing (a
        reply with nowhere to route would be silently dropped, which is the same
        behaviour as no handler at all).
        Failure modes: none.
        """
        if self._questions is None or self._card_lookup is None:
            return None
        return self._guarded(
            make_question_reply_handler(
                self._questions,
                owner_user_id=self._settings.owner_user_id,
                card_lookup=self._card_lookup,
                limit=self._settings.message_chunk_chars,
                limiter=self._limiter,
            )
        )

    def _bind(
        self,
        handler: Callable[..., Awaitable[None]],
    ) -> HandlerCallback:
        """Bind the transport's chunk limit and rate limiter to a fixed-text command.

        Args:
            handler: a command function whose only extra arguments are the
                keyword-only ``limit``/``limiter`` pair (:func:`start_command`,
                :func:`unknown_command`).

        Returns:
            A ``python-telegram-bot`` callback: ``(update, context)`` in, ``None`` out.

        ``python-telegram-bot`` calls a handler with exactly two positional
        arguments, so a command that must use the transport's bucket needs one
        closure per command. Failure modes: none.
        """
        limit = self._settings.message_chunk_chars
        limiter = self._limiter

        async def _run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            await handler(update, context, limit=limit, limiter=limiter)

        return _run

    def _build_commands(self) -> CommandRegistry:
        """Assemble the command registry from the handlers this build implements.

        Returns:
            A registry with ``/start``, ``/help``, ``/status`` and ``/settings``, each
            wrapped by :meth:`_guarded`, plus ``/chat`` when both the Studio chat client
            and the session store were injected. Registration order is the ``/help``
            order and the handler order.

        Commands whose backend does not exist yet (``/model``, ``/approve``, ``/gpu``, …)
        are **not** registered: their phases add their own spec. A ``available=False``
        spec would be skipped by :meth:`_ensure_application` and by ``/help`` — no such
        spec exists here (P3-2 requirement 1). ``/chat`` follows the same rule with a
        runtime condition: one missing port means no handler at all, because a command
        without a backend could only answer with a fake (P3-4a requirement 1).

        The registry is frozen before it is returned: ``/help`` and the handler
        registration read the same closed table.

        Failure modes: :class:`ValueError` from a command spec or from the ``/chat``
        wiring check (invalid persona slug or reply size) — a wiring error, raised before
        the bot can answer anyone.
        """
        registry = CommandRegistry()
        limit = self._settings.message_chunk_chars
        limiter = self._limiter
        registry.register(
            CommandSpec("start", START_DESCRIPTION, self._guarded(self._start_handler))
        )
        # /help renders the registry at call time, so registering it before the other
        # commands is safe: by the time a user types /help, all of them are present.
        registry.register(
            CommandSpec(
                "help",
                HELP_DESCRIPTION,
                self._guarded(make_help_handler(registry, limit=limit, limiter=limiter)),
            )
        )
        registry.register(
            CommandSpec(
                "status",
                STATUS_DESCRIPTION,
                self._guarded(
                    make_status_handler(
                        self._health,
                        poller_state=lambda: self.poller,
                        limit=limit,
                        limiter=limiter,
                    )
                ),
            )
        )
        registry.register(
            CommandSpec(
                "settings",
                SETTINGS_DESCRIPTION,
                self._guarded(
                    make_settings_handler(
                        self._settings,
                        self._access,
                        poller_state=lambda: self.poller,
                        limit=limit,
                        limiter=limiter,
                    )
                ),
            )
        )
        if self._chat is not None and self._sessions is not None:
            registry.register(
                CommandSpec(
                    "chat",
                    CHAT_DESCRIPTION,
                    self._guarded(
                        make_chat_handler(
                            self._chat,
                            self._sessions,
                            ids=self._ids,
                            now=self._now,
                            limits=self._chat_limits,
                            persona_slug=self._persona_slug,
                            reply_chars=self._settings.message_chunk_chars,
                            limiter=limiter,
                        )
                    ),
                )
            )
        if self._approvals is not None:
            owner_user_id = self._settings.owner_user_id
            registry.register(
                CommandSpec(
                    "approve",
                    APPROVE_DESCRIPTION,
                    self._guarded(
                        make_approval_command_handler(
                            self._approvals,
                            decision="approved",
                            owner_user_id=owner_user_id,
                            limit=limit,
                            limiter=limiter,
                        )
                    ),
                )
            )
            registry.register(
                CommandSpec(
                    "reject",
                    REJECT_DESCRIPTION,
                    self._guarded(
                        make_approval_command_handler(
                            self._approvals,
                            decision="denied",
                            owner_user_id=owner_user_id,
                            limit=limit,
                            limiter=limiter,
                        )
                    ),
                )
            )
        registry.freeze()
        return registry

    def _guarded(self, handler: HandlerCallback) -> HandlerCallback:
        """Wrap a command handler with a second allowlist check and task tracking.

        Args:
            handler: the command callback.

        Returns:
            A callback that refuses a non-allowlisted update *before* the handler runs
            and registers the current task so :meth:`stop` can cancel it.

        The gate in group ``-1`` already refused such an update; this is defence in
        depth for a handler registered later or by a future phase (§4.1.2 rule "the
        allowlist is enforced before any handler logic").
        """

        async def _run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            decision = self._decide(update)
            if decision is not AccessDecision.ALLOWED:
                await self._refuse(update, context, decision)
                raise ApplicationHandlerStop
            with self._tasks.track_current():
                await handler(update, context)

        return _run

    def _decide(self, update: object) -> AccessDecision:
        """Apply the access policy to one update.

        Args:
            update: any object with ``effective_user``/``effective_chat`` attributes.

        Returns:
            The :class:`AccessDecision`; a missing attribute counts as a missing
            identity. Failure modes: none.
        """
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        return self._access.permits(
            user_id=getattr(user, "id", None),
            chat_id=getattr(chat, "id", None),
            chat_type=getattr(chat, "type", None),
            is_bot=bool(getattr(user, "is_bot", False)),
        )

    async def _refuse(
        self, update: object, context: ContextTypes.DEFAULT_TYPE, decision: AccessDecision
    ) -> None:
        """Log one rejected update and, for an unknown user, send one short refusal.

        Args:
            update: the rejected update.
            context: the handler context (its bot answers the refusal).
            decision: the policy verdict that caused the rejection.

        Returns: ``None``. Failure modes: none; a send failure is not raised. Only the
        user id, the reason code and the chat type are logged — never the message text.

        The refusal deliberately bypasses the outbound token bucket (P3-5):
        :class:`~.access.RefusalThrottle` already allows exactly one refusal per user
        per cooldown, and a refusal suppressed by a second limiter would silently
        break the "one short refusal" rule of ``docs/SECURITY.md`` §4.1 (TM-90).
        """
        user = getattr(update, "effective_user", None)
        user_id = getattr(user, "id", None)
        if decision is AccessDecision.UNKNOWN_USER:
            _LOG.warning("telegram.unknown_user", user_id=user_id)
            emit_audit(
                self._audit,
                "telegram.unknown_user",
                {"outcome": "rejected", "error_code": "forbidden_actor"},
            )
            if user_id is not None and self._refusals.allow(user_id):
                await reply(context, _chat_id(update), REFUSAL_TEXT)
            return
        chat = getattr(update, "effective_chat", None)
        _LOG.warning(
            "telegram.update_rejected",
            reason_code=decision.value,
            user_id=user_id,
            chat_type=str(getattr(chat, "type", "unknown")),
        )

    async def _rollback_start(self) -> None:
        """Best-effort teardown after a failed start.

        Returns: ``None``. Failure modes: none surfaced; every step swallows its own
        error so the original exception stays the one the caller sees. Propagates
        :class:`asyncio.CancelledError`.
        """
        application, self._application = self._application, None
        self._poll_state = _POLL_STOPPED
        if application is None:
            return
        updater = application.updater
        if updater is not None:
            try:
                await updater.stop()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - rollback never masks the original error
                pass
        try:
            if _is_running(application):
                await application.stop()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - rollback never masks the original error
            pass
        try:
            await application.shutdown()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - rollback never masks the original error
            pass


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def error_code_for(error: object) -> str:
    """Map an exception to a §4.4.2 error code without reading its message.

    Args:
        error: the failure being classified; any object is accepted.

    Returns:
        The error's own ``code`` when it is a known taxonomy code, otherwise the
        transport mapping (``telegram_conflict``, ``telegram_rejected``,
        ``telegram_rate_limited``, ``telegram_payload_invalid``,
        ``telegram_unavailable``) or ``internal``.

    Failure modes: none; malformed values are ignored.
    """
    code = getattr(error, "code", None)
    if isinstance(code, str) and code in ALL_ERROR_CODES:
        return code
    if isinstance(error, RetryAfter):
        return "telegram_rate_limited"
    if isinstance(error, Conflict):
        return "telegram_conflict"
    if isinstance(error, Forbidden):
        return "telegram_rejected"
    if isinstance(error, BadRequest):
        return "telegram_payload_invalid"
    if isinstance(error, InvalidToken):
        return "telegram_unavailable"
    if isinstance(error, (NetworkError, TimedOut)):
        return "telegram_unavailable"
    if isinstance(error, TelegramError):
        return "telegram_unavailable"
    return APPLICATION_ERROR_CODE


def _bot_token(settings: TelegramSettings) -> str:
    """Return the plain token for the PTB builder, or refuse with a value-free error.

    Args:
        settings: the ``telegram`` section.

    Returns:
        The token; it is passed straight to PTB and never stored or logged.

    Failure modes:
        :class:`~unsloth_remote.config.ConfigError` ``config_secret_missing`` when the
        token is not configured.
    """
    secret = settings.bot_token
    if secret is None:
        raise ConfigError(
            CONFIG_SECRET_MISSING,
            field=SECRET_TELEGRAM_BOT_TOKEN,
            message="required secret is not set; add it to the environment or the secret file",
        )
    return secret.get_secret_value()


def _chat_id(update: object) -> int | None:
    """Return an update's chat id, or ``None`` when it has no chat.

    Args:
        update: the incoming update.

    Returns: the id or ``None``. Failure modes: none.
    """
    chat = getattr(update, "effective_chat", None)
    return None if chat is None else getattr(chat, "id", None)


def _as_exception(error: object) -> BaseException | None:
    """Return ``error`` when it is an exception, else ``None``.

    Args:
        error: a candidate.

    Returns: the exception or ``None``. Failure modes: none.
    """
    return error if isinstance(error, BaseException) else None


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC ``datetime`` (§4.8.1).

    The default wall clock of ``/chat``: it is only used for ``created_at`` and
    ``received_at``; every deadline in this transport is monotonic (:attr:`TelegramBot`'s
    ``clock``).
    """
    return datetime.now(UTC)


def _is_running(application: ApplicationLike) -> bool:
    """Report whether a PTB application is running, tolerating a fake without it.

    Args:
        application: the application-like object.

    Returns: the ``running`` flag, ``False`` when absent. Failure modes: none.
    """
    return bool(getattr(application, "running", False))


def _internal(message: str) -> Exception:
    """Build the ``internal`` error used for a lifecycle misuse.

    Args:
        message: one plain sentence naming the state, never a value.

    Returns:
        An :class:`~unsloth_remote.errors.UnslothRemoteError` with code ``internal``.
        Failure modes: none.
    """
    return UnslothRemoteError(APPLICATION_ERROR_CODE, message=message)
