"""Approval state machine tests (§3.9, §3.15): atomicity, replay, exhaustion, restart."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from support import open_database

from unsloth_remote.storage import (
    ADMISSION_CREATED,
    ADMISSION_JOINED,
    ADMISSION_REFUSED,
    ADMISSION_REPLAYED,
    Admission,
    Database,
)

pytestmark = pytest.mark.unit

OWNER = 4242


async def _create(database: Database, clock, **overrides) -> Admission:
    """Create an approval with the frozen defaults plus any override."""
    fields = {
        "action_fingerprint": "fp-1",
        "action": "delete the checkpoint",
        "summary": "Removes the last checkpoint file",
        "details": "path is not shown to the model",
        "risk": "high",
        "owner_chat_id": OWNER,
        "card_sha256": "b" * 64,
        "card_chars": 210,
        "now": clock.epoch(),
        "ttl_s": 900,
        "replay_window_s": 300,
        "max_joiners": 8,
    }
    fields.update(overrides)
    return await database.approvals.create(**fields)  # type: ignore[arg-type]


async def test_create_inserts_pending_record(database: Database, clock) -> None:
    """A first request creates one pending row with the frozen defaults."""
    admission = await _create(database, clock)
    assert admission.outcome == ADMISSION_CREATED
    record = admission.record
    assert record is not None
    assert record.state == "pending"
    assert record.join_count == 0
    assert record.delivery_count == 0
    assert record.card_state == "sent"
    assert record.expires_at == clock.epoch() + 900
    assert record.terminal_at is None
    assert record.decided_by is None
    assert record.schema_version == 1


async def test_second_request_joins_the_pending_record(database: Database, clock) -> None:
    """Same fingerprint while pending joins the record; no second row, no new card."""
    first = await _create(database, clock)
    second = await _create(database, clock)
    assert first.record is not None
    assert second.outcome == ADMISSION_JOINED
    assert second.record is not None
    assert second.record.approval_id == first.record.approval_id
    assert second.join_count == 1
    assert await database.approvals.count_pending() == 1


async def test_joiner_cap_is_refused_without_changing_the_record(database: Database, clock) -> None:
    """Beyond ``max_joiners`` the call is refused with ``rate_limited`` (L-6)."""
    first = await _create(database, clock, max_joiners=2)
    assert first.record is not None
    joined = await _create(database, clock, max_joiners=2)
    joined_again = await _create(database, clock, max_joiners=2)
    refused = await _create(database, clock, max_joiners=2)

    assert joined.outcome == ADMISSION_JOINED
    assert joined_again.join_count == 2
    assert refused.outcome == ADMISSION_REFUSED
    assert refused.refusal_code == "rate_limited"
    assert refused.record is not None
    assert refused.join_count == 2
    stored = await database.approvals.get_row(first.record.approval_id)
    assert stored is not None
    assert stored.join_count == 2


async def test_approve_wins_once(database: Database, clock) -> None:
    """The guarded update decides once; ``terminal_at`` and ``decided_by`` are set."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id

    outcome = await database.approvals.decide(
        approval_id, decision="approved", decided_by=OWNER, now=clock.epoch(), reason="ok"
    )
    assert outcome.applied is True
    assert outcome.record is not None
    assert outcome.record.state == "approved"
    assert outcome.record.decided_by == OWNER
    assert outcome.record.decided_at == clock.epoch()
    assert outcome.record.terminal_at == clock.epoch()
    assert outcome.record.reason == "ok"
    assert outcome.previous_state == "pending"


