"""Wiring of the Telegram transport against the real PTB and monitoring types (P3-1).

These tests build the genuine ``python-telegram-bot`` ``Application`` with a *shape*
token. Building performs no network I/O (only ``initialize`` would call ``getMe``), so
the test asserts the wiring — handler groups, update types, the error handler and the
injected ``Runtime.snapshot`` health callable — without touching Telegram.

P3-2 adds the command-routing checks. PTB's dispatcher evaluates handler groups in
ascending order and stops at the first handler of a group whose ``check_update``
matches (``telegram/ext/_application.py``, ``process_update``: ``break  # Only a max of
1 handler per group is handled``). Asserting ``check_update`` per registered handler is
therefore the same decision the dispatcher makes, without starting a polling loop.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from telegram import Update, User
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, TypeHandler

from unsloth_remote.config import LoggingSettings, Settings, StudioSettings, TelegramSettings
from unsloth_remote.lifecycle import Runtime
from unsloth_remote.telegram.bot import ALLOWED_UPDATES, TelegramBot, build_application
from unsloth_remote.telegram.commands import REFUSAL_TEXT, START_TEXT, UNKNOWN_COMMAND_TEXT

pytestmark = pytest.mark.integration

BOT_TOKEN = "987654321:" + "Q1w2E3r4" * 4 + "xyz"
BOT_USERNAME = "unsloth_test_bot"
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
    """One updater, no webhook, group -1 gate, four commands, the unknown handler."""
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

    group_zero = handlers_of(built, 0)
    command_handlers = [handler for handler in group_zero if isinstance(handler, CommandHandler)]
    assert len(command_handlers) == 4
    commands = [name for handler in command_handlers for name in handler.commands]
    assert commands == ["start", "help", "status", "settings"]

    # The unknown-command hint is last in the group: PTB runs at most one handler per
    # group (the first whose filter matches), so a known command never reaches it.
    assert isinstance(group_zero[-1], MessageHandler)
    assert len(group_zero) == len(command_handlers) + 1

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
# Command routing: known vs unknown, with real Bot API shaped updates
# --------------------------------------------------------------------------- #


def _command_update(application: Any, text: str) -> Update:
    """Build a real ``Update`` for one command message, without touching the network.

    ``CommandHandler.check_update`` reads ``message.get_bot().username``; PTB fills that
    cache from ``getMe`` during ``initialize()``, which this offline test must not call,
    so the cached bot identity is supplied directly.
    """
    application.bot._bot_user = User(  # noqa: SLF001 - avoids a network getMe
        id=1, is_bot=True, first_name="Unsloth Remote", username=BOT_USERNAME
    )
    command = text.split()[0]
    return Update.de_json(
        {
            "update_id": 7,
            "message": {
                "message_id": 1,
                "date": 1700000000,
                "chat": {"id": OWNER_ID, "type": "private"},
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Owner"},
                "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}],
            },
        },
        application.bot,
    )


def test_a_known_command_is_claimed_by_exactly_one_command_handler() -> None:
    """PTB takes the first matching handler of a group; ``/settings`` must be it."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    group_zero = handlers_of(bot.build(), 0)
    update = _command_update(application, "/settings")

    first_match = next(handler for handler in group_zero if handler.check_update(update))
    assert isinstance(first_match, CommandHandler)
    assert set(first_match.commands) == {"settings"}


def test_an_unknown_command_is_claimed_only_by_the_trailing_message_handler() -> None:
    """No known command matches, so the fixed hint — and nothing else — answers."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    group_zero = handlers_of(bot.build(), 0)
    update = _command_update(application, "/zork")

    assert [handler for handler in group_zero if _command_match(handler, update)] == []
    assert isinstance(group_zero[-1], MessageHandler)
    assert group_zero[-1].check_update(update) is True


def _command_match(handler: Any, update: Update) -> bool:
    """Whether a ``CommandHandler`` (not the trailing filter) claims the update."""
    return isinstance(handler, CommandHandler) and bool(handler.check_update(update))


async def test_the_registered_settings_command_renders_the_running_settings() -> None:
    """End to end: the owner gets the settings lines, and no secret."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    settings_handler = next(
        handler for handler in handlers_of(bot.build(), 0) if "settings" in handler.commands
    )
    context = FakeContext()
    await settings_handler.callback(_owner_update(), context)  # type: ignore[arg-type]
    [text] = [entry["text"] for entry in context.bot.sent]
    assert text.startswith("Unsloth Remote Telegram settings")
    assert "owner configured: yes" in text
    assert BOT_TOKEN not in text
    assert str(OWNER_ID) not in text


async def test_the_registered_unknown_handler_answers_with_the_fixed_hint() -> None:
    """End to end: the trailing handler answers an unknown command, allowlist first."""
    application = build_application(telegram_settings())
    bot = TelegramBot(telegram_settings(), application_factory=lambda _s: application)
    group_zero = handlers_of(bot.build(), 0)
    unknown = group_zero[-1]
    context = FakeContext()
    await unknown.callback(_owner_update(), context)  # type: ignore[arg-type]
    assert [entry["text"] for entry in context.bot.sent] == [UNKNOWN_COMMAND_TEXT]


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
