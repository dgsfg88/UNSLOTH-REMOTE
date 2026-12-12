"""``/chat``: one turn through the injected Studio chat client and session store (P3-4a).

Everything here is offline: the chat client and the session store are fakes that record
what the handler asked for, the update is a stand-in with only the attributes a handler
reads, and no credential is real. The tests cover the requirements of
``docs/tasks/P3-4a.md``: happy path, empty text, history order, no cross-chat leakage,
the five mapped Studio errors, the command's absence without its dependencies, and the
rule that neither a secret nor a message body reaches a log record.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from telegram.ext import ApplicationHandlerStop, CommandHandler
from telegram_support import (
    BOT_TOKEN,
    OTHER_ID,
    OWNER_CHAT_ID,
    OWNER_ID,
    STUDIO_KEY,
    FakeApplication,
    FakeContext,
    full_settings,
    telegram_settings,
)

from unsloth_remote.config import LoggingSettings
from unsloth_remote.errors import ALL_ERROR_CODES, MAX_USER_MESSAGE_CHARS, UnslothRemoteError
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.monitoring.logging import LoggingSetup, configure_logging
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
from unsloth_remote.telegram.bot import TelegramBot
from unsloth_remote.telegram.chat import (
    CHAT_USAGE_TEXT,
    EMPTY_ANSWER_TEXT,
    ERROR_TEXTS,
    MAX_REPLY_CHUNKS,
    ChatLimits,
    context_messages,
    make_chat_handler,
    resolve_model_id,
    split_text,
)

pytestmark = pytest.mark.unit

MODEL_ID = "unsloth/Qwen3-4B-Instruct-2507"
ANSWER_TEXT = "Four layers, one answer from the resident model."
FIXED_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

_CORR_RE = re.compile(r"corr_[0-9a-f]{16}")
_MSG_RE = re.compile(r"msg_[0-9a-f]{16}")
_SES_RE = re.compile(r"ses_[0-9a-f]{16}")

#: The five codes `docs/tasks/P3-4a.md` requires a fixed sentence for.
MAPPED_CODES = (
    "studio_unavailable",
    "studio_no_model",
    "studio_busy",
    "studio_timeout",
    "studio_auth_rejected",
)


# --------------------------------------------------------------------------- #
# Fakes: one chat port, one session port, one update
# --------------------------------------------------------------------------- #


def loaded(model_id: str = MODEL_ID, *, loaded: bool = True) -> LoadedModel:
    """Build one ``LoadedModel`` row as Studio's read returns it."""
    return LoadedModel(
        model_id=model_id,
        loaded=loaded,
        context_length=32768,
        supports_tools=None,
        is_vision=None,
    )


class FakeChat:
    """A :class:`~unsloth_remote.ports.StudioChatClient` that records and replays.

    Args:
        answer: the content of the successful :class:`ChatResult`.
        models: the rows ``loaded_models`` reports (default: one loaded model).
        errors: exceptions raised by ``complete`` in order, one per call.

    Inputs: ``complete``/``loaded_models`` calls. Outputs: ``requests``, ``origins``,
    ``model_queries``. Failure modes: only the injected ``errors``.
    """

    def __init__(
        self,
        *,
        answer: str = ANSWER_TEXT,
        models: tuple[LoadedModel, ...] | None = None,
        errors: list[BaseException] | None = None,
    ) -> None:
        self.answer = answer
        self.models = (loaded(),) if models is None else models
        self.errors = list(errors or ())
        self.requests: list[ChatRequest] = []
        self.origins: list[Origin] = []
        self.model_queries = 0

    async def complete(self, req: ChatRequest, *, origin: Origin) -> ChatResult:
        """Record the request and return the canned answer, or raise the next error."""
        self.requests.append(req)
        self.origins.append(origin)
        if self.errors:
            raise self.errors.pop(0)
        return ChatResult(
            content=self.answer,
            finish_reason="stop",
            usage=TokenUsage(prompt=4, completion=6, total=10),
            model_id=req.model_id,
            monitor_id="mon_0a1b2c3d",
            created_id="chatcmpl-0a1b2c3d4e5f",
        )

    def stream(self, req: ChatRequest, *, origin: Origin) -> AsyncIterator[ChatChunk]:
        """Streaming is P3-5; a streaming call here is a bug in the caller."""
        raise AssertionError("P3-4a never streams")

    async def cancel(self, thread_id: str) -> None:
        """Nothing to cancel in this task."""
        return None

    async def loaded_models(self) -> tuple[LoadedModel, ...]:
        """Report the injected rows (this is the only model source ``/chat`` accepts)."""
        self.model_queries += 1
        return self.models


