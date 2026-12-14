"""``/help`` and the unknown-command handler (P3-2 requirements 3, 4 and 5)."""

from __future__ import annotations

from typing import Any

import pytest
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler
from telegram_support import (
    OTHER_ID,
    FakeApplication,
    FakeContext,
    FakeUpdate,
    telegram_settings,
)

from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.commands import REFUSAL_TEXT, UNKNOWN_COMMAND_TEXT
from unsloth_remote.telegram.registry import CommandSpec

pytestmark = pytest.mark.unit


def make_bot() -> TelegramBot:
    """Build a transport over a fake application (no network, no token use)."""
    return TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: FakeApplication(),
        shutdown_grace_s=0.5,
    )


def group_zero(bot: TelegramBot) -> list[Any]:
    """Return the handlers registered in group ``0``, in registration order."""
    return [handler for handler, group in bot.build().handlers if group == 0]


def command_callbacks(bot: TelegramBot) -> dict[str, Any]:
    """Map each registered command name to its callback."""
    return {
        next(iter(handler.commands)): handler.callback
        for handler in group_zero(bot)
        if isinstance(handler, CommandHandler)
    }


def unknown_handler(bot: TelegramBot) -> MessageHandler:
    """Return the trailing ``MessageHandler(filters.COMMAND)``."""
    for handler in reversed(group_zero(bot)):
        if isinstance(handler, MessageHandler):
            return handler
    raise AssertionError("no unknown-command handler registered")


# --------------------------------------------------------------------------- #
# /help
# --------------------------------------------------------------------------- #


async def test_help_renders_the_registry() -> None:
    """``/help`` lists exactly the registered commands, one line each, plain text."""
    bot = make_bot()
    context = FakeContext()
    await command_callbacks(bot)["help"](FakeUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    assert sent["text"] == bot.commands.help_text()
    assert sent["parse_mode"] is None
    assert sent["disable_web_page_preview"] is True
    for name in ("start", "help", "status", "settings"):
        assert sent["text"].count(f"/{name} - ") == 1


async def test_help_offers_no_command_without_a_backend() -> None:
    """P3-2 scope: the studio/approval/media commands are not advertised."""
    bot = make_bot()
    text = bot.commands.help_text()
    for absent in ("/chat", "/model", "/models", "/agents", "/jobs", "/gpu", "/approve", "/pause"):
        assert absent not in text
    assert [spec.name for spec in bot.commands.available] == ["start", "help", "status", "settings"]
    assert all(spec.available for spec in bot.commands.specs)


# --------------------------------------------------------------------------- #
# Unknown command
# --------------------------------------------------------------------------- #


def test_the_unknown_handler_is_registered_after_every_command() -> None:
    """PTB runs one handler per group in registration order: the hint must be last."""
    handlers = group_zero(make_bot())
    assert isinstance(handlers[-1], MessageHandler)
    assert all(isinstance(handler, CommandHandler) for handler in handlers[:-1])
    assert [name for handler in handlers[:-1] for name in handler.commands] == [
        "start",
        "help",
        "status",
        "settings",
    ]


def test_the_transport_freezes_its_registry() -> None:
    """The table ``/help`` renders is the closed one the handlers were registered from."""
    bot = make_bot()
    assert bot.commands.frozen is True
    with pytest.raises(RuntimeError, match="frozen"):
        bot.commands.register(CommandSpec("late", "too late", _noop))


async def _noop(update: Any, context: Any) -> None:
    """A placeholder handler for the freeze assertion."""
    return None


async def test_an_unknown_command_gets_one_fixed_hint() -> None:
    """The reply is the constant, and it does not echo what the user typed."""
    bot = make_bot()
    context = FakeContext()
    await unknown_handler(bot).callback(FakeUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    assert sent["text"] == UNKNOWN_COMMAND_TEXT
    assert sent["parse_mode"] is None
    assert sent["disable_web_page_preview"] is True
    assert sent["chat_id"] is not None


async def test_the_hint_does_not_echo_the_command() -> None:
    """Even with the text present on the update, nothing of it is quoted back."""
    bot = make_bot()

    class _ShoutingUpdate(FakeUpdate):
        """An update whose text is a hostile command mentioning a secret."""

        @property
        def effective_message(self) -> Any:
            message = type("M", (), {"text": "/zork " + "sk-unsloth-" + "Q7w8E9r0"})
            return message()

    context = FakeContext()
    await unknown_handler(bot).callback(_ShoutingUpdate(), context)  # type: ignore[arg-type]
    [sent] = context.bot.sent
    assert sent["text"] == UNKNOWN_COMMAND_TEXT
    assert "zork" not in sent["text"]
    assert "sk-unsloth" not in sent["text"]


async def test_an_unknown_command_from_a_stranger_is_refused_before_the_hint() -> None:
    """The allowlist re-check runs inside the handler, before any reply (§4.1)."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await unknown_handler(bot).callback(
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.texts == [REFUSAL_TEXT]
    assert UNKNOWN_COMMAND_TEXT not in context.bot.texts


async def test_the_hint_is_not_sent_without_a_chat() -> None:
    """A malformed update stops at the allowlist re-check: no send, no exception leak."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await unknown_handler(bot).callback(FakeUpdate(chat_id=None), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_the_hint_never_runs_for_a_known_command() -> None:
    """A registered command is served by its own handler, not by the hint."""
    bot = make_bot()
    context = FakeContext()
    await command_callbacks(bot)["settings"](FakeUpdate(), context)  # type: ignore[arg-type]
    assert context.bot.texts != [UNKNOWN_COMMAND_TEXT]
    assert "Unsloth Remote Telegram settings" in context.bot.texts[0]
