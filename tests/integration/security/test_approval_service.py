"""The storage-backed approval state machine, proven against a real SQLite file (P7-2).

Every scenario runs the real repositories, the real latch and a real temporary database;
only the card transport is faked (P7-3 owns Telegram). The tests cover the properties the
task brief and ADR-003 require: present/approve/deny/expire/pending, fingerprint replay,
single-use and double-click safety, the joiner cap, restart rehydration, emergency
revocation, and the rule that neither an audit row nor a log line carries a body or a
token.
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
    approval_draft,
    build_settings,
    open_database,
    question_draft,
)

from unsloth_remote.config import GatewaySettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import (
    ApprovalPort,
    ApprovalRequest,
    ApprovalState,
    DeliveryStatus,
    RiskLevel,
)
from unsloth_remote.security import (
    APPROVAL_DECIDED,
    APPROVAL_EXPIRED,
    APPROVAL_REJECTED,
    APPROVAL_REQUESTED,
    ApprovalService,
    ApprovalText,
    card_digest,
)

pytestmark = pytest.mark.integration

LOG_NAME = "unsloth_remote.security"


def past(harness: Harness) -> float:
    """A monotonic deadline that has already passed (the ``pending`` case)."""
    return harness.clock.monotonic() - 0.001


def future(harness: Harness, seconds: float = 30.0) -> float:
    """A monotonic deadline in the future (the blocking case)."""
    return harness.deadline(seconds)


async def events_of(harness: Harness) -> list[str]:
    """The audit event names written so far, in order."""
    return [str(row.event) for row in await harness.audit_rows()]


# --------------------------------------------------------------------------- #
# Present, approve, deny
# --------------------------------------------------------------------------- #


async def test_open_persists_a_pending_row_and_sends_one_card(harness: Harness) -> None:
    draft = approval_draft()

    opened = await harness.approvals.open(draft)

    assert opened.outcome == "created"
    assert opened.record.state == "pending"
    assert opened.record.owner_chat_id == OWNER_CHAT_ID
    assert opened.record.card_sha256 == draft.card_sha256
    assert opened.record.card_chars == len(draft.card_text)
    assert opened.record.telegram_message_id is not None
    assert opened.card.ok is True
    assert opened.resolvable_until is None
    assert harness.cards.sent_ids == (draft.approval_id,)

    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None
    assert stored.action == draft.action
    assert stored.summary == draft.summary
    assert stored.action_fingerprint == draft.action_fingerprint

    rows = await harness.audit_rows()
    assert [row.event for row in rows] == [APPROVAL_REQUESTED]
    assert rows[0].approval_id == draft.approval_id
    assert rows[0].sha256 == draft.card_sha256
    assert rows[0].size_bytes == len(draft.card_text)


async def test_approve_wakes_a_blocked_wait_and_marks_the_first_delivery(
    harness: Harness,
) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)

    service = harness.approvals
    import asyncio

    waiter = asyncio.create_task(service.wait(draft.approval_id, future(harness)))
    await asyncio.sleep(0)  # let the waiter block on the latch
    decision = await service.decide(
        draft.approval_id, decision="approved", decided_by=OWNER_USER_ID, reason="looks fine"
    )
    resolved = await asyncio.wait_for(waiter, timeout=5)

    assert resolved is not None
    assert resolved.state is ApprovalState.approved
    assert resolved.decided_by == OWNER_USER_ID
    assert resolved.delivery is DeliveryStatus.first
    assert resolved.reason == "looks fine"
    assert decision.state is ApprovalState.approved

    again = await service.wait(draft.approval_id, past(harness))
    assert again is not None
    assert again.state is ApprovalState.approved
    assert again.delivery is DeliveryStatus.repeat

    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None
    assert stored.state == "approved"
    assert stored.decided_by == OWNER_USER_ID
    assert stored.delivery_count == 2
    assert stored.delivered_at is not None
    assert stored.terminal_at is not None

    assert APPROVAL_DECIDED in await events_of(harness)


async def test_denied_decision_is_reported_and_audited(harness: Harness) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)

    decision = await harness.approvals.decide(
        draft.approval_id, decision="denied", decided_by=OWNER_USER_ID
    )
    resolved = await harness.approvals.wait(draft.approval_id, past(harness))

    assert decision.state is ApprovalState.denied
    assert resolved is not None and resolved.state is ApprovalState.denied

    rows = await harness.audit_rows()
    decided = [row for row in rows if row.event == APPROVAL_DECIDED]
    assert len(decided) == 1
    assert decided[0].decision == "denied"
    assert decided[0].decided_by == OWNER_USER_ID


# --------------------------------------------------------------------------- #
# Pending, expiry and the resolvability window (H-1)
# --------------------------------------------------------------------------- #


async def test_wait_returns_pending_at_the_deadline_and_keeps_the_row(harness: Harness) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)

    assert await harness.approvals.wait(draft.approval_id, past(harness)) is None

    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None and stored.state == "pending"

    # The id is still reachable and can be decided later (§3.11 "aborted").
    await harness.approvals.decide(draft.approval_id, decision="approved", decided_by=OWNER_USER_ID)
    resolved = await harness.approvals.wait(draft.approval_id, past(harness))
    assert resolved is not None and resolved.state is ApprovalState.approved


async def test_expiry_is_lazy_then_becomes_unknown_after_the_window(harness: Harness) -> None:
    draft = approval_draft(ttl_s=60)
    await harness.approvals.open(draft)
    harness.clock.advance(61)

    expired = await harness.approvals.wait(draft.approval_id, past(harness))

    assert expired is not None
    assert expired.state is ApprovalState.expired
    assert expired.decided_by == 0  # nobody decided it
    assert expired.delivery is DeliveryStatus.first

    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None
    assert stored.expired_reason == "timeout"
    assert stored.terminal_at == stored.expires_at
    assert APPROVAL_EXPIRED in await events_of(harness)

    harness.clock.advance(REPLAY_WINDOW_S + 1)

    with pytest.raises(UnslothRemoteError) as excinfo:
        await harness.approvals.wait(draft.approval_id, past(harness))
    assert excinfo.value.code == "unknown_approval"
    assert await harness.approvals.get(draft.approval_id) is None


# --------------------------------------------------------------------------- #
# Single use, double click, owner authority
# --------------------------------------------------------------------------- #


async def test_second_decision_is_ignored_and_changes_nothing(harness: Harness) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)

    first = await harness.approvals.decide(
        draft.approval_id, decision="approved", decided_by=OWNER_USER_ID
    )
    second = await harness.approvals.decide(
        draft.approval_id, decision="denied", decided_by=OWNER_USER_ID
    )

    assert first.state is ApprovalState.approved
    assert second.state is ApprovalState.approved  # the first tap won
    assert second.delivery is DeliveryStatus.repeat

    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None and stored.state == "approved"

    rows = await harness.audit_rows()
    rejected = [row for row in rows if row.event == APPROVAL_REJECTED]
    assert rejected and rejected[-1].error_code == "callback_rejected"


async def test_a_non_owner_cannot_decide(harness: Harness) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)

    with pytest.raises(UnslothRemoteError) as excinfo:
        await harness.approvals.decide(
            draft.approval_id, decision="approved", decided_by=OWNER_USER_ID + 1
        )

    assert excinfo.value.code == "forbidden_actor"
    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None and stored.state == "pending"
    rows = await harness.audit_rows()
    assert any(
        row.event == APPROVAL_REJECTED and row.error_code == "forbidden_actor" for row in rows
    )


async def test_service_without_an_owner_refuses_every_decision(harness: Harness) -> None:
    """A service built without ``telegram.owner_user_id`` must fail closed."""
    draft = approval_draft()
    await harness.approvals.open(draft)
    blind = ApprovalService(
        database=harness.database,
        latch=harness.latch,
        cards=harness.cards,
        audit=harness.audit,
        settings=harness.settings.gateway,
        owner_user_id=None,
    )

    with pytest.raises(UnslothRemoteError) as excinfo:
        await blind.decide(draft.approval_id, decision="approved", decided_by=OWNER_USER_ID)

    assert excinfo.value.code == "forbidden_actor"


# --------------------------------------------------------------------------- #
# Fingerprint reuse: joiners and replay (ADR-003 §3)
# --------------------------------------------------------------------------- #


async def test_a_second_call_joins_the_pending_record_without_a_card(harness: Harness) -> None:
    first = await harness.approvals.open(approval_draft())
    joined = await harness.approvals.open(approval_draft(approval_id="apr_00000000000000a2"))

    assert joined.outcome == "joined"
    assert joined.record.approval_id == first.record.approval_id
    assert joined.record.join_count == 1
    assert (
        joined.card.ok is True
        and joined.card.telegram_message_id == first.record.telegram_message_id
    )
    assert harness.cards.sent_ids == (first.record.approval_id,)  # one card only


async def test_joiner_cap_refuses_the_extra_caller(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path).model_copy(
        update={"gateway": GatewaySettings(max_joiners_per_approval=2)}
    )
    database = await open_database(settings, clock, ids)
    cards = FakeCardSender()
    wired = Harness(database=database, clock=clock, ids=ids, cards=cards, settings=settings)
    try:
        await wired.approvals.open(approval_draft())
        await wired.approvals.open(approval_draft(approval_id="apr_00000000000000a2"))
        await wired.approvals.open(approval_draft(approval_id="apr_00000000000000a3"))

        with pytest.raises(UnslothRemoteError) as excinfo:
            await wired.approvals.open(approval_draft(approval_id="apr_00000000000000a4"))

        assert excinfo.value.code == "rate_limited"
        assert excinfo.value.retry_after_s == 30
        assert len(cards.presented) == 1  # no second card, no second record
        stored = await database.approvals.get_row("apr_00000000000000a1")
        assert stored is not None and stored.join_count == 2
    finally:
        await wired.close()


async def test_a_decided_fingerprint_is_replayed_inside_the_window_only(
    harness: Harness,
) -> None:
    first = approval_draft()
    await harness.approvals.open(first)
    await harness.approvals.decide(first.approval_id, decision="approved", decided_by=OWNER_USER_ID)

    replay = await harness.approvals.open(approval_draft(approval_id="apr_00000000000000a2"))

    assert replay.outcome == "replayed"
    assert replay.record.approval_id == first.approval_id
    assert replay.record.state == "approved"
    assert replay.resolvable_until is not None
    assert len(harness.cards.presented) == 1

    harness.clock.advance(REPLAY_WINDOW_S + 1)
    fresh = await harness.approvals.open(approval_draft(approval_id="apr_00000000000000a3"))

    assert fresh.outcome == "created"
    assert fresh.record.approval_id == "apr_00000000000000a3"
    assert len(harness.cards.presented) == 2  # a new card for a new action window


# --------------------------------------------------------------------------- #
# Fail-closed delivery
# --------------------------------------------------------------------------- #


async def test_undeliverable_card_expires_the_record_and_fails_closed(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    database = await open_database(settings, clock, ids)
    cards = FakeCardSender(fail=True)
    wired = Harness(database=database, clock=clock, ids=ids, cards=cards, settings=settings)
    try:
        opened = await wired.approvals.open(approval_draft())

        assert opened.card.ok is False
        assert opened.card.error_code == "telegram_unavailable"
        stored = await database.approvals.get_row(opened.record.approval_id)
        assert stored is not None
        assert stored.state == "expired"
        assert stored.expired_reason == "undeliverable"
        assert stored.card_state == "failed"

        decision = await wired.approvals.wait(opened.record.approval_id, past(wired))
        assert decision is not None and decision.state is ApprovalState.expired

        rows = await wired.audit_rows()
        assert rows[0].event == APPROVAL_REQUESTED
        assert rows[0].outcome.value == "failed"
        assert rows[0].error_code == "telegram_unavailable"
    finally:
        await wired.close()


async def test_a_sender_that_raises_is_treated_as_undeliverable(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    database = await open_database(settings, clock, ids)
    cards = FakeCardSender(raise_on_present=True)
    wired = Harness(database=database, clock=clock, ids=ids, cards=cards, settings=settings)
    try:
        opened = await wired.approvals.open(approval_draft())

        assert opened.card.ok is False
        stored = await database.approvals.get_row(opened.record.approval_id)
        assert stored is not None and stored.state == "expired"
    finally:
        await wired.close()


# --------------------------------------------------------------------------- #
# Restart rehydration (§3.15)
# --------------------------------------------------------------------------- #


async def test_a_pending_decision_survives_a_restart(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    first = await open_database(settings, clock, ids)
    cards = FakeCardSender()
    first_harness = Harness(database=first, clock=clock, ids=ids, cards=cards, settings=settings)
    draft = approval_draft()
    await first_harness.approvals.open(draft)
    await first_harness.close()

    # A fresh process: new clock, new id generator, same database file. The generator
    # starts above the first process's range so its ids cannot collide with the rows the
    # previous run already wrote (a real generator is random, not a counter).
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
        report = await second_harness.approvals.rehydrate()
        assert report.pending == (draft.approval_id,)
        assert report.expired_due == 0

        stored = await second_harness.approvals.get(draft.approval_id)
        assert stored is not None and stored.state == "pending"

        await second_harness.approvals.decide(
            draft.approval_id, decision="approved", decided_by=OWNER_USER_ID
        )
        decision = await second_harness.approvals.wait(draft.approval_id, past(second_harness))
        assert decision is not None
        assert decision.state is ApprovalState.approved
        assert decision.delivery is DeliveryStatus.first  # nobody reported it before
        assert len(second_harness.cards.presented) == 0  # a card is never re-sent
    finally:
        await second_harness.close()


async def test_a_decision_made_before_the_restart_is_readable_after_it(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    first = await open_database(settings, clock, ids)
    first_harness = Harness(
        database=first, clock=clock, ids=ids, cards=FakeCardSender(), settings=settings
    )
    draft = approval_draft()
    await first_harness.approvals.open(draft)
    await first_harness.approvals.decide(
        draft.approval_id, decision="denied", decided_by=OWNER_USER_ID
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
        decision = await second_harness.approvals.wait(draft.approval_id, past(second_harness))
        assert decision is not None
        assert decision.state is ApprovalState.denied
        assert decision.decided_by == OWNER_USER_ID
    finally:
        await second_harness.close()


async def test_rehydrate_expires_due_and_undeliverable_rows(harness: Harness) -> None:
    await harness.approvals.open(approval_draft(ttl_s=1))
    # A record whose card commit never happened (§3.15 two-phase send, TM-87).
    await harness.database.approvals.create(
        action_fingerprint="e" * 64,
        action="Rotate the logs",
        summary="Archive and truncate.",
        details=None,
        risk="low",
        owner_chat_id=OWNER_CHAT_ID,
        card_sha256="c" * 64,
        card_chars=90,
        now=harness.database.now_epoch(),
        ttl_s=900,
        replay_window_s=REPLAY_WINDOW_S,
        max_joiners=8,
        approval_id="apr_00000000000000e1",
        card_state="failed",
    )
    harness.clock.advance(2)

    report = await harness.approvals.rehydrate()

    assert report.expired_due >= 1
    assert report.expired_undeliverable == 1
    assert report.pending == ()
    undeliverable = await harness.database.approvals.get_row("apr_00000000000000e1")
    assert undeliverable is not None
    assert undeliverable.state == "expired"
    assert undeliverable.expired_reason == "undeliverable"


async def test_rehydrate_expires_a_pending_row_with_no_committed_card(harness: Harness) -> None:
    """TM-87: a crash before/after send but before the id commit must fail closed.

    ``card_state='sent'`` with ``telegram_message_id IS NULL`` is exactly the state left
    by a crash between the row commit and the card-id commit. On rehydration the record
    must expire as ``undeliverable`` instead of staying answerable without a proven card.
    """
    now = harness.database.now_epoch()
    admission = await harness.database.approvals.create(
        action_fingerprint="2" * 64,
        action="Delete 3 old checkpoints",
        summary="The card was never confirmed as sent.",
        details=None,
        risk="low",
        owner_chat_id=OWNER_CHAT_ID,
        card_sha256="c" * 64,
        card_chars=90,
        now=now,
        ttl_s=900,
        replay_window_s=REPLAY_WINDOW_S,
        max_joiners=8,
        approval_id="apr_00000000000000e2",
    )
    assert admission.record is not None
    assert admission.record.card_state == "sent"
    assert admission.record.telegram_message_id is None

    report = await harness.approvals.rehydrate()

    assert report.pending == ()
    assert report.expired_undeliverable == 1
    row = await harness.database.approvals.get_row("apr_00000000000000e2")
    assert row is not None
    assert row.state == "expired"
    assert row.expired_reason == "undeliverable"
    assert row.card_state == "failed"
    assert row.decided_at is None

    stale = await harness.approvals.decide(
        "apr_00000000000000e2", decision="approved", decided_by=OWNER_USER_ID
    )
    assert stale.state is ApprovalState.expired
    assert stale.delivery is DeliveryStatus.repeat
    stored = await harness.database.approvals.get_row("apr_00000000000000e2")
    assert stored is not None and stored.state == "expired"
    rows = await harness.audit_rows()
    assert not [row for row in rows if row.event == APPROVAL_DECIDED]


# --------------------------------------------------------------------------- #
# Emergency revocation (H-3)
# --------------------------------------------------------------------------- #


async def test_revocation_expires_pending_records_and_wakes_waiters(harness: Harness) -> None:
    first = approval_draft()
    second = approval_draft(approval_id="apr_00000000000000a2", fingerprint="a" * 64)
    await harness.approvals.open(first)
    await harness.approvals.open(second)
    await harness.questions.open(question_draft())

    expired = await harness.approvals.revoke()
    revoked_questions = await harness.questions.revoke()

    assert expired == 2
    assert revoked_questions == 1

    decision = await harness.approvals.wait(first.approval_id, past(harness))
    assert decision is not None and decision.state is ApprovalState.expired
    stored = await harness.database.approvals.get_row(first.approval_id)
    assert stored is not None and stored.expired_reason == "token_rotated"

    question = await harness.questions.get("qst_00000000000000b1")
    assert question is not None and question.state == "expired"
    assert question.expired_reason == "token_rotated"
    assert await harness.questions.wait("qst_00000000000000b1", past(harness)) is None

    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 2


async def test_revoke_does_not_re_audit_a_row_expired_by_another_reason(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout expiry racing with revocation is not audited as ``token_rotated``."""
    draft = approval_draft()
    await harness.approvals.open(draft)
    repository = harness.database.approvals
    original = repository.expire_pending

    async def racing_expire_pending(*, now: int, reason: str) -> int:
        await repository.expire_due(now=harness.database.now_epoch() + 10_000)
        return await original(now=now, reason=reason)

    monkeypatch.setattr(repository, "expire_pending", racing_expire_pending)

    assert await harness.approvals.revoke(reason="token_rotated") == 0
    row = await repository.get_row(draft.approval_id)
    assert row is not None and row.state == "expired" and row.expired_reason == "timeout"
    rows = await harness.audit_rows()
    assert not [row for row in rows if row.event == APPROVAL_EXPIRED]