class FakeSessions:
    """A :class:`~unsloth_remote.ports.SessionStore` over dictionaries.

    Args:
        fail_roles: roles whose ``append_message`` raises ``write_error`` (a storage
            failure on the assistant turn, for example).

    Inputs: the port calls. Outputs: ``asked_keys``, ``appended``, ``sessions``.
    Failure modes: only an injected ``write_error``.
    """

    def __init__(self, *, fail_roles: frozenset[str] = frozenset()) -> None:
        self.fail_roles = fail_roles
        self.write_error: UnslothRemoteError = UnslothRemoteError(
            "storage_unavailable", message="database is locked"
        )
        self.asked_keys: list[SessionKey] = []
        self.appended: list[MessageRecord] = []
        self.rows: dict[str, list[MessageRecord]] = {}
        self.sessions: dict[SessionKey, SessionRecord] = {}
        self.bound: list[tuple[str, str]] = []
        self.resets = 0

    async def get_or_create(self, key: SessionKey) -> SessionRecord:
        """Return the row for ``key``, creating it on first use."""
        self.asked_keys.append(key)
        if key not in self.sessions:
            session_id = f"ses_{len(self.sessions) + 1:016x}"
            self.sessions[key] = SessionRecord(
                session_id=session_id,
                chat_id=key.chat_id,
                thread_id=key.thread_id,
                persona_id=None,
                studio_thread_id=None,
                state="active",
                message_count=0,
                created_at=FIXED_NOW,
                last_used_at=FIXED_NOW,
            )
        return self.sessions[key]

    async def bind_persona(self, session_id: str, persona_slug: str) -> None:
        """Record a persona binding (unused by ``/chat``)."""
        self.bound.append((session_id, persona_slug))

    async def append_message(self, msg: MessageRecord) -> None:
        """Append one message, unless the injected role filter rejects it."""
        if msg.role in self.fail_roles:
            raise self.write_error
        self.appended.append(msg)
        self.rows.setdefault(msg.session_id, []).append(msg)

    async def history(self, session_id: str, limit: int) -> tuple[MessageRecord, ...]:
        """Return the newest ``limit`` rows, oldest first (the store's contract)."""
        assert limit > 0
        return tuple(self.rows.get(session_id, [])[-limit:])

    async def reset(self, session_id: str) -> None:
        """Record one reset (unused by ``/chat``)."""
        self.resets += 1


class _User:
    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.is_bot = False


class _Chat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.type = "private"


class _Message:
    def __init__(self, text: str | None, message_id: int, thread_id: int | None) -> None:
        self.text = text
        self.message_id = message_id
        if thread_id is not None:
            self.message_thread_id = thread_id


class ChatUpdate:
    """An update with the attributes ``/chat`` reads, and nothing else."""

    def __init__(
        self,
        text: str | None,
        *,
        user_id: int = OWNER_ID,
        chat_id: int | None = OWNER_CHAT_ID,
        update_id: int = 1,
        message_id: int = 11,
        thread_id: int | None = None,
    ) -> None:
        self.update_id = update_id
        self.effective_user = _User(user_id)
        self.effective_chat = None if chat_id is None else _Chat(chat_id)
        self.effective_message = _Message(text, message_id, thread_id)


def make_handler(
    chat: FakeChat,
    sessions: FakeSessions,
    *,
    limits: ChatLimits | None = None,
    reply_chars: int = 4000,
) -> Any:
    """Build the handler with a deterministic id generator and frozen clock."""
    return make_chat_handler(
        chat,
        sessions,
        ids=SequenceIdGenerator(),
        now=lambda: FIXED_NOW,
        limits=limits,
        reply_chars=reply_chars,
    )


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #


