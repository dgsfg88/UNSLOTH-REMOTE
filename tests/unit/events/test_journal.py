"""Journal: canonical payload JSON, bounds, best-effort writes and the real adapter."""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from event_support import (
    FakeJournalStore,
    FrozenClock,
    SequentialIds,
    build_events_settings,
    build_settings,
    sample_payload,
)

from unsloth_remote.config import EventSettings
from unsloth_remote.events import (
    MAX_PAYLOAD_JSON_CHARS,
    EventFactory,
    EventJournal,
    JournalRow,
    RepositoryJournalStore,
    payload_to_json,
)
from unsloth_remote.events.types import EVENT_PAYLOAD_TYPES
from unsloth_remote.storage import Database

pytestmark = pytest.mark.unit

LOGGER = "unsloth_remote.events"


def _row(event_id: str = "evt_0000000000000001", **overrides: object) -> JournalRow:
    """Build a journal row with frozen defaults plus any override."""
    values: dict[str, object] = {
        "event_id": event_id,
        "name": "chat.cancelled",
        "seq": 1,
        "occurred_at": 1_000,
        "corr_id": "corr_0123456789abcdef",
        "causation_id": None,
        "origin_module": "telegram",
        "payload_json": '{"session_id":"x"}',
        "created_at": 1_000,
    }
    values.update(overrides)
    return JournalRow(**values)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Serialisation
# --------------------------------------------------------------------------- #


def test_payload_json_is_canonical_and_uses_the_frozen_values() -> None:
    """Keys are the declared fields in order; enums become their string value."""
    payload = sample_payload("gateway.notify.requested")
    encoded = payload_to_json(payload)
    assert encoded == (
        '{"notification_id":"x","level":"info","task_id":"x","body_sha256":"x",'
        '"body_chars":0,"dedupe_hit":false,"delivery":"first"}'
    )
    assert '"text"' not in encoded


def test_payload_json_encodes_datetimes_as_utc_z() -> None:
    """A naive datetime is refused; an aware one is written as ISO-8601 ``Z``."""
    payload = dataclasses.make_dataclass("Probe", [("when", datetime)], frozen=True, slots=True)(
        datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    )
    assert payload_to_json(payload) == '{"when":"2026-12-12T12:00:00Z"}'
    naive = dataclasses.make_dataclass("ProbeNaive", [("when", datetime)], frozen=True, slots=True)(
        datetime(2026, 12, 12, 12, 0)
    )
    with pytest.raises(ValueError, match="naive"):
        payload_to_json(naive)


def test_payload_json_encodes_tuples_as_lists() -> None:
    """A tuple field (``degraded_reasons``) becomes a JSON array."""
    payload = sample_payload("app.health.changed")
    assert payload_to_json(payload) == '{"healthy":false,"degraded_reasons":["x"]}'


def test_payload_json_refuses_a_body_key() -> None:
    """A payload that declares a forbidden key can never reach the journal."""
    probe = dataclasses.make_dataclass("WithText", [("text", str)], frozen=True, slots=True)(
        "hello"
    )
    with pytest.raises(ValueError, match="forbidden body keys"):
        payload_to_json(probe)


def test_payload_json_refuses_a_non_dataclass() -> None:
    """An object payload is a programming error, not a silent ``str()``."""
    with pytest.raises(TypeError, match="not an event payload"):
        payload_to_json({"text": "hello"})


def test_payload_json_refuses_an_oversized_payload() -> None:
    """A payload above the cap is refused instead of being written."""
    payload = dataclasses.make_dataclass("Huge", [("blob", str)], frozen=True, slots=True)(
        "y" * (MAX_PAYLOAD_JSON_CHARS + 10)
    )
    with pytest.raises(ValueError, match="cap"):
        payload_to_json(payload)


def test_every_frozen_payload_serialises_without_a_body_key() -> None:
    """All 38 payloads round-trip to JSON with no forbidden key (§4.3.3)."""
    for name in EVENT_PAYLOAD_TYPES:
        encoded = payload_to_json(sample_payload(name))
        assert encoded.startswith("{") and encoded.endswith("}")
        for forbidden in ('"text"', '"content"', '"card_text"', '"answer_text"', '"caption"'):
            assert forbidden not in encoded
        assert '"reason"' not in encoded


# --------------------------------------------------------------------------- #
# Best-effort writes
# --------------------------------------------------------------------------- #


async def test_disabled_journal_is_inert(clock: FrozenClock) -> None:
    """Without a store the journal reports nothing and accepts everything silently."""
    journal = EventJournal(None, clock=clock, settings=build_events_settings())
    assert journal.enabled is False
    assert await journal.count() == 0
    assert await journal.tail() == ()
    assert await journal.prune(now=1) == 0


