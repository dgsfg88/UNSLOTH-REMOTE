"""Bus semantics: delivery, isolation, overflow, cancellation, shutdown, journal."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from event_support import (
    FakeJournalStore,
    FrozenClock,
    RecordingHandler,
    build_events_settings,
    running,
    until,
    worker_task_names,
)

from unsloth_remote.config import EventSettings
from unsloth_remote.events import EventBus, EventFactory, EventJournal
from unsloth_remote.ports import ApprovalState, DeliveryStatus, Event

pytestmark = pytest.mark.unit

LOGGER = "unsloth_remote.events"


def _event_names(records: list[logging.LogRecord]) -> list[str]:
    """Return the log message of every captured record."""
    return [record.getMessage() for record in records]


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #


async def test_publish_delivers_to_matching_subscribers(
    bus: EventBus, handler: RecordingHandler, make_event: Any
) -> None:
    """One published event reaches one subscriber that asked for its name."""
    async with running(bus):
        bus.subscribe("chat.cancelled", handler)
        event = make_event("chat.cancelled")
        bus.publish(event)
        await bus.drain(2)
    assert handler.received == [event]
    assert bus.stats.delivered == 1


async def test_subscription_filters_other_names(bus: EventBus, make_event: Any) -> None:
    """A subscriber only receives the names it registered for."""
    cancelled = RecordingHandler()
    failed = RecordingHandler()
    async with running(bus):
        bus.subscribe("chat.cancelled", cancelled)
        bus.subscribe(("chat.failed", "chat.completed"), failed)
        bus.publish(make_event("chat.cancelled"))
        bus.publish(make_event("chat.failed"))
        await bus.drain(2)
    assert cancelled.names == ["chat.cancelled"]
    assert failed.names == ["chat.failed"]


async def test_fifo_order_per_subscription(bus: EventBus, make_event: Any) -> None:
    """Delivery is FIFO per subscription (§4.3.3)."""
    handler = RecordingHandler()
    async with running(bus):
        bus.subscribe("chat.completed", handler)
        events = [make_event("chat.completed") for _ in range(5)]
        for event in events:
            bus.publish(event)
        await bus.drain(2)
    assert handler.received == events


async def test_publish_before_start_is_delivered_after_start(
    bus: EventBus, handler: RecordingHandler, make_event: Any
) -> None:
    """Publishing to a stopped bus queues the event instead of losing it."""
    bus.subscribe("chat.cancelled", handler)
    event = make_event("chat.cancelled")
    bus.publish(event)
    assert handler.calls == 0
    await bus.start()
    await bus.drain(2)
    await bus.stop(1)
    assert handler.received == [event]


async def test_at_most_once_with_duplicate_names(
    bus: EventBus, handler: RecordingHandler, make_event: Any
) -> None:
    """One event is delivered once even when the name is registered twice."""
    async with running(bus):
        bus.subscribe(("chat.cancelled", "chat.cancelled"), handler)
        events = [make_event("chat.cancelled") for _ in range(5)]
        for event in events:
            bus.publish(event)
        await bus.drain(2)
    assert handler.received == events
    assert len({event.event_id for event in handler.received}) == 5


async def test_unrouted_event_is_counted_not_an_error(
    bus: EventBus, make_event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """An event with no subscriber is normal: counted, journalled, no log noise."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    async with running(bus):
        bus.publish(make_event("studio.catalog.refreshed"))
        await bus.drain(1)
    assert bus.stats.unrouted == 1
    assert bus.stats.rejected == 0
    assert caplog.records == []


# --------------------------------------------------------------------------- #
# Isolation
# --------------------------------------------------------------------------- #