async def test_one_turn_is_stored_and_answered() -> None:
    """User turn stored, one request, assistant turn stored, the answer delivered."""
    chat, sessions = FakeChat(), FakeSessions()
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat what are you working on?"), context)

    assert sessions.asked_keys == [
        SessionKey(chat_id=OWNER_CHAT_ID, thread_id=0, persona_slug="assistant")
    ]
    assert [record.role for record in sessions.appended] == ["user", "assistant"]
    user, assistant = sessions.appended
    assert user.content == "what are you working on?"
    assert user.content_chars == len(user.content)
    assert user.artifact_ids == ()
    assert user.telegram_message_id == 11
    assert _MSG_RE.fullmatch(user.message_id) is not None
    assert assistant.content == ANSWER_TEXT
    assert assistant.model_id == MODEL_ID
    assert assistant.studio_monitor_id == "mon_0a1b2c3d"
    assert (assistant.tokens_in, assistant.tokens_out) == (4, 6)
    assert assistant.created_at == FIXED_NOW

    [request] = chat.requests
    assert request.model_id == MODEL_ID
    assert request.mcp_enabled is False
    assert request.stream is False
    assert [(message.role, message.content) for message in request.messages] == [
        ("user", user.content)
    ]

    [origin] = chat.origins
    assert origin.module == "telegram"
    assert _CORR_RE.fullmatch(origin.corr_id) is not None
    assert origin.chat_id == OWNER_CHAT_ID
    assert origin.update_id == 1
    assert origin.received_at == FIXED_NOW

    assert context.bot.texts == [ANSWER_TEXT]
    assert context.bot.sent[0]["parse_mode"] is None
    assert context.bot.sent[0]["disable_web_page_preview"] is True


async def test_multiline_text_is_kept_verbatim_after_the_command() -> None:
    """Only the command token is removed: newlines and indentation survive."""
    chat, sessions = FakeChat(), FakeSessions()
    await make_handler(chat, sessions)(
        ChatUpdate("/chat first line\nsecond line\n  indented"), FakeContext()
    )
    [request] = chat.requests
    assert request.messages[0].content == "first line\nsecond line\n  indented"


async def test_a_topic_chat_is_a_different_session() -> None:
    """``message_thread_id`` is part of the session key (``0`` means no topic)."""
    chat, sessions = FakeChat(), FakeSessions()
    handler = make_handler(chat, sessions)
    await handler(ChatUpdate("/chat in the topic", thread_id=7), FakeContext())
    await handler(ChatUpdate("/chat in the main chat"), FakeContext())
    assert [key.thread_id for key in sessions.asked_keys] == [7, 0]
    assert len(sessions.sessions) == 2


# --------------------------------------------------------------------------- #
# Empty text
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", ["/chat", "/chat   ", "/chat\n\n", ""])
async def test_empty_text_gets_the_usage_hint_and_touches_no_backend(text: str) -> None:
    """No command argument means no session, no Studio call, no stored row."""
    chat, sessions = FakeChat(), FakeSessions()
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate(text), context)
    assert context.bot.texts == [CHAT_USAGE_TEXT]
    assert chat.requests == []
    assert chat.model_queries == 0
    assert sessions.asked_keys == []
    assert sessions.appended == []


async def test_an_update_without_a_chat_is_not_answered() -> None:
    """There is nowhere to reply, and nothing must raise."""
    chat, sessions = FakeChat(), FakeSessions()
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat hello", chat_id=None), context)
    assert context.bot.sent == []
    assert chat.requests == []


# --------------------------------------------------------------------------- #
# History: order, bounds, isolation, no attachment replay
# --------------------------------------------------------------------------- #


async def test_the_second_turn_carries_the_first_turn_in_order() -> None:
    """The request context is user, assistant, user — oldest first."""
    chat, sessions = FakeChat(), FakeSessions()
    handler = make_handler(chat, sessions)
    await handler(ChatUpdate("/chat first", update_id=1), FakeContext())
    await handler(ChatUpdate("/chat second", update_id=2), FakeContext())

    first, second = chat.requests
    assert [(message.role, message.content) for message in first.messages] == [("user", "first")]
    assert [(message.role, message.content) for message in second.messages] == [
        ("user", "first"),
        ("assistant", ANSWER_TEXT),
        ("user", "second"),
    ]
    # One session: the same chat and topic reuse the row.
    assert sessions.asked_keys[0] == sessions.asked_keys[1]
    assert len(sessions.sessions) == 1


