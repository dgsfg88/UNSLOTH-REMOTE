"""Question state-machine tests (§3.10): first answer wins, resume, expiry, retention."""

from __future__ import annotations

import pytest

from unsloth_remote.storage import Database

pytestmark = pytest.mark.unit

OWNER = 4242


async def _ask(database: Database, clock, **overrides):
    """Create a question with frozen defaults plus any override."""
    fields = {
        "question": "Which dataset should I use?",
        "options": ("small", "full"),
        "allow_free_text": True,
        "owner_chat_id": OWNER,
        "card_sha256": "c" * 64,
        "card_chars": 180,
        "now": clock.epoch(),
        "ttl_s": 900,
    }
    fields.update(overrides)
    return await database.questions.create(**fields)  # type: ignore[arg-type]


async def test_create_stores_the_question_and_options(database: Database, clock) -> None:
    """The question text is stored verbatim so a resume is byte-identical."""
    record = await _ask(database, clock)
    assert record.state == "pending"
    assert record.question == "Which dataset should I use?"
    assert record.question_chars == len("Which dataset should I use?")
    assert record.question_sha256 is not None
    assert record.options_json == '["small","full"]'
    assert record.allow_free_text is True
    assert record.delivery_count == 0
    assert record.expires_at == clock.epoch() + 900
    assert record.card_state == "sent"


async def test_free_text_question_has_no_options(database: Database, clock) -> None:
    """``options_json`` is NULL for a free-text-only question."""
    record = await _ask(database, clock, options=None, allow_free_text=True)
    assert record.options_json is None


async def test_first_answer_wins(database: Database, clock) -> None:
    """A later answer from a stale card is discarded (§3.10)."""
    record = await _ask(database, clock)

    first = await database.questions.answer(
        record.question_id,
        text=None,
        choice_index=1,
        choice_text="full",
        decided_by=OWNER,
        now=clock.epoch(),
    )
    second = await database.questions.answer(
        record.question_id,
        text="something else",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER,
        now=clock.epoch() + 1,
    )

    assert first.applied is True
    assert second.applied is False
    assert second.previous_state == "answered"
    stored = await database.questions.get_row(record.question_id)
    assert stored is not None
    assert stored.state == "answered"
    assert stored.answer_choice_index == 1
    assert stored.answer_choice_text == "full"
    assert stored.answer_text is None
    assert stored.answered_at == clock.epoch()
    assert stored.terminal_at == clock.epoch()
    assert stored.decided_by == OWNER


async def test_free_text_answer_is_stored(database: Database, clock) -> None:
    """A free-text answer is stored as given (already sanitised by the caller)."""
    record = await _ask(database, clock)
    outcome = await database.questions.answer(
        record.question_id,
        text="use the small split",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER,
        now=clock.epoch(),
    )
    assert outcome.applied is True
    assert outcome.record is not None
    assert outcome.record.answer_text == "use the small split"


async def test_answer_is_capped(database: Database, clock) -> None:
    """An answer over 4000 characters is refused before the write (M-10)."""
    record = await _ask(database, clock)
    with pytest.raises(ValueError):
        await database.questions.answer(
            record.question_id,
            text="x" * 4001,
            choice_index=None,
            choice_text=None,
            decided_by=OWNER,
            now=clock.epoch(),
        )


async def test_answer_requires_content_and_actor(database: Database, clock) -> None:
    """An empty answer or a missing owner id is a programming error."""
    record = await _ask(database, clock)
    with pytest.raises(ValueError):
        await database.questions.answer(
            record.question_id,
            text=None,
            choice_index=None,
            choice_text=None,
            decided_by=OWNER,
            now=clock.epoch(),
        )
    with pytest.raises(ValueError):
        await database.questions.answer(
            record.question_id,
            text="ok",
            choice_index=None,
            choice_text=None,
            decided_by=0,
            now=clock.epoch(),
        )
    with pytest.raises(ValueError):
        await database.questions.answer(
            record.question_id,
            text=None,
            choice_index=-1,
            choice_text="bad",
            decided_by=OWNER,
            now=clock.epoch(),
        )


async def test_answer_after_expiry_is_discarded(database: Database, clock) -> None:
    """The guard requires an unexpired pending row; the lazy expiry runs first."""
    record = await _ask(database, clock, ttl_s=10)
    clock.advance(11)
    outcome = await database.questions.answer(
        record.question_id,
        text="too late",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER,
        now=clock.epoch(),
    )
    assert outcome.applied is False
    assert outcome.record is not None
    assert outcome.record.state == "expired"
    assert outcome.record.answer_text is None
    assert outcome.record.expired_reason == "timeout"


