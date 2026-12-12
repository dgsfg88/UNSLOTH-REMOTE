"""Users, conversation sessions/messages and gateway-token metadata tests."""

from __future__ import annotations

import pytest

from unsloth_remote.ports import IdKind, MessageRecord, SessionKey
from unsloth_remote.storage import Database

pytestmark = pytest.mark.unit

OWNER = 4242
CHAT = 99


async def test_user_upsert_and_touch(database: Database) -> None:
    """The users table mirrors the allowlist and tracks first/last seen."""
    record = await database.users.upsert(OWNER, chat_id=CHAT, role="owner", now=100)
    assert record.user_id == OWNER
    assert record.role == "owner"
    assert record.first_seen_at == 100
    assert record.is_blocked is False

    await database.users.touch(OWNER, now=200, chat_id=CHAT + 1)
    refreshed = await database.users.get(OWNER)
    assert refreshed is not None
    assert refreshed.first_seen_at == 100
    assert refreshed.last_seen_at == 200
    assert refreshed.chat_id == CHAT + 1

    again = await database.users.upsert(OWNER, chat_id=CHAT, role="owner", now=300)
    assert again.first_seen_at == 100
    assert again.last_seen_at == 300


async def test_local_block_is_not_a_telegram_ban(database: Database) -> None:
    """``is_blocked`` is a local flag and can be cleared again."""
    await database.users.upsert(OWNER, chat_id=CHAT, role="owner", now=1)
    assert await database.users.set_blocked(OWNER, blocked=True, now=2) is True
    blocked = await database.users.get(OWNER)
    assert blocked is not None
    assert blocked.is_blocked is True
    assert await database.users.set_blocked(OWNER, blocked=False, now=3) is True
    cleared = await database.users.get(OWNER)
    assert cleared is not None
    assert cleared.is_blocked is False


async def test_user_role_is_validated(database: Database) -> None:
    """Only ``owner`` and ``allowlisted`` are accepted."""
    with pytest.raises(ValueError):
        await database.users.upsert(OWNER, chat_id=CHAT, role="admin", now=1)


async def test_list_users_is_ordered(database: Database) -> None:
    """``list_users`` returns rows by user id."""
    await database.users.upsert(20, chat_id=20, role="allowlisted", now=1)
    await database.users.upsert(10, chat_id=10, role="owner", now=1)
    assert [row.user_id for row in await database.users.list_users()] == [10, 20]


async def test_session_is_created_once_per_key(database: Database) -> None:
    """``ux_sessions_key`` makes ``(chat_id, thread_id)`` unique and idempotent."""
    key = SessionKey(chat_id=CHAT, thread_id=0, persona_slug="assistant")
    first = await database.sessions.get_or_create(key)
    second = await database.sessions.get_or_create(key)
    assert first.session_id == second.session_id
    assert first.state == "active"
    assert first.message_count == 0
    assert first.persona_id is None  # the slug does not exist yet


async def test_session_binds_to_a_persona(database: Database) -> None:
    """Binding resolves the slug to ``personas.persona_id``."""
    persona = await database.personas.upsert(
        slug="assistant",
        display_name="Assistant",
        system_prompt="Be brief.",
        params={"temperature": 0.1},
        enabled=True,
        is_default=True,
        now=1,
    )
    session = await database.sessions.get_or_create(
        SessionKey(chat_id=CHAT, thread_id=7, persona_slug="assistant")
    )
    assert session.persona_id == persona.persona_id
    assert session.thread_id == 7

    other = await database.sessions.get_or_create(
        SessionKey(chat_id=CHAT, thread_id=0, persona_slug="assistant")
    )
    assert await database.sessions.bind_persona(other.session_id, "assistant") is True
    rebound = await database.sessions.get(other.session_id)
    assert rebound is not None
    assert rebound.persona_id == persona.persona_id
    assert await database.sessions.set_studio_thread(other.session_id, "ur-abc")