async def test_handler_exception_is_isolated_and_counted(
    bus: EventBus, make_event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A raising handler is counted, logged and skipped; the subscription continues."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    flaky = RecordingHandler(fail_with=RuntimeError, fail_times=1)
    async with running(bus):
        subscription = bus.subscribe("chat.cancelled", flaky)
        first = make_event("chat.cancelled")
        second = make_event("chat.cancelled")
        bus.publish(first)
        bus.publish(second)
        await bus.drain(2)
    assert flaky.received == [second]
    assert subscription.errors == 1
    assert bus.stats.handler_errors == 1
    assert "events.handler_error" in _event_names(caplog.records)
    for record in caplog.records:
        # Never the exception text: it can carry a body or a path (§9.2, §4.4.1).
        assert record.exc_info is None
        assert "handler failure for the test" not in record.getMessage()


async def test_slow_subscriber_cannot_stall_another(bus: EventBus, make_event: Any) -> None:
    """A blocked handler holds only its own queue; a healthy one keeps receiving."""
    gate = asyncio.Event()
    slow = RecordingHandler(gate=gate)
    fast = RecordingHandler()
    async with running(bus):
        bus.subscribe("chat.cancelled", slow)
        bus.subscribe("chat.cancelled", fast)
        bus.publish(make_event("chat.cancelled"))
        bus.publish(make_event("chat.cancelled"))
        await until(lambda: len(fast.received) == 2)
        assert slow.calls == 1
        assert slow.received == []
        gate.set()
        await bus.drain(2)
    assert len(slow.received) == 2


async def test_handler_timeout_is_counted_and_the_bus_recovers(
    clock: FrozenClock, journal: EventJournal, make_event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A handler over ``events.subscriber_timeout_s`` is cancelled and the worker lives."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    settings = EventSettings(subscriber_timeout_s=1)
    slow = RecordingHandler(delay=30)
    bus = EventBus(settings, journal=journal)
    async with running(bus) as started:
        subscription = started.subscribe("chat.cancelled", slow)
        started.publish(make_event("chat.cancelled"))
        await until(lambda: subscription.errors == 1, tries=20000)
        assert slow.cancelled is True
        started.publish(make_event("chat.cancelled"))
        await until(lambda: slow.calls == 2)
        await started.drain(2)
    assert "events.handler_timeout" in _event_names(caplog.records)


async def test_handler_cancelled_error_does_not_kill_the_subscription(
    bus: EventBus, make_event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A ``CancelledError`` raised by a handler is isolated like any other failure."""
    caplog.set_level(logging.ERROR, logger=LOGGER)

    class Cancelling:
        calls = 0

        async def __call__(self, event: Event) -> None:
            self.calls += 1
            if self.calls == 1:
                raise asyncio.CancelledError
            raise RuntimeError("second call fails for the test")

    handler = Cancelling()
    async with running(bus) as started:
        subscription = started.subscribe("chat.cancelled", handler)
        started.publish(make_event("chat.cancelled"))
        started.publish(make_event("chat.cancelled"))
        await bus.drain(2)
        assert handler.calls == 2
        assert subscription.errors == 2
    assert "events.handler_cancelled" in _event_names(caplog.records)


# --------------------------------------------------------------------------- #
# Overflow and drop accounting
# --------------------------------------------------------------------------- #


async def test_full_queue_drops_with_counter_and_warning(
    clock: FrozenClock,
    journal_store: FakeJournalStore,
    make_event: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Overflow drops for that subscriber only, counts it and logs a WARNING."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    settings = build_events_settings(drop_warn_threshold=1)
    journal = EventJournal(journal_store, clock=clock, settings=settings)
    bus = EventBus(settings, journal=journal)
    gate = asyncio.Event()
    blocked = RecordingHandler(gate=gate)
    healthy = RecordingHandler()
    async with running(bus) as started:
        subscription = started.subscribe("chat.cancelled", blocked, queue_size=1)
        started.subscribe("chat.cancelled", healthy)
        first = make_event("chat.cancelled")
        second = make_event("chat.cancelled")
        third = make_event("chat.cancelled")
        started.publish(first)
        await until(lambda: blocked.calls == 1)
        started.publish(second)  # fills the one-slot queue
        started.publish(third)  # dropped, and publish must not raise
        await until(lambda: len(healthy.received) == 3)
        assert subscription.dropped == 1
        assert started.stats.dropped == 1
        gate.set()
        await started.drain(2)
    assert [event.event_id for event in blocked.received] == [first.event_id, second.event_id]
    assert "events.dropped" in _event_names(caplog.records)
    dropped = next(r for r in caplog.records if r.getMessage() == "events.dropped")
    assert dropped.levelno == logging.WARNING
    assert dropped.__dict__["event_name"] == "chat.cancelled"
    assert dropped.__dict__["threshold"] == 1


async def test_drain_timeout_is_logged_and_not_raised(
    bus: EventBus, make_event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A drain that cannot finish logs a WARNING and returns."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    gate = asyncio.Event()
    bus.subscribe("chat.cancelled", RecordingHandler(gate=gate))
    await bus.start()
    try:
        bus.publish(make_event("chat.cancelled"))
        await bus.drain(0.05)
        assert "events.drain_timeout" in _event_names(caplog.records)
    finally:
        gate.set()
        await bus.stop(1)


# --------------------------------------------------------------------------- #
# Shutdown, close and cancellation
# --------------------------------------------------------------------------- #


async def test_close_detaches_and_discards(bus: EventBus, make_event: Any) -> None:
    """``Subscription.close`` detaches, stops the worker and is idempotent."""
    handler = RecordingHandler()
    async with running(bus) as started:
        subscription = started.subscribe("chat.cancelled", handler)
        subscription.close()
        subscription.close()
        started.publish(make_event("chat.cancelled"))
        await asyncio.sleep(0)
        assert started.stats.subscriptions == 0
        assert started.stats.unrouted == 1
    assert handler.calls == 0
    assert worker_task_names() == set()


async def test_stop_drains_and_leaves_no_tasks(
    bus: EventBus, handler: RecordingHandler, make_event: Any
) -> None:
    """``stop`` flushes queued events and awaits every worker."""
    before = {task.get_name() for task in asyncio.all_tasks()}
    bus.subscribe(("chat.cancelled", "chat.completed"), handler)
    await bus.start()
    events = [make_event("chat.cancelled"), make_event("chat.completed")]
    for event in events:
        bus.publish(event)
    await bus.stop(2)
    assert handler.received == events
    leftovers = {task.get_name() for task in asyncio.all_tasks()} - before
    assert leftovers == set()
    assert worker_task_names() == set()


async def test_stop_cancels_a_blocked_handler(bus: EventBus, make_event: Any) -> None:
    """A handler still blocked at shutdown is cancelled and awaited, not orphaned."""
    gate = asyncio.Event()
    handler = RecordingHandler(gate=gate)
    bus.subscribe("chat.cancelled", handler)
    await bus.start()
    bus.publish(make_event("chat.cancelled"))
    await until(lambda: handler.calls == 1)
    await bus.stop(1)
    assert handler.cancelled is True
    assert worker_task_names() == set()


async def test_drain_is_a_no_op_before_start(bus: EventBus) -> None:
    """Draining a stopped bus returns immediately instead of hanging."""
    await bus.drain(0.01)
    assert bus.running is False


async def test_handler_that_closes_its_own_subscription_does_not_orphan_the_worker(
    bus: EventBus, make_event: Any
) -> None:
    """Closing from inside a handler detaches cleanly after the handler returns."""
    seen: list[str] = []
    holder: dict[str, Any] = {}

    class SelfClosing:
        async def __call__(self, event: Event) -> None:
            seen.append(event.name)
            holder["subscription"].close()

    async with running(bus) as started:
        holder["subscription"] = started.subscribe("chat.cancelled", SelfClosing())
        started.publish(make_event("chat.cancelled"))
        await until(lambda: started.stats.subscriptions == 0)
        await asyncio.sleep(0)
    assert seen == ["chat.cancelled"]
    assert worker_task_names() == set()


async def test_start_and_stop_are_idempotent(bus: EventBus) -> None:
    """Starting twice or stopping twice never leaks a second worker."""
    await bus.start()
    await bus.start()
    assert worker_task_names() == {"events-journal"}  # no subscriptions yet
    await bus.stop(1)
    await bus.stop(1)
    assert bus.running is False


# --------------------------------------------------------------------------- #
# Rejected publishes
# --------------------------------------------------------------------------- #


async def test_unknown_name_is_rejected_without_raising(
    bus: EventBus, handler: RecordingHandler, make_event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """``publish`` never raises (§4.3.3): an unknown name is counted and logged."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    event = make_event("chat.cancelled")
    bogus = Event(
        event_id=event.event_id,
        name="chat.unknown",
        occurred_at=event.occurred_at,
        seq=event.seq,
        corr_id=event.corr_id,
        causation_id=None,
        origin_module="test",
        payload=event.payload,
    )
    async with running(bus) as started:
        started.subscribe("chat.cancelled", handler)
        started.publish(bogus)
        await started.drain(1)
    assert started.stats.rejected == 1
    assert handler.received == []
    assert "events.payload_rejected" in _event_names(caplog.records)


async def test_mismatched_payload_is_rejected_without_raising(
    bus: EventBus, factory: EventFactory, make_event: Any
) -> None:
    """A payload that does not belong to the name is dropped, never raised."""
    other = make_event("chat.completed")
    event = Event(
        event_id=other.event_id,
        name="chat.cancelled",
        occurred_at=other.occurred_at,
        seq=other.seq,
        corr_id=other.corr_id,
        causation_id=None,
        origin_module="test",
        payload=other.payload,
    )
    handler = RecordingHandler()
    async with running(bus) as started:
        started.subscribe("chat.cancelled", handler)
        started.publish(event)
        await started.drain(1)
    assert started.stats.rejected == 1
    assert handler.received == []


def test_subscribe_rejects_unknown_names_and_bad_queue_sizes(bus: EventBus) -> None:
    """Registration is where a §4.3.2 defect is allowed to be loud."""
    with pytest.raises(ValueError, match="4.3.2"):
        bus.subscribe("chat.unknown", RecordingHandler())
    with pytest.raises(ValueError, match="at least one"):
        bus.subscribe((), RecordingHandler())
    with pytest.raises(ValueError, match="queue_size"):
        bus.subscribe("chat.cancelled", RecordingHandler(), queue_size=0)


# --------------------------------------------------------------------------- #
# Journal integration
# --------------------------------------------------------------------------- #


async def test_journal_receives_every_valid_event(
    bus: EventBus,
    journal: EventJournal,
    journal_store: FakeJournalStore,
    factory: EventFactory,
    make_event: Any,
) -> None:
    """Every valid published event becomes one journal row, with correlation."""
    async with running(bus):
        bus.publish(make_event("chat.cancelled"))
        bus.publish(make_event("chat.completed", causation_id="evt_00000000000000ff"))
        await journal.drain(2)
    assert [row.name for row in journal_store.rows] == ["chat.cancelled", "chat.completed"]
    assert journal_store.rows[0].corr_id == "corr_0123456789abcdef"
    assert journal_store.rows[1].causation_id == "evt_00000000000000ff"
    assert journal_store.rows[0].payload_json == '{"session_id":"x","after_chunks":0}'
    assert journal.written == 2
    assert bus.stats.journal_errors == 0


async def test_journal_failure_never_fails_the_producer(
    bus: EventBus,
    journal: EventJournal,
    journal_store: FakeJournalStore,
    handler: RecordingHandler,
    make_event: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A broken journal is counted and logged; publish and delivery are unaffected."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    journal_store.fail_with = RuntimeError
    async with running(bus) as started:
        started.subscribe("chat.cancelled", handler)
        started.publish(make_event("chat.cancelled"))
        await journal.drain(2)
        await started.drain(2)
    assert len(handler.received) == 1
    assert journal.errors == 1
    assert started.stats.journal_errors == 1
    assert "events.journal_append_failed" in _event_names(caplog.records)
    for record in caplog.records:
        assert "journal store failure for the test" not in record.getMessage()


async def test_rejected_event_is_not_journalled(
    bus: EventBus, journal: EventJournal, journal_store: FakeJournalStore, make_event: Any
) -> None:
    """An event that fails validation produces no journal row."""
    valid = make_event("chat.completed")
    bogus = Event(
        event_id=valid.event_id,
        name="chat.cancelled",
        occurred_at=valid.occurred_at,
        seq=valid.seq,
        corr_id=valid.corr_id,
        causation_id=None,
        origin_module="test",
        payload=valid.payload,
    )
    async with running(bus):
        bus.publish(bogus)
        await journal.drain(1)
    assert journal_store.rows == []


async def test_bus_starts_and_stops_the_journal(bus: EventBus) -> None:
    """The journal writer follows the bus lifecycle and leaves no task behind."""
    await bus.start()
    assert worker_task_names() == {"events-journal"}
    await bus.stop(1)
    assert worker_task_names() == set()


async def test_stats_snapshot_is_consistent(
    bus: EventBus, handler: RecordingHandler, make_event: Any
) -> None:
    """The counter snapshot reports subscription count and queue depth."""
    async with running(bus) as started:
        started.subscribe("chat.cancelled", handler)
        stats = started.stats
        assert stats.subscriptions == 1
        assert stats.published == 0
        started.publish(make_event("chat.cancelled"))
        await started.drain(1)
        after = started.stats
        assert after.published == 1
        assert after.delivered == 1
        assert after.dropped == 0
        assert after.rejected == 0
        assert after.pending == 0


async def test_bus_without_a_journal_works(events_settings: EventSettings, make_event: Any) -> None:
    """A journal-less bus is valid (tests, or a process without a database)."""
    bus = EventBus(events_settings)
    handler = RecordingHandler()
    async with running(bus) as started:
        assert started.journal is None
        started.subscribe("chat.cancelled", handler)
        started.publish(make_event("chat.cancelled"))
        await started.drain(1)
        assert started.stats.journal_dropped == 0
        assert started.stats.journal_errors == 0
    assert len(handler.received) == 1


def test_payload_enum_fields_survive_the_bus(bus: EventBus, factory: EventFactory) -> None:
    """A published payload keeps its frozen enum members (no stringly-typed drift)."""
    from event_support import sample_payload

    event = factory.new(
        "gateway.approval.decided",
        sample_payload("gateway.approval.decided"),
        corr_id="corr_0123456789abcdef",
        origin_module="security",
    )
    payload = event.payload
    assert payload.state is ApprovalState.pending  # type: ignore[attr-defined]
    assert payload.delivery is DeliveryStatus.first  # type: ignore[attr-defined]