async def test_store_failure_is_counted_and_the_writer_recovers(
    clock: FrozenClock,
    store: FakeJournalStore,
    factory: EventFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing append is counted, never raised, and the writer keeps working."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    journal = EventJournal(store, clock=clock, settings=build_events_settings())
    store.fail_with = RuntimeError
    journal.start()
    try:
        journal.submit(_event(factory, "chat.cancelled"))
        await journal.drain(2)
        assert journal.errors == 1
        assert journal.written == 0
        store.fail_with = None
        journal.submit(_event(factory, "chat.cancelled"))
        await journal.drain(2)
    finally:
        await journal.stop(2)
    assert journal.errors == 1
    assert journal.written == 1
    assert len(store.rows) == 1
    messages = [record.getMessage() for record in caplog.records]
    assert "events.journal_append_failed" in messages
    assert all("journal store failure for the test" not in message for message in messages)


async def test_journal_queue_overflow_drops_and_warns(
    clock: FrozenClock, store: FakeJournalStore, factory: EventFactory
) -> None:
    """A full journal queue drops diagnostic rows only; the producer is unaffected."""
    settings = EventSettings(drop_warn_threshold=1)
    journal = EventJournal(store, clock=clock, settings=settings)
    for _ in range(settings.queue_size + 3):
        journal.submit(_event(factory, "chat.cancelled"))
    assert journal.dropped == 3
    assert journal.pending == settings.queue_size
    journal.start()
    await journal.drain(2)
    await journal.stop(2)
    assert journal.written == settings.queue_size


async def test_tail_count_and_prune_delegate_to_the_store(
    clock: FrozenClock, store: FakeJournalStore
) -> None:
    """``count``/``tail``/``prune`` are thin, typed views over the store."""
    await store.append(_row("evt_0000000000000001", occurred_at=1_000))
    await store.append(_row("evt_0000000000000002", occurred_at=2_000))
    journal = EventJournal(store, clock=clock, settings=build_events_settings())
    assert await journal.count() == 2
    tail = await journal.tail(limit=1)
    assert [row.occurred_at for row in tail] == [2_000]
    assert await journal.prune(now=2_500, ttl_s=1_000, max_rows=0) == 1
    assert await journal.count() == 1


async def test_prune_uses_the_settings_snapshot_by_default(
    clock: FrozenClock, store: FakeJournalStore
) -> None:
    """``prune`` falls back to ``events.journal_ttl_s``/``journal_max_rows``."""
    await store.append(_row("evt_0000000000000001", occurred_at=1_000))
    settings = build_events_settings(journal_ttl_s=60, journal_max_rows=1_000)
    journal = EventJournal(store, clock=clock, settings=settings)
    assert await journal.prune(now=10_000) == 1


def test_repository_adapter_requires_a_repository() -> None:
    """Wiring ``None`` is a composition-root defect, not a runtime condition."""
    with pytest.raises(ValueError, match="requires an events journal repository"):
        RepositoryJournalStore(None)


# --------------------------------------------------------------------------- #
# The real repository (duck-typed adapter)
# --------------------------------------------------------------------------- #


async def test_repository_adapter_writes_a_real_journal_row(
    tmp_path: Path, clock: FrozenClock, ids: SequentialIds, factory: EventFactory
) -> None:
    """``RepositoryJournalStore`` feeds ``Database.events_journal`` unchanged.

    This is the one test that proves the duck-typed adapter: ``JournalRow`` must be
    accepted by ``EventJournalRepository.append`` without either module importing the
    other (§4.1.2).
    """
    database = await Database.open(build_settings(tmp_path), clock=clock, ids=ids)
    try:
        journal = EventJournal(
            RepositoryJournalStore(database.events_journal),
            clock=clock,
            settings=build_events_settings(),
        )
        journal.start()
        try:
            journal.submit(_event(factory, "chat.cancelled"))
            await journal.drain(5)
        finally:
            await journal.stop(5)
        assert journal.written == 1
        assert await journal.count() == 1
        rows = await journal.tail(limit=1)
        assert rows[0].name == "chat.cancelled"
        assert rows[0].payload_json == '{"session_id":"x","after_chunks":0}'
        assert rows[0].corr_id == "corr_0123456789abcdef"
        assert rows[0].occurred_at == int(datetime(2026, 12, 12, 12, 0, tzinfo=UTC).timestamp())
        assert await journal.prune(now=rows[0].occurred_at + 10, ttl_s=1, max_rows=0) == 1
        assert await journal.count() == 0
    finally:
        await database.aclose()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _event(factory: EventFactory, name: str):
    """Build one valid event for ``name``."""
    return factory.new(
        name,
        sample_payload(name),
        corr_id="corr_0123456789abcdef",
        origin_module="telegram",
    )
