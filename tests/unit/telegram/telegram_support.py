"""Shared fakes for the Telegram unit tests (offline, deterministic, no credentials).

Everything here is a *shape*: the bot token is ``<id>:<repeated chars>`` and the two
other secrets follow the documented patterns so a redaction test has something real to
mask, while a reviewer can see at a glance that nothing secret is in the repository.

The fakes satisfy the structural protocols of :mod:`unsloth_remote.telegram.bot`
(``ApplicationLike``/``PollingUpdater``) and the attribute surface a handler actually
reads (``effective_user``, ``effective_chat``, ``context.bot.send_message``). They are
deliberately *not* ``telegram.Update`` instances: no Bot API object is constructed, so a
test can never accidentally reach the network.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from unsloth_remote.config import (
    GatewaySettings,
    LoggingSettings,
    SecuritySettings,
    Settings,
    StudioSettings,
    TelegramSettings,
)
from unsloth_remote.monitoring.health import ComponentHealth, ComponentStatus, HealthSnapshot

#: Fake Telegram bot token: ``<bot_id>:<35 chars>`` (the §4.8.5 bot-token shape).
BOT_TOKEN = "123456789:" + "Z9y8X7w6" * 4 + "abc"

#: Fake Studio key (the ``sk-unsloth-`` shape) so a redaction test has two secrets.
STUDIO_KEY = "sk-unsloth-" + "Q7w8E9r0" * 5

#: Fake gateway token (``urg_`` + 43 URL-safe characters).
GATEWAY_TOKEN = "urg_" + "A1b2C3d4" * 5 + "xyz"

OWNER_ID = 424242
OWNER_CHAT_ID = 424242
OTHER_ID = 555001
OBSERVED_AT = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)


def telegram_settings(**overrides: Any) -> TelegramSettings:
    """Build a valid ``TelegramSettings`` with the owner and a fake token.

    Args:
        **overrides: field values replacing the defaults (for example
            ``allow_multiple_users=True`` or ``drop_pending_updates=True``).

    Returns:
        A frozen ``TelegramSettings``. The cross-field rules of ``load_settings`` do not
        run here, which is what a unit test of one component needs.

    Failure modes: :class:`pydantic.ValidationError` for an out-of-range value.
    """
    values: dict[str, Any] = {
        "enabled": True,
        "bot_token": SecretStr(BOT_TOKEN),
        "owner_user_id": OWNER_ID,
        "owner_chat_id": OWNER_CHAT_ID,
        "allowed_user_ids": [OWNER_ID],
        "allow_multiple_users": False,
        "poll_timeout_s": 25,
        "drop_pending_updates": False,
        "update_dedupe_ttl_s": 600,
    }
    values.update(overrides)
    return TelegramSettings(**values)


def full_settings(telegram: TelegramSettings | None = None) -> Settings:
    """Build a complete ``Settings`` tree for :func:`configure_logging`.

    Args:
        telegram: the ``telegram`` section; defaults to :func:`telegram_settings`.

    Returns:
        A frozen ``Settings`` carrying every configured secret value, so the logging
        pipeline redacts exact matches as well as shapes.

    Failure modes: :class:`pydantic.ValidationError` for an invalid field.
    """
    return Settings(
        telegram=telegram if telegram is not None else telegram_settings(),
        studio=StudioSettings(api_key=SecretStr(STUDIO_KEY)),
        gateway=GatewaySettings(token=SecretStr(GATEWAY_TOKEN)),
        security=SecuritySettings(),
        logging=LoggingSettings(file=Path("logs/app.jsonl"), console=True),
    )


def snapshot(
    *,
    ready: bool = True,
    live: bool = True,
    status: ComponentStatus = ComponentStatus.ok,
    components: tuple[ComponentHealth, ...] | None = None,
) -> HealthSnapshot:
    """Build one health snapshot with the four core components by default.

    Args:
        ready: aggregate readiness.
        live: aggregate liveness.
        status: aggregate status.
        components: explicit components; defaults to the four core ones, all ``ok``.

    Returns:
        A frozen :class:`~unsloth_remote.monitoring.health.HealthSnapshot`.
        Failure modes: none.
    """
    if components is None:
        components = tuple(
            ComponentHealth(
                name=name,
                status=ComponentStatus.ok,
                error_code=None,
                required=True,
                observed_at=OBSERVED_AT,
                changed_at=OBSERVED_AT,
                consecutive_failures=0,
            )
            for name in ("config", "storage", "events", "logging")
        )
    return HealthSnapshot(
        components=components,
        status=status,
        ready=ready,
        live=live,
        generated_at=OBSERVED_AT,
        started_at=OBSERVED_AT,
    )


class FakeClock:
    """Deterministic monotonic clock for the dedupe and refusal-throttle tests."""

    def __init__(self, start: float = 1000.0) -> None:
        """Freeze the clock at ``start`` seconds. Failure modes: none."""
        self.now = start

    def __call__(self) -> float:
        """Return the frozen monotonic time. Failure modes: none."""
        return self.now

    def advance(self, seconds: float) -> float:
        """Move the clock forward and return the new value. Failure modes: none."""
        self.now += seconds
        return self.now


@dataclass(frozen=True, slots=True)
class FakeUser:
    """The ``User`` fields the transport reads."""

    id: int
    is_bot: bool = False


@dataclass(frozen=True, slots=True)
class FakeChat:
    """The ``Chat`` fields the transport reads."""

    id: int
    type: str = "private"


class FakeUpdate:
    """A minimal ``telegram.Update`` stand-in with only the read attributes.

    Args:
        update_id: the Telegram update id used by the dedupe cache.
        user_id: ``effective_user.id``; ``None`` simulates an update without a sender.
        chat_id: ``effective_chat.id``; ``None`` simulates an update without a chat.
        chat_type: ``effective_chat.type``.
        is_bot: whether the sender is a bot account.

    Inputs: the values above. Outputs: ``update_id``, ``effective_user``,
    ``effective_chat``. Failure modes: none.
    """

    __slots__ = ("_chat_id", "_chat_type", "_is_bot", "_user_id", "update_id")

    def __init__(
        self,
        update_id: int = 1,
        *,
        user_id: int | None = OWNER_ID,
        chat_id: int | None = OWNER_CHAT_ID,
        chat_type: str = "private",
        is_bot: bool = False,
    ) -> None:
        self.update_id = update_id
        self._user_id = user_id
        self._chat_id = chat_id
        self._chat_type = chat_type
        self._is_bot = is_bot

    @property
    def effective_user(self) -> FakeUser | None:
        """The sending user, or ``None``."""
        return None if self._user_id is None else FakeUser(self._user_id, self._is_bot)

    @property
    def effective_chat(self) -> FakeChat | None:
        """The chat the update arrived in, or ``None``."""
        return None if self._chat_id is None else FakeChat(self._chat_id, self._chat_type)


class FakeBot:
    """Record outbound calls instead of performing them.

    Args:
        fail: exception raised by ``send_message`` instead of recording; used to test
            that a failed refusal is swallowed.

    Inputs: ``send_message`` calls. Outputs: the recorded ``sent`` list.
    Failure modes: only the injected ``fail``.
    """

    def __init__(self, fail: BaseException | None = None) -> None:
        """Create the recorder. Failure modes: none."""
        self.sent: list[dict[str, Any]] = []
        self._fail = fail

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one send, or raise the injected failure.

        Args:
            chat_id: destination chat.
            text: plain-text body.
            **kwargs: any extra Bot API argument the caller passes.

        Returns:
            An opaque message stand-in.

        Failure modes: the injected ``fail`` exception.
        """
        if self._fail is not None:
            raise self._fail
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return object()

    @property
    def texts(self) -> list[str]:
        """The recorded message bodies, in order."""
        return [entry["text"] for entry in self.sent]


