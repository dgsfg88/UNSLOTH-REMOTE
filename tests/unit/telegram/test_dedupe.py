"""Bounded TTL update deduplication (P3-1, ``telegram.update_dedupe_ttl_s``)."""

from __future__ import annotations

import pytest
from telegram_support import FakeClock

from unsloth_remote.telegram.dedupe import MAX_TRACKED_UPDATES, UpdateDeduper

pytestmark = pytest.mark.unit


def test_first_sighting_is_new_and_the_second_is_a_duplicate() -> None:
    """Telegram retries the same update; only the first may be routed."""
    dedupe = UpdateDeduper(600, clock=FakeClock())
    assert dedupe.seen(101) is False
    assert dedupe.seen(101) is True
    assert len(dedupe) == 1


def test_an_update_id_is_forgotten_after_the_ttl() -> None:
    """The window is the configured TTL, not forever."""
    clock = FakeClock()
    dedupe = UpdateDeduper(600, clock=clock)
    assert dedupe.seen(7) is False
    clock.advance(599)
    assert dedupe.seen(7) is True
    clock.advance(2)
    assert dedupe.seen(7) is False


def test_distinct_ids_do_not_collide() -> None:
    """The cache is keyed by id, never by user or chat."""
    dedupe = UpdateDeduper(60, clock=FakeClock())
    assert dedupe.seen(1) is False
    assert dedupe.seen(2) is False
    assert dedupe.seen(1) is True
    assert dedupe.seen(2) is True


def test_none_is_never_remembered() -> None:
    """An unexpected update shape is routed once and never cached."""
    dedupe = UpdateDeduper(60, clock=FakeClock())
    assert dedupe.seen(None) is False
    assert dedupe.seen(None) is False
    assert len(dedupe) == 0


def test_the_map_is_bounded_and_evicts_the_oldest() -> None:
    """A burst cannot grow the structure without limit."""
    clock = FakeClock()
    dedupe = UpdateDeduper(600, max_entries=2, clock=clock)
    assert dedupe.seen(1) is False
    assert dedupe.seen(2) is False
    assert dedupe.seen(3) is False
    assert len(dedupe) == 2
    # The oldest entry was evicted, so it is treated as new again.
    assert dedupe.seen(1) is False


def test_expired_entries_are_pruned_on_the_next_insert() -> None:
    """Pruning keeps the map small without a background task."""
    clock = FakeClock()
    dedupe = UpdateDeduper(60, clock=clock)
    dedupe.seen(1)
    dedupe.seen(2)
    clock.advance(61)
    dedupe.seen(3)
    assert len(dedupe) == 1


def test_discard_allows_a_deliberate_retry() -> None:
    """A caller that failed before routing can hand the id back."""
    dedupe = UpdateDeduper(60, clock=FakeClock())
    assert dedupe.seen(5) is False
    dedupe.discard(5)
    assert dedupe.seen(5) is False


def test_clear_empties_the_cache() -> None:
    """A transport restart starts from an empty cache."""
    dedupe = UpdateDeduper(60, clock=FakeClock())
    dedupe.seen(1)
    dedupe.clear()
    assert len(dedupe) == 0


def test_the_ttl_is_exposed_and_the_default_bound_is_documented() -> None:
    """The effective TTL and the hard bound are observable, not implicit."""
    dedupe = UpdateDeduper(600, clock=FakeClock())
    assert dedupe.ttl_s == 600
    assert MAX_TRACKED_UPDATES >= 1000


def test_a_non_positive_ttl_is_clamped() -> None:
    """A zero TTL would disable dedupe entirely; it is clamped instead."""
    dedupe = UpdateDeduper(0, clock=FakeClock())
    assert dedupe.ttl_s == 1
    assert dedupe.seen(9) is False
    assert dedupe.seen(9) is True
