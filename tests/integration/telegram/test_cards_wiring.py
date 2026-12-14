"""Real PTB wiring for approval/question callbacks and fallback commands (P7-3).

The genuine ``telegram.Application`` is built with a shape token and real
``telegram.Update`` objects are handed to the registered handlers; nothing touches
the network. The services and the Bot API are recording fakes from the unit
support module.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from card_support import (
    APPROVAL_ID,
    OWNER_CHAT_ID,
    OWNER_ID,
    QUESTION_ID,
    FakeApprovalService,
    FakeCardLookup,
    FakeContext,
    FakeQuestionRecord,
    FakeQuestionService,
    RecordingCardBot,
    approval_data,
    make_answer,
    make_decision,
)
from pydantic import SecretStr
from telegram import Update, User
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
)

from unsloth_remote.config import LoggingSettings, Settings, StudioSettings, TelegramSettings
from unsloth_remote.telegram.bot import (
    ALLOWED_UPDATES_WITH_CALLBACKS,
    TelegramBot,
    build_application,
)
from unsloth_remote.telegram.callbacks import ANSWER_RECORDED_TEXT
from unsloth_remote.telegram.commands import APPROVAL_APPROVED_TEXT, REFUSAL_TEXT

pytestmark = pytest.mark.integration

BOT_TOKEN = "246813579:" + "P3q5R7s9" * 4 + "xyz"
BOT_USERNAME = "unsloth_test_bot"
OTHER_ID = 737373
STUDIO_KEY = "sk-unsloth-" + "K1l2M3n4" * 5


def telegram_settings() -> TelegramSettings:
    """Return a valid ``telegram`` section with the fake token and owner."""
    return TelegramSettings(
        bot_token=SecretStr(BOT_TOKEN),
        owner_user_id=OWNER_ID,
        owner_chat_id=OWNER_CHAT_ID,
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
    """Minimal plain-text reply recorder."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return object()


class ReplyContext:
    """Context carrying the plain reply recorder (and empty args)."""

    def __init__(self, bot: FakeBot | None = None) -> None:
        self.bot = bot if bot is not None else FakeBot()
        self.args: list[str] = []
        self.error: BaseException | None = None


def make_bot(
    *,
    approvals: FakeApprovalService | None = None,
    questions: FakeQuestionService | None = None,
    card_lookup: FakeCardLookup | None = None,
) -> tuple[TelegramBot, Any]:
    application = build_application(telegram_settings())
    bot = TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: application,
        approvals=approvals,
        questions=questions,
        card_lookup=card_lookup,
    )
    return bot, application


def handlers_of(application: Any, group: int) -> list[Any]:
    return list(application.handlers.get(group, []))


def _command_update(application: Any, text: str, *, user_id: int = OWNER_ID) -> Update:
    application.bot._bot_user = User(  # noqa: SLF001 - avoids a network getMe
        id=1, is_bot=True, first_name="Unsloth Remote", username=BOT_USERNAME
    )
    command = text.split()[0]
    return Update.de_json(
        {
            "update_id": 11,
            "message": {
                "message_id": 3,
                "date": 1700000000,
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
                "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}],
            },
        },
        application.bot,
    )


def _callback_update(application: Any, data: str, *, user_id: int = OWNER_ID) -> Update:
    return Update.de_json(
        {
            "update_id": 12,
            "callback_query": {
                "id": "cb_live",
                "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
                "message": {
                    "message_id": 7001,
                    "date": 1700000000,
                    "chat": {"id": OWNER_CHAT_ID, "type": "private"},
                    "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                    "text": "Original card",
                },
                "chat_instance": "1",
                "data": data,
            },
        },
        application.bot,
    )


def _reply_update(application: Any, text: str, *, reply_to: int = 7001) -> Update:
    return Update.de_json(
        {
            "update_id": 13,
            "message": {
                "message_id": 4,
                "date": 1700000000,
                "chat": {"id": OWNER_CHAT_ID, "type": "private"},
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Owner"},
                "text": text,
                "reply_to_message": {
                    "message_id": reply_to,
                    "date": 1700000000,
                    "chat": {"id": OWNER_CHAT_ID, "type": "private"},
                    "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                    "text": "Question card",
                },
            },
        },
        application.bot,
    )