class FakeContext:
    """The handler context surface the transport uses (``bot`` and ``error``)."""

    def __init__(self, bot: FakeBot | None = None, error: BaseException | None = None) -> None:
        """Create the context. Failure modes: none."""
        self.bot = bot if bot is not None else FakeBot()
        self.error = error


class FakeUpdater:
    """Record ``start_polling``/``stop`` instead of polling. Mirrors ``PollingUpdater``."""

    def __init__(self) -> None:
        """Create the recorder. Failure modes: none."""
        self.start_kwargs: dict[str, Any] | None = None
        self.start_calls = 0
        self.stop_calls = 0
        self.running = False

    async def start_polling(self, **kwargs: Any) -> object:
        """Record the long-poll parameters and mark the updater running."""
        self.start_calls += 1
        self.start_kwargs = kwargs
        self.running = True
        return object()

    async def stop(self) -> None:
        """Record one stop and mark the updater stopped."""
        self.stop_calls += 1
        self.running = False


class FakeApplication:
    """An ``ApplicationLike`` that records the lifecycle instead of touching Telegram.

    Args:
        updater: the polling updater; defaults to :class:`FakeUpdater`.
        fail_initialize: exception raised by ``initialize`` (a failed-start test).
        fail_stop: exception raised by ``stop`` (a shutdown-resilience test).

    Inputs: lifecycle calls. Outputs: the ``calls`` trace, ``handlers`` and
    ``error_handlers``. Failure modes: only the injected failures.
    """

    def __init__(
        self,
        updater: FakeUpdater | None = None,
        *,
        fail_initialize: BaseException | None = None,
        fail_stop: BaseException | None = None,
    ) -> None:
        """Create the fake application. Failure modes: none."""
        self.updater = updater if updater is not None else FakeUpdater()
        self.bot = FakeBot()
        self.calls: list[str] = []
        self.handlers: list[tuple[Any, int]] = []
        self.error_handlers: list[Any] = []
        self.running = False
        self._fail_initialize = fail_initialize
        self._fail_stop = fail_stop

    async def initialize(self) -> None:
        """Record ``initialize``, raising the injected failure if any."""
        self.calls.append("initialize")
        if self._fail_initialize is not None:
            raise self._fail_initialize

    async def start(self) -> None:
        """Record ``start`` and mark the application running."""
        self.calls.append("start")
        self.running = True

    async def stop(self) -> None:
        """Record ``stop``, raising the injected failure if any."""
        self.calls.append("stop")
        if self._fail_stop is not None:
            raise self._fail_stop
        self.running = False

    async def shutdown(self) -> None:
        """Record ``shutdown``."""
        self.calls.append("shutdown")

    def add_handler(self, handler: Any, group: int = 0) -> None:
        """Record one handler registration."""
        self.handlers.append((handler, group))

    def add_error_handler(self, callback: Any, block: bool = True) -> None:
        """Record the application-level error handler."""
        self.error_handlers.append(callback)

    @property
    def groups(self) -> dict[int, int]:
        """Map each handler group to the number of handlers registered in it."""
        counts: dict[int, int] = {}
        for _handler, group in self.handlers:
            counts[group] = counts.get(group, 0) + 1
        return counts