async def test_cancel_is_best_effort_and_never_raises(harness: Harness) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)

    await harness.approvals.cancel(draft.approval_id, "token_rotated")

    assert harness.cards.cancelled == [(draft.approval_id, "token_rotated")]


# --------------------------------------------------------------------------- #
# Lazy timeout expiry audit, both report paths (P7-5b, defect D-1)
# --------------------------------------------------------------------------- #


async def test_expiry_observed_by_blocking_wait_audits_exactly_once(harness: Harness) -> None:
    """A blocking ``wait`` that observes the lazy timeout writes one expiry row."""
    draft = approval_draft(ttl_s=60)
    await harness.approvals.open(draft)

    waiter = asyncio.create_task(harness.approvals.wait(draft.approval_id, future(harness, 0.05)))
    for _ in range(200):
        if harness.latch.pending == 1:
            break
        await asyncio.sleep(0.001)
    assert harness.latch.pending == 1  # the call is blocked on the pending record

    harness.clock.advance(61)  # the approval expires while the call is blocked
    expired = await asyncio.wait_for(waiter, timeout=5)

    assert expired is not None
    assert expired.state is ApprovalState.expired
    assert expired.decided_by == 0  # nobody decided it
    assert expired.delivery is DeliveryStatus.first

    rows = await harness.audit_rows()
    expired_rows = [row for row in rows if row.event == APPROVAL_EXPIRED]
    assert len(expired_rows) == 1
    assert expired_rows[0].approval_id == draft.approval_id
    assert expired_rows[0].decision == "expired"
    assert expired_rows[0].outcome.value == "ok"

    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "timeout"
    assert stored.delivered_at is not None

    # A repeat report after the expiry adds no second expiry audit.
    repeat = await harness.approvals.wait(draft.approval_id, past(harness))
    assert repeat is not None
    assert repeat.state is ApprovalState.expired
    assert repeat.delivery is DeliveryStatus.repeat
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 1


