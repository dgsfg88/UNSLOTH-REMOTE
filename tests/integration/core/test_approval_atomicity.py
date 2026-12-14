"""Approval and question atomicity against the real SQLite repository (P2-6 criterion 3).

Every transition here is the frozen §3.9/§3.10 state machine: one record per
fingerprint, one card, ``rowcount`` as the only authority, single use, monotonic expiry
and replay only inside the resolvability window (``INTERFACES.md`` §3.9, §3.15).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from core_support import count_rows

from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.ports import ApprovalState, IdKind
from unsloth_remote.storage import (
    ADMISSION_CREATED,
    ADMISSION_JOINED,
    ADMISSION_REFUSED,
    ADMISSION_REPLAYED,
    Admission,
    Database,
)

pytestmark = pytest.mark.integration


async def _create(
    database: Database,
    clock: ManualClock,
    *,
    fingerprint: str = "fp-" + "a" * 60,
    ttl_s: int = 900,
    replay_window_s: int = 300,
    max_joiners: int = 8,
    approval_id: str | None = None,
) -> Admission:
    """Create one approval through the real repository."""
    return await database.approvals.create(
        action_fingerprint=fingerprint,
        action="delete the checkpoint",
        summary="Remove the last checkpoint file",
        details="The next run starts from the base model.",
        risk="medium",
        owner_chat_id=555,
        card_sha256="b" * 64,
        card_chars=140,
        now=clock.epoch(),
        ttl_s=ttl_s,
        replay_window_s=replay_window_s,
        max_joiners=max_joiners,
        approval_id=approval_id,
    )


async def _create_question(
    database: Database,
    clock: ManualClock,
    *,
    ttl_s: int = 900,
) -> str:
    """Create one question through the real repository and return its id."""
    record = await database.questions.create(
        question="Continue with the 7B model?",
        options=["yes", "no"],
        allow_free_text=False,
        owner_chat_id=555,
        card_sha256="c" * 64,
        card_chars=90,
        now=clock.epoch(),
        ttl_s=ttl_s,
    )
    return record.question_id


# --------------------------------------------------------------------------- #
# One record per fingerprint, one card
# --------------------------------------------------------------------------- #


async def test_joiners_share_one_pending_record_and_the_cap_refuses(
    database: Database, clock: ManualClock
) -> None:
    first = await _create(database, clock, max_joiners=1)
    assert first.outcome == ADMISSION_CREATED
    assert first.record is not None
    approval_id = first.record.approval_id
    assert first.record.state == "pending"
    assert first.record.join_count == 0
    assert await count_rows(database, "gateway_approvals") == 1

    second = await _create(database, clock, max_joiners=1)
    assert second.outcome == ADMISSION_JOINED
    assert second.record is not None
    assert second.record.approval_id == approval_id
    assert second.record.join_count == 1
    assert second.join_count == 1
    assert await count_rows(database, "gateway_approvals") == 1

    third = await _create(database, clock, max_joiners=1)
    assert third.outcome == ADMISSION_REFUSED
    assert third.refusal_code == "rate_limited"
    assert third.record is not None
    assert third.record.approval_id == approval_id
    assert third.record.join_count == 1
    assert await count_rows(database, "gateway_approvals") == 1


async def test_a_card_is_attached_once_and_never_re_sent(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id

    assert await database.approvals.attach_card(approval_id, telegram_message_id=1001) is True
    assert await database.approvals.attach_card(approval_id, telegram_message_id=1002) is False

    record = await database.approvals.get_row(approval_id)
    assert record is not None
    assert record.telegram_message_id == 1001
    assert record.delivery_count == 0


async def test_delivery_marking_is_at_most_once_and_counted(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id

    first = await database.approvals.mark_delivered(approval_id, now=clock.epoch())
    second = await database.approvals.mark_delivered(approval_id, now=clock.epoch())
    unknown = await database.approvals.mark_delivered("apr_" + "0" * 16, now=clock.epoch())

    assert first.first is True and first.known is True
    assert second.first is False and second.known is True
    assert unknown.first is False and unknown.known is False

    record = await database.approvals.get_row(approval_id)
    assert record is not None
    assert record.delivery_count == 2


# --------------------------------------------------------------------------- #
# Decisions: one winner, one audit-visible outcome
# --------------------------------------------------------------------------- #


async def test_the_first_decision_wins_and_a_double_click_changes_nothing(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    created_at = admission.record.created_at

    first = await database.approvals.decide(
        approval_id, decision="approved", decided_by=555, now=clock.epoch()
    )
    assert first.applied is True
    assert first.previous_state == "pending"
    assert first.record is not None
    assert first.record.state == ApprovalState.approved.value
    assert first.record.decided_by == 555
    assert first.record.terminal_at == clock.epoch()

    clock.advance(1)
    second = await database.approvals.decide(
        approval_id, decision="denied", decided_by=999, now=clock.epoch()
    )
    assert second.applied is False
    assert second.previous_state == "approved"
    assert second.record is not None
    assert second.record.state == "approved"
    assert second.record.decided_by == 555
    assert second.record.decided_at == first.record.decided_at
    assert second.record.created_at == created_at

    assert await count_rows(database, "gateway_approvals") == 1


async def test_reject_is_a_terminal_decision(database: Database, clock: ManualClock) -> None:
    admission = await _create(database, clock)
    assert admission.record is not None

    outcome = await database.approvals.decide(
        admission.record.approval_id, decision="denied", decided_by=555, now=clock.epoch()
    )
    assert outcome.applied is True
    assert outcome.record is not None
    assert outcome.record.state == "denied"
    assert outcome.record.reason is None

    resolved = await database.approvals.get(
        admission.record.approval_id, now=clock.epoch(), replay_window_s=300
    )
    assert resolved is not None
    assert resolved.state == "denied"


async def test_a_decision_requires_an_owner_and_a_valid_state(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock)
    assert admission.record is not None

    with pytest.raises(ValueError):
        await database.approvals.decide(
            admission.record.approval_id, decision="approved", decided_by=0, now=clock.epoch()
        )
    with pytest.raises(ValueError):
        await database.approvals.decide(
            admission.record.approval_id, decision="maybe", decided_by=555, now=clock.epoch()
        )

    record = await database.approvals.get_row(admission.record.approval_id)
    assert record is not None
    assert record.state == "pending"


# --------------------------------------------------------------------------- #
# Expiry and replay
# --------------------------------------------------------------------------- #


async def test_expiry_is_monotonic_and_a_late_tap_is_refused(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock, ttl_s=60)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    deadline = admission.record.expires_at

    clock.advance(61)
    resolved = await database.approvals.get(approval_id, now=clock.epoch(), replay_window_s=300)
    assert resolved is not None
    assert resolved.state == "expired"
    assert resolved.expired_reason == "timeout"
    # terminal_at is anchored on the deadline, never on the read instant.
    assert resolved.terminal_at == deadline
    assert deadline < clock.epoch()

    late = await database.approvals.decide(
        approval_id, decision="approved", decided_by=555, now=clock.epoch()
    )
    assert late.applied is False
    assert late.record is not None
    assert late.record.state == "expired"
    assert late.record.decided_by is None
    assert await count_rows(database, "gateway_approvals") == 1


async def test_replay_reports_the_terminal_record_once_and_only_inside_the_window(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock, replay_window_s=300)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.approvals.decide(
        approval_id, decision="approved", decided_by=555, now=clock.epoch()
    )

    clock.advance(10)
    replay = await _create(database, clock, replay_window_s=300)
    assert replay.outcome == ADMISSION_REPLAYED
    assert replay.record is not None
    assert replay.record.approval_id == approval_id
    assert replay.record.state == "approved"
    assert await count_rows(database, "gateway_approvals") == 1

    # Outside the window the record is no longer resolvable, so a new request is a new
    # record — retention never discloses the old decision (H-1).
    clock.advance(301)
    fresh = await _create(database, clock, replay_window_s=300)
    assert fresh.outcome == ADMISSION_CREATED
    assert fresh.record is not None
    assert fresh.record.approval_id != approval_id
    assert fresh.record.state == "pending"
    assert await count_rows(database, "gateway_approvals") == 2
    assert await database.approvals.count_pending() == 1


async def test_an_expired_row_is_failed_closed_before_a_new_one(
    database: Database, clock: ManualClock
) -> None:
    first = await _create(database, clock, ttl_s=60, replay_window_s=0)
    assert first.record is not None
    old_id = first.record.approval_id

    clock.advance(61)
    second = await _create(database, clock, ttl_s=60, replay_window_s=0)
    assert second.outcome == ADMISSION_CREATED
    assert second.record is not None
    assert second.record.approval_id != old_id
    assert second.record.state == "pending"

    old = await database.approvals.get_row(old_id)
    assert old is not None
    assert old.state == "expired"
    assert old.expired_reason == "timeout"
    assert await count_rows(database, "gateway_approvals") == 2
    assert await database.approvals.count_pending() == 1


async def test_token_revocation_expires_every_pending_record(
    database: Database, clock: ManualClock
) -> None:
    for index in range(3):
        admission = await _create(database, clock, fingerprint=f"fp-{index:02d}" + "a" * 58)
        assert admission.outcome == ADMISSION_CREATED

    revoked = await database.approvals.expire_pending(now=clock.epoch(), reason="token_rotated")
    assert revoked == 3
    assert await database.approvals.count_pending() == 0

    records = await database.read(
        lambda connection: tuple(
            str(row[0])
            for row in connection.exec_driver_sql(
                "SELECT state FROM gateway_approvals ORDER BY approval_id"
            )
        )
    )
    assert records == ("expired", "expired", "expired")


# --------------------------------------------------------------------------- #
# Questions follow the same single-resolution rule
# --------------------------------------------------------------------------- #


async def test_the_first_answer_wins_and_a_second_is_discarded(
    database: Database, clock: ManualClock
) -> None:
    question_id = await _create_question(database, clock)

    first = await database.questions.answer(
        question_id,
        text="yes, continue",
        choice_index=None,
        choice_text=None,
        decided_by=555,
        now=clock.epoch(),
    )
    assert first.applied is True
    assert first.previous_state == "pending"
    assert first.record is not None
    assert first.record.state == "answered"
    assert first.record.answer_text == "yes, continue"

    clock.advance(1)
    second = await database.questions.answer(
        question_id,
        text=None,
        choice_index=1,
        choice_text="no",
        decided_by=999,
        now=clock.epoch(),
    )
    assert second.applied is False
    assert second.previous_state == "answered"
    assert second.record is not None
    assert second.record.answer_text == "yes, continue"
    assert second.record.decided_by == 555
    assert await count_rows(database, "gateway_questions") == 1


async def test_a_late_answer_sees_expired_not_pending(
    database: Database, clock: ManualClock
) -> None:
    question_id = await _create_question(database, clock, ttl_s=60)
    clock.advance(61)

    outcome = await database.questions.answer(
        question_id,
        text="too late",
        choice_index=None,
        choice_text=None,
        decided_by=555,
        now=clock.epoch(),
    )
    assert outcome.applied is False
    assert outcome.record is not None
    assert outcome.record.state == "expired"
    assert outcome.record.expired_reason == "timeout"
    assert outcome.record.answer_text is None


async def test_a_new_question_never_reuses_a_card(database: Database, clock: ManualClock) -> None:
    first = await _create_question(database, clock)
    clock.advance(1)
    second = await _create_question(database, clock)

    assert first != second
    assert await count_rows(database, "gateway_questions") == 2
    assert await database.questions.count_pending() == 2


def test_manual_clock_advances_wall_and_monotonic_together() -> None:
    """Guard the fixture assumption every expiry test above depends on."""
    clock = ManualClock()
    before = (clock.now(), clock.monotonic(), clock.epoch())
    clock.advance(30)
    after = (clock.now(), clock.monotonic(), clock.epoch())
    assert after[0] - before[0] == timedelta(seconds=30)
    assert after[1] == before[1] + 30
    assert after[2] == before[2] + 30
    assert IdKind.APPROVAL.value == "approval"


async def test_an_expired_record_is_not_replayed_and_a_new_card_is_created(
    database: Database, clock: ManualClock
) -> None:
    """After expiry the same fingerprint creates a fresh pending record (§3.7.2, TM-37A)."""
    first = await _create(database, clock, ttl_s=60, replay_window_s=300)
    assert first.record is not None
    approval_id = first.record.approval_id

    clock.advance(61)
    repeat = await _create(database, clock, ttl_s=60, replay_window_s=300)

    assert repeat.outcome == ADMISSION_CREATED
    assert repeat.record is not None
    assert repeat.record.approval_id != approval_id
    assert repeat.record.state == "pending"
    assert await count_rows(database, "gateway_approvals") == 2
    assert await database.approvals.count_pending() == 1

    # The old expired id still answers expired inside its own resolvability window.
    expired = await database.approvals.get(approval_id, now=clock.epoch(), replay_window_s=300)
    assert expired is not None
    assert expired.approval_id == approval_id
    assert expired.state == "expired"
    assert expired.expired_reason == "timeout"


async def test_retention_closes_a_record_and_it_then_discloses_nothing(
    database: Database, clock: ManualClock
) -> None:
    admission = await _create(database, clock, replay_window_s=60)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.approvals.decide(
        approval_id, decision="approved", decided_by=555, now=clock.epoch()
    )

    clock.advance(60 + 3600 + 1)
    closed = await database.approvals.close_due(now=clock.epoch(), retention_s=3600)
    assert closed == 1

    # A closed row is not resolvable: retention cannot be used to read an old decision.
    assert await database.approvals.get(approval_id, now=clock.epoch(), replay_window_s=60) is None
    row = await database.approvals.get_row(approval_id)
    assert row is not None
    assert row.state == "closed"
    assert row.closed_at == clock.epoch()
    assert row.decided_by == 555

    # A new request is a new record once the row is closed, never a replay.
    fresh = await _create(database, clock)
    assert fresh.outcome == ADMISSION_CREATED
    assert fresh.record is not None
    assert fresh.record.approval_id != approval_id
