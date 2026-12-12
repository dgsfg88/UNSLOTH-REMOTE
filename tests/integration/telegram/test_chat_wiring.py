"""``/chat`` wiring against the real PTB application (P3-4a).

These tests build the genuine ``python-telegram-bot`` ``Application`` with a *shape*
token and drive the handlers with real :class:`telegram.Update` objects. Nothing touches
the network: only the command callback is invoked, never ``initialize()``/``getMe``, and
the chat client plus the session store are recording fakes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from telegram import Update, User
from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler

from unsloth_remote.config import LoggingSettings, Settings, StudioSettings, TelegramSettings
from unsloth_remote.ports import (
    ChatChunk,
    ChatRequest,
    ChatResult,
    LoadedModel,
    MessageRecord,
    Origin,
    SessionKey,
    SessionRecord,
    TokenUsage,
)
from unsloth_remote.telegram.bot import TelegramBot, build_application
from unsloth_remote.telegram.chat import CHAT_USAGE_TEXT
from unsloth_remote.telegram.commands import REFUSAL_TEXT

pytestmark = pytest.mark.integration

BOT_TOKEN = "135792468:" + "R2t4Y6u8" * 4 + "xyz"
BOT_USERNAME = "unsloth_test_bot"
OWNER_ID = 717171
OTHER_ID = 828282
STUDIO_KEY = "sk-unsloth-" + "F1g2H3j4" * 5
MODEL_ID = "unsloth/Qwen3-4B-Instruct-2507"
ANSWER = "The studio is idle right now."
FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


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


class FakeChat:
    """The Studio chat port as a recorder (no HTTP, no key)."""

    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []

    async def complete(self, req: ChatRequest, *, origin: Origin) -> ChatResult:
        """Record the request and answer once."""
        self.requests.append(req)
        return ChatResult(
            content=ANSWER,
            finish_reason="stop",
            usage=TokenUsage(prompt=3, completion=6, total=9),
            model_id=req.model_id,
            monitor_id="mon_integration",
            created_id="chatcmpl-001122334455",
        )

    def stream(self, req: ChatRequest, *, origin: Origin) -> AsyncIterator[ChatChunk]:
        """Streaming arrives with P3-5."""
        raise AssertionError("P3-4a never streams")

    async def cancel(self, thread_id: str) -> None:
        """Nothing to cancel here."""
        return None

    async def loaded_models(self) -> tuple[LoadedModel, ...]:
        """Report one resident model, which is what ``/chat`` sends."""
        return (
            LoadedModel(
                model_id=MODEL_ID,
                loaded=True,
                context_length=32768,
                supports_tools=None,
                is_vision=None,
            ),
        )


class FakeSessions:
    """The session port as two dictionaries (no SQLite)."""

    def __init__(self) -> None:
        self.messages: list[MessageRecord] = []
        self.keys: list[SessionKey] = []

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Return a stable session for the key."""
        self.keys.append(key)
        return SessionRecord(
            session_id="ses_00000000000000a1",
            chat_id=key.chat_id,
            thread_id=key.thread_id,
            persona_id=None,
            studio_thread_id=None,
            state="active",
            message_count=0,
            created_at=FIXED_NOW,
            last_used_at=FIXED_NOW,
        )

    async def bind_persona(self, session_id: str, persona_slug: str) -> None:
        """Unused by ``/chat``."""
        return None

    async def append_message(self, msg: MessageRecord) -> None:
        """Record one stored message."""
        self.messages.append(msg)

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Return the recorded rows (oldest first), newest ``limit``."""
        return tuple(self.messages[-limit:])

    async def reset(self, session_id: str) -> None:
        """Unused by ``/chat``."""
        return None


class FakeBot:
    """Minimal bot recorder so a handler can reply without the Bot API."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one outbound message."""
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return object()


class FakeContext:
    """The two context attributes the transport reads."""

    def __init__(self) -> None:
        self.bot = FakeBot()
        self.error: BaseException | None = None


def make_bot(*, chat: FakeChat | None = None, sessions: FakeSessions | None = None) -> Any:
    """Build a transport over the real application with the injected fakes."""
    application = build_application(telegram_settings())
    return TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: application,
        chat=chat,
        sessions=sessions,
    )