async def test_history_never_crosses_into_another_chat() -> None:
    """Two chats are two sessions; neither context contains the other's text."""
    chat, sessions = FakeChat(), FakeSessions()
    handler = make_handler(chat, sessions)
    await handler(ChatUpdate("/chat private-a", chat_id=OWNER_CHAT_ID), FakeContext())
    await handler(ChatUpdate("/chat private-b", chat_id=OWNER_CHAT_ID + 1), FakeContext())

    assert len(sessions.sessions) == 2
    _, second = chat.requests
    contents = [message.content for message in second.messages]
    assert contents == ["private-b"]
    assert all("private-a" not in content for content in contents)


async def test_attachment_references_are_never_replayed() -> None:
    """A stored ``artifact_ids`` tuple is not copied into the chat context."""
    chat, sessions = FakeChat(), FakeSessions()
    key = SessionKey(chat_id=OWNER_CHAT_ID, thread_id=0, persona_slug="assistant")
    session = await sessions.get_or_create(key)
    await sessions.append_message(
        MessageRecord(
            message_id="msg_00000000000000ff",
            session_id=session.session_id,
            role="user",
            content="earlier turn with a file",
            content_chars=24,
            artifact_ids=("art_AAAAAAAAAAAAAAAAAAAAAA",),
            model_id=None,
            studio_monitor_id=None,
            tokens_in=None,
            tokens_out=None,
            telegram_message_id=None,
            created_at=FIXED_NOW,
        )
    )
    await make_handler(chat, sessions)(ChatUpdate("/chat follow-up"), FakeContext())
    [request] = chat.requests
    assert [message.content for message in request.messages] == [
        "earlier turn with a file",
        "follow-up",
    ]
    assert all(message.artifact_ids == () for message in request.messages)


async def test_the_context_is_bounded_by_message_count() -> None:
    """Only the newest ``history_messages`` turns (plus the new one) are sent."""
    chat, sessions = FakeChat(), FakeSessions()
    key = SessionKey(chat_id=OWNER_CHAT_ID, thread_id=0, persona_slug="assistant")
    session = await sessions.get_or_create(key)
    for index in range(50):
        await sessions.append_message(
            MessageRecord(
                message_id=f"msg_{index:016x}",
                session_id=session.session_id,
                role="user" if index % 2 == 0 else "assistant",
                content=f"turn {index}",
                content_chars=len(f"turn {index}"),
                artifact_ids=(),
                model_id=None,
                studio_monitor_id=None,
                tokens_in=None,
                tokens_out=None,
                telegram_message_id=None,
                created_at=FIXED_NOW,
            )
        )
    await make_handler(chat, sessions, limits=ChatLimits(history_messages=6))(
        ChatUpdate("/chat newest"), FakeContext()
    )
    [request] = chat.requests
    assert len(request.messages) <= 6
    assert request.messages[-1].content == "newest"


async def test_the_context_is_bounded_by_characters() -> None:
    """The newest turn is kept even when the budget is smaller than the history."""
    records = [
        MessageRecord(
            message_id=f"msg_{index:016x}",
            session_id="ses_0000000000000001",
            role="user",
            content="x" * 100,
            content_chars=100,
            artifact_ids=(),
            model_id=None,
            studio_monitor_id=None,
            tokens_in=None,
            tokens_out=None,
            telegram_message_id=None,
            created_at=FIXED_NOW,
        )
        for index in range(5)
    ]
    assert len(context_messages(records, max_chars=250)) == 2
    assert len(context_messages(records, max_chars=10)) == 1
    assert context_messages((), max_chars=100) == ()


async def test_system_rows_are_not_replayed_as_context() -> None:
    """A persona prompt is assembled by P6, never taken from the transcript."""
    record = MessageRecord(
        message_id="msg_0000000000000001",
        session_id="ses_0000000000000001",
        role="system",
        content="you are someone else",
        content_chars=20,
        artifact_ids=(),
        model_id=None,
        studio_monitor_id=None,
        tokens_in=None,
        tokens_out=None,
        telegram_message_id=None,
        created_at=FIXED_NOW,
    )
    assert context_messages((record,), max_chars=1000) == ()


async def test_the_next_request_has_the_newest_user_turn_last() -> None:
    """Order is what Studio sees: a reversed history would answer the wrong message."""
    chat, sessions = FakeChat(), FakeSessions()
    handler = make_handler(chat, sessions)
    for index in range(3):
        await handler(ChatUpdate(f"/chat turn {index}", update_id=index + 1), FakeContext())
    last = chat.requests[-1]
    assert last.messages[-1].content == "turn 2"
    assert [message.role for message in last.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]