async def test_expiry_observed_by_get_and_claim_delivery_audits_exactly_once(
    harness: Harness,
) -> None:
    """The ``wait_for_approval`` resume path (``get`` + ``claim_delivery``) audits once."""
    draft = approval_draft(ttl_s=60)
    await harness.approvals.open(draft)
    harness.clock.advance(61)

    record = await harness.approvals.get(draft.approval_id)
    assert record is not None
    assert record.state == "expired"
    assert record.expired_reason == "timeout"
    # The lazy read alone writes no expiry audit row.
    assert sum(1 for row in await harness.audit_rows() if row.event == APPROVAL_EXPIRED) == 0

    first = await harness.approvals.claim_delivery(draft.approval_id)
    assert first is DeliveryStatus.first
    rows = await harness.audit_rows()
    expired_rows = [row for row in rows if row.event == APPROVAL_EXPIRED]
    assert len(expired_rows) == 1
    assert expired_rows[0].approval_id == draft.approval_id
    assert expired_rows[0].decision == "expired"
    assert expired_rows[0].outcome.value == "ok"

    # A repeated resume reports ``repeat`` and audits nothing new.
    again = await harness.approvals.get(draft.approval_id)
    assert again is not None and again.state == "expired"
    second = await harness.approvals.claim_delivery(draft.approval_id)
    assert second is DeliveryStatus.repeat
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 1
    assert sum(1 for row in rows if row.event == APPROVAL_REQUESTED) == 1