def handlers_of(application: Any, group: int) -> list[Any]:
    """Return the handlers registered in one PTB group."""
    return list(application.handlers.get(group, []))


def chat_callback(application: Any) -> Any:
    """Return the registered ``/chat`` callback."""
    for handler in handlers_of(application, 0):
        if isinstance(handler, CommandHandler) and "chat" in handler.commands:
            return handler.callback
    raise AssertionError("no /chat handler registered")


def _update(application: Any, text: str, *, user_id: int = OWNER_ID) -> Update:
    """Build one real ``Update`` for a private-chat message."""
    command = text.split()[0]
    return Update.de_json(
        {
            "update_id": 9,
            "message": {
                "message_id": 42,
                "date": 1700000000,
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
                "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}],
            },
        },
        application.bot,
    )


def test_chat_is_registered_after_the_other_commands() -> None:
    """Group 0 gains one more ``CommandHandler``; the unknown hint stays last."""
    bot = make_bot(chat=FakeChat(), sessions=FakeSessions())
    built = bot.build()

    assert list(built.handlers) == [-1, 0]
    group_zero = handlers_of(built, 0)
    commands = [
        name
        for handler in group_zero
        if isinstance(handler, CommandHandler)
        for name in handler.commands
    ]
    assert commands == ["start", "help", "status", "settings", "chat"]
    assert isinstance(group_zero[-1], MessageHandler)
    assert bot.commands.names == ("start", "help", "status", "settings", "chat")


def test_a_real_chat_command_is_claimed_by_the_chat_handler() -> None:
    """PTB's own filter claims ``/chat`` for the chat handler, not for the hint."""
    bot = make_bot(chat=FakeChat(), sessions=FakeSessions())
    application = bot.build()
    application.bot._bot_user = User(  # noqa: SLF001 - avoids a network getMe
        id=1, is_bot=True, first_name="Unsloth Remote", username=BOT_USERNAME
    )
    update = _update(application, "/chat hello")
    first_match = next(
        handler for handler in handlers_of(application, 0) if handler.check_update(update)
    )
    assert isinstance(first_match, CommandHandler)
    assert set(first_match.commands) == {"chat"}


async def test_the_registered_chat_command_answers_with_studios_text() -> None:
    """End to end through the real handler: store, ask, store, reply."""
    chat, sessions = FakeChat(), FakeSessions()
    application = make_bot(chat=chat, sessions=sessions).build()
    context = FakeContext()
    await chat_callback(application)(_update(application, "/chat hello"), context)  # type: ignore[arg-type]

    assert [entry["text"] for entry in context.bot.sent] == [ANSWER]
    assert [record.role for record in sessions.messages] == ["user", "assistant"]
    [request] = chat.requests
    assert [message.content for message in request.messages] == ["hello"]
    assert request.mcp_enabled is False
    assert request.model_id == MODEL_ID


async def test_the_registered_chat_command_asks_for_text_when_empty() -> None:
    """``/chat`` with no argument never reaches Studio."""
    chat = FakeChat()
    application = make_bot(chat=chat, sessions=FakeSessions()).build()
    context = FakeContext()
    await chat_callback(application)(_update(application, "/chat"), context)  # type: ignore[arg-type]

    assert [entry["text"] for entry in context.bot.sent] == [CHAT_USAGE_TEXT]
    assert chat.requests == []


async def test_the_registered_chat_command_refuses_a_stranger() -> None:
    """The command wrapper is part of the wiring: a stranger gets one refusal."""
    chat = FakeChat()
    sessions = FakeSessions()
    application = make_bot(chat=chat, sessions=sessions).build()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await chat_callback(application)(
            _update(application, "/chat hello", user_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert [entry["text"] for entry in context.bot.sent] == [REFUSAL_TEXT]
    assert chat.requests == []
    assert sessions.messages == []


def test_without_the_ports_the_command_is_not_registered() -> None:
    """The real dispatcher has no ``/chat`` handler when no backend exists."""
    application = make_bot().build()
    group_zero = handlers_of(application, 0)
    assert all(
        "chat" not in handler.commands
        for handler in group_zero
        if isinstance(handler, CommandHandler)
    )
    assert "chat" not in make_bot().commands