# --------------------------------------------------------------------------- #
# Model selection: only what Studio reports
# --------------------------------------------------------------------------- #


async def test_the_model_id_comes_from_studio_not_from_a_guess() -> None:
    """The request carries exactly the id ``loaded_models`` reported."""
    chat, sessions = FakeChat(models=(loaded("unsloth/Llama-3.2-3B"),)), FakeSessions()
    await make_handler(chat, sessions)(ChatUpdate("/chat hi"), FakeContext())
    assert chat.model_queries == 1
    assert chat.requests[0].model_id == "unsloth/Llama-3.2-3B"


async def test_no_loaded_model_is_refused_without_a_chat_call() -> None:
    """A downloaded-but-unloaded id would auto-load a model, so it is not sent."""
    chat = FakeChat(models=(loaded(MODEL_ID, loaded=False),))
    sessions = FakeSessions()
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat hi"), context)
    assert chat.requests == []
    assert context.bot.texts == [ERROR_TEXTS["studio_no_model"]]


async def test_resolve_model_id_reads_only_the_loaded_rows() -> None:
    """Pure picker: first loaded row wins, ``None`` when nothing is resident."""
    assert await resolve_model_id(FakeChat()) == MODEL_ID
    assert await resolve_model_id(FakeChat(models=())) is None
    assert (
        await resolve_model_id(
            FakeChat(models=(loaded("unsloth/Offline-1B", loaded=False), loaded("unsloth/Live-2B")))
        )
        == "unsloth/Live-2B"
    )


# --------------------------------------------------------------------------- #
# Errors: fixed sentences, no exception text
# --------------------------------------------------------------------------- #


def test_every_error_sentence_is_a_fixed_code_bound_string() -> None:
    """Each key is a real §4.4.2 code and each sentence is short and value-free."""
    assert set(ERROR_TEXTS) <= set(ALL_ERROR_CODES)
    for code, text in ERROR_TEXTS.items():
        assert len(text) <= MAX_USER_MESSAGE_CHARS, code
        assert "{" not in text and "}" not in text, code
        assert text.endswith("."), code


@pytest.mark.parametrize("code", MAPPED_CODES)
async def test_each_mapped_studio_error_gets_its_fixed_sentence(code: str) -> None:
    """The reply is the table value; the assistant turn is not stored."""
    chat = FakeChat(errors=[UnslothRemoteError(code, message="upstream detail")])
    sessions = FakeSessions()
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat hi"), context)

    assert context.bot.texts == [ERROR_TEXTS[code]]
    assert [record.role for record in sessions.appended] == ["user"]
    for text in context.bot.texts:
        assert "upstream detail" not in text
        assert "UnslothRemoteError" not in text


async def test_a_storage_failure_on_the_user_turn_gets_a_fixed_sentence() -> None:
    """A locked database is answered in plain words, not with SQL or a traceback."""
    chat, sessions = FakeChat(), FakeSessions(fail_roles=frozenset({"user"}))
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat hi"), context)
    assert context.bot.texts == [ERROR_TEXTS["storage_unavailable"]]
    assert chat.requests == []


async def test_an_unmapped_code_is_left_to_the_transport_error_handler() -> None:
    """No sentence is invented for a code this handler does not map."""
    error = UnslothRemoteError("internal", message="shape drift")
    chat, sessions = FakeChat(errors=[error]), FakeSessions()
    context = FakeContext()
    with pytest.raises(UnslothRemoteError):
        await make_handler(chat, sessions)(ChatUpdate("/chat hi"), context)
    assert context.bot.sent == []


async def test_a_failure_to_store_the_answer_still_delivers_it() -> None:
    """The answer exists; a failed write is logged, never swallowed with the reply."""
    chat, sessions = FakeChat(), FakeSessions(fail_roles=frozenset({"assistant"}))
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat hi"), context)
    assert context.bot.texts == [ANSWER_TEXT]
    assert [record.role for record in sessions.appended] == ["user"]


async def test_an_empty_answer_gets_the_fixed_notice() -> None:
    """``message.content: null`` is a valid empty answer (``STUDIO_API`` §4.2)."""
    chat, sessions = FakeChat(answer=""), FakeSessions()
    context = FakeContext()
    await make_handler(chat, sessions)(ChatUpdate("/chat hi"), context)
    assert context.bot.texts == [EMPTY_ANSWER_TEXT]


