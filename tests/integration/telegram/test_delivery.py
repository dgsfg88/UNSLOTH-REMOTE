"""Chunking and rate limiting through the real handler wiring (task P3-5).

The genuine ``python-telegram-bot`` ``Application`` is built with a *shape* token and
each registered callback is invoked with a real :class:`telegram.Update`; only the
Studio chat client and the session store are recording fakes. Nothing calls
``initialize()``/``getMe`` and nothing reaches the network.

What this file proves that the unit tests cannot: the callbacks *as registered by*
:class:`~unsloth_remote.telegram.bot.TelegramBot` really do pass
``telegram.message_chunk_chars`` and the transport's bucket into every reply.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import SecretStr
from telegram import Update
from telegram.ext import ApplicationHandlerStop, CommandHandler

from unsloth_remote.config import TelegramSettings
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
from unsloth_remote.telegram.messages import THROTTLED_TEXT
from unsloth_remote.telegram.rate_limit import RateLimiter

pytestmark = pytest.mark.integration

BOT_TOKEN = "246813579:" + "S3u5W7y9" * 4 + "xyz"
BOT_USERNAME = "unsloth_test_bot"
OWNER_ID = 616161
OTHER_ID = 737373
MODEL_ID = "unsloth/Qwen3-4B-Instruct-2507"
FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

#: Deliberately longer than one 120-character message and shorter than
#: ``MAX_REPLY_CHUNKS * 120`` so the answer is split but never truncated.
LONG_ANSWER = "\n\n".join(f"Paragraph {index}. " + ("word " * 22).strip() for index in range(4))


def telegram_settings(**overrides: Any) -> TelegramSettings:
    """Return a valid ``telegram`` section with the fake token and owner."""
    values: dict[str, Any] = {
        "bot_token": SecretStr(BOT_TOKEN),
        "owner_user_id": OWNER_ID,
        "owner_chat_id": OWNER_ID,
        "allowed_user_ids": [OWNER_ID],
    }
    values.update(overrides)
    return TelegramSettings(**values)


def small_message_settings() -> TelegramSettings:
    """The same section with a 120-character chunk size, so chunking is observable.

    120 is the smallest value above the configuration floor (100); a real reply is
    then split into several pieces without being truncated by ``MAX_REPLY_CHUNKS``.
    """
    return telegram_settings(message_chunk_chars=120)


class FakeChat:
    """The Studio chat port as a recorder (no HTTP, no key)."""

    def __init__(self, answer: str = LONG_ANSWER) -> None:
        """Create the recorder with one scripted answer."""
        self.answer = answer
        self.requests: list[ChatRequest] = []

    async def complete(self, req: ChatRequest, *, origin: Origin) -> ChatResult:
        """Record the request and answer once."""
        self.requests.append(req)
        return ChatResult(
            content=self.answer,
            finish_reason="stop",
            usage=TokenUsage(prompt=3, completion=6, total=9),
            model_id=req.model_id,
            monitor_id="mon_integration",
            created_id="chatcmpl-001122334455",
        )

    def stream(self, req: ChatRequest, *, origin: Origin) -> AsyncIterator[ChatChunk]:
        """Streaming is not wired in this task."""
        raise AssertionError("P3-5 does not stream")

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
    """The session port as a list (no SQLite)."""

    def __init__(self) -> None:
        """Create the recorder. Failure modes: none."""
        self.messages: list[MessageRecord] = []

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Return a stable session for the key."""
        return SessionRecord(
            session_id="ses_00000000000000b2",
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
        """Create the recorder. Failure modes: none."""
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one outbound message."""
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return object()

    @property
    def texts(self) -> list[str]:
        """The recorded bodies, in delivery order."""
        return [entry["text"] for entry in self.sent]


class FakeContext:
    """The two context attributes the transport reads."""

    def __init__(self) -> None:
        """Create the context with a recording bot."""
        self.bot = FakeBot()
        self.error: BaseException | None = None


def make_bot(
    *,
    chat: FakeChat | None = None,
    sessions: FakeSessions | None = None,
    limiter: RateLimiter | None = None,
    settings: TelegramSettings | None = None,
) -> Any:
    """Build a transport over the real application with the injected fakes."""
    section = settings if settings is not None else telegram_settings()
    application = build_application(section)
    return TelegramBot(
        section,
        application_factory=lambda _settings: application,
        chat=chat,
        sessions=sessions,
        limiter=limiter,
    )


def handlers_of(application: Any, group: int) -> list[Any]:
    """Return the handlers registered in one PTB group."""
    return list(application.handlers.get(group, []))


def command_callback(application: Any, name: str) -> Any:
    """Return the registered callback for one command name."""
    for handler in handlers_of(application, 0):
        if isinstance(handler, CommandHandler) and name in handler.commands:
            return handler.callback
    raise AssertionError(f"no /{name} handler registered")


def update_for(application: Any, text: str, *, user_id: int = OWNER_ID) -> Update:
    """Build one real ``Update`` for a private-chat message."""
    command = text.split()[0]
    return Update.de_json(
        {
            "update_id": 11,
            "message": {
                "message_id": 43,
                "date": 1700000000,
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
                "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(command)}],
            },
        },
        application.bot,
    )


# --------------------------------------------------------------------------- #
# /chat: the answer path
# --------------------------------------------------------------------------- #


async def test_a_long_chat_answer_is_delivered_as_ordered_chunks() -> None:
    """The registered ``/chat`` callback splits Studio's answer under the limit."""
    application = make_bot(
        chat=FakeChat(), sessions=FakeSessions(), settings=small_message_settings()
    ).build()
    context = FakeContext()
    await command_callback(application, "chat")(
        update_for(application, "/chat hello"),  # type: ignore[arg-type]
        context,  # type: ignore[arg-type]
    )

    pieces = context.bot.texts
    assert len(pieces) > 1
    assert all(0 < len(piece) <= 120 for piece in pieces)
    assert all(entry["parse_mode"] is None for entry in context.bot.sent)
    assert all(entry["disable_web_page_preview"] is True for entry in context.bot.sent)
    assert " ".join(" ".join(pieces).split()) == " ".join(LONG_ANSWER.split())


async def test_a_chat_answer_is_not_split_when_it_already_fits() -> None:
    """One short answer is one message: chunking never reflows what fits."""
    application = make_bot(chat=FakeChat("Short answer."), sessions=FakeSessions()).build()
    context = FakeContext()
    await command_callback(application, "chat")(
        update_for(application, "/chat hello"),  # type: ignore[arg-type]
        context,  # type: ignore[arg-type]
    )
    assert context.bot.texts == ["Short answer."]


# --------------------------------------------------------------------------- #
# Commands: the reply path
# --------------------------------------------------------------------------- #


async def test_a_command_reply_is_chunked_by_the_registered_handler() -> None:
    """``/settings`` is longer than 120 characters, so the wiring must split it."""
    application = make_bot(settings=small_message_settings()).build()
    context = FakeContext()
    await command_callback(application, "settings")(
        update_for(application, "/settings"),  # type: ignore[arg-type]
        context,  # type: ignore[arg-type]
    )

    pieces = context.bot.texts
    assert len(pieces) > 1
    assert all(len(piece) <= 120 for piece in pieces)
    assert " ".join(" ".join(pieces).split()).startswith("Unsloth Remote Telegram settings")
    assert all(entry["parse_mode"] is None for entry in context.bot.sent)


async def test_the_transport_bucket_throttles_a_second_command_with_a_fixed_sentence() -> None:
    """A burst of one allows one reply; the next is refused without reaching Telegram."""
    limiter = RateLimiter(burst=1, per_minute=60)
    application = make_bot(limiter=limiter).build()
    start = command_callback(application, "start")
    context = FakeContext()

    await start(update_for(application, "/start"), context)  # type: ignore[arg-type]
    await start(update_for(application, "/start"), context)  # type: ignore[arg-type]

    assert len(context.bot.texts) == 2
    assert context.bot.texts[0].startswith("Unsloth Remote is connected.")
    assert context.bot.texts[1] == THROTTLED_TEXT


async def test_the_bucket_is_shared_by_every_command_of_one_transport() -> None:
    """``/start`` and ``/settings`` draw from the same per-chat bucket."""
    limiter = RateLimiter(burst=1, per_minute=60)
    application = make_bot(limiter=limiter).build()
    context = FakeContext()

    await command_callback(application, "start")(
        update_for(application, "/start"),  # type: ignore[arg-type]
        context,  # type: ignore[arg-type]
    )
    await command_callback(application, "settings")(
        update_for(application, "/settings"),  # type: ignore[arg-type]
        context,  # type: ignore[arg-type]
    )
    assert context.bot.texts[-1] == THROTTLED_TEXT


async def test_a_stranger_gets_one_refusal_and_no_studio_call() -> None:
    """The allowlist gate stays first: no chunking, no bucket, no answer."""
    chat = FakeChat()
    application = make_bot(chat=chat, sessions=FakeSessions()).build()
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await command_callback(application, "chat")(
            update_for(application, "/chat hello", user_id=OTHER_ID),  # type: ignore[arg-type]
            context,  # type: ignore[arg-type]
        )
    assert context.bot.texts == ["Not authorised."]
    assert chat.requests == []