@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_decided_approvals_keep_their_audit_without_expiry_rows(
    harness: Harness, decision: str
) -> None:
    """Decided paths are unchanged: one decision row, no expiry row, repeats quiet."""
    draft = approval_draft()
    await harness.approvals.open(draft)
    await harness.approvals.decide(draft.approval_id, decision=decision, decided_by=OWNER_USER_ID)

    first = await harness.approvals.wait(draft.approval_id, past(harness))
    assert first is not None
    assert first.state is ApprovalState(decision)
    assert first.delivery is DeliveryStatus.first
    repeat = await harness.approvals.wait(draft.approval_id, past(harness))
    assert repeat is not None and repeat.delivery is DeliveryStatus.repeat

    rows = await harness.audit_rows()
    decided = [row for row in rows if row.event == APPROVAL_DECIDED]
    assert len(decided) == 1
    assert decided[0].decision == decision
    assert decided[0].decided_by == OWNER_USER_ID
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 0


async def test_revoked_expiry_is_not_re_audited_on_first_delivery(harness: Harness) -> None:
    """``token_rotated`` is audited by revoke only, never again by claim_delivery."""
    draft = approval_draft()
    await harness.approvals.open(draft)
    assert await harness.approvals.revoke() == 1

    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 1

    assert await harness.approvals.claim_delivery(draft.approval_id) is DeliveryStatus.first
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 1

    # The wait path converges on the same claim and also adds no row.
    decision = await harness.approvals.wait(draft.approval_id, past(harness))
    assert decision is not None
    assert decision.state is ApprovalState.expired
    assert decision.delivery is DeliveryStatus.repeat
    rows = await harness.audit_rows()
    assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 1