async def test_double_click_changes_nothing(database: Database, clock) -> None:
    """A second tap is acknowledged and applies nothing (§3.9 rule 2)."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id

    first = await database.approvals.decide(
        approval_id, decision="denied", decided_by=OWNER, now=clock.epoch()
    )
    second = await database.approvals.decide(
        approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
    )
    assert first.applied is True
    assert second.applied is False
    assert second.previous_state == "denied"
    stored = await database.approvals.get_row(approval_id)
    assert stored is not None
    assert stored.state == "denied"
    assert stored.decided_by == OWNER


async def test_decide_before_expiry_only(database: Database, clock) -> None:
    """A tap after ``expires_at`` cannot decide and sees the lazy expiry (§3.9 rule 3)."""
    admission = await _create(database, clock, ttl_s=60)
    assert admission.record is not None
    deadline = admission.record.expires_at
    clock.advance(61)
    outcome = await database.approvals.decide(
        admission.record.approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
    )
    assert outcome.applied is False
    assert outcome.record is not None
    assert outcome.record.state == "expired"
    assert outcome.record.expired_reason == "timeout"
    assert outcome.record.terminal_at == deadline
    assert outcome.record.decided_by is None


async def test_expire_due_uses_the_deadline_as_terminal(database: Database, clock) -> None:
    """Expiry is monotonic and anchored on ``expires_at``, not on ``now``."""
    admission = await _create(database, clock, ttl_s=30)
    assert admission.record is not None
    deadline = admission.record.expires_at
    clock.advance(31)

    assert await database.approvals.expire_due(now=clock.epoch()) == 1
    stored = await database.approvals.get_row(admission.record.approval_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "timeout"
    assert stored.terminal_at == deadline
    # Idempotent: a second sweep changes nothing.
    assert await database.approvals.expire_due(now=clock.epoch()) == 0


async def test_expired_record_is_still_resolvable_inside_the_window(
    database: Database, clock
) -> None:
    """``expired`` is reportable inside one window and grants nothing (H-1)."""
    admission = await _create(database, clock, ttl_s=30)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    clock.advance(31)
    await database.approvals.expire_due(now=clock.epoch())

    inside = await database.approvals.get(approval_id, now=clock.epoch(), replay_window_s=300)
    assert inside is not None
    assert inside.state == "expired"

    clock.advance(301)
    outside = await database.approvals.get(approval_id, now=clock.epoch(), replay_window_s=300)
    assert outside is None


async def test_replay_returns_the_same_record_within_the_window(database: Database, clock) -> None:
    """A repeated request reports the decision and never creates a second card."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.approvals.decide(
        approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
    )

    replay = await _create(database, clock)
    assert replay.outcome == ADMISSION_REPLAYED
    assert replay.record is not None
    assert replay.record.approval_id == approval_id
    assert replay.record.state == "approved"
    assert await database.approvals.count_created_since(0) == 1