async def test_a_real_reply_to_a_question_card_reaches_the_reply_handler() -> None:
    questions = FakeQuestionService(
        record=FakeQuestionRecord(options_json=None, allow_free_text=True),
        answer_result=make_answer(text="use train-b"),
    )
    bot, application = make_bot(
        questions=questions,
        card_lookup=FakeCardLookup({7001: QUESTION_ID}),
    )
    built = bot.build()
    update = _reply_update(application, "use train-b")
    reply_handler = next(
        handler for handler in handlers_of(built, 0) if isinstance(handler, MessageHandler)
    )
    assert reply_handler.check_update(update)

    context = ReplyContext()
    await reply_handler.callback(update, context)  # type: ignore[arg-type]

    assert questions.answer_calls == [
        {
            "question_id": QUESTION_ID,
            "text": "use train-b",
            "choice_index": None,
            "choice_text": None,
            "decided_by": OWNER_ID,
        }
    ]
    assert [entry["text"] for entry in context.bot.sent] == [ANSWER_RECORDED_TEXT]


async def test_services_are_wired_into_the_real_application() -> None:
    bot, application = make_bot(
        approvals=FakeApprovalService(),
        questions=FakeQuestionService(),
        card_lookup=FakeCardLookup(),
    )
    built = bot.build()

    assert built is application
    assert bot.allowed_updates == ALLOWED_UPDATES_WITH_CALLBACKS
    assert list(application.handlers) == [-1, 0]
    assert len(handlers_of(application, -1)) == 1
    zero = handlers_of(application, 0)
    assert any(isinstance(handler, CallbackQueryHandler) for handler in zero)
    commands = [
        next(iter(handler.commands)) for handler in zero if isinstance(handler, CommandHandler)
    ]
    assert commands == ["start", "help", "status", "settings", "approve", "reject"]
    assert isinstance(zero[-1], MessageHandler)


async def test_a_real_callback_query_update_reaches_the_wired_decision_handler() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    bot, application = make_bot(approvals=service)
    built = bot.build()
    update = _callback_update(application, approval_data("approve"))
    callback_handler = next(
        handler for handler in handlers_of(built, 0) if isinstance(handler, CallbackQueryHandler)
    )
    assert callback_handler.check_update(update) is True

    recording = RecordingCardBot()
    context = FakeContext(recording)
    await callback_handler.callback(update, context)  # type: ignore[arg-type]

    assert service.calls[0]["approval_id"] == APPROVAL_ID
    assert service.calls[0]["decision"] == "approved"
    assert recording.answers[0]["text"] == "Approved."
    assert recording.edits and recording.edits[0]["reply_markup"] is None


async def test_a_real_approve_command_reaches_the_fallback_handler() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    bot, application = make_bot(approvals=service)
    built = bot.build()
    update = _command_update(application, f"/approve {APPROVAL_ID}")
    approve_handler = next(
        handler
        for handler in handlers_of(built, 0)
        if isinstance(handler, CommandHandler) and "approve" in handler.commands
    )
    assert approve_handler.check_update(update)

    context = ReplyContext()
    await approve_handler.callback(update, context)  # type: ignore[arg-type]

    assert service.calls[0]["approval_id"] == APPROVAL_ID
    assert service.calls[0]["decided_by"] == OWNER_ID
    assert [entry["text"] for entry in context.bot.sent] == [APPROVAL_APPROVED_TEXT]


async def test_the_gate_refuses_a_stranger_callback_before_the_callback_handler() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    bot, application = make_bot(approvals=service)
    built = bot.build()
    update = _callback_update(application, approval_data("approve"), user_id=OTHER_ID)
    gate = handlers_of(built, -1)[0]
    context = ReplyContext()
    with pytest.raises(ApplicationHandlerStop):
        await gate.callback(update, context)
    assert service.calls == []
    assert [entry["text"] for entry in context.bot.sent] == [REFUSAL_TEXT]


async def test_a_real_stranger_approve_command_is_refused_by_the_wrapper() -> None:
    service = FakeApprovalService(result=make_decision("approved"))
    bot, application = make_bot(approvals=service)
    built = bot.build()
    update = _command_update(application, f"/approve {APPROVAL_ID}", user_id=OTHER_ID)
    approve_handler = next(
        handler
        for handler in handlers_of(built, 0)
        if isinstance(handler, CommandHandler) and "approve" in handler.commands
    )
    context = ReplyContext()
    with pytest.raises(ApplicationHandlerStop):
        await approve_handler.callback(update, context)  # type: ignore[arg-type]
    assert service.calls == []
    assert [entry["text"] for entry in context.bot.sent] == [REFUSAL_TEXT]