# --------------------------------------------------------------------------- #
# Delivery: plain text, split under the ceiling
# --------------------------------------------------------------------------- #


async def test_a_long_answer_is_split_under_the_limit() -> None:
    """Every delivered piece fits, and no word of the answer is lost."""
    paragraphs = [f"Paragraph {index}. " + ("word " * 400).strip() for index in range(4)]
    answer = "\n\n".join(paragraphs)
    chat = FakeChat(answer=answer)
    context = FakeContext()
    await make_handler(chat, FakeSessions(), reply_chars=2000)(ChatUpdate("/chat hi"), context)

    pieces = context.bot.texts
    assert len(pieces) > 1
    assert all(len(piece) <= 2000 for piece in pieces)
    assert all(entry["parse_mode"] is None for entry in context.bot.sent)
    assert " ".join(" ".join(pieces).split()) == " ".join(answer.split())


async def test_an_enormous_answer_is_bounded_by_the_chunk_cap() -> None:
    """One answer cannot become hundreds of Bot API calls (P3-5 owns the real policy)."""
    chat = FakeChat(answer="a" * 200_000)
    context = FakeContext()
    await make_handler(chat, FakeSessions(), reply_chars=1000)(ChatUpdate("/chat hi"), context)
    assert len(context.bot.texts) <= MAX_REPLY_CHUNKS
    assert context.bot.texts[-1].endswith("(truncated)")


def test_split_text_prefers_paragraph_boundaries() -> None:
    """A cut lands on ``\\n\\n`` before it lands inside a line."""
    text = "first paragraph " * 10 + "\n\n" + "second paragraph " * 10
    pieces = split_text(text, 200)
    assert pieces[0] == ("first paragraph " * 10).strip()
    assert all(len(piece) <= 200 for piece in pieces)
    assert " ".join(" ".join(pieces).split()) == " ".join(text.split())


def test_split_text_hard_cuts_an_unbroken_token() -> None:
    """A single 9000-character token still progresses and stays within the limit."""
    pieces = split_text("x" * 9000, 4000)
    assert [len(piece) for piece in pieces] == [4000, 4000, 1000]
    assert "".join(pieces) == "x" * 9000


def test_split_text_edge_cases() -> None:
    """Empty text yields nothing; a short text is one piece; a bad limit is refused."""
    assert split_text("", 4000) == ()
    assert split_text("short", 4000) == ("short",)
    with pytest.raises(ValueError):
        split_text("text", 0)


# --------------------------------------------------------------------------- #
# Wiring: the command exists only when both ports do
# --------------------------------------------------------------------------- #


def make_bot(**kwargs: Any) -> TelegramBot:
    """Build a transport over a fake application, with optional injected ports."""
    return TelegramBot(
        telegram_settings(),
        application_factory=lambda _settings: FakeApplication(),
        shutdown_grace_s=0.5,
        **kwargs,
    )


def registered_commands(bot: TelegramBot) -> dict[str, Any]:
    """Map each registered command name to its callback."""
    return {
        next(iter(handler.commands)): handler.callback
        for handler, _group in bot.build().handlers
        if isinstance(handler, CommandHandler)
    }


def test_chat_is_absent_without_both_ports() -> None:
    """No fake: a missing chat client or session store means no command at all."""
    assert "chat" not in make_bot().commands
    assert "chat" not in make_bot(chat=FakeChat()).commands
    assert "chat" not in make_bot(sessions=FakeSessions()).commands
    for bot in (make_bot(), make_bot(chat=FakeChat()), make_bot(sessions=FakeSessions())):
        assert "/chat - " not in bot.commands.help_text()


def test_chat_is_registered_and_advertised_when_both_ports_exist() -> None:
    """The registry, ``/help`` and the handlers all agree that ``/chat`` exists."""
    bot = make_bot(chat=FakeChat(), sessions=FakeSessions())
    assert [spec.name for spec in bot.commands.available] == [
        "start",
        "help",
        "status",
        "settings",
        "chat",
    ]
    assert "/chat - " in bot.commands.help_text()
    assert "chat" in registered_commands(bot)
    # The gate keeps group -1 and is still the only handler there (P3-4a requirement 5).
    groups = [group for _handler, group in bot.build().handlers]
    assert groups.count(-1) == 1
    assert groups[0] == -1