async def test_expire_due_and_undeliverable(database: Database, clock) -> None:
    """Timeout and undeliverable use the frozen reasons and terminal timestamps."""
    timed = await _ask(database, clock, ttl_s=30)
    card_failed = await _ask(database, clock, question="second?", ttl_s=900, card_state="failed")
    clock.advance(31)

    assert await database.questions.expire_due(now=clock.epoch()) == 1
    assert await database.questions.fail_unsent_cards(now=clock.epoch()) == 1

    first = await database.questions.get_row(timed.question_id)
    second = await database.questions.get_row(card_failed.question_id)
    assert first is not None and second is not None
    assert first.state == "expired"
    assert first.expired_reason == "timeout"
    assert first.terminal_at == timed.expires_at
    assert second.state == "expired"
    assert second.expired_reason == "undeliverable"
    assert second.terminal_at == clock.epoch()


async def test_resume_returns_the_answer_inside_the_window(database: Database, clock) -> None:
    """``ask_user(question_id=…)`` reports the stored answer inside the window."""
    record = await _ask(database, clock)
    await database.questions.answer(
        record.question_id,
        text="small",
        choice_index=0,
        choice_text="small",
        decided_by=OWNER,
        now=clock.epoch(),
    )
    inside = await database.questions.get(
        record.question_id, now=clock.epoch() + 10, replay_window_s=300
    )
    assert inside is not None
    assert inside.state == "answered"
    assert inside.answer_text == "small"

    outside = await database.questions.get(
        record.question_id, now=clock.epoch() + 301, replay_window_s=300
    )
    assert outside is None


async def test_pending_question_blocks_again(database: Database, clock) -> None:
    """A pending question is resolvable while unexpired; after that it reports expired."""
    record = await _ask(database, clock, ttl_s=60)
    inside = await database.questions.get(record.question_id, now=clock.epoch(), replay_window_s=0)
    assert inside is not None
    assert inside.state == "pending"

    # Lazy expiry on read: just past the deadline it answers "expired" inside the
    # window, never "pending" and never a silent "unknown" (H-1).
    just_expired = await database.questions.get(
        record.question_id, now=clock.epoch() + 61, replay_window_s=300
    )
    assert just_expired is not None
    assert just_expired.state == "expired"

    outside = await database.questions.get(
        record.question_id, now=clock.epoch() + 61 + 301, replay_window_s=300
    )
    assert outside is None


async def test_revocation_expires_pending_questions(database: Database, clock) -> None:
    """H-3 revocation applies to questions too."""
    await _ask(database, clock)
    assert await database.questions.expire_pending(now=clock.epoch(), reason="token_rotated") == 1
    assert await database.questions.count_pending() == 0


async def test_delivery_marking_and_card_attach(database: Database, clock) -> None:
    """Delivery is marked once, counted every time; the card id is written once."""
    record = await _ask(database, clock)
    assert await database.questions.attach_card(record.question_id, telegram_message_id=55)
    assert not await database.questions.attach_card(record.question_id, telegram_message_id=66)
    first = await database.questions.mark_delivered(record.question_id, now=clock.epoch())
    again = await database.questions.mark_delivered(record.question_id, now=clock.epoch() + 1)
    assert first.first is True
    assert again.first is False
    stored = await database.questions.get_row(record.question_id)
    assert stored is not None
    assert stored.telegram_message_id == 55
    assert stored.delivered_at == clock.epoch()
    assert stored.delivery_count == 2


async def test_close_due_hides_the_answer(database: Database, clock) -> None:
    """Retention closes answered questions; a closed row discloses no answer (H-1)."""
    record = await _ask(database, clock)
    await database.questions.answer(
        record.question_id,
        text="yes",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER,
        now=clock.epoch(),
    )
    assert await database.questions.close_due(now=clock.epoch() + 10, retention_s=86400) == 0
    assert await database.questions.close_due(now=clock.epoch() + 86401, retention_s=86400) == 1
    stored = await database.questions.get_row(record.question_id)
    assert stored is not None
    assert stored.state == "closed"
    assert (
        await database.questions.get(
            record.question_id, now=clock.epoch() + 86401, replay_window_s=3600
        )
        is None
    )


async def test_list_pending_and_counts(database: Database, clock) -> None:
    """Pending listing and the card-cap counter see only real rows."""
    first = await _ask(database, clock)
    second = await _ask(database, clock, question="second?")
    pending = await database.questions.list_pending(now=clock.epoch())
    assert [record.question_id for record in pending] == [first.question_id, second.question_id]
    assert await database.questions.count_pending() == 2
    assert await database.questions.count_created_since(0) == 2
    assert await database.questions.count_created_since(clock.epoch() + 1) == 0


async def test_caller_supplied_question_id_is_validated(database: Database, clock) -> None:
    """A malformed id is rejected before any write."""
    with pytest.raises(ValueError):
        await _ask(database, clock, question_id="qst_short")
    record = await _ask(database, clock, question_id="qst_0123456789abcdef")
    assert record.question_id == "qst_0123456789abcdef"
