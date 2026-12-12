"""Envelope factory and the handler-registration seam (no business handlers)."""

from __future__ import annotations

import dataclasses
from datetime import datetime

import pytest
from event_support import FrozenClock, RecordingHandler, SequentialIds, sample_payload

from unsloth_remote.events import EventBus, EventFactory, HandlerBinding, bind_handlers

pytestmark = pytest.mark.unit

CORR = "corr_0123456789abcdef"


@pytest.fixture
def factory(clock: FrozenClock, ids: SequentialIds) -> EventFactory:
    """An envelope factory over the frozen clock and deterministic ids."""
    return EventFactory(clock=clock, ids=ids)


def test_new_builds_a_complete_envelope(factory: EventFactory, clock: FrozenClock) -> None:
    """Ids, sequence, time, correlation and causation come from one place."""
    payload = sample_payload("chat.cancelled")
    event = factory.new(
        "chat.cancelled",
        payload,
        corr_id=CORR,
        origin_module="telegram",
        causation_id="evt_0000000000000001",
    )
    assert event.event_id == "evt_0000000000000001"
    assert event.name == "chat.cancelled"
    assert event.occurred_at is clock.now()
    assert event.seq == 1
    assert event.corr_id == CORR
    assert event.causation_id == "evt_0000000000000001"
    assert event.origin_module == "telegram"
    assert event.payload is payload
    assert event.schema_version == 1


def test_sequence_is_per_process_and_monotonic(factory: EventFactory) -> None:
    """``seq`` is the tie-breaker for equal timestamps."""
    first = factory.new(
        "chat.cancelled", sample_payload("chat.cancelled"), corr_id=CORR, origin_module="telegram"
    )
    second = factory.new(
        "chat.cancelled", sample_payload("chat.cancelled"), corr_id=CORR, origin_module="telegram"
    )
    assert (first.seq, second.seq) == (1, 2)
    assert factory.seq == 2


def test_new_rejects_a_bad_pairing(factory: EventFactory) -> None:
    """A defect at the publisher is loud, unlike ``publish`` (§4.3.3)."""
    with pytest.raises(ValueError, match="4.3.2"):
        factory.new(
            "chat.unknown", sample_payload("chat.cancelled"), corr_id=CORR, origin_module="x"
        )
    with pytest.raises(ValueError, match="requires a"):
        factory.new(
            "chat.cancelled", sample_payload("chat.completed"), corr_id=CORR, origin_module="x"
        )


def test_new_rejects_malformed_metadata(factory: EventFactory) -> None:
    """Correlation ids, module names, causation ids and schema versions are validated."""
    payload = sample_payload("chat.cancelled")
    with pytest.raises(ValueError, match="corr_id"):
        factory.new("chat.cancelled", payload, corr_id="corr_XYZ", origin_module="telegram")
    with pytest.raises(ValueError, match="origin_module"):
        factory.new("chat.cancelled", payload, corr_id=CORR, origin_module="")
    with pytest.raises(ValueError, match="causation_id"):
        factory.new(
            "chat.cancelled", payload, corr_id=CORR, origin_module="telegram", causation_id=""
        )
    with pytest.raises(ValueError, match="schema_version"):
        factory.new(
            "chat.cancelled", payload, corr_id=CORR, origin_module="telegram", schema_version=0
        )


def test_new_rejects_a_naive_clock(ids: SequentialIds) -> None:
    """§4.8.1: an envelope timestamp is always timezone-aware."""

    class NaiveClock(FrozenClock):
        def now(self) -> datetime:
            return datetime(2026, 12, 12, 12, 0)  # noqa: DTZ001 - the defect under test

    factory = EventFactory(clock=NaiveClock(), ids=ids)
    with pytest.raises(ValueError, match="naive"):
        factory.new(
            "chat.cancelled",
            sample_payload("chat.cancelled"),
            corr_id=CORR,
            origin_module="telegram",
        )


async def test_bind_handlers_registers_every_binding(events_settings, journal, make_event) -> None:
    """``bind_handlers`` is the typed seam: one call, one subscription per binding."""
    cancelled = RecordingHandler()
    failed = RecordingHandler()
    bus = EventBus(events_settings, journal=journal)
    names = [binding.names for binding in [HandlerBinding.one("chat.cancelled", cancelled)]]
    assert names == [("chat.cancelled",)]
    await bus.start()
    try:
        subscriptions = bind_handlers(
            bus,
            [
                HandlerBinding.one("chat.cancelled", cancelled),
                HandlerBinding(("chat.failed", "chat.completed"), failed, queue_size=32),
            ],
        )
        assert len(subscriptions) == 2
        bus.publish(make_event("chat.cancelled"))
        bus.publish(make_event("chat.failed"))
        bus.publish(make_event("chat.completed"))
        await bus.drain(2)
    finally:
        await bus.stop(1)
    assert cancelled.names == ["chat.cancelled"]
    assert failed.names == ["chat.failed", "chat.completed"]


def test_handler_binding_is_frozen() -> None:
    """A binding is an immutable value, and its default keeps ``events.queue_size``."""
    binding = HandlerBinding.one("chat.cancelled", RecordingHandler())
    assert binding.queue_size is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.queue_size = 4  # type: ignore[misc]
