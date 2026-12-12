"""Wiring of the Telegram transport against the real PTB and monitoring types (P3-1).

These tests build the genuine ``python-telegram-bot`` ``Application`` with a *shape*
token. Building performs no network I/O (only ``initialize`` would call ``getMe``), so
the test asserts the wiring — handler groups, update types, the error handler and the
injected ``Runtime.snapshot`` health callable — without touching Telegram.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from telegram import Update
from telegram.ext import ApplicationHandlerStop, CommandHandler, TypeHandler

from unsloth_remote.config import LoggingSettings, Settings, StudioSettings, TelegramSettings
from unsloth_remote.lifecycle import Runtime
from unsloth_remote.telegram.bot import ALLOWED_UPDATES, TelegramBot, build_application
from unsloth_remote.telegram.commands import REFUSAL_TEXT, START_TEXT

pytestmark = pytest.mark.integration

BOT_TOKEN = "987654321:" + "Q1w2E3r4" * 4 + "xyz"
OWNER_ID = 313131
OTHER_ID = 909090
STUDIO_KEY = "sk-unsloth-" + "M4n5B6v7" * 5


def telegram_settings() -> TelegramSettings:
    """Return a valid ``telegram`` section with the fake token and owner."""
    return TelegramSettings(
        bot_token=SecretStr(BOT_TOKEN),
        owner_user_id=OWNER_ID,
        owner_chat_id=OWNER_ID,
        allowed_user_ids=[OWNER_ID],
    )


def settings_tree() -> Settings:
    """Return a complete settings tree (no cross-field load, no disk)."""
    return Settings(
        telegram=telegram_settings(),
        studio=StudioSettings(api_key=SecretStr(STUDIO_KEY)),
        logging=LoggingSettings(file=Path("logs/app.jsonl"), console=False),
    )


class FakeBot:
    """Minimal bot recorder so a handler can reply without the Bot API."""

    def __init__(self) -> None:
        """Create the recorder. Failure modes: none."""
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one outbound message."""
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return object()


class FakeContext:
    """The two context attributes the transport reads."""

    def __init__(self) -> None:
        """Create the context with a recording bot."""
        self.bot = FakeBot()
        self.error: BaseException | None = None


def handlers_of(application: Any, group: int) -> list[Any]:
    """Return the handlers registered in one PTB group."""
    return list(application.handlers.get(group, []))


# --------------------------------------------------------------------------- #
# Real Application wiring
# --------------------------------------------------------------------------- #


def test_the_real_application_is_polling_only_and_carries_every_handler() -> None:
    """One updater, no webhook, group -1 gate, three commands, one error handler."""
    application = build_application(telegram_settings())
    assert application.updater is not None
    assert application.updater.running is False
    assert application.bot.token == BOT_TOKEN
    assert ALLOWED_UPDATES == ("message",)

    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    built = bot.build()

    # PTB runs handler groups in ascending order: the gate is always first.
    assert list(built.handlers) == [-1, 0]
    gate_handlers = handlers_of(built, -1)
    assert len(gate_handlers) == 1
    assert isinstance(gate_handlers[0], TypeHandler)
    assert gate_handlers[0].type is Update

    command_handlers = handlers_of(built, 0)
    assert len(command_handlers) == 3
    assert all(isinstance(handler, CommandHandler) for handler in command_handlers)
    commands = {name for handler in command_handlers for name in handler.commands}
    assert commands == {"start", "help", "status"}

    assert bot.on_error in built.error_handlers


async def test_a_real_update_reaches_the_gate_and_is_refused() -> None:
    """The registered gate is the first thing a real ``Update`` meets."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    gate = handlers_of(bot.build(), -1)[0]
    assert gate.check_update(Update(update_id=1)) is True

    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate.callback(Update(update_id=1), context)
    assert context.bot.sent == []


async def test_the_registered_status_command_uses_the_runtime_snapshot() -> None:
    """``Runtime.snapshot`` satisfies the injected probe signature end to end."""
    runtime = Runtime(settings=settings_tree())
    application = build_application(telegram_settings())
    bot = TelegramBot(
        telegram_settings(),
        health=runtime.snapshot,
        application_factory=lambda _s: application,
    )
    status_handler = next(
        handler for handler in handlers_of(bot.build(), 0) if "status" in handler.commands
    )
    context = FakeContext()
    await status_handler.callback(_owner_update(), context)  # type: ignore[arg-type]
    [text] = [entry["text"] for entry in context.bot.sent]
    assert text.startswith("Unsloth Remote status")
    # The runtime never started, so no component is registered — and the renderer says
    # exactly that instead of inventing a green status.
    assert "components: none registered" in text
    await runtime.stop()


async def test_the_registered_start_command_answers_the_owner() -> None:
    """End to end: a real CommandHandler callback for the owner sends ``/start`` text."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    start_handler = next(
        handler for handler in handlers_of(bot.build(), 0) if "start" in handler.commands
    )
    context = FakeContext()
    await start_handler.callback(_owner_update(), context)  # type: ignore[arg-type]
    assert context.bot.sent[0]["text"] == START_TEXT
    assert context.bot.sent[0]["disable_web_page_preview"] is True


async def test_the_registered_help_command_refuses_a_stranger() -> None:
    """The command wrapper is part of the wiring, not only of the gate group."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    help_handler = next(
        handler for handler in handlers_of(bot.build(), 0) if "help" in handler.commands
    )
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await help_handler.callback(
            _stranger_update(),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert [entry["text"] for entry in context.bot.sent] == [REFUSAL_TEXT]


# --------------------------------------------------------------------------- #
# Helpers: minimal update stand-ins with the attributes a handler reads
# --------------------------------------------------------------------------- #


class _User:
    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.is_bot = False


class _Chat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.type = "private"


class _Update:
    def __init__(self, user_id: int, chat_id: int) -> None:
        self.update_id = 5
        self.effective_user = _User(user_id)
        self.effective_chat = _Chat(chat_id)


def _owner_update() -> _Update:
    """An update from the configured owner in the owner chat."""
    return _Update(OWNER_ID, OWNER_ID)


def _stranger_update() -> _Update:
    """An update from a user that is not on the allowlist."""
    return _Update(OTHER_ID, OTHER_ID)


def test_the_snapshot_carries_a_utc_timestamp() -> None:
    """Sanity check of the injected probe: an unstarted runtime still answers."""
    runtime = Runtime(settings=settings_tree())
    snapshot = runtime.snapshot()
    assert snapshot.generated_at.tzinfo is not None
    assert snapshot.generated_at <= datetime.now(UTC)
