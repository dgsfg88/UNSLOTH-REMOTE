"""Events integration: bus, journal and latch wired to the real repository (criterion 5).

The bus is at-most-once and never the source of truth (``INTERFACES.md`` §4.3.3). These
tests prove delivery, per-subscriber drop accounting, durable body-free journal rows and
the storage-first single-resolution latch against the real ``events`` table.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from core_support import RecordingHandler, event_tasks, notify_event, until

from unsloth_remote.config import EventSettings
from unsloth_remote.events import (
    FORBIDDEN_PAYLOAD_KEYS,
    EventBus,
    EventFactory,
    EventJournal,
    RepositoryJournalStore,
    SingleResolutionLatch,
)
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.ports import ApprovalState, Decision, DeliveryStatus
from unsloth_remote.storage import Database

pytestmark = pytest.mark.integration


def _bus(
    database: Database, clock: ManualClock, settings: EventSettings
) -> tuple[EventBus, EventJournal]:
    """Build a bus plus journal over the real journal repository."""
    journal = EventJournal(
        RepositoryJournalStore(database.events_journal), clock=clock, settings=settings
    )
    return EventBus(settings, journal=journal), journal


async def test_delivery_and_journal_persistence_are_independent(
    database: Database,
    clock: ManualClock,
    ids: SequenceIdGenerator,
) -> None:
    event_settings = EventSettings(queue_size=64)
    bus, journal = _bus(database, clock, event_settings)
    factory = EventFactory(clock=clock, ids=ids)
    first = RecordingHandler()
    second = RecordingHandler()
    bus.subscribe("gateway.notify.requested", first)
    bus.subscribe("gateway.notify.requested", second)

    await bus.start()
    try:
        for number in range(1, 4):
            bus.publish(notify_event(factory, number=number))
        await bus.drain(2.0)
        await journal.drain(2.0)

        assert first.names == ["gateway.notify.requested"] * 3
        assert second.names == ["gateway.notify.requested"] * 3
        stats = bus.stats
        assert stats.published == 3
        assert stats.delivered == 6
        assert stats.dropped == 0
        assert stats.rejected == 0
        assert stats.subscriptions == 2

        assert journal.written == 3
        assert journal.errors == 0
        assert await database.events_journal.count() == 3

        forbidden = set(FORBIDDEN_PAYLOAD_KEYS)
        for row in await journal.tail(limit=10):
            payload = json.loads(row.payload_json)
            assert not (forbidden & set(payload))
            assert payload["body_sha256"] == "a" * 64
            assert row.corr_id == "corr_0123456789abcdef"
            assert row.origin_module == "mcp"
    finally:
        await bus.stop(2.0)
    assert event_tasks() == set()


async def test_a_full_queue_drops_only_that_subscriber(
    database: Database, clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    event_settings = EventSettings(queue_size=16)
    bus, journal = _bus(database, clock, event_settings)
    factory = EventFactory(clock=clock, ids=ids)
    gate = asyncio.Event()
    slow = RecordingHandler(gate=gate)
    fast = RecordingHandler()
    slow_subscription = bus.subscribe("gateway.notify.requested", slow, queue_size=1)
    bus.subscribe("gateway.notify.requested", fast)

    await bus.start()
    try:
        for number in range(1, 6):
            bus.publish(notify_event(factory, number=number))  # never raises

        stats = bus.stats
        assert stats.published == 5
        assert stats.dropped == 4
        assert slow_subscription.dropped == 4
        assert slow_subscription.errors == 0

        gate.set()
        await bus.drain(2.0)
        assert slow.names == ["gateway.notify.requested"]
        assert fast.names == ["gateway.notify.requested"] * 5
        await journal.drain(2.0)
        assert journal.written == 5
    finally:
        await bus.stop(2.0)
    assert event_tasks() == set()


class _FailingStore:
    """A journal store whose append always fails (the diagnostic-only failure path)."""

    def __init__(self) -> None:
        self.attempts = 0

    async def append(self, row: object) -> None:
        self.attempts += 1
        raise RuntimeError("disk is on fire")

    async def count(self) -> int:
        return 0

    async def tail(self, *, limit: int = 50) -> list[object]:
        return []

    async def prune(self, *, now: int, ttl_s: int, max_rows: int) -> int:
        return 0


async def test_a_journal_failure_never_fails_delivery(
    clock: ManualClock, ids: SequenceIdGenerator
) -> None:
    event_settings = EventSettings(queue_size=16)
    store = _FailingStore()
    journal = EventJournal(store, clock=clock, settings=event_settings)
    bus = EventBus(event_settings, journal=journal)
    factory = EventFactory(clock=clock, ids=ids)
    handler = RecordingHandler()
    bus.subscribe("gateway.notify.requested", handler)

    await bus.start()
    try:
        bus.publish(notify_event(factory))
        await bus.drain(2.0)
        await until(lambda: journal.errors == 1)
        assert handler.names == ["gateway.notify.requested"]
        assert journal.written == 0
        assert store.attempts == 1
        assert bus.stats.delivered == 1
    finally:
        await bus.stop(2.0)
    assert event_tasks() == set()


async def test_latch_is_storage_first_and_resolves_exactly_once(
    database: Database, clock: ManualClock
) -> None:
    admission = await database.approvals.create(
        action_fingerprint="fp-" + "a" * 60,
        action="delete the checkpoint",
        summary="Remove the last checkpoint file",
        details=None,
        risk="medium",
        owner_chat_id=555,
        card_sha256="b" * 64,
        card_chars=100,
        now=clock.epoch(),
        ttl_s=900,
        replay_window_s=300,
        max_joiners=8,
    )
    assert admission.record is not None
    approval_id = admission.record.approval_id
    latch = SingleResolutionLatch(clock=clock)

    waiter = asyncio.create_task(latch.wait(approval_id, clock.monotonic() + 10))
    await asyncio.sleep(0)
    assert latch.resolved(approval_id) is False

    # The decision is committed first; the latch is only a wake-up memo.
    outcome = await database.approvals.decide(
        approval_id, decision="approved", decided_by=555, now=clock.epoch()
    )
    assert outcome.applied is True
    decision = Decision(
        state=ApprovalState.approved,
        decided_at=clock.now(),
        decided_by=555,
        reason=None,
        delivery=DeliveryStatus.first,
    )
    latch.resolve(approval_id, decision)

    assert await asyncio.wait_for(waiter, 2.0) == decision
    assert latch.resolved(approval_id) is True
    assert latch.pending == 0

    # A second resolution keeps the first value and wakes nobody twice.
    latch.resolve(
        approval_id,
        Decision(
            state=ApprovalState.denied,
            decided_at=clock.now(),
            decided_by=999,
            reason="changed my mind",
            delivery=DeliveryStatus.repeat,
        ),
    )
    assert await latch.wait(approval_id, clock.monotonic() + 1) == decision

    record = await database.approvals.get_row(approval_id)
    assert record is not None
    assert record.state == "approved"
    assert record.decided_by == 555

    latch.forget(approval_id)
    assert len(latch) == 0


async def test_a_value_resolved_before_the_wait_is_returned_immediately(
    clock: ManualClock,
) -> None:
    latch = SingleResolutionLatch(clock=clock)
    key = "apr_" + "1" * 16
    decision = Decision(
        state=ApprovalState.approved,
        decided_at=clock.now(),
        decided_by=555,
        reason=None,
        delivery=DeliveryStatus.first,
    )
    latch.resolve(key, decision)

    assert await latch.wait(key, clock.monotonic() + 10) == decision


async def test_an_unresolved_wait_returns_none_at_its_deadline(
    clock: ManualClock,
) -> None:
    latch = SingleResolutionLatch(clock=clock)
    key = "qst_" + "2" * 16

    # A deadline already in the past resolves to None (pending), never an exception.
    assert await latch.wait(key, clock.monotonic() - 1) is None

    with pytest.raises(ValueError):
        latch.wait("not-an-approval-id", clock.monotonic() + 1)
    with pytest.raises(ValueError):
        latch.resolve(
            "fp-" + "a" * 60,
            Decision(
                state=ApprovalState.denied,
                decided_at=clock.now(),
                decided_by=555,
                reason=None,
                delivery=DeliveryStatus.first,
            ),
        )


async def test_forget_keeps_a_blocked_waiter_alive(clock: ManualClock) -> None:
    latch = SingleResolutionLatch(clock=clock)
    key = "apr_" + "3" * 16
    waiter = asyncio.create_task(latch.wait(key, clock.monotonic() + 10))
    await asyncio.sleep(0)

    latch.forget(key)
    decision = Decision(
        state=ApprovalState.expired,
        decided_at=clock.now(),
        decided_by=555,
        reason=None,
        delivery=DeliveryStatus.first,
    )
    latch.resolve(key, decision)
    assert await asyncio.wait_for(waiter, 2.0) == decision

    latch.forget(key)
    assert len(latch) == 0