async def test_messages_append_and_history(database: Database, clock) -> None:
    """Messages are appended in order and returned oldest-first, limited to the newest."""
    session = await database.sessions.get_or_create(
        SessionKey(chat_id=CHAT, thread_id=0, persona_slug="assistant")
    )
    for index in range(3):
        await database.sessions.append_message(
            MessageRecord(
                message_id=str(database.new_id(IdKind.MESSAGE)),
                session_id=session.session_id,
                role="user" if index % 2 == 0 else "assistant",
                content=f"message {index}",
                content_chars=len(f"message {index}"),
                artifact_ids=("art_" + "a" * 22,) if index == 2 else (),
                model_id=None,
                studio_monitor_id=None,
                tokens_in=None,
                tokens_out=None,
                telegram_message_id=None,
                created_at=clock.now(),
            )
        )
        clock.advance(1)

    history = await database.sessions.history(session.session_id, limit=10)
    assert [message.content for message in history] == [
        "message 0",
        "message 1",
        "message 2",
    ]
    assert history[-1].artifact_ids == ("art_" + "a" * 22,)

    newest = await database.sessions.history(session.session_id, limit=2)
    assert [message.content for message in newest] == ["message 1", "message 2"]

    refreshed = await database.sessions.get(session.session_id)
    assert refreshed is not None
    assert refreshed.message_count == 3
    assert await database.sessions.count_messages(session.session_id) == 3


async def test_session_reset_archives_instead_of_deleting(database: Database) -> None:
    """``reset`` archives the session and keeps its history (§4.2.7)."""
    session = await database.sessions.get_or_create(
        SessionKey(chat_id=CHAT, thread_id=0, persona_slug="assistant")
    )
    assert await database.sessions.reset(session.session_id) is True
    archived = await database.sessions.get(session.session_id)
    assert archived is not None
    assert archived.state == "archived"
    assert await database.sessions.reset(session.session_id) is False


async def test_history_retention_deletes_only_messages(database: Database, clock) -> None:
    """The Q-4.7 sweeper deletes old messages, never the session row."""
    session = await database.sessions.get_or_create(
        SessionKey(chat_id=CHAT, thread_id=0, persona_slug="assistant")
    )
    await database.sessions.append_message(
        MessageRecord(
            message_id=str(database.new_id(IdKind.MESSAGE)),
            session_id=session.session_id,
            role="user",
            content="old",
            content_chars=3,
            artifact_ids=(),
            model_id=None,
            studio_monitor_id=None,
            tokens_in=None,
            tokens_out=None,
            telegram_message_id=None,
            created_at=clock.now(),
        )
    )
    clock.advance(10)
    assert await database.sessions.delete_messages_before(cutoff=clock.epoch()) == 1
    assert await database.sessions.get(session.session_id) is not None


async def test_history_limit_must_be_positive(database: Database) -> None:
    """A non-positive limit is a programming error."""
    with pytest.raises(ValueError):
        await database.sessions.history("ses_0123456789abcdef", limit=0)


async def test_gateway_token_metadata_is_metadata_only(database: Database) -> None:
    """The token table stores an id, generation and state — never a value."""
    token_id = str(database.new_id(IdKind.TOKEN))
    record = await database.tokens.register(token_id, generation=1, source="secret_file", now=100)
    assert record.token_id == token_id
    assert record.state == "current"
    assert record.source == "secret_file"
    assert record.retired_at is None
    current = await database.tokens.current()
    assert current is not None
    assert current.token_id == token_id
    assert await database.tokens.next_generation() == 2


async def test_token_rotation_demotes_the_previous_current(database: Database) -> None:
    """A new current token makes the old one ``previous`` in the same transaction."""
    first = str(database.new_id(IdKind.TOKEN))
    second = str(database.new_id(IdKind.TOKEN))
    await database.tokens.register(first, generation=1, source="secret_file", now=1)
    await database.tokens.register(second, generation=2, source="secret_file", now=2)
    current = await database.tokens.current()
    assert current is not None
    assert current.token_id == second
    demoted = await database.tokens.get(first)
    assert demoted is not None
    assert demoted.state == "previous"

    assert await database.tokens.retire(second, now=3) is True
    retired = await database.tokens.get(second)
    assert retired is not None
    assert retired.state == "retired"
    assert retired.retired_at == 3
    assert await database.tokens.current() is None
    assert len(await database.tokens.list_all()) == 2


async def test_token_id_and_enums_are_validated(database: Database) -> None:
    """A malformed token id or an unknown state/source is refused."""
    with pytest.raises(ValueError):
        await database.tokens.register("tok_SHORT", generation=1, source="env", now=1)
    with pytest.raises(ValueError):
        await database.tokens.register(
            "tok_00000000000a", generation=1, source="env", now=1, state="active"
        )
    with pytest.raises(ValueError):
        await database.tokens.register("tok_00000000000b", generation=1, source="prompt", now=1)
