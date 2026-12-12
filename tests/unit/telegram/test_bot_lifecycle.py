"""Bootstrap lifecycle: build, start, idempotence, rollback, shutdown (P3-1 req. 1, 6)."""

from __future__ import annotations

import asyncio

import pytest
from telegram_support import FakeApplication, telegram_settings

from unsloth_remote.config import CONFIG_INVALID, CONFIG_SECRET_MISSING, ConfigError
from unsloth_remote.telegram.bot import (
    ALLOWED_UPDATES,
    POLL_BOOTSTRAP_RETRIES,
    BotState,
    TelegramBot,
    build_application,
)

pytestmark = pytest.mark.unit


def make_bot(application: FakeApplication, **settings_overrides: object) -> TelegramBot:
    """Build a transport whose factory always returns ``application``."""
    return TelegramBot(
        telegram_settings(**settings_overrides),
        application_factory=lambda _settings: application,
        shutdown_grace_s=0.5,
    )


# --------------------------------------------------------------------------- #
# Build (no network)
# --------------------------------------------------------------------------- #


def test_build_registers_the_gate_commands_and_error_handler() -> None:
    """The gate is group -1 so no command can run before the allowlist."""
    application = FakeApplication()
    bot = make_bot(application)
    built = bot.build()
    assert built is application
    # Four commands plus the trailing unknown-command handler in group 0.
    assert application.groups == {-1: 1, 0: 5}
    assert len(application.error_handlers) == 1
    assert bot.application is application


def test_build_is_idempotent() -> None:
    """Building twice reuses the application and does not double-register."""
    application = FakeApplication()
    bot = make_bot(application)
    bot.build()
    bot.build()
    assert application.groups == {-1: 1, 0: 5}


def test_the_real_application_is_built_with_the_configured_token() -> None:
    """``build_application`` hands the secret to PTB and creates a polling updater."""
    settings = telegram_settings()
    application = build_application(settings)
    assert application.updater is not None
    assert application.bot.token == settings.bot_token.get_secret_value()  # type: ignore[union-attr]
    assert application.running is False


def test_a_missing_token_is_a_value_free_config_error() -> None:
    """The builder refuses without echoing anything."""
    with pytest.raises(ConfigError) as caught:
        build_application(telegram_settings(bot_token=None))
    assert caught.value.code == CONFIG_SECRET_MISSING
    assert caught.value.field == "UNSLOTH_REMOTE_TELEGRAM_BOT_TOKEN"


# --------------------------------------------------------------------------- #
# Start
# --------------------------------------------------------------------------- #


async def test_start_initialises_and_polls_with_long_polling_only() -> None:
    """The polling parameters come from settings; nothing else is started."""
    application = FakeApplication()
    bot = make_bot(application, poll_timeout_s=30, drop_pending_updates=True)
    await bot.start()

    assert application.calls == ["initialize", "start"]
    assert application.updater is not None
    kwargs = application.updater.start_kwargs
    assert kwargs is not None
    assert kwargs["timeout"] == 30
    assert kwargs["drop_pending_updates"] is True
    assert kwargs["allowed_updates"] == list(ALLOWED_UPDATES)
    assert kwargs["bootstrap_retries"] == POLL_BOOTSTRAP_RETRIES
    assert callable(kwargs["error_callback"])
    assert "webhook" not in str(kwargs).lower()
    assert bot.state is BotState.RUNNING
    assert bot.poller == "running"


async def test_a_second_start_is_a_no_op() -> None:
    """Idempotent start: no second ``initialize``, no second polling loop."""
    application = FakeApplication()
    bot = make_bot(application)
    await bot.start()
    await bot.start()
    assert application.calls == ["initialize", "start"]
    assert application.updater is not None
    assert application.updater.start_calls == 1


async def test_start_after_stop_is_refused() -> None:
    """A stopped transport is not restartable in place; a new instance is."""
    bot = make_bot(FakeApplication())
    await bot.start()
    await bot.stop()
    with pytest.raises(Exception) as caught:
        await bot.start()
    assert getattr(caught.value, "code", None) == "internal"


