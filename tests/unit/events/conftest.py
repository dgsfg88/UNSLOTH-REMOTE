"""Fixtures for the events unit tests (deterministic, offline, no real clock)."""

from __future__ import annotations

import pytest
from event_support import (
    FakeJournalStore,
    FrozenClock,
    RecordingHandler,
    SequentialIds,
    build_events_settings,
    sample_payload,
)

from unsloth_remote.config import EventSettings
from unsloth_remote.events import EventBus, EventFactory, EventJournal
from unsloth_remote.ports import Event


@pytest.fixture
def clock() -> FrozenClock:
    """A frozen, deterministic clock."""
    return FrozenClock()


@pytest.fixture
def ids() -> SequentialIds:
    """A deterministic id generator producing frozen-format ids."""
    return SequentialIds()


@pytest.fixture
def events_settings() -> EventSettings:
    """Small but valid ``events.*`` settings (``queue_size=8``)."""
    return build_events_settings()


@pytest.fixture
def factory(clock: FrozenClock, ids: SequentialIds) -> EventFactory:
    """An envelope factory over the frozen clock and deterministic ids."""
    return EventFactory(clock=clock, ids=ids)


@pytest.fixture
def journal_store() -> FakeJournalStore:
    """An in-memory journal store."""
    return FakeJournalStore()


@pytest.fixture
def store(journal_store: FakeJournalStore) -> FakeJournalStore:
    """Alias of :func:`journal_store` for the journal-focused tests."""
    return journal_store


@pytest.fixture
def journal(
    journal_store: FakeJournalStore, clock: FrozenClock, events_settings: EventSettings
) -> EventJournal:
    """A journal over the in-memory store."""
    return EventJournal(journal_store, clock=clock, settings=events_settings)


@pytest.fixture
def bus(events_settings: EventSettings, journal: EventJournal) -> EventBus:
    """A bus with an attached journal (not started; call ``await bus.start()``)."""
    return EventBus(events_settings, journal=journal)


@pytest.fixture
def handler() -> RecordingHandler:
    """A recording subscriber."""
    return RecordingHandler()


@pytest.fixture
def make_event(factory: EventFactory):
    """Return a factory that builds a valid ``Event`` for a name with a sample payload."""

    def build(name: str, *, causation_id: str | None = None) -> Event:
        return factory.new(
            name,
            sample_payload(name),
            corr_id="corr_0123456789abcdef",
            origin_module="test",
            causation_id=causation_id,
        )

    return build
