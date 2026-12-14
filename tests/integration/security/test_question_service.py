"""The storage-backed question state machine against a real SQLite file (P7-2, §3.10).

Same shape as the approval suite: real repositories, real latch, real temporary database,
fake card transport. These tests prove first-answer-wins, the option/short-answer shape,
expiry and resume inside the one window, restart durability, revocation, and that no
question text, answer text or token reaches the audit or the logs.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from approval_support import (
    BODY_MARKER,
    OWNER_CHAT_ID,
    OWNER_USER_ID,
    REPLAY_WINDOW_S,
    START,
    FakeCardSender,
    Harness,
    build_settings,
    open_database,
    question_draft,
)

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import DeliveryStatus, QuestionPort, QuestionRequest
from unsloth_remote.security import (
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_REJECTED,
    QUESTION_REQUESTED,
    QuestionService,
    QuestionText,
)

pytestmark = pytest.mark.integration

LOG_NAME = "unsloth_remote.security"


def past(harness: Harness) -> float:
    """A monotonic deadline that has already passed (the ``pending`` case)."""
    return harness.clock.monotonic() - 0.001


async def events_of(harness: Harness) -> list[str]:
    """The audit event names written so far, in order."""
    return [str(row.event) for row in await harness.audit_rows()]


# --------------------------------------------------------------------------- #
# Present and answer
# --------------------------------------------------------------------------- #


async def test_open_persists_a_pending_question_and_sends_one_card(harness: Harness) -> None:
    draft = question_draft()

    opened = await harness.questions.open(draft)

    assert opened.record.state == "pending"
    assert opened.record.owner_chat_id == OWNER_CHAT_ID
    assert opened.record.card_sha256 == draft.card_sha256
    assert opened.record.options_json is not None
    assert opened.record.telegram_message_id is not None
    assert opened.card.ok is True
    assert harness.cards.sent_ids == (draft.question_id,)

    rows = await harness.audit_rows()
    assert [row.event for row in rows] == [QUESTION_REQUESTED]
    assert rows[0].question_id == draft.question_id
    assert rows[0].sha256 == draft.card_sha256


async def test_free_text_answer_wakes_a_blocked_wait(harness: Harness) -> None:
    draft = question_draft(options=None, allow_free_text=True)
    await harness.questions.open(draft)

    waiter = asyncio.create_task(harness.questions.wait(draft.question_id, harness.deadline(30)))
    await asyncio.sleep(0)
    answered = await harness.questions.answer(
        draft.question_id,
        text="use train-b",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER_USER_ID,
    )
    resolved = await asyncio.wait_for(waiter, timeout=5)

    assert answered is not None and answered.delivery is DeliveryStatus.first
    assert resolved is not None
    assert resolved.text == "use train-b"
    assert resolved.choice_index is None
    assert resolved.delivery is DeliveryStatus.first

    again = await harness.questions.wait(draft.question_id, past(harness))
    assert again is not None
    assert again.text == "use train-b"
    assert again.delivery is DeliveryStatus.repeat

    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.state == "answered"
    assert stored.decided_by == OWNER_USER_ID
    assert stored.delivery_count == 2
    assert QUESTION_ANSWERED in await events_of(harness)


async def test_option_answer_keeps_the_text_the_owner_saw(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    answered = await harness.questions.answer(
        draft.question_id,
        text=None,
        choice_index=1,
        choice_text="train-b",
        decided_by=OWNER_USER_ID,
    )

    assert answered is not None
    assert answered.text == ""  # a bare option tap carries no free text
    assert answered.choice_index == 1
    assert answered.choice_text == "train-b"

    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.answer_choice_index == 1
    assert stored.answer_choice_text == "train-b"


async def test_first_answer_wins_and_later_answers_are_discarded(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    first = await harness.questions.answer(
        draft.question_id,
        text=None,
        choice_index=0,
        choice_text="train-a",
        decided_by=OWNER_USER_ID,
    )
    second = await harness.questions.answer(
        draft.question_id,
        text=None,
        choice_index=1,
        choice_text="train-b",
        decided_by=OWNER_USER_ID,
    )

    assert first is not None and first.choice_index == 0
    assert second is not None
    assert second.choice_index == 0  # the stored answer, not the new tap
    assert second.delivery is DeliveryStatus.repeat

    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.answer_choice_index == 0

    rows = await harness.audit_rows()
    assert any(
        row.event == QUESTION_REJECTED and row.error_code == "callback_rejected" for row in rows
    )


async def test_a_non_owner_cannot_answer(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    with pytest.raises(UnslothRemoteError) as excinfo:
        await harness.questions.answer(
            draft.question_id,
            text="mine",
            choice_index=None,
            choice_text=None,
            decided_by=OWNER_USER_ID + 1,
        )

    assert excinfo.value.code == "forbidden_actor"
    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None and stored.state == "pending"


# --------------------------------------------------------------------------- #
# Pending, expiry and resume (H-1)
# --------------------------------------------------------------------------- #


async def test_wait_returns_none_while_pending_and_the_row_stays_answerable(
    harness: Harness,
) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    assert await harness.questions.wait(draft.question_id, past(harness)) is None

    stored = await harness.questions.get(draft.question_id)
    assert stored is not None and stored.state == "pending"

    await harness.questions.answer(
        draft.question_id,
        text="later",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER_USER_ID,
    )
    answered = await harness.questions.wait(draft.question_id, past(harness))
    assert answered is not None and answered.text == "later"


async def test_expiry_is_lazy_and_audited_once_on_first_claim(harness: Harness) -> None:
    draft = question_draft(ttl_s=60)
    await harness.questions.open(draft)
    harness.clock.advance(61)

    assert await harness.questions.wait(draft.question_id, past(harness)) is None
    assert await harness.questions.wait(draft.question_id, past(harness)) is None

    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "timeout"
    assert stored.terminal_at == stored.expires_at
    # wait() must not consume the delivery mark or write the expiry audit.
    assert stored.delivered_at is None
    assert sum(1 for row in await harness.audit_rows() if row.event == QUESTION_EXPIRED) == 0

    first = await harness.questions.claim_delivery(draft.question_id)
    assert first is DeliveryStatus.first
    assert sum(1 for row in await harness.audit_rows() if row.event == QUESTION_EXPIRED) == 1

    second = await harness.questions.claim_delivery(draft.question_id)
    assert second is DeliveryStatus.repeat
    assert sum(1 for row in await harness.audit_rows() if row.event == QUESTION_EXPIRED) == 1
    assert await harness.questions.wait(draft.question_id, past(harness)) is None


async def test_an_expired_question_becomes_unknown_after_the_window(harness: Harness) -> None:
    draft = question_draft(ttl_s=60)
    await harness.questions.open(draft)
    harness.clock.advance(61)
    assert await harness.questions.wait(draft.question_id, past(harness)) is None

    harness.clock.advance(REPLAY_WINDOW_S + 1)

    with pytest.raises(UnslothRemoteError) as excinfo:
        await harness.questions.wait(draft.question_id, past(harness))
    assert excinfo.value.code == "unknown_question"
    assert await harness.questions.get(draft.question_id) is None


async def test_resume_inside_the_window_returns_the_stored_answer(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)
    await harness.questions.answer(
        draft.question_id,
        text="keep it",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER_USER_ID,
    )

    harness.clock.advance(REPLAY_WINDOW_S - 1)
    resumed = await harness.questions.wait(draft.question_id, past(harness))
    assert resumed is not None and resumed.text == "keep it"

    harness.clock.advance(2)
    with pytest.raises(UnslothRemoteError):
        await harness.questions.wait(draft.question_id, past(harness))


# --------------------------------------------------------------------------- #
# Restart, revocation, delivery failure
# --------------------------------------------------------------------------- #


async def test_a_pending_question_survives_a_restart(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    first = await open_database(settings, clock, ids)
    first_harness = Harness(
        database=first, clock=clock, ids=ids, cards=FakeCardSender(), settings=settings
    )
    draft = question_draft()
    await first_harness.questions.open(draft)
    await first_harness.close()

    restarted_clock = ManualClock(START)
    restarted_ids = SequenceIdGenerator(start=1000)
    restarted = await open_database(settings, restarted_clock, restarted_ids)
    second_harness = Harness(
        database=restarted,
        clock=restarted_clock,
        ids=restarted_ids,
        cards=FakeCardSender(),
        settings=settings,
    )
    try:
        report = await second_harness.questions.rehydrate()
        assert report.pending == (draft.question_id,)

        await second_harness.questions.answer(
            draft.question_id,
            text="after restart",
            choice_index=None,
            choice_text=None,
            decided_by=OWNER_USER_ID,
        )
        answer = await second_harness.questions.wait(draft.question_id, past(second_harness))
        assert answer is not None and answer.text == "after restart"
        assert len(second_harness.cards.presented) == 0  # a card is never re-sent
    finally:
        await second_harness.close()


async def test_rehydrate_expires_a_pending_question_with_no_committed_card(
    harness: Harness,
) -> None:
    """TM-87: a pending question whose card id was never committed expires undeliverable."""
    now = harness.database.now_epoch()
    record = await harness.database.questions.create(
        question="Keep the training run?",
        options=None,
        allow_free_text=True,
        owner_chat_id=OWNER_CHAT_ID,
        card_sha256="c" * 64,
        card_chars=80,
        now=now,
        ttl_s=900,
        question_id="qst_00000000000000c2",
    )
    assert record.card_state == "sent"
    assert record.telegram_message_id is None

    report = await harness.questions.rehydrate()

    assert report.pending == ()
    assert report.expired_undeliverable == 1
    row = await harness.database.questions.get_row("qst_00000000000000c2")
    assert row is not None
    assert row.state == "expired"
    assert row.expired_reason == "undeliverable"
    assert row.card_state == "failed"
    assert row.answer_text is None

    stale = await harness.questions.answer(
        "qst_00000000000000c2",
        text="late answer",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER_USER_ID,
    )
    assert stale is None
    still = await harness.database.questions.get_row("qst_00000000000000c2")
    assert still is not None and still.state == "expired" and still.answer_text is None
    rows = await harness.audit_rows()
    assert not [row for row in rows if row.event == QUESTION_ANSWERED]


async def test_an_answer_made_before_the_restart_is_readable_after_it(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    first = await open_database(settings, clock, ids)
    first_harness = Harness(
        database=first, clock=clock, ids=ids, cards=FakeCardSender(), settings=settings
    )
    draft = question_draft()
    await first_harness.questions.open(draft)
    await first_harness.questions.answer(
        draft.question_id,
        text=None,
        choice_index=0,
        choice_text="train-a",
        decided_by=OWNER_USER_ID,
    )
    await first_harness.close()

    restarted_clock = ManualClock(START)
    restarted_ids = SequenceIdGenerator(start=1000)
    restarted = await open_database(settings, restarted_clock, restarted_ids)
    second_harness = Harness(
        database=restarted,
        clock=restarted_clock,
        ids=restarted_ids,
        cards=FakeCardSender(),
        settings=settings,
    )
    try:
        answer = await second_harness.questions.wait(draft.question_id, past(second_harness))
        assert answer is not None
        assert answer.choice_index == 0
        assert answer.choice_text == "train-a"
        assert answer.delivery is DeliveryStatus.first
    finally:
        await second_harness.close()


async def test_revocation_expires_a_pending_question(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    assert await harness.questions.revoke() == 1

    stored = await harness.questions.get(draft.question_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "token_rotated"
    assert await harness.questions.wait(draft.question_id, past(harness)) is None
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 1

    # Revocation already audited the expiry; the first delivery claim must not add one.
    assert await harness.questions.claim_delivery(draft.question_id) is DeliveryStatus.first
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 1


async def test_revoke_wakes_a_blocked_wait_with_expired(harness: Harness) -> None:
    """D-2: revoke resolves the latch so a blocked wait returns expired, not timeout."""
    draft = question_draft()
    await harness.questions.open(draft)

    waiter = asyncio.create_task(harness.questions.wait(draft.question_id, harness.deadline(30)))
    for _ in range(200):
        if harness.latch.pending >= 1:
            break
        await asyncio.sleep(0.001)
    assert harness.latch.pending >= 1  # the waiter is blocked on the latch

    assert await harness.questions.revoke() == 1
    resolved = await asyncio.wait_for(waiter, timeout=5)

    assert resolved is None  # frozen port: expired is indistinguishable from no answer
    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "token_rotated"
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 1
    assert sum(1 for row in rows if row.event == QUESTION_ANSWERED) == 0


async def test_revoke_wakes_every_blocked_waiter_once(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    first = asyncio.create_task(harness.questions.wait(draft.question_id, harness.deadline(30)))
    second = asyncio.create_task(harness.questions.wait(draft.question_id, harness.deadline(30)))
    for _ in range(200):
        if harness.latch.pending >= 1:
            break
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.01)  # let the second waiter attach to the same latch key
    assert harness.latch.pending == 1  # one retained key with two waiters

    assert await harness.questions.revoke() == 1
    assert await asyncio.wait_for(first, timeout=5) is None
    assert await asyncio.wait_for(second, timeout=5) is None
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 1


async def test_a_stale_answer_after_revoke_changes_nothing(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)
    assert await harness.questions.revoke() == 1

    stale = await harness.questions.answer(
        draft.question_id,
        text="too late",
        choice_index=None,
        choice_text=None,
        decided_by=OWNER_USER_ID,
    )

    assert stale is None
    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "token_rotated"
    assert stored.answer_text is None
    assert stored.answer_choice_index is None
    assert stored.answer_choice_text is None
    assert stored.answered_at is None
    assert stored.decided_by is None
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == QUESTION_ANSWERED) == 0
    assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 1
    rejected = [row for row in rows if row.event == QUESTION_REJECTED]
    assert rejected and rejected[-1].error_code == "callback_rejected"


async def test_repeat_revoke_is_idempotent(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    assert await harness.questions.revoke() == 1
    assert await harness.questions.revoke() == 0

    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "token_rotated"
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 1
    assert await harness.questions.wait(draft.question_id, past(harness)) is None


async def test_undeliverable_question_card_fails_closed(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    database = await open_database(settings, clock, ids)
    cards = FakeCardSender(fail=True)
    wired = Harness(database=database, clock=clock, ids=ids, cards=cards, settings=settings)
    try:
        opened = await wired.questions.open(question_draft())

        assert opened.card.ok is False
        stored = await database.questions.get_row(opened.record.question_id)
        assert stored is not None
        assert stored.state == "expired"
        assert stored.expired_reason == "undeliverable"
        assert stored.card_state == "failed"

        rows = await wired.audit_rows()
        assert rows[0].event == QUESTION_REQUESTED
        assert rows[0].outcome.value == "failed"
        assert rows[0].error_code == "telegram_unavailable"

        # The failed present already audited the undeliverable expiry; claiming the
        # delivery must not add a second QUESTION_EXPIRED row.
        assert await wired.questions.claim_delivery(opened.record.question_id) is (
            DeliveryStatus.first
        )
        rows = await wired.audit_rows()
        assert sum(1 for row in rows if row.event == QUESTION_EXPIRED) == 0
    finally:
        await wired.close()


async def test_cancel_is_best_effort(harness: Harness) -> None:
    draft = question_draft()
    await harness.questions.open(draft)

    await harness.questions.cancel(draft.question_id, "token_rotated")

    assert harness.cards.cancelled == [(draft.question_id, "token_rotated")]


# --------------------------------------------------------------------------- #
# The frozen port path
# --------------------------------------------------------------------------- #


def question_request(draft: object) -> QuestionRequest:
    """Build the frozen transport carrier from a draft."""
    return QuestionRequest(
        question_id=draft.question_id,  # type: ignore[attr-defined]
        owner_chat_id=draft.owner_chat_id,  # type: ignore[attr-defined]
        card_text=draft.card_text,  # type: ignore[attr-defined]
        card_sha256=draft.card_sha256,  # type: ignore[attr-defined]
        option_count=2,
        expires_at=draft.expires_at,  # type: ignore[attr-defined]
        origin=draft.origin,  # type: ignore[attr-defined]
    )


async def test_present_requires_the_question_text_for_a_new_record(harness: Harness) -> None:
    with pytest.raises(ValueError):
        await harness.questions.present(question_request(question_draft()))


async def test_present_creates_once_then_never_resends(harness: Harness) -> None:
    draft = question_draft()
    request = question_request(draft)

    first = await harness.questions.present(
        request,
        text=QuestionText(question=draft.question, options=draft.options, allow_free_text=False),
    )
    second = await harness.questions.present(request)

    assert first.ok is True
    assert second.telegram_message_id == first.telegram_message_id
    assert len(harness.cards.presented) == 1


async def test_present_attaches_a_card_to_a_pending_question_that_has_none(
    harness: Harness,
) -> None:
    """A pending row without a message id is presented exactly once (two-phase send)."""
    draft = question_draft()
    await harness.database.questions.create(
        question=draft.question,
        options=draft.options,
        allow_free_text=draft.allow_free_text,
        owner_chat_id=draft.owner_chat_id,
        card_sha256=draft.card_sha256,
        card_chars=len(draft.card_text),
        now=harness.database.now_epoch(),
        ttl_s=900,
        question_id=draft.question_id,
    )

    first = await harness.questions.present(question_request(draft))
    second = await harness.questions.present(question_request(draft))

    assert first.ok is True
    assert second.telegram_message_id == first.telegram_message_id
    stored = await harness.database.questions.get_row(draft.question_id)
    assert stored is not None
    assert stored.telegram_message_id == first.telegram_message_id
    assert len(harness.cards.presented) == 1


async def test_claim_delivery_rejects_an_unknown_question(harness: Harness) -> None:
    with pytest.raises(UnslothRemoteError) as excinfo:
        await harness.questions.claim_delivery("qst_00000000000000ff")

    assert excinfo.value.code == "unknown_question"


def test_service_implements_the_frozen_port(harness: Harness) -> None:
    port: QuestionPort = harness.questions
    assert callable(port.present) and callable(port.wait) and callable(port.cancel)


# --------------------------------------------------------------------------- #
# Durable counts (P7-4f, §3.13, M-2)
# --------------------------------------------------------------------------- #


async def test_durable_counts_track_pending_and_created_windows(harness: Harness) -> None:
    first = question_draft()
    second = question_draft(question_id="qst_00000000000000b2")
    await harness.questions.open(first)
    harness.clock.advance(100)
    await harness.questions.open(second)

    created_base = int(START.timestamp())
    assert await harness.questions.pending_count() == 2
    assert await harness.questions.created_since(created_base) == 2
    assert await harness.questions.created_since(created_base + 100) == 1
    assert await harness.questions.created_since(created_base + 101) == 0

    await harness.questions.answer(
        first.question_id,
        text=None,
        choice_index=0,
        choice_text="train-a",
        decided_by=OWNER_USER_ID,
    )
    assert await harness.questions.pending_count() == 1


async def test_durable_counts_are_visible_to_a_fresh_service_after_restart(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    first_db = await open_database(settings, clock, ids)
    first = Harness(
        database=first_db, clock=clock, ids=ids, cards=FakeCardSender(), settings=settings
    )
    await first.questions.open(question_draft())
    await first.questions.open(question_draft(question_id="qst_00000000000000b2"))
    await first.close()

    restarted_clock = ManualClock(START)
    restarted_ids = SequenceIdGenerator(start=1000)
    restarted_db = await open_database(settings, restarted_clock, restarted_ids)
    second = Harness(
        database=restarted_db,
        clock=restarted_clock,
        ids=restarted_ids,
        cards=FakeCardSender(),
        settings=settings,
    )
    try:
        assert await second.questions.pending_count() == 2
        assert await second.questions.created_since(int(START.timestamp())) == 2
        assert await second.questions.created_since(int(START.timestamp()) + 1) == 0
    finally:
        await second.close()


async def test_service_built_without_an_owner_refuses_answers(harness: Harness) -> None:
    """Construction with ``owner_user_id=None`` fails closed on every answer."""
    blind = QuestionService(
        database=harness.database,
        latch=harness.latch,
        cards=harness.cards,
        audit=harness.audit,
        settings=harness.settings.gateway,
        owner_user_id=None,
    )
    draft = question_draft()
    await blind.open(draft)

    with pytest.raises(UnslothRemoteError) as excinfo:
        await blind.answer(
            draft.question_id,
            text="x",
            choice_index=None,
            choice_text=None,
            decided_by=OWNER_USER_ID,
        )

    assert excinfo.value.code == "forbidden_actor"


# --------------------------------------------------------------------------- #
# No bodies, no tokens (§3.16, G-9)
# --------------------------------------------------------------------------- #


async def test_no_question_or_answer_body_reaches_audit_or_logs(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    draft = question_draft()
    await harness.questions.open(draft)
    await harness.questions.answer(
        draft.question_id,
        text=BODY_MARKER,
        choice_index=None,
        choice_text=None,
        decided_by=OWNER_USER_ID,
    )
    await harness.questions.wait(draft.question_id, past(harness))
    await harness.questions.rehydrate()

    rows = await harness.audit_rows()
    assert rows
    for row in rows:
        rendered = repr(row)
        assert BODY_MARKER not in rendered
        assert draft.question not in rendered
        assert "urg_" not in rendered
        assert "sk-unsloth-" not in rendered
    assert BODY_MARKER not in caplog.text
    assert draft.question not in caplog.text