async def test_replay_denied_inside_window_replays_denial(database: Database, clock) -> None:
    """A denied decision inside the window replays the same record (no second card)."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.approvals.decide(
        approval_id, decision="denied", decided_by=OWNER, now=clock.epoch()
    )

    replay = await _create(database, clock)
    assert replay.outcome == ADMISSION_REPLAYED
    assert replay.record is not None
    assert replay.record.approval_id == approval_id
    assert replay.record.state == "denied"
    assert await database.approvals.count_created_since(0) == 1


async def test_replay_window_is_anchored_on_decided_at(database: Database, clock) -> None:
    """The replay window counts from ``terminal_at`` (the decision), not ``created_at``."""
    admission = await _create(database, clock, ttl_s=900)
    assert admission.record is not None
    clock.advance(600)
    await database.approvals.decide(
        admission.record.approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
    )
    clock.advance(299)
    inside = await _create(database, clock)
    assert inside.outcome == ADMISSION_REPLAYED
    assert inside.record is not None
    assert inside.record.approval_id == admission.record.approval_id

    clock.advance(2)
    outside = await _create(database, clock)
    assert outside.outcome == ADMISSION_CREATED
    assert outside.record is not None
    assert outside.record.approval_id != admission.record.approval_id
    assert outside.record.state == "pending"


@pytest.mark.parametrize("expired_reason", ["timeout", "undeliverable", "token_rotated"])
async def test_expired_fingerprint_creates_a_new_record(
    database: Database, clock, expired_reason: str
) -> None:
    """An expired record never replays: same fingerprint mints a new id/card (TM-37A)."""
    admission = await _create(database, clock, ttl_s=30)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    if expired_reason == "timeout":
        clock.advance(31)
        assert await database.approvals.expire_due(now=clock.epoch()) == 1
    elif expired_reason == "undeliverable":
        assert await database.approvals.mark_card_failed(approval_id, now=clock.epoch())
    else:
        assert (
            await database.approvals.expire_pending(now=clock.epoch(), reason="token_rotated") == 1
        )
    old = await database.approvals.get_row(approval_id)
    assert old is not None
    assert old.state == "expired"
    assert old.expired_reason == expired_reason

    fresh = await _create(database, clock, ttl_s=30)
    assert fresh.outcome == ADMISSION_CREATED
    assert fresh.record is not None
    assert fresh.record.approval_id != approval_id
    assert fresh.record.state == "pending"
    assert fresh.record.card_state == "sent"
    assert fresh.record.terminal_at is None
    assert await database.approvals.count_pending() == 1
    assert await database.approvals.count_created_since(0) == 2


async def test_replay_outside_the_window_creates_a_new_record(database: Database, clock) -> None:
    """Past ``terminal_at + approval_replay_window_s`` the old decision is unknown (H-1)."""
    admission = await _create(database, clock)
    assert admission.record is not None
    await database.approvals.decide(
        admission.record.approval_id,
        decision="denied",
        decided_by=OWNER,
        now=clock.epoch(),
    )
    clock.advance(301)

    fresh = await _create(database, clock)
    assert fresh.outcome == ADMISSION_CREATED
    assert fresh.record is not None
    assert fresh.record.approval_id != admission.record.approval_id
    assert fresh.record.state == "pending"


async def test_pending_fingerprint_is_unique(database: Database, clock) -> None:
    """The partial unique index allows exactly one pending row per fingerprint."""
    first = await _create(database, clock, action_fingerprint="fp-unique")
    second = await _create(database, clock, action_fingerprint="fp-unique")
    assert first.record is not None
    assert second.record is not None
    assert first.record.approval_id == second.record.approval_id
    total = await database.approvals.count_created_since(0)
    assert total == 1


async def test_two_different_fingerprints_coexist(database: Database, clock) -> None:
    """Different actions are different approvals and both stay pending."""
    first = await _create(database, clock, action_fingerprint="fp-a")
    second = await _create(database, clock, action_fingerprint="fp-b")
    assert first.record is not None
    assert second.record is not None
    assert first.record.approval_id != second.record.approval_id
    assert await database.approvals.count_pending() == 2


async def test_revocation_expires_every_pending_record(database: Database, clock) -> None:
    """Emergency revocation (H-3) expires pending rows with ``token_rotated``."""
    await _create(database, clock, action_fingerprint="fp-a")
    await _create(database, clock, action_fingerprint="fp-b")
    assert await database.approvals.expire_pending(now=clock.epoch(), reason="token_rotated") == 2
    rows = await database.read(
        lambda conn: tuple(
            conn.execute(
                sa.text("SELECT state, expired_reason, terminal_at FROM gateway_approvals")
            ).all()
        )
    )
    assert all(row[0] == "expired" for row in rows)
    assert all(row[1] == "token_rotated" for row in rows)
    assert all(row[2] == clock.epoch() for row in rows)
    assert await database.approvals.count_pending() == 0


async def test_undeliverable_card_fails_closed(database: Database, clock) -> None:
    """A card whose commit never happened can never look answerable (TM-87)."""
    admission = await _create(database, clock, card_state="failed")
    assert admission.record is not None
    assert await database.approvals.fail_unsent_cards(now=clock.epoch()) == 1
    stored = await database.approvals.get_row(admission.record.approval_id)
    assert stored is not None
    assert stored.state == "expired"
    assert stored.expired_reason == "undeliverable"
    assert stored.card_state == "failed"


async def test_mark_card_failed_expires_one_record(database: Database, clock) -> None:
    """The two-phase send can fail one record without touching the others."""
    first = await _create(database, clock, action_fingerprint="fp-a")
    second = await _create(database, clock, action_fingerprint="fp-b")
    assert first.record is not None
    assert second.record is not None
    assert await database.approvals.mark_card_failed(first.record.approval_id, now=clock.epoch())
    stored = await database.approvals.get_row(first.record.approval_id)
    assert stored is not None
    assert stored.state == "expired"
    other = await database.approvals.get_row(second.record.approval_id)
    assert other is not None
    assert other.state == "pending"


async def test_card_id_is_stored_once(database: Database, clock) -> None:
    """``telegram_message_id`` is written once; a card is never re-sent (§3.15)."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    assert await database.approvals.attach_card(approval_id, telegram_message_id=77) is True
    assert await database.approvals.attach_card(approval_id, telegram_message_id=88) is False
    stored = await database.approvals.get_row(approval_id)
    assert stored is not None
    assert stored.telegram_message_id == 77