def test_the_chat_wiring_refuses_an_unusable_persona_or_reply_size() -> None:
    """A wiring mistake fails at build time, never in front of the user."""
    with pytest.raises(ValueError):
        make_chat_handler(FakeChat(), FakeSessions(), ids=SequenceIdGenerator(), persona_slug="")
    with pytest.raises(ValueError):
        make_chat_handler(FakeChat(), FakeSessions(), ids=SequenceIdGenerator(), reply_chars=5000)
    with pytest.raises(ValueError):
        ChatLimits(history_messages=0)
    with pytest.raises(ValueError):
        ChatLimits(history_chars=100, prompt_chars=200)


async def test_the_registered_chat_refuses_a_stranger_before_any_backend_call() -> None:
    """The per-command allowlist re-check runs before the handler logic (§4.1)."""
    chat, sessions = FakeChat(), FakeSessions()
    bot = make_bot(chat=chat, sessions=sessions)
    callback = registered_commands(bot)["chat"]
    context = FakeContext()
    with pytest.raises(ApplicationHandlerStop):
        await callback(ChatUpdate("/chat hello", user_id=OTHER_ID, chat_id=OTHER_ID), context)
    assert chat.requests == []
    assert sessions.asked_keys == []


# --------------------------------------------------------------------------- #
# Logging: codes and ids, never a body or a secret
# --------------------------------------------------------------------------- #


@pytest.fixture
def capture() -> Iterator[Callable[[], StringIO]]:
    """Install the real logging pipeline at DEBUG over a captured stream, then close it."""
    setups: list[LoggingSetup] = []

    def _configure() -> StringIO:
        stream = StringIO()
        settings = full_settings().model_copy(
            update={
                "logging": LoggingSettings(level="DEBUG", file=Path("logs/app.jsonl"), console=True)
            }
        )
        setups.append(configure_logging(settings, console_stream=stream, file_output=False))
        return stream

    yield _configure
    for setup in setups:
        setup.close()


def records(stream: StringIO) -> list[dict[str, Any]]:
    """Parse the captured JSON lines."""
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


async def test_a_failure_logs_the_code_and_corr_id_only(
    capture: Callable[[], StringIO],
) -> None:
    """The exception may quote a token and a body; neither may reach a record or a reply."""
    stream = capture()
    leaked = f"{BOT_TOKEN} upstream body: {ANSWER_TEXT}"
    chat = FakeChat(errors=[UnslothRemoteError("studio_unavailable", message=leaked)])
    context = FakeContext()
    await make_handler(chat, FakeSessions())(ChatUpdate("/chat hi"), context)

    raw = stream.getvalue()
    assert BOT_TOKEN not in raw
    assert STUDIO_KEY not in raw
    assert ANSWER_TEXT not in raw

    [record] = [item for item in records(stream) if item.get("event") == "telegram.chat_failed"]
    assert record["level"] == "WARNING"
    assert record["error_code"] == "studio_unavailable"
    assert _CORR_RE.fullmatch(record["corr_id"]) is not None
    assert "exception" not in record
    for body_field in ("text", "message_text", "content", "body", "prompt", "message"):
        assert body_field not in record

    assert context.bot.texts == [ERROR_TEXTS["studio_unavailable"]]


async def test_a_successful_turn_logs_counts_not_content(capture: Callable[[], StringIO]) -> None:
    """The DEBUG turn record carries sizes and ids only; the answer text never appears."""
    stream = capture()
    chat = FakeChat(answer="the secret plan is forty-two")
    sessions = FakeSessions()
    await make_handler(chat, sessions)(ChatUpdate("/chat what is the plan?"), FakeContext())

    raw = stream.getvalue()
    assert "the secret plan is forty-two" not in raw
    assert "what is the plan?" not in raw

    [record] = [item for item in records(stream) if item.get("event") == "telegram.chat_turn"]
    assert record["level"] == "DEBUG"
    assert record["content_chars"] == len("the secret plan is forty-two")
    assert record["context_messages"] == 1
    assert record["usage_total"] == 10
    assert _SES_RE.fullmatch(record["session_id"]) is not None
    assert _CORR_RE.fullmatch(record["corr_id"]) is not None