async def test_undeliverable_expiry_is_not_re_audited_on_first_delivery(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    """``undeliverable`` is audited by the failed present only, not by claim_delivery."""
    settings = build_settings(tmp_path)
    database = await open_database(settings, clock, ids)
    cards = FakeCardSender(fail=True)
    wired = Harness(database=database, clock=clock, ids=ids, cards=cards, settings=settings)
    try:
        opened = await wired.approvals.open(approval_draft())
        assert opened.card.ok is False

        assert await wired.approvals.claim_delivery(opened.record.approval_id) is (
            DeliveryStatus.first
        )
        rows = await wired.audit_rows()
        assert sum(1 for row in rows if row.event == APPROVAL_EXPIRED) == 0
        requested = [row for row in rows if row.event == APPROVAL_REQUESTED]
        assert len(requested) == 1
        assert requested[0].outcome.value == "failed"
        assert requested[0].error_code == "telegram_unavailable"
    finally:
        await wired.close()


# --------------------------------------------------------------------------- #
# The frozen port path
# --------------------------------------------------------------------------- #


def approval_request(draft: object) -> ApprovalRequest:
    """Build the frozen transport carrier from a draft."""
    return ApprovalRequest(
        approval_id=draft.approval_id,  # type: ignore[attr-defined]
        owner_chat_id=draft.owner_chat_id,  # type: ignore[attr-defined]
        card_text=draft.card_text,  # type: ignore[attr-defined]
        card_sha256=draft.card_sha256,  # type: ignore[attr-defined]
        action_fingerprint=draft.action_fingerprint,  # type: ignore[attr-defined]
        risk=RiskLevel.medium,
        expires_at=draft.expires_at,  # type: ignore[attr-defined]
        origin=draft.origin,  # type: ignore[attr-defined]
    )


async def test_present_requires_the_binding_text_for_a_new_record(harness: Harness) -> None:
    request = approval_request(approval_draft())

    with pytest.raises(ValueError):
        await harness.approvals.present(request)


async def test_present_creates_once_then_never_resends(harness: Harness) -> None:
    draft = approval_draft()
    request = approval_request(draft)

    first = await harness.approvals.present(
        request, text=ApprovalText(action=draft.action, summary=draft.summary)
    )
    second = await harness.approvals.present(request)
    third = await harness.approvals.present(
        request, text=ApprovalText(action=draft.action, summary=draft.summary)
    )

    assert first.ok is True
    assert first.telegram_message_id is not None
    assert second.telegram_message_id == first.telegram_message_id
    assert third.telegram_message_id == first.telegram_message_id
    assert len(harness.cards.presented) == 1


async def test_present_refuses_a_card_that_is_not_bound_to_the_id(harness: Harness) -> None:
    draft = approval_draft()
    await harness.approvals.open(draft)
    other = approval_request(
        approval_draft(approval_id=draft.approval_id, card_text="a different card")
    )

    with pytest.raises(ValueError):
        await harness.approvals.present(other)


async def test_present_on_a_decided_record_never_sends_a_card(harness: Harness) -> None:
    draft = approval_draft()
    await harness.database.approvals.create(
        action_fingerprint=draft.action_fingerprint,
        action=draft.action,
        summary=draft.summary,
        details=draft.details,
        risk="medium",
        owner_chat_id=draft.owner_chat_id,
        card_sha256=draft.card_sha256,
        card_chars=len(draft.card_text),
        now=harness.database.now_epoch(),
        ttl_s=900,
        replay_window_s=REPLAY_WINDOW_S,
        max_joiners=8,
        approval_id=draft.approval_id,
    )
    await harness.approvals.decide(draft.approval_id, decision="approved", decided_by=OWNER_USER_ID)

    receipt = await harness.approvals.present(approval_request(draft))

    assert receipt.ok is False
    assert receipt.error_code == "unknown_approval"
    assert harness.cards.presented == []  # nothing to present, nothing sent


async def test_claim_delivery_rejects_an_unknown_id(harness: Harness) -> None:
    with pytest.raises(UnslothRemoteError) as excinfo:
        await harness.approvals.claim_delivery("apr_00000000000000ff")

    assert excinfo.value.code == "unknown_approval"


async def test_present_attaches_a_card_to_a_pending_record_that_has_none(
    harness: Harness,
) -> None:
    """The two-phase send: a pending row without a message id is presented exactly once."""
    draft = approval_draft()
    await harness.database.approvals.create(
        action_fingerprint=draft.action_fingerprint,
        action=draft.action,
        summary=draft.summary,
        details=draft.details,
        risk="medium",
        owner_chat_id=draft.owner_chat_id,
        card_sha256=draft.card_sha256,
        card_chars=len(draft.card_text),
        now=harness.database.now_epoch(),
        ttl_s=900,
        replay_window_s=REPLAY_WINDOW_S,
        max_joiners=8,
        approval_id=draft.approval_id,
    )

    first = await harness.approvals.present(approval_request(draft))
    second = await harness.approvals.present(approval_request(draft))

    assert first.ok is True
    assert second.telegram_message_id == first.telegram_message_id
    stored = await harness.database.approvals.get_row(draft.approval_id)
    assert stored is not None
    assert stored.telegram_message_id == first.telegram_message_id
    assert len(harness.cards.presented) == 1


def test_service_implements_the_frozen_port(harness: Harness) -> None:
    port: ApprovalPort = harness.approvals
    assert callable(port.present) and callable(port.wait) and callable(port.cancel)


# --------------------------------------------------------------------------- #
# Durable counts (P7-4f, §3.13, M-2)
# --------------------------------------------------------------------------- #


async def test_durable_counts_track_pending_and_created_windows(harness: Harness) -> None:
    first = approval_draft()
    second = approval_draft(approval_id="apr_00000000000000a2", fingerprint="a" * 64)
    await harness.approvals.open(first)
    harness.clock.advance(100)
    await harness.approvals.open(second)

    created_base = int(START.timestamp())
    assert await harness.approvals.pending_count() == 2
    assert await harness.approvals.created_since(created_base) == 2
    assert await harness.approvals.created_since(created_base + 100) == 1
    assert await harness.approvals.created_since(created_base + 101) == 0

    await harness.approvals.decide(first.approval_id, decision="approved", decided_by=OWNER_USER_ID)
    assert await harness.approvals.pending_count() == 1


async def test_durable_counts_are_visible_to_a_fresh_service_after_restart(
    tmp_path: Path, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    settings = build_settings(tmp_path)
    first_db = await open_database(settings, clock, ids)
    first = Harness(
        database=first_db, clock=clock, ids=ids, cards=FakeCardSender(), settings=settings
    )
    await first.approvals.open(approval_draft())
    await first.approvals.open(
        approval_draft(approval_id="apr_00000000000000a2", fingerprint="a" * 64)
    )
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
        assert await second.approvals.pending_count() == 2
        assert await second.approvals.created_since(int(START.timestamp())) == 2
        assert await second.approvals.created_since(int(START.timestamp()) + 1) == 0
    finally:
        await second.close()


# --------------------------------------------------------------------------- #
# No bodies, no tokens (§3.16, G-9)
# --------------------------------------------------------------------------- #


async def test_no_body_or_token_reaches_the_audit_or_the_logs(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    draft = approval_draft()
    await harness.approvals.open(draft)
    await harness.approvals.decide(
        draft.approval_id, decision="approved", decided_by=OWNER_USER_ID, reason=BODY_MARKER
    )
    await harness.approvals.wait(draft.approval_id, past(harness))
    await harness.approvals.rehydrate()

    rows = await harness.audit_rows()
    assert rows
    for row in rows:
        rendered = repr(row)
        assert BODY_MARKER not in rendered
        assert "urg_" not in rendered
        assert "sk-unsloth-" not in rendered
        assert "Bearer" not in rendered
        # The card is represented by its digest only.
        assert row.sha256 != draft.card_text
        if row.sha256 is not None:
            assert row.sha256 == card_digest(draft.card_text) or len(row.sha256) == 64

    assert BODY_MARKER not in caplog.text
    assert draft.summary not in caplog.text