async def test_delivery_is_marked_once_and_counted(database: Database, clock) -> None:
    """``delivered_at`` moves once; ``delivery_count`` counts every report."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.approvals.decide(
        approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
    )

    first = await database.approvals.mark_delivered(approval_id, now=clock.epoch())
    second = await database.approvals.mark_delivered(approval_id, now=clock.epoch() + 5)
    assert first.first is True
    assert first.known is True
    assert second.first is False
    stored = await database.approvals.get_row(approval_id)
    assert stored is not None
    assert stored.delivered_at == clock.epoch()
    assert stored.delivery_count == 2
    unknown = await database.approvals.mark_delivered("apr_ffffffffffffffff", now=1)
    assert unknown.known is False


async def test_close_due_respects_retention(database: Database, clock) -> None:
    """Retention closes rows after ``terminal_at + retention_s`` and discloses nothing."""
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.approvals.decide(
        approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
    )

    assert await database.approvals.close_due(now=clock.epoch() + 100, retention_s=86400) == 0
    assert await database.approvals.close_due(now=clock.epoch() + 86401, retention_s=86400) == 1
    stored = await database.approvals.get_row(approval_id)
    assert stored is not None
    assert stored.state == "closed"
    assert stored.closed_at == clock.epoch() + 86401
    # A closed record answers "unknown": retention discloses no decision (H-1).
    assert (
        await database.approvals.get(approval_id, now=clock.epoch() + 86401, replay_window_s=3600)
        is None
    )


async def test_pending_survives_a_restart(settings, clock, ids) -> None:
    """A pending record is reloaded after a restart and can still be decided (§3.15)."""
    database = await open_database(settings, clock, ids)
    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id
    await database.aclose()

    reopened = await open_database(settings, clock, ids)
    try:
        pending = await reopened.approvals.list_pending(now=clock.epoch())
        assert [record.approval_id for record in pending] == [approval_id]
        outcome = await reopened.approvals.decide(
            approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
        )
        assert outcome.applied is True
    finally:
        await reopened.aclose()


async def test_expired_stays_expired_across_a_restart(settings, clock, ids) -> None:
    """``expires_at <= now`` can never return to pending, even after a restart."""
    database = await open_database(settings, clock, ids)
    admission = await _create(database, clock, ttl_s=10)
    assert admission.record is not None
    await database.approvals.expire_due(now=clock.epoch() + 11)
    await database.aclose()

    reopened = await open_database(settings, clock, ids)
    try:
        assert await reopened.approvals.list_pending(now=clock.epoch() + 11) == ()
        stored = await reopened.approvals.get_row(admission.record.approval_id)
        assert stored is not None
        assert stored.state == "expired"
    finally:
        await reopened.aclose()


async def test_decided_by_is_required(database: Database, clock) -> None:
    """A decision without an owner id is a programming error (M-9)."""
    admission = await _create(database, clock)
    assert admission.record is not None
    with pytest.raises(ValueError):
        await database.approvals.decide(
            admission.record.approval_id, decision="approved", decided_by=0, now=clock.epoch()
        )
    with pytest.raises(ValueError):
        await database.approvals.decide(
            admission.record.approval_id, decision="maybe", decided_by=OWNER, now=clock.epoch()
        )


async def test_get_expires_lazily(database: Database, clock) -> None:
    """§3.9 rule 3: a read just past the deadline reports ``expired``, not pending."""
    admission = await _create(database, clock, ttl_s=10)
    assert admission.record is not None
    deadline = admission.record.expires_at
    clock.advance(11)

    record = await database.approvals.get(
        admission.record.approval_id, now=clock.epoch(), replay_window_s=300
    )
    assert record is not None
    assert record.state == "expired"
    assert record.expired_reason == "timeout"
    assert record.terminal_at == deadline
    # The lazy path persisted the expiry, not just rewrote it in memory.
    stored = await database.approvals.get_row(admission.record.approval_id)
    assert stored is not None
    assert stored.state == "expired"
    # Lazy ``get`` still reports the expiry for the existing id inside the window,
    # but a repeated ``request_approval`` for that fingerprint never replays an
    # expired record: it mints a new record/card (§3.7.2, TM-37A).
    still_inside = await database.approvals.get(
        admission.record.approval_id, now=clock.epoch(), replay_window_s=300
    )
    assert still_inside is not None
    assert still_inside.state == "expired"
    fresh = await _create(database, clock, ttl_s=10)
    assert fresh.outcome == ADMISSION_CREATED
    assert fresh.record is not None
    assert fresh.record.approval_id != admission.record.approval_id
    assert fresh.record.state == "pending"


async def test_unknown_id_is_not_resolvable(database: Database, clock) -> None:
    """An id that never existed answers ``unknown_approval`` (``None`` here)."""
    assert (
        await database.approvals.get("apr_0123456789abcdef", now=clock.epoch(), replay_window_s=300)
        is None
    )


async def test_concurrent_decisions_apply_exactly_once(database: Database, clock) -> None:
    """Two racing taps cannot both win: the guarded ``UPDATE`` is the only authority."""
    import asyncio

    admission = await _create(database, clock)
    assert admission.record is not None
    approval_id = admission.record.approval_id

    outcomes = await asyncio.gather(
        database.approvals.decide(
            approval_id, decision="approved", decided_by=OWNER, now=clock.epoch()
        ),
        database.approvals.decide(
            approval_id, decision="denied", decided_by=OWNER, now=clock.epoch()
        ),
    )
    assert sum(1 for outcome in outcomes if outcome.applied) == 1
    stored = await database.approvals.get_row(approval_id)
    assert stored is not None
    assert stored.state in {"approved", "denied"}
    # The losing call reports the winner's state, it does not overwrite it.
    loser = next(outcome for outcome in outcomes if not outcome.applied)
    assert loser.record is not None
    assert loser.record.state == stored.state


async def test_concurrent_creates_never_duplicate_a_pending_row(database: Database, clock) -> None:
    """The partial unique index plus the single writer allow exactly one pending row."""
    import asyncio

    results = await asyncio.gather(
        *(_create(database, clock, action_fingerprint="fp-race") for _ in range(6))
    )
    assert sum(1 for result in results if result.outcome == ADMISSION_CREATED) == 1
    assert sum(1 for result in results if result.outcome == ADMISSION_JOINED) == 5
    assert await database.approvals.count_pending() == 1


async def test_caller_supplied_id_is_validated(database: Database, clock) -> None:
    """A malformed ``approval_id`` from the gateway is rejected before the write."""
    with pytest.raises(ValueError):
        await _create(database, clock, approval_id="apr_NOTHEX")
    admission = await _create(database, clock, approval_id="apr_0123456789abcdef")
    assert admission.record is not None
    assert admission.record.approval_id == "apr_0123456789abcdef"
