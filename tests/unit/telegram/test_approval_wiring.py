"""Wiring of approval/question services into the transport (P7-3)."""

from __future__ import annotations

from typing import Any

import pytest
from card_support import (
    OWNER_ID,
    FakeApprovalService,
    FakeCallbackQuery,
    FakeCallbackUpdate,
    FakeCardLookup,
    FakeContext,
    FakeQuestionService,
)
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
)
from telegram_support import FakeApplication, FakeBot, telegram_settings

from unsloth_remote.telegram.bot import (
    ALLOWED_UPDATES,
    ALLOWED_UPDATES_WITH_CALLBACKS,
    TelegramBot,
)

pytestmark = pytest.mark.unit


def make_bot(
    application: FakeApplication | None = None,
    *,
    approvals: FakeApprovalService | None = None,
    questions: FakeQuestionService | None = None,
    card_lookup: FakeCardLookup | None = None,
) -> tuple[TelegramBot, FakeApplication]:
    app = application if application is not None else FakeApplication()
    bot = TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: app,
        approvals=approvals,
        questions=questions,
        card_lookup=card_lookup,
    )
    return bot, app


def group_zero(app: FakeApplication) -> list[Any]:
    return [handler for handler, group in app.handlers if group == 0]


def test_without_services_no_callback_updates_or_handlers_are_registered() -> None:
    bot, app = make_bot()
    bot.build()
    assert bot.callbacks_wired is False
    assert bot.allowed_updates == ALLOWED_UPDATES == ("message",)
    zero = group_zero(app)
    assert not any(isinstance(handler, CallbackQueryHandler) for handler in zero)
    commands = [
        next(iter(handler.commands)) for handler in zero if isinstance(handler, CommandHandler)
    ]
    assert commands == ["start", "help", "status", "settings"]


async def test_wiring_services_adds_callback_updates_handlers_and_fallback_commands() -> None:
    bot, app = make_bot(
        approvals=FakeApprovalService(),
        questions=FakeQuestionService(),
        card_lookup=FakeCardLookup(),
    )
    built = bot.build()

    assert built is app
    assert bot.callbacks_wired is True
    assert bot.allowed_updates == ALLOWED_UPDATES_WITH_CALLBACKS == ("message", "callback_query")
    assert bot.commands.names == (
        "start",
        "help",
        "status",
        "settings",
        "approve",
        "reject",
    )
    groups = [group for _handler, group in app.handlers]
    assert groups.count(-1) == 1
    assert groups.index(-1) < min(index for index, group in enumerate(groups) if group == 0)
    gate = next(handler for handler, group in app.handlers if group == -1)
    assert isinstance(gate, TypeHandler)

    zero = group_zero(app)
    assert any(isinstance(handler, CallbackQueryHandler) for handler in zero)
    command_names = [
        next(iter(handler.commands)) for handler in zero if isinstance(handler, CommandHandler)
    ]
    assert command_names == ["start", "help", "status", "settings", "approve", "reject"]
    # The trailing unknown-command handler stays last in group 0.
    assert isinstance(zero[-1], MessageHandler)
    reply_handlers = [
        handler
        for handler in zero
        if isinstance(handler, MessageHandler) and handler is not zero[-1]
    ]
    assert len(reply_handlers) == 1


async def test_start_polling_requests_callback_query_only_when_services_are_wired() -> None:
    bot, _app = make_bot(
        approvals=FakeApprovalService(),
        questions=FakeQuestionService(),
        card_lookup=FakeCardLookup(),
    )
    await bot.start()
    try:
        updater = bot.application.updater  # type: ignore[union-attr]
        assert updater.start_kwargs is not None
        assert updater.start_kwargs["allowed_updates"] == ["message", "callback_query"]
    finally:
        await bot.stop()


async def test_questions_alone_wire_callbacks_and_reply_handler_only() -> None:
    bot, app = make_bot(
        questions=FakeQuestionService(),
        card_lookup=FakeCardLookup(),
    )
    bot.build()
    assert bot.allowed_updates == ALLOWED_UPDATES_WITH_CALLBACKS
    zero = group_zero(app)
    assert any(isinstance(handler, CallbackQueryHandler) for handler in zero)
    commands = [
        next(iter(handler.commands)) for handler in zero if isinstance(handler, CommandHandler)
    ]
    assert commands == ["start", "help", "status", "settings"]


async def test_the_gate_still_runs_before_the_callback_handler() -> None:
    bot, app = make_bot(
        approvals=FakeApprovalService(),
        questions=FakeQuestionService(),
        card_lookup=FakeCardLookup(),
    )
    bot.build()
    gate = next(handler for handler, group in app.handlers if group == -1)
    stranger = FakeCallbackQuery(data="apr:apr_0123456789abcdef:approve")
    stranger.from_user = type(stranger.from_user)(555001)  # type: ignore[assignment]
    update = FakeCallbackUpdate(stranger)
    context = FakeContext(FakeBot())
    with pytest.raises(ApplicationHandlerStop):
        await gate.callback(update, context)  # type: ignore[arg-type]
    assert context.bot.texts == ["Not authorised."]


async def test_an_owner_callback_passes_the_gate() -> None:
    bot, app = make_bot(
        approvals=FakeApprovalService(),
        questions=FakeQuestionService(),
        card_lookup=FakeCardLookup(),
    )
    bot.build()
    gate = next(handler for handler, group in app.handlers if group == -1)
    query = FakeCallbackQuery(data="apr:apr_0123456789abcdef:approve", user_id=OWNER_ID)
    update = FakeCallbackUpdate(query)
    context = FakeContext(FakeBot())
    await gate.callback(update, context)  # type: ignore[arg-type]
    assert context.bot.texts == []


def test_owner_user_id_is_read_from_settings_for_commands() -> None:
    bot, _app = make_bot(approvals=FakeApprovalService())
    assert bot.settings.owner_user_id == OWNER_ID
    assert "approve" in bot.commands.names
    assert "reject" in bot.commands.names
