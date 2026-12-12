"""The allowlist gate and update dedupe, exercised through the registered handlers."""

from __future__ import annotations

from typing import Any

import pytest
from telegram.error import Forbidden
from telegram.ext import ApplicationHandlerStop, CommandHandler
from telegram_support import (
    OTHER_ID,
    OWNER_CHAT_ID,
    FakeApplication,
    FakeBot,
    FakeContext,
    FakeUpdate,
    telegram_settings,
)

from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.commands import REFUSAL_TEXT

pytestmark = pytest.mark.unit


def make_bot(application: FakeApplication | None = None, **overrides: Any) -> TelegramBot:
    """Build a transport over a fake application."""
    return TelegramBot(
        telegram_settings(**overrides),
        application_factory=lambda _settings: application or FakeApplication(),
        shutdown_grace_s=0.5,
    )


def gate_callback(bot: TelegramBot) -> Any:
    """Return the group ``-1`` callback exactly as PTB registered it."""
    application = bot.build()
    for handler, group in application.handlers:
        if group == -1:
            return handler.callback
    raise AssertionError("no gate handler registered")


def command_callbacks(bot: TelegramBot) -> dict[str, Any]:
    """Map command name to its registered callback."""
    callbacks: dict[str, Any] = {}
    for handler, _group in bot.build().handlers:
        if isinstance(handler, CommandHandler):
            callbacks[next(iter(handler.commands))] = handler.callback
    return callbacks


# --------------------------------------------------------------------------- #
# Accept / reject
# --------------------------------------------------------------------------- #


async def test_the_owner_update_passes_the_gate() -> None:
    """Nothing is sent and nothing stops the update for an allowed user."""
    bot = make_bot()
    context = FakeContext()
    await gate_callback(bot)(FakeUpdate(), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_an_unknown_user_gets_one_short_refusal_and_no_routing() -> None:
    """SR-10/TM-90: refusal only, and the update stops before any handler group."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(update_id=1, user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    [sent] = context.bot.sent
    assert sent["text"] == REFUSAL_TEXT
    assert sent["chat_id"] == OTHER_ID
    assert sent["disable_web_page_preview"] is True
    assert sent["parse_mode"] is None


async def test_a_repeated_unknown_user_is_refused_only_once_per_window() -> None:
    """The throttle keeps a flooder from turning the bot into a relay."""
    bot = make_bot()
    gate = gate_callback(bot)
    first = FakeContext()
    second = FakeContext()
    for update_id in (10, 11):
        with pytest.raises(ApplicationHandlerStop):
            await gate(
                FakeUpdate(update_id=update_id, user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
                first if update_id == 10 else second,  # type: ignore[arg-type]
            )
    assert len(first.bot.sent) == 1
    assert second.bot.sent == []


async def test_a_failed_refusal_send_is_swallowed() -> None:
    """A blocked bot must not crash the gate or leak the Telegram error."""
    bot = make_bot()
    context = FakeContext(bot=FakeBot(fail=Forbidden("user is deactivated")))
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.sent == []


async def test_an_owner_message_from_a_group_is_refused_silently() -> None:
    """Groups are unsupported: no routing and no refusal into them."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(chat_type="group"),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.sent == []


async def test_an_owner_message_from_a_foreign_private_chat_is_refused() -> None:
    """The owner is bound to ``owner_chat_id``."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(
            FakeUpdate(chat_id=OWNER_CHAT_ID + 7),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.sent == []


async def test_a_bot_sender_is_refused_without_a_refusal_message() -> None:
    """A bot account is not the owner and gets no answer."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(FakeUpdate(is_bot=True), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_an_update_without_a_sender_is_refused() -> None:
    """A malformed update is dropped before any lookup."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate_callback(bot)(FakeUpdate(user_id=None), context)  # type: ignore[arg-type]
    assert context.bot.sent == []


# --------------------------------------------------------------------------- #
# Dedupe (through the gate)
# --------------------------------------------------------------------------- #


async def test_a_duplicate_update_id_stops_before_any_handler() -> None:
    """The second delivery of one update is dropped, not re-answered."""
    bot = make_bot()
    gate = gate_callback(bot)
    context = FakeContext()
    update = FakeUpdate(update_id=42)
    await gate(update, context)  # type: ignore[arg-type]
    with pytest.raises(ApplicationHandlerStop):
        await gate(update, context)  # type: ignore[arg-type]
    assert context.bot.sent == []


async def test_dedupe_runs_before_the_allowlist() -> None:
    """A retried unknown-user update does not produce a second refusal."""
    bot = make_bot()
    gate = gate_callback(bot)
    context = FakeContext()
    update = FakeUpdate(update_id=43, user_id=OTHER_ID, chat_id=OTHER_ID)
    with pytest.raises(ApplicationHandlerStop):
        await gate(update, context)  # type: ignore[arg-type]
    with pytest.raises(ApplicationHandlerStop):
        await gate(update, context)  # type: ignore[arg-type]
    assert len(context.bot.sent) == 1


async def test_dedupe_uses_the_configured_ttl() -> None:
    """The cache window comes from ``telegram.update_dedupe_ttl_s``."""
    bot = make_bot(update_dedupe_ttl_s=120)
    assert bot.dedupe.ttl_s == 120


# --------------------------------------------------------------------------- #
# Command wrapper (defence in depth)
# --------------------------------------------------------------------------- #


async def test_an_allowed_command_runs_and_answers() -> None:
    """The registered ``/start`` callback answers the owner."""
    bot = make_bot()
    context = FakeContext()
    await command_callbacks(bot)["start"](FakeUpdate(), context)  # type: ignore[arg-type]
    assert len(context.bot.sent) == 1


async def test_a_command_from_an_unknown_user_never_runs() -> None:
    """Even without the group -1 gate, a stranger command is refused."""
    bot = make_bot()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await command_callbacks(bot)["help"](
            FakeUpdate(user_id=OTHER_ID, chat_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    [sent] = context.bot.sent
    assert sent["text"] == REFUSAL_TEXT