async def test_a_disabled_transport_is_refused() -> None:
    """``telegram.enabled=false`` is a configuration error, not a silent no-op."""
    bot = make_bot(FakeApplication(), enabled=False)
    with pytest.raises(ConfigError) as caught:
        await bot.start()
    assert caught.value.code == CONFIG_INVALID
    assert caught.value.field == "telegram.enabled"
    assert bot.state is BotState.CREATED


async def test_a_webhook_url_is_refused() -> None:
    """Long polling only: a configured webhook is a startup error."""
    bot = make_bot(FakeApplication(), webhook_url="https://example.invalid/hook")
    with pytest.raises(ConfigError) as caught:
        await bot.start()
    assert caught.value.field == "telegram.webhook_url"


async def test_a_missing_owner_is_refused() -> None:
    """The allowlist cannot exist without an owner identity."""
    bot = make_bot(FakeApplication(), owner_user_id=None)
    with pytest.raises(ConfigError) as caught:
        await bot.start()
    assert caught.value.field == "telegram.owner_user_id"


async def test_a_failed_initialize_rolls_back_and_marks_failed() -> None:
    """A failed start leaves nothing running and is reported as failed."""
    failure = RuntimeError("cannot reach api.telegram.org")
    application = FakeApplication(fail_initialize=failure)
    bot = make_bot(application)

    with pytest.raises(RuntimeError):
        await bot.start()

    assert bot.state is BotState.FAILED
    assert bot.application is None
    assert bot.poller == "stopped"
    assert application.calls[0] == "initialize"
    assert "shutdown" in application.calls
    assert application.running is False


# --------------------------------------------------------------------------- #
# Stop
# --------------------------------------------------------------------------- #


async def test_stop_closes_the_application_in_order() -> None:
    """Polling stops first, then the drain, then the close."""
    application = FakeApplication()
    bot = make_bot(application)
    await bot.start()
    application.calls.clear()

    await bot.stop()

    assert application.calls == ["stop", "shutdown"]
    assert application.updater is not None
    assert application.updater.stop_calls == 1
    assert bot.state is BotState.STOPPED
    assert bot.poller == "stopped"
    assert bot.application is None


async def test_a_second_stop_is_safe() -> None:
    """Idempotent stop: no second ``shutdown``, no error."""
    application = FakeApplication()
    bot = make_bot(application)
    await bot.start()
    await bot.stop()
    await bot.stop()
    assert application.calls.count("shutdown") == 1


async def test_stop_before_start_is_a_no_op() -> None:
    """Stopping a transport that never started is legal."""
    bot = make_bot(FakeApplication())
    await bot.stop()
    assert bot.state is BotState.STOPPED


async def test_a_failing_drain_does_not_prevent_the_close() -> None:
    """One stuck step must not leave the bot half-open."""
    application = FakeApplication(fail_stop=RuntimeError("drain failed"))
    bot = make_bot(application)
    await bot.start()
    await bot.stop()
    assert bot.state is BotState.STOPPED
    assert "shutdown" in application.calls


async def test_a_slow_drain_is_bounded_by_the_grace() -> None:
    """``Application.stop`` is awaited under a timeout, so shutdown cannot hang."""

    class SlowApplication(FakeApplication):
        async def stop(self) -> None:
            await asyncio.sleep(3600)

    application = SlowApplication()
    bot = TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: application,
        shutdown_grace_s=0.01,
    )
    await bot.start()
    await bot.stop()
    assert bot.state is BotState.STOPPED
    assert "shutdown" in application.calls


async def test_stop_cancels_a_handler_that_is_still_running() -> None:
    """Requirement 6: no orphan task survives a shutdown."""
    application = FakeApplication()
    bot = make_bot(application)
    await bot.start()

    started = asyncio.Event()

    async def stuck() -> None:
        with bot._tasks.track_current():
            started.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(stuck())
    await started.wait()
    await bot.stop()
    assert task.cancelled() is True
    assert bot._tasks.active == 0
